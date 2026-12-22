"""Pure in-memory production source pipeline orchestration (FB-0007 phase 15).

A thin, fail-closed orchestration layer above the existing pure modules:

1. ``source_intake.read_source_snapshot`` reads the real read-only source
   snapshot once (all I/O stays behind the caller-injected ``reader``).
2. The injected ``model_builder`` produces the base candidate; the candidate is
   normalized with ``draft_normalizer.normalize_draft`` and judged by the real
   ``draft_gate.seal_draft`` (provenance/seal gate + real QualityGuard).
3. When the real gate did not pass, a guard report is available and a
   ``completion_fn`` was injected, ``draft_supplement.supplement_draft`` is
   asked to fill only its supported support-sheet gaps; any applied result is
   normalized again and re-judged by a fresh real ``seal_draft``.
4. When the draft still did not pass, the optional injected
   ``reviewed_draft_postprocessor(draft, guard_report, snapshots) -> dict`` is
   called once for explicit business confirmation / evidence exception
   handling (for example an injected SOD resolver).  Its return value is
   normalized and still judged independently by a fresh real ``seal_draft``;
   it can never relax, replace or bypass the real QualityGuard.
5. Only after the real gate passed is the sealed draft handed to
   ``source_authoring.SourceAuthoringPlanner``.  The planner performs the
   authoritative seal again over a memory replay of the already captured
   snapshot (the injected reader is never called a second time) and builds
   either the real non-executable ``plan_only`` preview or, with
   ``plan_only=False``, invokes only the injected ``create_folder`` /
   ``copy_file`` callbacks through ``new_copy_plan.plan_new_copy``.

Design boundaries
-----------------
* Pure orchestration: no network calls, no filesystem reads/writes, no clock
  side effects, no git and no module-level mutable state.  Every side effect
  stays behind caller-injected callables.  The default policy is an in-memory
``GuardPolicy.load_default()`` (the same authoritative policy used by the
production gate). Explicit in-memory policies may be injected by isolated
tests, but never replace the default.
* Optional injected dependencies (for example a new-copy runtime adapter or a
  SOD resolver) are accepted only as injected callables / objects exposing the
  documented callback methods.  Nothing outside the existing pure modules is
  imported and no specific process, activity, role or template is hardcoded.
* ``create_folder`` / ``copy_file`` accept plain callables (including bound
  methods of a runtime adapter) or an adapter object exposing the method of
  the same name; they are forwarded to ``new_copy_plan`` unchanged.
  ``reviewed_draft_postprocessor`` accepts any callable (or an object exposing
  a callable ``postprocess`` / ``process`` / ``resolve`` method).
* Fail-closed: every stage failure returns ``ok=False`` with the failing
  ``stage``, a machine-readable ``code`` and redacted ``errors``.  A failed
  result carries ``snapshots=None``, ``draft=None``, ``draft_gate=None``,
  ``new_copy_plan=None`` -- no partially usable draft or config is ever
  returned.  ``new_copy_proven`` is True only after a real ``plan_only=False``
  planner run returned a complete new-copy config with a proven new folder
  token and passing provenance over the verified snapshot.
* ``plan_only=True`` is the default: it never invokes ``create_folder`` /
  ``copy_file`` and returns the non-executable preview (``executed=False``,
  ``new_copy_proven=False``, ``usable_as_config=False``).
* Every result records chronological stage audit (``audit``), per-gate
  ``attempts`` and the encountered machine ``codes``.  Audit/attempts never
  contain raw tokens, URLs or exception text; errors are scrubbed of source
  tokens, URL secrets, the parent token, copy-source tokens and extra secrets
  before they leave the module.  Nothing is persisted to disk.
* Result payloads stay in memory only.  As in the existing planner, a
  successful in-memory result may carry snapshot metadata and the new-copy
  config tokens required by the formal entry; callers must not persist or log
  them.
"""
from __future__ import annotations

import copy
import inspect
from collections.abc import Mapping
from typing import Any, Iterable

from . import draft_gate as _draft_gate
from . import draft_normalizer as _draft_normalizer
from . import draft_supplement as _draft_supplement
from . import source_authoring as _source_authoring
from . import source_intake as _source_intake
from .policy import GuardPolicy

SOURCE_PIPELINE_SCHEMA = "flow.expert.source-pipeline/1.0"
SOURCE_PIPELINE_AUDIT_SCHEMA = "flow.expert.source-pipeline-audit/1.0"

# ``stage`` of the result: where the pipeline stopped (success or failure).
STAGE_CONFIG = "config"
STAGE_SOURCE_INTAKE = _source_authoring.STAGE_SOURCE_INTAKE
STAGE_DRAFT_BUILD = "draft_build"
STAGE_DRAFT_NORMALIZE = "draft_normalize"
STAGE_DRAFT_GATE = _source_authoring.STAGE_DRAFT_GATE
STAGE_DRAFT_SUPPLEMENT = "draft_supplement"
STAGE_REVIEWED_POSTPROCESS = "reviewed_draft_postprocess"
STAGE_NEW_COPY_PLAN = _source_authoring.STAGE_NEW_COPY_PLAN
STAGE_PLAN_ONLY = _source_authoring.STAGE_PLAN_ONLY
STAGE_COMPLETE = _source_authoring.STAGE_COMPLETE

# Orchestrator-level machine-readable codes.  Upstream typed codes
# (SourceIntakeError.code, DraftGateResult.code, supplement errors,
# NewCopyError.code, SourceAuthoringPlanner codes) are passed through.
SOURCE_PIPELINE_CONFIG_INVALID = "SOURCE_PIPELINE_CONFIG_INVALID"
SOURCE_PIPELINE_SOURCE_INTAKE_ERROR = "SOURCE_PIPELINE_SOURCE_INTAKE_ERROR"
SOURCE_PIPELINE_SOURCE_SNAPSHOT_INVALID = "SOURCE_PIPELINE_SOURCE_SNAPSHOT_INVALID"
SOURCE_PIPELINE_DRAFT_NORMALIZE_ERROR = "SOURCE_PIPELINE_DRAFT_NORMALIZE_ERROR"
SOURCE_PIPELINE_DRAFT_GATE_ERROR = "SOURCE_PIPELINE_DRAFT_GATE_ERROR"
SOURCE_PIPELINE_DRAFT_NOT_PASSED = "SOURCE_PIPELINE_DRAFT_NOT_PASSED"
SOURCE_PIPELINE_SUPPLEMENT_ERROR = "SOURCE_PIPELINE_SUPPLEMENT_ERROR"
SOURCE_PIPELINE_POSTPROCESSOR_FAILED = "SOURCE_PIPELINE_POSTPROCESSOR_FAILED"
SOURCE_PIPELINE_POSTPROCESSOR_INVALID = "SOURCE_PIPELINE_POSTPROCESSOR_INVALID"
SOURCE_PIPELINE_AUTHORING_ERROR = "SOURCE_PIPELINE_AUTHORING_ERROR"
SOURCE_PIPELINE_PREVIEW_INVALID = "SOURCE_PIPELINE_PREVIEW_INVALID"

# Attempt kinds recorded in ``attempts``.
ATTEMPT_BASE = "base"
ATTEMPT_SUPPLEMENT = "supplement"
ATTEMPT_REVIEWED_POSTPROCESS = "reviewed_postprocess"

