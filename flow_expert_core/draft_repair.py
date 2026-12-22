"""Controlled, finite self-check repair loop for FlowModel drafts (FB-0007).

This module is a pure in-memory wrapper around
:func:`flow_expert_core.draft_gate.seal_draft` and the real
:class:`flow_expert_core.quality_guard.QualityGuard`:

1. The caller supplies verified source snapshots and an injected
   ``builder_fn`` that returns a FlowModel draft dict.  A one-argument builder
   receives the feedback mapping; a builder declaring two or more positional
   parameters receives ``(snapshots_copy, feedback)``.
2. Every round calls the real ``seal_draft`` (provenance/seal gate + real
   QualityGuard).  Nothing here rewrites, relaxes or clears the guard policy,
   and source snapshots are never modified.
3. When a round fails, a structured, sanitized feedback summary (rule ids,
   violation counts, per-rule statistics and capped violation snippets) is
   handed to the next builder call.  The loop retries at most ``max_attempts``
   times (default 3, hard cap 5) and never loops unboundedly.
4. Only a passed sealed draft is returned as ``ok=True`` with ``draft`` and the
   full ``guard_report``.  When attempts are exhausted the result is
   ``ok=False`` with ``draft=None`` and per-round sanitized statistics/summaries
   are retained in ``rounds``.

Design boundaries
-----------------
* No network calls, no filesystem reads/writes, no clock, no git and no
  process/flow-specific literals: everything is derived from the injected
  snapshots, builder and guard policy.
* ``assumptions_pending_confirmation`` is never cleared or rewritten by the
  loop; the sealed draft returned on success keeps it verbatim, and failed
  rounds expose a sanitized copy only as repair material for the builder.
* All error/violation text exposed in feedback and round summaries is
  scrubbed (including snapshot URL/sensitive values and ``extra_secrets``)
  and length-capped before being returned.
"""
from __future__ import annotations

import copy
import inspect
from typing import Any, Callable, Iterable, Mapping

from .draft_gate import seal_draft
from .source_model_builder import (
    _collect_secrets,
    _normalize_secrets,
    _scrub_text,
)

__all__ = [
    "DRAFT_REPAIR_SCHEMA",
    "DRAFT_REPAIR_FEEDBACK_SCHEMA",
    "DEFAULT_MAX_ATTEMPTS",
    "HARD_MAX_ATTEMPTS",
    "MAX_FEEDBACK_VIOLATIONS",
    "MAX_MESSAGE_CHARS",
    "DRAFT_REPAIR_CONFIG_INVALID",
    "DRAFT_REPAIR_BUILDER_NOT_CALLABLE",
    "DRAFT_REPAIR_BUILDER_SIGNATURE_INVALID",
    "DRAFT_REPAIR_BUILDER_FAILED",
    "DRAFT_REPAIR_GATE_ERROR",
    "DRAFT_REPAIR_EXHAUSTED",
    "BuilderFn",
    "repair_draft",
]

DRAFT_REPAIR_SCHEMA = "flow.expert.draft-repair/1.0"
DRAFT_REPAIR_FEEDBACK_SCHEMA = "flow.expert.draft-repair-feedback/1.0"

DEFAULT_MAX_ATTEMPTS = 3
HARD_MAX_ATTEMPTS = 5
MAX_FEEDBACK_VIOLATIONS = 30
MAX_MESSAGE_CHARS = 240

# Explicit machine-readable error codes (never silently degrade).
DRAFT_REPAIR_CONFIG_INVALID = "DRAFT_REPAIR_CONFIG_INVALID"
DRAFT_REPAIR_BUILDER_NOT_CALLABLE = "DRAFT_REPAIR_BUILDER_NOT_CALLABLE"
DRAFT_REPAIR_BUILDER_SIGNATURE_INVALID = "DRAFT_REPAIR_BUILDER_SIGNATURE_INVALID"
DRAFT_REPAIR_BUILDER_FAILED = "DRAFT_REPAIR_BUILDER_FAILED"
DRAFT_REPAIR_GATE_ERROR = "DRAFT_REPAIR_GATE_ERROR"
DRAFT_REPAIR_EXHAUSTED = "DRAFT_REPAIR_EXHAUSTED"

BuilderFn = Callable[..., Any]

_INSTRUCTIONS = (
    "仅根据结构化违规摘要修复草案；不得放宽、删除或绕过 QualityGuard 规则。",
    "必须保留全部 assumptions_pending_confirmation，不得清空或声明已定稿/已确认。",
    "不得修改来源快照、哈希或来源引用；只返回完整的 FlowModel 草案 dict。",
)


# ---------------------------------------------------------------------------
# Config / builder signature helpers
# ---------------------------------------------------------------------------


def _resolve_max_attempts(value: Any) -> tuple[int | None, Any, bool, str | None]:
    """Return (effective, requested, capped, error)."""
    if value is None:
        return DEFAULT_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS, False, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, value, False, "max_attempts 必须是 1..5 的整数"
    if value < 1:
        return None, value, False, "max_attempts 必须是 1..5 的整数"
    if value > HARD_MAX_ATTEMPTS:
        return HARD_MAX_ATTEMPTS, value, True, None
    return value, value, False, None


def _detect_builder_style(builder_fn: Any) -> str | None:
    """Detect whether the builder takes feedback only or (snapshot, feedback)."""
    try:
        sig = inspect.signature(builder_fn)
    except (TypeError, ValueError):
        return "feedback"
    params = list(sig.parameters.values())
    positional = [
        p for p in params
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind is p.VAR_POSITIONAL for p in params)
    has_feedback_kw = any(
        p.kind is p.KEYWORD_ONLY and p.name == "feedback" for p in params
    )
    if len(positional) >= 2 or (has_varargs and len(positional) >= 1):
        return "snapshot_and_feedback"
    if len(positional) == 1 or has_varargs:
        return "feedback"
    if has_feedback_kw:
        return "feedback_keyword"
    return None


def _invoke_builder(
    builder_fn: BuilderFn,
    snapshots: Any,
    feedback: Mapping[str, Any],
    style: str,
) -> Any:
    if style == "snapshot_and_feedback":
        return builder_fn(copy.deepcopy(snapshots), copy.deepcopy(dict(feedback)))
    if style == "feedback_keyword":
        return builder_fn(feedback=copy.deepcopy(dict(feedback)))
    return builder_fn(copy.deepcopy(dict(feedback)))


# ---------------------------------------------------------------------------
# Redaction helpers
# ---------------------------------------------------------------------------


def _prepare_secrets(snapshots: Any, extra_secrets: Iterable[Any] | None) -> tuple[str, ...]:
    secrets: set[str] = set(_normalize_secrets(extra_secrets))
    try:
        _collect_secrets(snapshots, secrets)
    except Exception:  # noqa: BLE001 - defensive: redaction must not crash the loop
        pass
    return tuple(sorted(
        {s for s in secrets if isinstance(s, str) and len(s) >= 2},
        key=lambda s: (-len(s), s),
    ))


def _scrub(value: Any, secrets: tuple[str, ...]) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    return _scrub_text(value, secrets)