_UNSET: Any = object()
_CALLBACK_METHOD_NAMES = ("create_folder", "copy_file")
_POSTPROCESSOR_METHOD_NAMES = (
    "postprocess", "process", "resolve", "resolve_sod_exceptions",
)


# ---------------------------------------------------------------------------
# Small helpers (config resolution / redaction / adapters)
# ---------------------------------------------------------------------------


def _pick(value: Any, default: Any) -> Any:
    return default if value is _UNSET else value


def _resolve_policy(policy: Any) -> Any:
    """Resolve the same authoritative policy used by the production gate.

    ``GuardPolicy()`` (dataclass defaults) omits the production enum and
    incompatible-duty rules, so it must never be the implicit default here.
    Callers may still inject an explicit in-memory policy for isolated tests.
    """
    if policy is None:
        return GuardPolicy.load_default()
    if isinstance(policy, Mapping):
        return GuardPolicy.from_dict(copy.deepcopy(dict(policy)))
    return policy


def _unwrap_callback(value: Any, attr: str) -> Any:
    """Accept a callable or an adapter object exposing the same-named method."""
    if value is None or callable(value):
        return value
    method = getattr(value, attr, None) if attr in _CALLBACK_METHOD_NAMES else None
    if callable(method):
        return method
    return value


def _unwrap_postprocessor(value: Any) -> Any:
    if value is None or callable(value):
        return value
    for attr in _POSTPROCESSOR_METHOD_NAMES:
        method = getattr(value, attr, None)
        if callable(method):
            return method
    return value


def _postprocessor_argument_order(postprocessor: Any) -> str:
    """Detect resolver-style ``(draft, snapshots, guard_report)`` callables.

    The documented contract is ``(draft, guard_report, snapshots) -> dict``.
    Existing pure resolvers (for example an injected SOD resolver) accept
    ``(draft, snapshots, guard_report=None)``; when the injected callable
    clearly declares that order by parameter name it is called accordingly so
    no hardcoded import or fragile wrapper is required.  Anything else keeps
    the documented positional order.
    """
    try:
        signature = inspect.signature(postprocessor)
    except (TypeError, ValueError):
        return "guard_second"
    positional = [
        p.name for p in signature.parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
    ]
    if (len(positional) >= 3 and positional[0] == "draft"
            and positional[1] == "snapshots"
            and positional[2] in ("guard_report", "guard", "report")):
        return "snapshots_second"
    return "guard_second"


def _unwrap_postprocessor_result(reviewed: Any) -> tuple[Any, dict[str, Any] | None]:
    """Unwrap a resolver-style result envelope ``{"draft": {...}, "ok": ...}``.

    A direct FlowModel draft mapping is returned unchanged.  A mapping that
    carries a nested ``draft`` mapping and is not itself a FlowModel draft
    (no ``schema_version``) is treated as a result envelope; its summary
    counts are returned as metadata for the audit trail.
    """
    if (isinstance(reviewed, Mapping)
            and "schema_version" not in reviewed
            and isinstance(reviewed.get("draft"), Mapping)):
        envelope = reviewed
        meta: dict[str, Any] = {"envelope": True, "changed": bool(envelope.get("changed"))}
        resolved_pairs = envelope.get("resolved_pairs")
        unresolved = envelope.get("unresolved")
        added = envelope.get("added")
        meta["resolved_pair_count"] = (
            len(resolved_pairs) if isinstance(resolved_pairs, (list, tuple)) else 0)
        meta["unresolved_count"] = (
            len(unresolved) if isinstance(unresolved, (list, tuple)) else 0)
        meta["added_count"] = (
            len(added) if isinstance(added, (list, tuple)) else 0)
        if envelope.get("ok") is False:
            return None, meta
        return envelope.get("draft"), meta
    return reviewed, None


def _iter_extra_secrets(extra_secrets: Any) -> list[Any]:
    if extra_secrets is None:
        return []
    if isinstance(extra_secrets, (str, bytes)):
        return [extra_secrets]
    try:
        return list(extra_secrets)
    except Exception:  # noqa: BLE001 - defensive: bad extras must not crash
        return []


def _build_secrets(sources: Any, copy_sources: Any, parent_token: Any,
                   extra_secrets: Any) -> set[str]:
    secrets = _source_authoring._collect_secrets(sources, copy_sources, parent_token)
    for value in _iter_extra_secrets(extra_secrets):
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                continue
        if isinstance(value, str) and value.strip():
            secrets.add(value.strip())
            if value != value.strip():
                secrets.add(value)
    return {s for s in secrets if isinstance(s, str) and s}


def _safe_text(value: Any, secrets: set[str]) -> str:
    return _source_authoring._redact_text("" if value is None else value, secrets)


def _add_code(codes: list[str], code: Any, secrets: set[str]) -> None:
    if code is None:
        return
    safe = _safe_text(code, secrets)
    if safe and safe not in codes:
        codes.append(safe)


def _add_stage(stages: list[dict[str, Any]], entry: dict[str, Any]) -> None:
    stages.append(entry)


def _initial_supplement_audit(configured: bool) -> dict[str, Any]:
    return {
        "configured": bool(configured),
        "attempted": False,
        "reason": None,
        "ok": None,
        "applied": False,
        "complete": False,
        "completion_called": False,
        "gap_count": 0,
        "added_l6_count": 0,
        "patched_business_rule_count": 0,
        "unresolved_count": 0,
        "ignored_violation_count": 0,
        "error_codes": [],
    }


def _initial_postprocessor_audit(configured: bool) -> dict[str, Any]:
    return {
        "configured": bool(configured),
        "attempted": False,
        "called": False,
        "applied": False,
        "ok": None,
        "reason": None,
        "code": None,
        "gate_passed": None,
        "error_codes": [],
        "envelope": False,
        "changed": None,
        "resolved_pair_count": 0,
        "unresolved_count": 0,
        "added_count": 0,
    }


# ---------------------------------------------------------------------------
# In-memory replay reader for the authoritative planner pass
# ---------------------------------------------------------------------------


class _ManifestReplayReader:
    """Read-only in-memory replay of an already captured, verified manifest.

    The underlying reader is called exactly once by the pipeline's intake.
    The authoritative ``SourceAuthoringPlanner`` pass re-reads only from this
    replay so no second external/network read can happen or drift.
    """

    def __init__(self, manifest: Mapping[str, Any]) -> None:
        self._items: dict[str, Mapping[str, Any]] = {}
        raw_sources = manifest.get("sources") if isinstance(manifest, Mapping) else None
        if isinstance(raw_sources, list):
            for item in raw_sources:
                if isinstance(item, Mapping) and isinstance(item.get("source_id"), str):
                    self._items[item["source_id"]] = item
        self.reads = 0

    def __call__(self, request: Any) -> dict[str, Any]:
        self.reads += 1
        source_id = getattr(request, "source_id", None)
        item = self._items.get(source_id) if isinstance(source_id, str) else None
        if item is None:
            raise _source_intake.SourceReadError(
                "来源快照回放缺少对应来源，拒绝生成快照",
                source_id=source_id if isinstance(source_id, str) else None,
                code="SOURCE_READ_FAILED",
            )
        return {
            "title": item.get("title") if isinstance(item.get("title"), str) else "",
            "blocks": copy.deepcopy(item.get("blocks") or []),
            "meta": copy.deepcopy(item.get("meta") or {}),
        }