def _clip(text: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _scrub_clip(value: Any, secrets: tuple[str, ...], limit: int = MAX_MESSAGE_CHARS) -> str:
    # Redact before truncation so a secret crossing the cut is not half-leaked.
    return _clip(_scrub(value, secrets), limit)


def _sanitize_obj(value: Any, secrets: tuple[str, ...], *, depth: int = 0) -> Any:
    if depth > 6:
        return "[truncated]"
    if isinstance(value, str):
        return _scrub_clip(value, secrets)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= 50:
                break
            safe_key = _scrub_clip(key if isinstance(key, str) else str(key), secrets, 80)
            out[safe_key] = _sanitize_obj(item, secrets, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_obj(item, secrets, depth=depth + 1) for item in list(value)[:50]]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    return _scrub_clip(type(value).__name__, secrets, 80)


def _safe_exception_text(exc: BaseException, secrets: tuple[str, ...]) -> str:
    try:
        raw = f"{type(exc).__name__}: {str(exc)}"
    except Exception:  # noqa: BLE001 - broken __str__ must not escape
        raw = type(exc).__name__
    return _scrub_clip(raw, secrets, MAX_MESSAGE_CHARS)


# ---------------------------------------------------------------------------
# Feedback / round summaries
# ---------------------------------------------------------------------------


def _build_feedback(
    *,
    attempt: int,
    max_attempts: int,
    previous_round: Mapping[str, Any] | None,
) -> dict[str, Any]:
    feedback: dict[str, Any] = {
        "schema": DRAFT_REPAIR_FEEDBACK_SCHEMA,
        "attempt": attempt,
        "previous_attempt": None,
        "max_attempts": max_attempts,
        "previous_ok": None,
        "code": None,
        "error_codes": [],
        "rule_ids": [],
        "violation_count": 0,
        "by_rule": {},
        "violations": [],
        "violations_truncated": False,
        "messages": [],
        "pending_confirmation_count": None,
        "pending_assumptions": [],
        "instructions": list(_INSTRUCTIONS),
    }
    if previous_round is not None:
        feedback.update({
            "previous_attempt": previous_round.get("attempt"),
            "previous_ok": False,
            "code": previous_round.get("code"),
            "error_codes": list(previous_round.get("error_codes") or ()),
            "rule_ids": list(previous_round.get("rule_ids") or ()),
            "violation_count": previous_round.get("violation_count", 0),
            "by_rule": copy.deepcopy(dict(previous_round.get("by_rule") or {})),
            "violations": copy.deepcopy(list(previous_round.get("violations") or ())),
            "violations_truncated": bool(previous_round.get("violations_truncated")),
            "messages": list(previous_round.get("messages") or ()),
            "pending_confirmation_count": previous_round.get("pending_confirmation_count"),
            "pending_assumptions": copy.deepcopy(
                list(previous_round.get("pending_assumptions") or ())),
        })
    return feedback


def _summarize_gate_result(
    attempt: int,
    result: Any,
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    report = result.guard_report if isinstance(result.guard_report, Mapping) else None
    passed = bool(result.ok) and bool(result.passed) and isinstance(result.draft, dict)

    raw_violations: list[Any] = []
    if report is not None:
        candidate = report.get("violations")
        if isinstance(candidate, (list, tuple)):
            raw_violations = list(candidate)

    violations: list[dict[str, Any]] = []
    by_rule: dict[str, int] = {}
    rule_ids: set[str] = set()
    for item in raw_violations:
        if not isinstance(item, Mapping):
            continue
        rid = _scrub_clip(item.get("rule_id") or "", secrets, 80)
        entry = {
            "rule_id": rid,
            "severity": _scrub_clip(item.get("severity") or "", secrets, 40),
            "object_type": _scrub_clip(item.get("object_type") or "", secrets, 80),
            "object_code": _scrub_clip(item.get("object_code") or "", secrets, 120),
            "field": _scrub_clip(item.get("field") or "", secrets, 120),
            "message": _scrub_clip(item.get("message") or "", secrets, MAX_MESSAGE_CHARS),
        }
        if len(violations) < MAX_FEEDBACK_VIOLATIONS:
            violations.append(entry)
        if rid:
            rule_ids.add(rid)
            by_rule[rid] = by_rule.get(rid, 0) + 1

    if report is not None:
        raw_count = report.get("count")
        violation_count = (
            raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool)
            else len(raw_violations)
        )
        if not raw_violations:
            raw_by_rule = report.get("by_rule")
            if isinstance(raw_by_rule, Mapping):
                for key, value in raw_by_rule.items():
                    rid = _scrub_clip(key, secrets, 80)
                    if not rid:
                        continue
                    cnt = value if isinstance(value, int) and not isinstance(value, bool) else 0
                    by_rule[rid] = by_rule.get(rid, 0) + cnt
                    rule_ids.add(rid)
    else:
        violation_count = 0
        for error in result.errors or ():
            if not isinstance(error, Mapping):
                continue
            detail = error.get("detail")
            if not isinstance(detail, Mapping):
                continue
            raw_count = detail.get("count")
            if isinstance(raw_count, int) and not isinstance(raw_count, bool):
                violation_count = raw_count
            raw_ids = detail.get("rule_ids")
            if isinstance(raw_ids, (list, tuple)):
                for rid in raw_ids:
                    cleaned = _scrub_clip(rid, secrets, 80)
                    if cleaned:
                        rule_ids.add(cleaned)

    if violation_count < 0:
        violation_count = 0
    violations_truncated = (
        len(raw_violations) > len(violations) or violation_count > len(violations)
    )

    error_codes: list[str] = []
    messages: list[str] = []
    errors: list[dict[str, Any]] = []
    for error in result.errors or ():
        if not isinstance(error, Mapping):
            continue
        code = _scrub_clip(error.get("code") or "", secrets, 80)
        message = _scrub_clip(error.get("message") or "", secrets, MAX_MESSAGE_CHARS)
        if code and code not in error_codes:
            error_codes.append(code)
        line = f"{code}: {message}" if code else message
        if line and line not in messages:
            messages.append(line)
        clean: dict[str, Any] = {"code": code, "message": message}
        detail = error.get("detail")
        if isinstance(detail, Mapping):
            clean["detail"] = _sanitize_obj(detail, secrets)
        errors.append(clean)
    if result.code and not passed:
        clean_code = _scrub_clip(result.code, secrets, 80)
        if clean_code and clean_code not in error_codes:
            error_codes.append(clean_code)
        if not messages:
            messages.append(clean_code)

    checked_rules: list[str] = []
    if report is not None and isinstance(report.get("checked_rules"), (list, tuple)):
        for rid in list(report.get("checked_rules"))[:200]:
            cleaned = _scrub_clip(rid, secrets, 80)
            if cleaned:
                checked_rules.append(cleaned)

    policy_hash = ""
    model_hash = ""
    if report is not None:
        policy_hash = _scrub_clip(report.get("policy_hash") or "", secrets, 128)
        model_hash = _scrub_clip(report.get("model_hash") or "", secrets, 128)

    has_provenance = result.provenance is not None
    pending_sanitized: list[Any] = []
    pending_count: int | None = None
    if has_provenance:
        raw_pending = result.assumptions_pending_confirmation or ()
        pending_sanitized = _sanitize_obj(list(raw_pending), secrets)
        pending_count = len(raw_pending)

    return {
        "attempt": attempt,
        "status": "passed" if passed else "rejected",
        "ok": passed,
        "passed": passed,
        "code": None if passed else _scrub_clip(result.code or "", secrets, 80),
        "error_codes": [] if passed else error_codes,
        "errors": [] if passed else errors,
        "rule_ids": [] if passed else sorted(rule_ids),
        "violation_count": 0 if passed else violation_count,
        "by_rule": {} if passed else dict(sorted(by_rule.items())),
        "violations": [] if passed else violations,
        "violations_truncated": False if passed else violations_truncated,
        "messages": [] if passed else messages,
        "checked_rules": checked_rules,
        "policy_hash": policy_hash,
        "model_hash": model_hash,
        "guard_ran": report is not None,
        "quality_passed": result.quality_passed,
        "pending_confirmation_count": pending_count,
        "pending_assumptions": pending_sanitized,
    }


def _error_round(
    attempt: int,
    code: str,
    message: str,
) -> dict[str, Any]:
    return {
        "attempt": attempt,
        "status": "builder_error" if code == DRAFT_REPAIR_BUILDER_FAILED else "gate_error",
        "ok": False,
        "passed": False,
        "code": code,
        "error_codes": [code],
        "errors": [{"code": code, "message": message}],
        "rule_ids": [],
        "violation_count": 0,
        "by_rule": {},
        "violations": [],
        "violations_truncated": False,
        "messages": [f"{code}: {message}"],
        "checked_rules": [],
        "policy_hash": "",
        "model_hash": "",
        "guard_ran": False,
        "quality_passed": None,
        "pending_confirmation_count": None,
        "pending_assumptions": [],
    }


# ---------------------------------------------------------------------------
# Result builders
# ---------------------------------------------------------------------------


def _base_result(
    *,
    max_attempts: int,
    max_attempts_requested: Any,
    max_attempts_capped: bool,
) -> dict[str, Any]:
    return {
        "schema": DRAFT_REPAIR_SCHEMA,
        "ok": False,
        "passed": False,
        "attempts": 0,
        "max_attempts": max_attempts,
        "max_attempts_requested": max_attempts_requested,
        "max_attempts_capped": max_attempts_capped,
        "exhausted": False,
        "code": None,
        "last_error_code": None,
        "errors": [],
        "draft": None,
        "provenance": None,
        "assumptions_pending_confirmation": [],
        "guard_report": None,
        "rounds": [],
        "feedback_history": [],
    }


def _config_failure(
    code: str,
    message: str,
    *,
    max_attempts: int,
    max_attempts_requested: Any,
    max_attempts_capped: bool,
) -> dict[str, Any]:
    out = _base_result(
        max_attempts=max_attempts,
        max_attempts_requested=max_attempts_requested,
        max_attempts_capped=max_attempts_capped,
    )
    out["code"] = code
    out["last_error_code"] = code
    out["errors"] = [{"code": code, "message": message}]
    return out


# ---------------------------------------------------------------------------
# Public entry
# ---------------------------------------------------------------------------


def repair_draft(
    snapshots: Any,
    builder_fn: BuilderFn | None = None,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    policy: Any = None,
    guard_factory: Any = None,
    required_fields: Any = None,
    extra_secrets: Iterable[Any] | None = (),
) -> dict[str, Any]:
    """Generate, seal and self-check a FlowModel draft with bounded retries.

    Parameters
    ----------
    snapshots:
        Verified source snapshots passed through to ``seal_draft`` unchanged.
        Multi-argument builders receive a defensive copy only.
    builder_fn:
        ``builder_fn(feedback) -> dict`` (or
        ``builder_fn(snapshots, feedback) -> dict``).  ``feedback`` is the
        structured repair summary; on the first attempt its lists are empty.
        Every call receives its own defensive copy.
    max_attempts:
        Maximum number of builder + seal_draft rounds.  Defaults to 3 and is
        hard-capped at 5; out-of-range/non-integer values fail closed.
    policy:
        Optional in-memory ``GuardPolicy`` forwarded to ``seal_draft`` as-is on
        every round (never copied into a weaker policy, never cleared).
    guard_factory:
        Optional ``callable(policy) -> guard`` forwarded to ``seal_draft``
        unchanged on every round; default is the real ``QualityGuard``.
    required_fields:
        Optional draft top-level field override forwarded unchanged.
    extra_secrets:
        Additional literal secret values to scrub from errors/feedback.

    Returns
    -------
    dict
        JSON-serializable result.  Success: ``ok=True`` with the sealed
        ``draft``, ``provenance``, ``assumptions_pending_confirmation`` and
        full ``guard_report``.  Exhaustion: ``ok=False``, ``draft=None``,
        ``code=DRAFT_REPAIR_EXHAUSTED`` and per-round summaries in ``rounds``.
    """
    effective, requested, capped, cfg_error = _resolve_max_attempts(max_attempts)
    if isinstance(requested, (int, bool, str)) or requested is None:
        safe_requested = requested
    else:
        safe_requested = type(requested).__name__

    if cfg_error or effective is None:
        return _config_failure(
            DRAFT_REPAIR_CONFIG_INVALID,
            _scrub(str(cfg_error or "max_attempts 无效"), ()),
            max_attempts=0,
            max_attempts_requested=safe_requested,
            max_attempts_capped=False,
        )

    if not callable(builder_fn):
        return _config_failure(
            DRAFT_REPAIR_BUILDER_NOT_CALLABLE,
            "builder_fn 必须可调用：接收 feedback 并返回 FlowModel 草案 dict",
            max_attempts=effective,
            max_attempts_requested=safe_requested,
            max_attempts_capped=capped,
        )

    style = _detect_builder_style(builder_fn)
    if style is None:
        return _config_failure(
            DRAFT_REPAIR_BUILDER_SIGNATURE_INVALID,
            "builder_fn 必须声明 feedback 参数（或 snapshots, feedback 两个位置参数）",
            max_attempts=effective,
            max_attempts_requested=safe_requested,
            max_attempts_capped=capped,
        )

    secrets = _prepare_secrets(snapshots, extra_secrets)
    rounds: list[dict[str, Any]] = []
    feedback_history: list[dict[str, Any]] = []
    feedback = _build_feedback(attempt=1, max_attempts=effective, previous_round=None)

    for attempt in range(1, effective + 1):
        feedback_history.append(copy.deepcopy(feedback))
        try:
            candidate = _invoke_builder(builder_fn, snapshots, feedback, style)
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized typed failure
            round_record = _error_round(
                attempt,
                DRAFT_REPAIR_BUILDER_FAILED,
                _safe_exception_text(exc, secrets),
            )
            rounds.append(round_record)
            feedback = _build_feedback(
                attempt=attempt + 1, max_attempts=effective, previous_round=round_record)
            continue

        try:
            gate_result = seal_draft(
                snapshots,
                draft=candidate,
                policy=policy,
                guard_factory=guard_factory,
                required_fields=required_fields,
            )
        except Exception as exc:  # noqa: BLE001 - mapped to sanitized typed failure
            round_record = _error_round(
                attempt,
                DRAFT_REPAIR_GATE_ERROR,
                _safe_exception_text(exc, secrets),
            )
            rounds.append(round_record)
            feedback = _build_feedback(
                attempt=attempt + 1, max_attempts=effective, previous_round=round_record)
            continue

        passed = (
            bool(getattr(gate_result, "ok", False))
            and bool(getattr(gate_result, "passed", False))
            and isinstance(getattr(gate_result, "draft", None), dict)
        )
        round_record = _summarize_gate_result(attempt, gate_result, secrets)
        if passed and round_record["passed"]:
            rounds.append(round_record)
            out = _base_result(
                max_attempts=effective,
                max_attempts_requested=safe_requested,
                max_attempts_capped=capped,
            )
            out.update({
                "ok": True,
                "passed": True,
                "attempts": len(rounds),
                "exhausted": False,
                "code": None,
                "last_error_code": None,
                "errors": [],
                "draft": copy.deepcopy(gate_result.draft),
                "provenance": copy.deepcopy(gate_result.provenance),
                "assumptions_pending_confirmation": [
                    copy.deepcopy(item) for item in (gate_result.assumptions_pending_confirmation or ())
                ],
                "guard_report": copy.deepcopy(gate_result.guard_report),
                "rounds": rounds,
                "feedback_history": feedback_history,
            })
            return out

        if not round_record["passed"]:
            # Fail-closed: an ok-looking gate result without usable draft is a rejection.
            if round_record["ok"]:
                round_record = dict(round_record)
                round_record.update({
                    "status": "gate_error",
                    "ok": False,
                    "passed": False,
                    "code": DRAFT_REPAIR_GATE_ERROR,
                    "error_codes": [DRAFT_REPAIR_GATE_ERROR],
                    "errors": [{
                        "code": DRAFT_REPAIR_GATE_ERROR,
                        "message": "seal_draft 未返回可用草案",
                    }],
                    "messages": [f"{DRAFT_REPAIR_GATE_ERROR}: seal_draft 未返回可用草案"],
                })
        rounds.append(round_record)
        feedback = _build_feedback(
            attempt=attempt + 1, max_attempts=effective, previous_round=round_record)

    last = rounds[-1] if rounds else {}
    out = _base_result(
        max_attempts=effective,
        max_attempts_requested=safe_requested,
        max_attempts_capped=capped,
    )
    out.update({
        "attempts": len(rounds),
        "exhausted": bool(rounds),
        "code": DRAFT_REPAIR_EXHAUSTED if rounds else DRAFT_REPAIR_GATE_ERROR,
        "last_error_code": last.get("code"),
        "errors": copy.deepcopy(list(last.get("errors") or ())),
        "rounds": rounds,
        "feedback_history": feedback_history,
    })
    return out