# ---------------------------------------------------------------------------
# Result / audit builders
# ---------------------------------------------------------------------------


def _audit_snapshot(state: Mapping[str, Any], secrets: set[str]) -> dict[str, Any]:
    return {
        "schema": SOURCE_PIPELINE_AUDIT_SCHEMA,
        "stages": _source_authoring._redact_obj(
            copy.deepcopy(state["stages"]), secrets),
        "supplement": _source_authoring._redact_obj(
            copy.deepcopy(state["supplement"]), secrets),
        "postprocessor": _source_authoring._redact_obj(
            copy.deepcopy(state["postprocessor"]), secrets),
        "authoring": (
            _source_authoring._redact_obj(copy.deepcopy(state["authoring"]), secrets)
            if state["authoring"] is not None else None
        ),
    }


def _failure(state: dict[str, Any], *, stage: str, plan_only: bool, code: str,
             message: str, errors: Any, secrets: set[str]) -> dict[str, Any]:
    safe_code = _safe_text(code, secrets)
    safe_message = _safe_text(message, secrets)
    normalized: list[dict[str, Any]] = []
    redacted_errors = _source_authoring._redact_obj(list(errors or []), secrets)
    for item in redacted_errors:
        if isinstance(item, Mapping):
            entry = dict(item)
            entry.setdefault("code", safe_code)
            entry.setdefault("message", safe_message)
            normalized.append(entry)
    if not normalized:
        normalized = [{"code": safe_code, "message": safe_message}]
    _add_code(state["codes"], safe_code, secrets)
    return {
        "schema": SOURCE_PIPELINE_SCHEMA,
        "ok": False,
        "stage": _safe_text(stage, secrets),
        "completed_stages": copy.deepcopy(list(state["completed"])),
        "plan_only": bool(plan_only),
        "code": safe_code,
        "message": safe_message,
        "errors": normalized,
        "executed": False,
        "new_copy_proven": False,
        "snapshots": None,
        "draft": None,
        "draft_gate": None,
        "new_copy_plan": None,
        "assumptions_pending_confirmation": [],
        "attempts": _source_authoring._redact_obj(
            copy.deepcopy(state["attempts"]), secrets),
        "codes": list(state["codes"]),
        "audit": _audit_snapshot(state, secrets),
    }


def _success(state: dict[str, Any], *, stage: str, plan_only: bool,
             snapshots: Mapping[str, Any], draft: Mapping[str, Any],
             gate_dict: Mapping[str, Any], new_copy: Mapping[str, Any],
             secrets: set[str]) -> dict[str, Any]:
    executed = (not plan_only) and stage == STAGE_COMPLETE
    proven = bool(
        executed and isinstance(new_copy, Mapping)
        and new_copy.get("new_copy_proven") is True
    )
    pending = draft.get("assumptions_pending_confirmation")
    pending_list = copy.deepcopy(list(pending)) if isinstance(pending, (list, tuple)) else []
    return {
        "schema": SOURCE_PIPELINE_SCHEMA,
        "ok": True,
        "stage": stage,
        "completed_stages": copy.deepcopy(list(state["completed"])),
        "plan_only": bool(plan_only),
        "code": None,
        "message": "",
        "errors": [],
        "executed": bool(executed and proven),
        "new_copy_proven": proven,
        "snapshots": copy.deepcopy(dict(snapshots)),
        "draft": copy.deepcopy(dict(draft)),
        "draft_gate": copy.deepcopy(dict(gate_dict)),
        "new_copy_plan": copy.deepcopy(dict(new_copy)),
        "assumptions_pending_confirmation": pending_list,
        "attempts": _source_authoring._redact_obj(
            copy.deepcopy(state["attempts"]), secrets),
        "codes": list(state["codes"]),
        "audit": _audit_snapshot(state, secrets),
    }


def _record_attempt(state: dict[str, Any], *, kind: str, gate: Any,
                    secrets: set[str], override_code: Any = None) -> dict[str, Any]:
    """Record one real ``seal_draft`` verdict in attempts/stages/codes."""
    attempts = state["attempts"]
    stages = state["stages"]
    passed = bool(
        gate.ok is True and gate.passed is True and isinstance(gate.draft, dict)
    )
    report = gate.guard_report if isinstance(gate.guard_report, Mapping) else None
    violations = report.get("violations") if report is not None else None
    rule_ids: list[str] = []
    if isinstance(violations, list):
        for item in violations:
            if isinstance(item, Mapping) and item.get("rule_id"):
                rid = _safe_text(item.get("rule_id"), secrets)
                if rid and rid not in rule_ids:
                    rule_ids.append(rid)
        rule_ids.sort()
    raw_count = report.get("count") if report is not None else None
    if isinstance(raw_count, int) and not isinstance(raw_count, bool):
        violation_count = raw_count
    else:
        violation_count = len(violations) if isinstance(violations, list) else 0
    error_codes: list[str] = []
    for err in gate.errors or ():
        if isinstance(err, Mapping) and err.get("code"):
            safe = _safe_text(err.get("code"), secrets)
            if safe and safe not in error_codes:
                error_codes.append(safe)
    if passed:
        code: str | None = None
    else:
        code = _safe_text(
            override_code or gate.code or SOURCE_PIPELINE_DRAFT_NOT_PASSED, secrets)
        if code and code not in error_codes:
            error_codes.append(code)
    attempt = {
        "attempt": len(attempts) + 1,
        "kind": kind,
        "passed": passed,
        "ok": bool(gate.ok),
        "code": code,
        "error_codes": error_codes,
        "quality_passed": gate.quality_passed,
        "guard_ran": report is not None,
        "violation_count": violation_count,
        "rule_ids": rule_ids,
    }
    attempts.append(attempt)
    _add_stage(stages, {
        "stage": STAGE_DRAFT_GATE,
        "ok": passed,
        "code": code,
        "attempt": attempt["attempt"],
        "kind": kind,
        "quality_passed": attempt["quality_passed"],
        "guard_ran": attempt["guard_ran"],
        "violation_count": violation_count,
        "rule_ids": list(rule_ids),
    })
    _add_code(state["codes"], code, secrets)
    for err_code in error_codes:
        _add_code(state["codes"], err_code, secrets)
    return attempt


# ---------------------------------------------------------------------------
# Pipeline service
# ---------------------------------------------------------------------------


class SourcePipeline:
    """Injectable production source pipeline (fail-closed, in-memory only).

    Constructor dependencies (all injectable, no I/O of its own):

    ``reader``
        Read-only source reader callable passed to ``source_intake``.
    ``model_builder``
        ``callable(snapshot_bundle) -> FlowModel draft dict`` (same contract
        as ``draft_gate.seal_draft``); its candidate is normalized and judged
        by the real gate.
    ``completion_fn``
        Optional ``callable(prompt, system, schema) -> str | dict`` used only
        by ``draft_supplement`` for supported support-sheet gaps.
    ``reviewed_draft_postprocessor``
        Optional ``callable(draft, guard_report, snapshots) -> dict`` for
        explicit business confirmation / evidence exception handling (e.g. a
        bound method of an injected SOD resolver).  Called at most once, only
        when the draft has not passed; its result is normalized and judged by
        a fresh real ``seal_draft``.
    ``create_folder`` / ``copy_file``
        Optional copy callbacks (same contract as ``new_copy_plan``) or an
        adapter object exposing the same-named method.  Only invoked when
        ``plan_only=False`` and the real gate passed.
    ``clock`` / ``policy``
        Optional read clock and in-memory ``GuardPolicy`` (mapping allowed);
``None`` policy means the production-authoritative ``GuardPolicy.load_default()``.

    Additional keyword-only defaults mirror ``SourceAuthoringPlanner``:
    ``guard_factory``, ``required_fields``, ``copy_sources``, ``parent_token``,
    ``folder_name``, ``run_name``, ``target_names``, ``request_id``, ``memo``
    and ``extra_secrets`` (extra literal values scrubbed from failures).
    Per-call overrides are accepted by :meth:`plan`.
    """

    def __init__(self, reader: Any = None, model_builder: Any = None,
                 completion_fn: Any = None, *,
                 reviewed_draft_postprocessor: Any = None,
                 create_folder: Any = None, copy_file: Any = None,
                 clock: Any = None, policy: Any = None,
                 guard_factory: Any = None, required_fields: Any = None,
                 copy_sources: Any = None, parent_token: Any = "",
                 folder_name: Any = "", run_name: Any = "", target_names: Any = None,
                 request_id: Any = "", memo: Any = None,
                 extra_secrets: Any = ()) -> None:
        self._reader = reader
        self._model_builder = model_builder
        self._completion_fn = completion_fn
        self._reviewed_draft_postprocessor = reviewed_draft_postprocessor
        self._create_folder = create_folder
        self._copy_file = copy_file
        self._clock = clock
        self._policy = policy
        self._guard_factory = guard_factory
        self._required_fields = required_fields
        self._copy_sources = copy_sources
        self._parent_token = parent_token
        self._folder_name = folder_name
        self._run_name = run_name
        self._target_names = target_names
        self._request_id = request_id
        self._memo = memo
        self._extra_secrets = extra_secrets

    # -- public entry -----------------------------------------------------
    def plan(self, sources: Any, *, plan_only: bool = True,
             reader: Any = _UNSET, model_builder: Any = _UNSET,
             completion_fn: Any = _UNSET,
             reviewed_draft_postprocessor: Any = _UNSET,
             create_folder: Any = _UNSET, copy_file: Any = _UNSET,
             clock: Any = _UNSET, policy: Any = _UNSET,
             guard_factory: Any = _UNSET, required_fields: Any = _UNSET,
             copy_sources: Any = _UNSET, parent_token: Any = _UNSET,
             folder_name: Any = _UNSET, run_name: Any = _UNSET,
             target_names: Any = _UNSET, request_id: Any = _UNSET,
             memo: Any = _UNSET, extra_secrets: Any = _UNSET) -> dict[str, Any]:
        """Run intake -> build/normalize/real gate -> supplement -> review ->
        authoritative planner preview or copy execution.

        Returns a JSON-serializable dict.  On any stage failure the result has
        ``ok=False``, the failing ``stage``/``code``, redacted ``errors``,
        ``draft=None``, ``draft_gate=None``, ``new_copy_plan=None`` and
        ``snapshots=None``.  On success ``stage`` is ``"plan_only"`` for the
        non-executable preview or ``"complete"`` for a proven new-copy config.
        """
        plan_only = bool(plan_only)
        reader = _pick(reader, self._reader)
        model_builder = _pick(model_builder, self._model_builder)
        completion_fn = _pick(completion_fn, self._completion_fn)
        postprocessor = _unwrap_postprocessor(
            _pick(reviewed_draft_postprocessor, self._reviewed_draft_postprocessor))
        create_folder = _unwrap_callback(
            _pick(create_folder, self._create_folder), "create_folder")
        copy_file = _unwrap_callback(
            _pick(copy_file, self._copy_file), "copy_file")
        clock = _pick(clock, self._clock)
        policy = _pick(policy, self._policy)
        guard_factory = _pick(guard_factory, self._guard_factory)
        required_fields = _pick(required_fields, self._required_fields)
        copy_sources = _pick(copy_sources, self._copy_sources)
        parent_token = _pick(parent_token, self._parent_token)
        folder_name = _pick(folder_name, self._folder_name)
        run_name = _pick(run_name, self._run_name)
        target_names = _pick(target_names, self._target_names)
        request_id = _pick(request_id, self._request_id)
        memo = _pick(memo, self._memo)
        extra_secrets = _pick(extra_secrets, self._extra_secrets)

        sources_list = _source_authoring._as_sources_list(sources)
        secrets = _build_secrets(sources_list, copy_sources, parent_token, extra_secrets)
        state: dict[str, Any] = {
            "attempts": [],
            "stages": [],
            "codes": [],
            "completed": [],
            "supplement": _initial_supplement_audit(completion_fn is not None),
            "postprocessor": _initial_postprocessor_audit(postprocessor is not None),
            "authoring": None,
        }

        def config_failure(message: str, **detail: Any) -> dict[str, Any]:
            err: dict[str, Any] = {"code": SOURCE_PIPELINE_CONFIG_INVALID,
                                   "message": message}
            for key, value in detail.items():
                if value is not None:
                    err[key] = value
            _add_stage(state["stages"], {
                "stage": STAGE_CONFIG, "ok": False,
                "code": SOURCE_PIPELINE_CONFIG_INVALID,
            })
            _add_code(state["codes"], SOURCE_PIPELINE_CONFIG_INVALID, secrets)
            return _failure(
                state, stage=STAGE_CONFIG, plan_only=plan_only,
                code=SOURCE_PIPELINE_CONFIG_INVALID, message=message,
                errors=[err], secrets=secrets)

        # ---- configuration pre-flight (fail closed before any read) -----
        if not callable(model_builder):
            return config_failure(
                "model_builder 必须可调用：接收快照并返回 FlowModel 草案 dict",
                field="model_builder")
        if completion_fn is not None and not callable(completion_fn):
            return config_failure(
                "completion_fn 必须可调用或为 None", field="completion_fn")
        if postprocessor is not None and not callable(postprocessor):
            return config_failure(
                "reviewed_draft_postprocessor 必须可调用或为 None",
                field="reviewed_draft_postprocessor")
        if create_folder is not None and not callable(create_folder):
            return config_failure(
                "create_folder 必须可调用、为暴露 create_folder 方法的适配器或 None",
                field="create_folder")
        if copy_file is not None and not callable(copy_file):
            return config_failure(
                "copy_file 必须可调用、为暴露 copy_file 方法的适配器或 None",
                field="copy_file")
        if clock is not None and not callable(clock):
            return config_failure("clock 必须可调用或为 None", field="clock")
        try:
            resolved_policy = _resolve_policy(policy)
        except Exception as exc:  # noqa: BLE001 - mapped to redacted config failure
            return config_failure(
                "policy 无效，无法在内存中解析 GuardPolicy",
                field="policy", error_type=type(exc).__name__)

        # ---- Stage 1: read-only source snapshot (real reader, once) -----
        try:
            manifest = _source_intake.read_source_snapshot(
                sources_list, reader=reader, clock=clock)
        except _source_intake.SourceIntakeError as exc:
            code = _safe_text(
                getattr(exc, "code", "") or _source_intake.SourceIntakeError.code,
                secrets)
            message = _safe_text(
                str(exc) or "来源读取失败，未生成快照", secrets)
            err: dict[str, Any] = {"code": code, "message": message}
            source_id = getattr(exc, "source_id", None)
            if source_id:
                err["source_id"] = _safe_text(source_id, secrets)
            detail = getattr(exc, "detail", None)
            if detail:
                err["detail"] = _safe_text(detail, secrets)
            _add_stage(state["stages"], {
                "stage": STAGE_SOURCE_INTAKE, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_SOURCE_INTAKE, plan_only=plan_only,
                code=code, message=message, errors=[err], secrets=secrets)
        except Exception as exc:  # noqa: BLE001 - typed redacted failure
            code = SOURCE_PIPELINE_SOURCE_INTAKE_ERROR
            message = "来源读取阶段发生未预期异常，未生成快照，未进入草案构建"
            _add_stage(state["stages"], {
                "stage": STAGE_SOURCE_INTAKE, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_SOURCE_INTAKE, plan_only=plan_only,
                code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message,
                         "error_type": type(exc).__name__}])
        if not isinstance(manifest, Mapping) or manifest.get("ok") is not True:
            code = SOURCE_PIPELINE_SOURCE_INTAKE_ERROR
            message = "来源读取未返回有效快照，未进入草案构建"
            _add_stage(state["stages"], {
                "stage": STAGE_SOURCE_INTAKE, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_SOURCE_INTAKE, plan_only=plan_only,
                code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message}])

        try:
            verification = _source_intake.verify_source_snapshot(manifest)
        except Exception as exc:  # noqa: BLE001 - fail closed on integrity probe error
            code = SOURCE_PIPELINE_SOURCE_SNAPSHOT_INVALID
            message = "来源快照完整性校验发生异常，未进入草案构建"
            _add_stage(state["stages"], {
                "stage": STAGE_SOURCE_INTAKE, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_SOURCE_INTAKE, plan_only=plan_only,
                code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message,
                         "error_type": type(exc).__name__}])
        if not isinstance(verification, Mapping) or verification.get("ok") is not True:
            code = SOURCE_PIPELINE_SOURCE_SNAPSHOT_INVALID
            message = "来源快照完整性校验未通过，未进入草案构建"
            issues = verification.get("issues") if isinstance(verification, Mapping) else None
            safe_issues = _source_authoring._redact_obj(
                copy.deepcopy(issues) if isinstance(issues, list) else [], secrets)
            _add_stage(state["stages"], {
                "stage": STAGE_SOURCE_INTAKE, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_SOURCE_INTAKE, plan_only=plan_only,
                code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message, "issues": safe_issues}])

        state["completed"].append(STAGE_SOURCE_INTAKE)
        _add_stage(state["stages"], {
            "stage": STAGE_SOURCE_INTAKE, "ok": True, "code": None,
            "verified": True,
            "source_count": manifest.get("source_count"),
            "manifest_sha256": _safe_text(manifest.get("manifest_sha256") or "", secrets),
        })

        # ---- Stages 2-4: builder -> normalize -> real seal_draft ---------
        base_state: dict[str, Any] = {"normalized": None, "error": None}

        def _base_builder(bundle: Any) -> dict[str, Any]:
            try:
                raw = model_builder(bundle)
            except Exception as exc:  # noqa: BLE001 - re-raised, mapped by seal_draft
                base_state["error"] = {
                    "stage": STAGE_DRAFT_BUILD,
                    "code": _draft_gate.DRAFT_BUILDER_FAILED,
                    "error_type": type(exc).__name__,
                }
                raise
            if not isinstance(raw, Mapping):
                base_state["error"] = {
                    "stage": STAGE_DRAFT_BUILD,
                    "code": _draft_gate.DRAFT_NOT_OBJECT,
                    "error_type": type(raw).__name__,
                }
                raise TypeError("model_builder must return a FlowModel draft mapping")
            try:
                normalized = _draft_normalizer.normalize_draft(
                    raw, policy=resolved_policy)
            except Exception as exc:  # noqa: BLE001 - re-raised, mapped below
                base_state["error"] = {
                    "stage": STAGE_DRAFT_NORMALIZE,
                    "code": SOURCE_PIPELINE_DRAFT_NORMALIZE_ERROR,
                    "error_type": type(exc).__name__,
                }
                raise
            base_state["normalized"] = normalized
            return normalized

        try:
            gate1 = _draft_gate.seal_draft(
                manifest, model_builder=_base_builder, policy=resolved_policy,
                guard_factory=guard_factory, required_fields=required_fields)
        except Exception as exc:  # noqa: BLE001 - mapped to typed redacted failure
            code = SOURCE_PIPELINE_DRAFT_GATE_ERROR
            message = "草案审核阶段发生未预期异常，未生成可用草稿"
            _add_stage(state["stages"], {
                "stage": STAGE_DRAFT_GATE, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_DRAFT_GATE, plan_only=plan_only,
                code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message,
                         "error_type": type(exc).__name__}])

        build_error = base_state["error"] if isinstance(base_state["error"], Mapping) else None
        override_code = None
        if build_error is not None and gate1.code == _draft_gate.DRAFT_BUILDER_FAILED:
            override_code = build_error["code"]
        attempt1 = _record_attempt(
            state, kind=ATTEMPT_BASE, gate=gate1, secrets=secrets,
            override_code=override_code)
        passed = bool(attempt1["passed"])
        current_gate: Any = gate1
        current_draft: dict[str, Any] | None = (
            copy.deepcopy(gate1.draft) if passed and isinstance(gate1.draft, dict)
            else (copy.deepcopy(base_state["normalized"])
                  if isinstance(base_state["normalized"], dict) else None)
        )

        # Builder/normalize failure: no candidate exists, nothing to supplement.
        if not passed and build_error is not None and override_code is not None:
            gate_errors = _source_authoring._redact_obj(
                [copy.deepcopy(e) for e in (gate1.errors or ())], secrets)
            errors: list[dict[str, Any]] = [
                dict(e) for e in gate_errors if isinstance(e, Mapping)]
            message = ("基础草案构建失败，未生成可用草稿"
                       if build_error["stage"] == STAGE_DRAFT_BUILD
                       else "草案规范化失败，未生成可用草稿")
            if not any(e.get("code") == override_code for e in errors):
                errors.insert(0, {"code": override_code, "message": message,
                                  "error_type": build_error.get("error_type")})
            for entry in errors:
                if entry.get("code") != override_code:
                    continue
                entry["message"] = message
                if not entry.get("error_type"):
                    detail = entry.get("detail")
                    if isinstance(detail, Mapping) and detail.get("error_type"):
                        entry["error_type"] = detail["error_type"]
                    elif build_error.get("error_type"):
                        entry["error_type"] = build_error["error_type"]
            return _failure(
                state, stage=str(build_error["stage"]), plan_only=plan_only,
                code=str(override_code), message=message, errors=errors,
                secrets=secrets)

        # ---- Stage 5: supplement supported gaps + normalize + real seal --
        if (not passed and current_draft is not None
                and callable(completion_fn)
                and isinstance(current_gate.guard_report, Mapping)):
            state["supplement"]["attempted"] = True
            try:
                supplement = _draft_supplement.supplement_draft(
                    current_draft, current_gate.guard_report, completion_fn,
                    policy=resolved_policy,
                    extra_secrets=tuple(sorted(secrets)))
            except Exception as exc:  # noqa: BLE001 - mapped to typed redacted failure
                code = SOURCE_PIPELINE_SUPPLEMENT_ERROR
                message = "草案缺口补充阶段发生未预期异常，未生成可用草稿"
                state["supplement"].update({
                    "attempted": True, "ok": False, "applied": False,
                    "error_codes": [code],
                })
                _add_stage(state["stages"], {
                    "stage": STAGE_DRAFT_SUPPLEMENT, "ok": False, "code": code,
                    "applied": False, "completion_called": False,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_DRAFT_SUPPLEMENT, plan_only=plan_only,
                    code=code, message=message, secrets=secrets,
                    errors=[{"code": code, "message": message,
                             "error_type": type(exc).__name__}])
            if not isinstance(supplement, Mapping):
                code = SOURCE_PIPELINE_SUPPLEMENT_ERROR
                message = "草案缺口补充阶段未返回有效结果，未生成可用草稿"
                state["supplement"].update({
                    "attempted": True, "ok": False, "applied": False,
                    "error_codes": [code],
                })
                _add_stage(state["stages"], {
                    "stage": STAGE_DRAFT_SUPPLEMENT, "ok": False, "code": code,
                    "applied": False, "completion_called": False,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_DRAFT_SUPPLEMENT, plan_only=plan_only,
                    code=code, message=message, secrets=secrets,
                    errors=[{"code": code, "message": message}])

            supplement_errors = [
                e for e in (supplement.get("errors") or []) if isinstance(e, Mapping)]
            supp_error_codes: list[str] = []
            for err in supplement_errors:
                if err.get("code"):
                    safe = _safe_text(err.get("code"), secrets)
                    if safe and safe not in supp_error_codes:
                        supp_error_codes.append(safe)
            supp_audit_raw = (
                supplement.get("audit") if isinstance(supplement.get("audit"), Mapping)
                else {})
            patched_rules = supp_audit_raw.get("patched_business_rules")
            unresolved = supp_audit_raw.get("unresolved")
            state["supplement"].update({
                "ok": bool(supplement.get("ok")),
                "applied": bool(supplement.get("applied")),
                "complete": bool(supplement.get("complete")),
                "completion_called": bool(supp_audit_raw.get("completion_called")),
                "gap_count": int(supp_audit_raw.get("gap_count") or 0),
                "added_l6_count": int(supp_audit_raw.get("added_l6_count") or 0),
                "patched_business_rule_count": (
                    len(patched_rules) if isinstance(patched_rules, (list, tuple)) else 0),
                "unresolved_count": (
                    len(unresolved) if isinstance(unresolved, (list, tuple)) else 0),
                "ignored_violation_count": int(
                    supp_audit_raw.get("ignored_violation_count") or 0),
                "error_codes": supp_error_codes,
            })
            _add_stage(state["stages"], {
                "stage": STAGE_DRAFT_SUPPLEMENT,
                "ok": bool(supplement.get("ok")),
                "code": supp_error_codes[0] if supp_error_codes else None,
                "applied": bool(supplement.get("applied")),
                "complete": bool(supplement.get("complete")),
                "completion_called": bool(supp_audit_raw.get("completion_called")),
                "gap_count": state["supplement"]["gap_count"],
                "added_l6_count": state["supplement"]["added_l6_count"],
                "unresolved_count": state["supplement"]["unresolved_count"],
            })
            for err_code in supp_error_codes:
                _add_code(state["codes"], err_code, secrets)

            if supplement.get("applied") and isinstance(supplement.get("draft"), Mapping):
                state["completed"].append(STAGE_DRAFT_SUPPLEMENT)
                try:
                    supplemented = _draft_normalizer.normalize_draft(
                        supplement["draft"], policy=resolved_policy)
                except Exception as exc:  # noqa: BLE001
                    code = SOURCE_PIPELINE_DRAFT_NORMALIZE_ERROR
                    message = "补充后的草案规范化失败，未生成可用草稿"
                    _add_stage(state["stages"], {
                        "stage": STAGE_DRAFT_NORMALIZE, "ok": False, "code": code,
                    })
                    _add_code(state["codes"], code, secrets)
                    return _failure(
                        state, stage=STAGE_DRAFT_NORMALIZE, plan_only=plan_only,
                        code=code, message=message, secrets=secrets,
                        errors=[{"code": code, "message": message,
                                 "error_type": type(exc).__name__}])
                try:
                    gate2 = _draft_gate.seal_draft(
                        manifest, draft=supplemented, policy=resolved_policy,
                        guard_factory=guard_factory, required_fields=required_fields)
                except Exception as exc:  # noqa: BLE001
                    code = SOURCE_PIPELINE_DRAFT_GATE_ERROR
                    message = "草案审核阶段发生未预期异常，未生成可用草稿"
                    _add_stage(state["stages"], {
                        "stage": STAGE_DRAFT_GATE, "ok": False, "code": code,
                    })
                    _add_code(state["codes"], code, secrets)
                    return _failure(
                        state, stage=STAGE_DRAFT_GATE, plan_only=plan_only,
                        code=code, message=message, secrets=secrets,
                        errors=[{"code": code, "message": message,
                                 "error_type": type(exc).__name__}])
                attempt2 = _record_attempt(
                    state, kind=ATTEMPT_SUPPLEMENT, gate=gate2, secrets=secrets)
                current_draft = copy.deepcopy(supplemented)
                current_gate = gate2
                passed = bool(attempt2["passed"])
                if passed and isinstance(gate2.draft, dict):
                    current_draft = copy.deepcopy(gate2.draft)
        elif not passed:
            if not callable(completion_fn):
                state["supplement"]["reason"] = "completion_unavailable"
            elif current_draft is None:
                state["supplement"]["reason"] = "no_candidate_draft"
            elif not isinstance(current_gate.guard_report, Mapping):
                state["supplement"]["reason"] = "no_guard_report"
            else:
                state["supplement"]["reason"] = "not_attempted"

        # ---- Stage 6: optional reviewed postprocessor + real seal --------
        if passed:
            if not state["supplement"]["attempted"]:
                state["supplement"]["reason"] = "not_needed"
            state["postprocessor"]["reason"] = (
                "not_configured" if postprocessor is None else "already_passed")
        elif postprocessor is None:
            state["postprocessor"]["reason"] = "not_configured"
        elif current_draft is None:
            state["postprocessor"]["reason"] = "no_candidate_draft"
        else:
            state["postprocessor"]["called"] = True
            guard_feedback = (
                copy.deepcopy(dict(current_gate.guard_report))
                if isinstance(current_gate.guard_report, Mapping) else None)
            argument_order = _postprocessor_argument_order(postprocessor)
            try:
                if argument_order == "snapshots_second":
                    reviewed = postprocessor(
                        copy.deepcopy(current_draft),
                        copy.deepcopy(dict(manifest)),
                        guard_feedback,
                    )
                else:
                    reviewed = postprocessor(
                        copy.deepcopy(current_draft),
                        guard_feedback,
                        copy.deepcopy(dict(manifest)),
                    )
            except Exception as exc:  # noqa: BLE001 - typed redacted failure
                code = SOURCE_PIPELINE_POSTPROCESSOR_FAILED
                message = "复核后处理回调失败，未生成可用草稿"
                state["postprocessor"].update({
                    "attempted": True, "ok": False, "applied": False,
                    "code": code, "error_codes": [code],
                })
                _add_stage(state["stages"], {
                    "stage": STAGE_REVIEWED_POSTPROCESS, "ok": False, "code": code,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_REVIEWED_POSTPROCESS, plan_only=plan_only,
                    code=code, message=message, secrets=secrets,
                    errors=[{"code": code, "message": message,
                             "error_type": type(exc).__name__}])
            reviewed, envelope_meta = _unwrap_postprocessor_result(reviewed)
            if envelope_meta is not None:
                state["postprocessor"].update(envelope_meta)
            if not isinstance(reviewed, Mapping):
                code = SOURCE_PIPELINE_POSTPROCESSOR_INVALID
                message = (
                    "复核后处理回调必须返回 FlowModel 草案对象，未生成可用草稿"
                    if envelope_meta is None else
                    "复核后处理结果信封未包含可用草案，未生成可用草稿")
                state["postprocessor"].update({
                    "ok": False, "applied": False, "code": code,
                    "error_codes": [code],
                })
                _add_stage(state["stages"], {
                    "stage": STAGE_REVIEWED_POSTPROCESS, "ok": False, "code": code,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_REVIEWED_POSTPROCESS, plan_only=plan_only,
                    code=code, message=message, secrets=secrets,
                    errors=[{"code": code, "message": message,
                             "error_type": type(reviewed).__name__}])
            try:
                reviewed_draft = _draft_normalizer.normalize_draft(
                    reviewed, policy=resolved_policy)
            except Exception as exc:  # noqa: BLE001
                code = SOURCE_PIPELINE_POSTPROCESSOR_INVALID
                message = "复核后处理返回的草案无法规范化，未生成可用草稿"
                state["postprocessor"].update({
                    "ok": False, "applied": False, "code": code,
                    "error_codes": [code],
                })
                _add_stage(state["stages"], {
                    "stage": STAGE_REVIEWED_POSTPROCESS, "ok": False, "code": code,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_REVIEWED_POSTPROCESS, plan_only=plan_only,
                    code=code, message=message, secrets=secrets,
                    errors=[{"code": code, "message": message,
                             "error_type": type(exc).__name__}])
            state["completed"].append(STAGE_REVIEWED_POSTPROCESS)
            state["postprocessor"].update({
                "attempted": True, "applied": True, "ok": True,
            })
            _add_stage(state["stages"], {
                "stage": STAGE_REVIEWED_POSTPROCESS,
                "ok": True,
                "code": None,
                "applied": True,
            })
            try:
                gate3 = _draft_gate.seal_draft(
                    manifest, draft=reviewed_draft, policy=resolved_policy,
                    guard_factory=guard_factory, required_fields=required_fields)
            except Exception as exc:  # noqa: BLE001
                code = SOURCE_PIPELINE_DRAFT_GATE_ERROR
                message = "草案审核阶段发生未预期异常，未生成可用草稿"
                state["postprocessor"].update({
                    "ok": False, "code": code, "gate_passed": False,
                    "error_codes": [code],
                })
                _add_stage(state["stages"], {
                    "stage": STAGE_DRAFT_GATE, "ok": False, "code": code,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_DRAFT_GATE, plan_only=plan_only,
                    code=code, message=message, secrets=secrets,
                    errors=[{"code": code, "message": message,
                             "error_type": type(exc).__name__}])
            attempt3 = _record_attempt(
                state, kind=ATTEMPT_REVIEWED_POSTPROCESS, gate=gate3,
                secrets=secrets)
            state["postprocessor"].update({
                "applied": True,
                "ok": True,
                "code": attempt3["code"],
                "gate_passed": bool(attempt3["passed"]),
                "error_codes": list(attempt3["error_codes"]) if not attempt3["passed"] else [],
            })
            current_draft = copy.deepcopy(reviewed_draft)
            current_gate = gate3
            passed = bool(attempt3["passed"])
            if passed and isinstance(gate3.draft, dict):
                current_draft = copy.deepcopy(gate3.draft)

        # ---- Still not passed: fail closed, no draft/config returned ----
        if not passed:
            gate_errors = _source_authoring._redact_obj(
                [copy.deepcopy(e) for e in (current_gate.errors or ())], secrets)
            errors = [dict(e) for e in gate_errors if isinstance(e, Mapping)]
            code = _safe_text(
                current_gate.code or SOURCE_PIPELINE_DRAFT_NOT_PASSED, secrets)
            if not errors:
                errors = [{"code": code,
                           "message": "草案审核未通过，未生成可用草稿与新副本结果"}]
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_DRAFT_GATE, plan_only=plan_only, code=code,
                message="草案审核未通过，未生成可用草稿与新副本结果",
                errors=errors, secrets=secrets)

        assert current_draft is not None
        sealed_draft = copy.deepcopy(dict(current_draft))

        # ---- Stage 7: authoritative planner (re-seal + preview / copy) ---
        replay_reader = _ManifestReplayReader(manifest)
        captured_read_at = manifest.get("read_at")
        planner = _source_authoring.SourceAuthoringPlanner(
            reader=replay_reader,
            model_builder=lambda _bundle: copy.deepcopy(sealed_draft),
            create_folder=create_folder, copy_file=copy_file,
            copy_sources=copy_sources, parent_token=parent_token,
            folder_name=folder_name, run_name=run_name,
            target_names=target_names, request_id=request_id, memo=memo,
            policy=resolved_policy, guard_factory=guard_factory,
            required_fields=required_fields,
            clock=(lambda: captured_read_at) if isinstance(captured_read_at, str) else None,
        )
        try:
            authoring = planner.plan(sources_list, plan_only=plan_only)
        except Exception as exc:  # noqa: BLE001 - mapped to typed redacted failure
            code = SOURCE_PIPELINE_AUTHORING_ERROR
            message = "新副本规划阶段发生未预期异常，未生成可用结果"
            state["authoring"] = {
                "reached": True, "ok": False, "plan_only": plan_only,
                "stage": STAGE_PLAN_ONLY if plan_only else STAGE_NEW_COPY_PLAN,
                "code": code, "error_type": type(exc).__name__,
            }
            final_stage = STAGE_PLAN_ONLY if plan_only else STAGE_NEW_COPY_PLAN
            _add_stage(state["stages"], {
                "stage": final_stage, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=final_stage, plan_only=plan_only, code=code,
                message=message, secrets=secrets,
                errors=[{"code": code, "message": message,
                         "error_type": type(exc).__name__}])

        if not isinstance(authoring, Mapping) or authoring.get("ok") is not True:
            raw_stage = authoring.get("stage") if isinstance(authoring, Mapping) else None
            code = _safe_text(
                (authoring.get("code") if isinstance(authoring, Mapping) else None)
                or SOURCE_PIPELINE_AUTHORING_ERROR, secrets)
            message = _safe_text(
                (authoring.get("message") if isinstance(authoring, Mapping) else None)
                or "新副本规划阶段未通过，未生成可用结果", secrets)
            raw_errors = (authoring.get("errors") if isinstance(authoring, Mapping) else None)
            safe_errors = _source_authoring._redact_obj(
                copy.deepcopy(raw_errors) if isinstance(raw_errors, list) else [], secrets)
            errors = [dict(e) for e in safe_errors if isinstance(e, Mapping)]
            if not errors:
                errors = [{"code": code, "message": message}]
            if raw_stage == STAGE_SOURCE_INTAKE:
                final_stage = STAGE_SOURCE_INTAKE
            elif raw_stage == _source_authoring.STAGE_DRAFT_GATE:
                final_stage = STAGE_DRAFT_GATE
            elif plan_only:
                final_stage = STAGE_PLAN_ONLY
            else:
                final_stage = STAGE_NEW_COPY_PLAN
                state["completed"].append(STAGE_DRAFT_GATE)
            state["authoring"] = {
                "reached": True, "ok": False, "plan_only": plan_only,
                "stage": raw_stage, "code": code,
                "executed": False, "new_copy_proven": False,
            }
            _add_stage(state["stages"], {
                "stage": final_stage, "ok": False, "code": code,
                "authoring_stage": raw_stage,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=final_stage, plan_only=plan_only, code=code,
                message=message, errors=errors, secrets=secrets)

        snapshots_out = authoring.get("snapshots")
        draft_out = authoring.get("draft")
        gate_out = authoring.get("draft_gate")
        new_copy_out = authoring.get("new_copy_plan")

        if plan_only:
            preview_ok = (
                isinstance(new_copy_out, Mapping)
                and new_copy_out.get("plan_only") is True
                and new_copy_out.get("executed") is False
                and new_copy_out.get("new_copy_proven") is False
                and new_copy_out.get("usable_as_config") is False
            )
            state["authoring"] = {
                "reached": True, "ok": bool(preview_ok), "plan_only": True,
                "stage": authoring.get("stage"),
                "code": None if preview_ok else SOURCE_PIPELINE_PREVIEW_INVALID,
                "executed": False, "new_copy_proven": False,
            }
            if not preview_ok:
                code = SOURCE_PIPELINE_PREVIEW_INVALID
                message = "只读预演未返回不可执行 preview，拒绝返回部分结果"
                _add_stage(state["stages"], {
                    "stage": STAGE_PLAN_ONLY, "ok": False, "code": code,
                })
                _add_code(state["codes"], code, secrets)
                return _failure(
                    state, stage=STAGE_PLAN_ONLY, plan_only=True, code=code,
                    message=message, secrets=secrets,
                    errors=[{"code": code, "message": message}])
            state["completed"].extend([STAGE_DRAFT_GATE, STAGE_PLAN_ONLY])
            _add_stage(state["stages"], {
                "stage": STAGE_PLAN_ONLY, "ok": True, "code": None,
                "executed": False, "new_copy_proven": False,
                "usable_as_config": False,
            })
            return _success(
                state, stage=STAGE_PLAN_ONLY, plan_only=True,
                snapshots=snapshots_out, draft=draft_out,
                gate_dict=gate_out, new_copy=new_copy_out, secrets=secrets)

        folder = new_copy_out.get("folder") if isinstance(new_copy_out, Mapping) else None
        proven = bool(
            isinstance(new_copy_out, Mapping)
            and authoring.get("stage") == STAGE_COMPLETE
            and new_copy_out.get("new_copy_proven") is True
            and isinstance(folder, Mapping)
            and isinstance(folder.get("token"), str) and bool(folder.get("token").strip())
        )
        if not proven:
            code = _source_authoring.AUTHORING_NEW_COPY_INVALID
            message = "新副本规划未返回已证明的新副本 config，拒绝返回部分结果"
            state["authoring"] = {
                "reached": True, "ok": False, "plan_only": False,
                "stage": authoring.get("stage"), "code": code,
                "executed": False, "new_copy_proven": False,
            }
            state["completed"].append(STAGE_DRAFT_GATE)
            _add_stage(state["stages"], {
                "stage": STAGE_NEW_COPY_PLAN, "ok": False, "code": code,
            })
            _add_code(state["codes"], code, secrets)
            return _failure(
                state, stage=STAGE_NEW_COPY_PLAN, plan_only=False, code=code,
                message=message, secrets=secrets,
                errors=[{"code": code, "message": message}])

        state["authoring"] = {
            "reached": True, "ok": True, "plan_only": False,
            "stage": authoring.get("stage"), "code": None,
            "executed": True, "new_copy_proven": True,
        }
        state["completed"].extend([STAGE_DRAFT_GATE, STAGE_NEW_COPY_PLAN])
        _add_stage(state["stages"], {
            "stage": STAGE_NEW_COPY_PLAN, "ok": True, "code": None,
            "executed": True, "new_copy_proven": True,
        })
        return _success(
            state, stage=STAGE_COMPLETE, plan_only=False,
            snapshots=snapshots_out, draft=draft_out,
            gate_dict=gate_out, new_copy=new_copy_out, secrets=secrets)


def plan_source_pipeline(sources: Any, *, reader: Any = None,
                         model_builder: Any = None, completion_fn: Any = None,
                         plan_only: bool = True, **dependencies: Any) -> dict[str, Any]:
    """Functional helper: build a :class:`SourcePipeline` and run it."""
    pipeline = SourcePipeline(
        reader=reader, model_builder=model_builder, completion_fn=completion_fn,
        **dependencies)
    return pipeline.plan(sources, plan_only=plan_only)


__all__ = [
    "SOURCE_PIPELINE_SCHEMA",
    "SOURCE_PIPELINE_AUDIT_SCHEMA",
    "STAGE_CONFIG",
    "STAGE_SOURCE_INTAKE",
    "STAGE_DRAFT_BUILD",
    "STAGE_DRAFT_NORMALIZE",
    "STAGE_DRAFT_GATE",
    "STAGE_DRAFT_SUPPLEMENT",
    "STAGE_REVIEWED_POSTPROCESS",
    "STAGE_NEW_COPY_PLAN",
    "STAGE_PLAN_ONLY",
    "STAGE_COMPLETE",
    "SOURCE_PIPELINE_CONFIG_INVALID",
    "SOURCE_PIPELINE_SOURCE_INTAKE_ERROR",
    "SOURCE_PIPELINE_SOURCE_SNAPSHOT_INVALID",
    "SOURCE_PIPELINE_DRAFT_NORMALIZE_ERROR",
    "SOURCE_PIPELINE_DRAFT_GATE_ERROR",
    "SOURCE_PIPELINE_DRAFT_NOT_PASSED",
    "SOURCE_PIPELINE_SUPPLEMENT_ERROR",
    "SOURCE_PIPELINE_POSTPROCESSOR_FAILED",
    "SOURCE_PIPELINE_POSTPROCESSOR_INVALID",
    "SOURCE_PIPELINE_AUTHORING_ERROR",
    "SOURCE_PIPELINE_PREVIEW_INVALID",
    "ATTEMPT_BASE",
    "ATTEMPT_SUPPLEMENT",
    "ATTEMPT_REVIEWED_POSTPROCESS",
    "SourcePipeline",
    "plan_source_pipeline",
]
