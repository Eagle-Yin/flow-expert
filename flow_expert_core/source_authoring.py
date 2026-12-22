"""Injectable preview orchestration for source-based new-flow authoring.

FB-0007 phase 5: a thin, fail-closed orchestration layer that chains three
existing pure modules without modifying any of them:

1. :mod:`flow_expert_core.source_intake`
   ``read_source_snapshot(sources, reader=..., clock=...)`` -- read-only source
   snapshots with block pointers and deterministic hashes.
2. :mod:`flow_expert_core.draft_gate`
   ``seal_draft(snapshot, model_builder=...)`` -- caller-injected draft builder,
   provenance sealing and QualityGuard review.
3. :mod:`flow_expert_core.new_copy_plan`
   ``plan_new_copy(copy_sources, create_folder=..., copy_file=...)`` -- only
   reached after the draft gate passed and only when the caller explicitly
   injected the two copy callbacks (executed mode); produces the new-copy
   config draft.

Design boundaries
-----------------
* Pure orchestration: no network calls, no filesystem reads/writes, no git and
  no module-level mutable state.  All I/O stays behind caller-injected
  callbacks (``reader`` / ``model_builder`` / ``create_folder`` /
  ``copy_file``).
* Fail-closed and short-circuiting: every stage failure returns ``ok=False``
  with the failing ``stage`` and a machine-readable ``code``.  Later stages are
  never entered.  A failure result carries ``snapshots=None``, ``draft=None``,
  ``draft_gate=None`` and ``new_copy_plan=None`` -- no partially usable config
  is ever returned.
* Failure redaction: failure messages/errors are scrubbed of source tokens,
  source URLs, the parent token and copy-source secrets, and raw exception
  text from unexpected errors is never echoed.  Snapshot content, titles and
  raw tokens are never copied into the draft provenance (handled by
  ``draft_gate``).
* ``plan_only=True`` stops after a passing draft gate: it never invokes
  ``create_folder`` / ``copy_file`` and returns a clearly non-executable
  preview (``executed=False``, ``new_copy_proven=False``) instead of a config.
* ``plan_only=False`` (default) requires the caller-injected ``create_folder``
  and ``copy_file`` callbacks; they are invoked only after the draft gate has
  passed.
* Nothing here is bound to a specific flow name, template or data root:
  ``sources`` are generic source descriptors and ``copy_sources`` (optional,
  defaults to a mapping derived from the validated manifest) uses the generic
  shape accepted by ``new_copy_plan``.
"""
from __future__ import annotations

import copy
from typing import Any, Callable, Mapping

from . import draft_gate as _draft_gate
from . import new_copy_plan as _new_copy_plan
from . import source_intake as _source_intake
from .knowledge import mask_token

SOURCE_AUTHORING_SCHEMA = "flow.expert.source-authoring/1.0"
NEW_COPY_PREVIEW_SCHEMA = "flow.expert.new-copy-plan.preview/1.0"

# ``stage`` of the result: where the pipeline stopped (success or failure).
STAGE_SOURCE_INTAKE = "source_intake"
STAGE_DRAFT_GATE = "draft_gate"
STAGE_NEW_COPY_PLAN = "new_copy_plan"
STAGE_PLAN_ONLY = "plan_only"
STAGE_COMPLETE = "complete"

# Orchestrator-level codes for unexpected failures.  Upstream typed codes
# (``SourceIntakeError.code``, ``DraftGateResult.code``, ``NewCopyError.code``)
# are passed through unchanged.
AUTHORING_SOURCE_INTAKE_ERROR = "AUTHORING_SOURCE_INTAKE_ERROR"
AUTHORING_DRAFT_GATE_ERROR = "AUTHORING_DRAFT_GATE_ERROR"
AUTHORING_DRAFT_GATE_NOT_PASSED = "AUTHORING_DRAFT_GATE_NOT_PASSED"
AUTHORING_NEW_COPY_ERROR = "AUTHORING_NEW_COPY_ERROR"
AUTHORING_NEW_COPY_INVALID = "AUTHORING_NEW_COPY_INVALID"

_UNSET: Any = object()
_COPY_SECRET_KEYS = frozenset({"token", "source_token", "url", "parent_token"})
_DATA_FIELDS = ("snapshots", "draft", "draft_gate", "new_copy_plan", "assumptions_pending_confirmation")


def _pick(value: Any, default: Any) -> Any:
    return default if value is _UNSET else value


def _as_sources_list(sources: Any) -> Any:
    """Materialize a one-shot source sequence once; leave invalid shapes as-is."""
    if sources is None or isinstance(sources, (str, bytes, Mapping)):
        return sources
    try:
        return list(sources)
    except Exception:  # noqa: BLE001 - let source_intake report the typed error
        return sources


# ---------------------------------------------------------------------------
# Redaction helpers (failure path only)
# ---------------------------------------------------------------------------


def _add_secret(secrets: set[str], value: Any) -> None:
    if isinstance(value, str) and value:
        secrets.add(value)
        stripped = value.strip()
        if stripped:
            secrets.add(stripped)


def _add_url_secrets(secrets: set[str], value: Any) -> None:
    """Add a URL plus its query/fragment values and long path segments.

    Secrets frequently travel inside a URL (``?access_token=...`` or a token
    path segment); exception text may echo only that inner value, so the raw
    URL alone is not enough to scrub a failure reliably.
    """
    if not isinstance(value, str) or not value:
        return
    _add_secret(secrets, value)
    text = value.strip()
    for sep in ("?", "#"):
        if sep not in text:
            continue
        tail = text.split(sep, 1)[1]
        for part in tail.split("&"):
            if "=" in part:
                _, inner = part.split("=", 1)
                if len(inner.strip()) >= 4:
                    _add_secret(secrets, inner)
            elif len(part.strip()) >= 4:
                _add_secret(secrets, part)
    body = text.split("://", 1)[1] if "://" in text else text
    for sep in ("?", "#"):
        body = body.split(sep, 1)[0]
    if "/" in body:
        for segment in body.split("/")[1:]:
            if len(segment.strip()) >= 8:
                _add_secret(secrets, segment)


def _collect_copy_secrets(node: Any, secrets: set[str], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(node, Mapping):
        if "token" in node or "source_token" in node:
            _add_secret(secrets, node.get("token"))
            _add_secret(secrets, node.get("source_token"))
            _add_url_secrets(secrets, node.get("url"))
            return
        for value in node.values():
            if isinstance(value, str):
                # Flat ``name -> token`` mapping entry.
                _add_secret(secrets, value)
            else:
                _collect_copy_secrets(value, secrets, depth + 1)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_copy_secrets(item, secrets, depth + 1)
    elif isinstance(node, str):
        _add_secret(secrets, node)


def _collect_secrets(sources: Any, copy_sources: Any, parent_token: Any) -> set[str]:
    secrets: set[str] = set()
    _add_secret(secrets, parent_token)
    items: list[Any]
    if isinstance(sources, Mapping):
        items = [sources]
    elif isinstance(sources, (list, tuple)):
        items = list(sources)
    elif sources is not None and not isinstance(sources, (str, bytes)):
        try:
            items = list(sources)
        except Exception:  # noqa: BLE001
            items = []
    else:
        items = []
    for item in items:
        if isinstance(item, Mapping):
            for key in ("token", "source_token", "access_token"):
                _add_secret(secrets, item.get(key))
            _add_url_secrets(secrets, item.get("url"))
        else:
            _add_secret(secrets, getattr(item, "token", None))
            _add_url_secrets(secrets, getattr(item, "url", None))
    if copy_sources is not None:
        _collect_copy_secrets(copy_sources, secrets)
    return secrets


def _redact_text(value: Any, secrets: set[str]) -> str:
    out = str(value)
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        out = out.replace(secret, "[redacted]")
    return out


def _redact_obj(node: Any, secrets: set[str]) -> Any:
    if isinstance(node, str):
        return _redact_text(node, secrets)
    if isinstance(node, Mapping):
        return {str(k): _redact_obj(v, secrets) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_redact_obj(item, secrets) for item in node]
    if node is None or isinstance(node, (bool, int, float)):
        return node
    return _redact_text(node, secrets)


# ---------------------------------------------------------------------------
# Result builders
# ---------------------------------------------------------------------------


def _failure(*, stage: str, completed_stages: tuple[str, ...], plan_only: bool,
             code: str, message: str, errors: Any, secrets: set[str]) -> dict[str, Any]:
    safe_code = _redact_text(code, secrets)
    safe_message = _redact_text(message, secrets)
    normalized: list[dict[str, Any]] = []
    redacted_errors = _redact_obj(list(errors or []), secrets)
    for item in redacted_errors:
        if isinstance(item, Mapping):
            entry = dict(item)
            entry.setdefault("code", safe_code)
            entry.setdefault("message", safe_message)
            normalized.append(entry)
    if not normalized:
        normalized = [{"code": safe_code, "message": safe_message}]
    return {
        "schema": SOURCE_AUTHORING_SCHEMA,
        "ok": False,
        "stage": stage,
        "completed_stages": list(completed_stages),
        "plan_only": bool(plan_only),
        "code": safe_code,
        "message": safe_message,
        "errors": normalized,
        "snapshots": None,
        "draft": None,
        "draft_gate": None,
        "new_copy_plan": None,
        "assumptions_pending_confirmation": [],
    }


def _success(*, stage: str, completed_stages: tuple[str, ...], plan_only: bool,
             snapshots: Mapping[str, Any], gate_dict: Mapping[str, Any],
             draft: Mapping[str, Any], new_copy_plan: Mapping[str, Any]) -> dict[str, Any]:
    pending = draft.get("assumptions_pending_confirmation")
    pending_list = copy.deepcopy(list(pending)) if isinstance(pending, (list, tuple)) else []
    return {
        "schema": SOURCE_AUTHORING_SCHEMA,
        "ok": True,
        "stage": stage,
        "completed_stages": list(completed_stages),
        "plan_only": bool(plan_only),
        "code": None,
        "message": "",
        "errors": [],
        "snapshots": copy.deepcopy(dict(snapshots)),
        "draft": copy.deepcopy(dict(draft)),
        "draft_gate": copy.deepcopy(dict(gate_dict)),
        "new_copy_plan": copy.deepcopy(dict(new_copy_plan)),
        "assumptions_pending_confirmation": pending_list,
    }


# ---------------------------------------------------------------------------
# Plan-only preview / derived copy sources
# ---------------------------------------------------------------------------


def _build_preview(snapshots: Mapping[str, Any], *, create_folder: Any, copy_file: Any,
                   parent_token: Any, folder_name: Any, run_name: Any,
                   request_id: Any) -> dict[str, Any]:
    """Non-executable preview of the copy stage (no callbacks are invoked)."""
    items: list[dict[str, Any]] = []
    raw_sources = snapshots.get("sources") if isinstance(snapshots, Mapping) else None
    for item in raw_sources if isinstance(raw_sources, list) else []:
        if not isinstance(item, Mapping):
            continue
        items.append({
            "source_id": item.get("source_id", ""),
            "kind": item.get("kind", ""),
            "token_masked": item.get("token_masked", ""),
            "token_sha256": item.get("token_sha256", ""),
        })
    parent = parent_token if isinstance(parent_token, str) else ""
    missing: list[str] = []
    if not callable(create_folder):
        missing.append("create_folder")
    if not callable(copy_file):
        missing.append("copy_file")
    if not parent.strip():
        missing.append("parent_token")
    return {
        "schema": NEW_COPY_PREVIEW_SCHEMA,
        "plan_only": True,
        "executed": False,
        "new_copy_proven": False,
        "usable_as_config": False,
        "folder_name": folder_name if isinstance(folder_name, str) else "",
        "run_name": run_name if isinstance(run_name, str) else "",
        "request_id": request_id if isinstance(request_id, str) else "",
        "parent_token_masked": mask_token(parent) if parent else "",
        "sources": items,
        "missing_requirements": missing,
    }


def _derive_copy_sources(sources: Any) -> dict[str, dict[str, str]]:
    """Derive a generic ``new_copy_plan`` source mapping from the manifest."""
    requests = _source_intake.validate_source_manifest(sources)
    derived: dict[str, dict[str, str]] = {}
    for request in requests:
        derived[request.source_id] = {"token": request.token, "kind": request.kind}
    return derived


# ---------------------------------------------------------------------------
# Planner service
# ---------------------------------------------------------------------------


class SourceAuthoringPlanner:
    """Injectable three-stage authoring orchestrator.

    Constructor arguments configure reusable defaults; :meth:`plan` accepts the
    same dependency names as per-call overrides.  ``copy_sources`` defaults to
    ``None``, which means "derive a flat ``source_id -> {token, kind}`` mapping
    from the validated source manifest"; callers with grouped sources or
    custom copy kinds/names pass the ``new_copy_plan`` mapping explicitly.
    """

    def __init__(self, *, reader: Any = None, model_builder: Any = None,
                 create_folder: Any = None, copy_file: Any = None,
                 copy_sources: Any = None, parent_token: Any = "",
                 folder_name: Any = "", run_name: Any = "", target_names: Any = None,
                 request_id: Any = "", memo: Any = None, policy: Any = None,
                 guard_factory: Any = None, required_fields: Any = None,
                 clock: Any = None) -> None:
        self._reader = reader
        self._model_builder = model_builder
        self._create_folder = create_folder
        self._copy_file = copy_file
        self._copy_sources = copy_sources
        self._parent_token = parent_token
        self._folder_name = folder_name
        self._run_name = run_name
        self._target_names = target_names
        self._request_id = request_id
        self._memo = memo
        self._policy = policy
        self._guard_factory = guard_factory
        self._required_fields = required_fields
        self._clock = clock

    def plan(self, sources: Any, *, plan_only: bool = False,
             reader: Any = _UNSET, model_builder: Any = _UNSET,
             create_folder: Any = _UNSET, copy_file: Any = _UNSET,
             copy_sources: Any = _UNSET, parent_token: Any = _UNSET,
             folder_name: Any = _UNSET, run_name: Any = _UNSET,
             target_names: Any = _UNSET, request_id: Any = _UNSET,
             memo: Any = _UNSET, policy: Any = _UNSET,
             guard_factory: Any = _UNSET, required_fields: Any = _UNSET,
             clock: Any = _UNSET) -> dict[str, Any]:
        """Run source intake -> draft gate -> (optional) new-copy planning.

        Returns a JSON-serializable dict.  On any stage failure the result has
        ``ok=False``, the failing ``stage``/``code`` and ``None`` for every
        data field (no partial snapshot, draft or config).  On success
        ``ok=True``; ``stage`` is ``"plan_only"`` (preview only, no callbacks)
        or ``"complete"`` (config draft produced by the copy callbacks).
        """
        plan_only = bool(plan_only)
        reader = _pick(reader, self._reader)
        model_builder = _pick(model_builder, self._model_builder)
        create_folder = _pick(create_folder, self._create_folder)
        copy_file = _pick(copy_file, self._copy_file)
        copy_sources = _pick(copy_sources, self._copy_sources)
        parent_token = _pick(parent_token, self._parent_token)
        folder_name = _pick(folder_name, self._folder_name)
        run_name = _pick(run_name, self._run_name)
        target_names = _pick(target_names, self._target_names)
        request_id = _pick(request_id, self._request_id)
        memo = _pick(memo, self._memo)
        policy = _pick(policy, self._policy)
        guard_factory = _pick(guard_factory, self._guard_factory)
        required_fields = _pick(required_fields, self._required_fields)
        clock = _pick(clock, self._clock)

        sources = _as_sources_list(sources)
        secrets = _collect_secrets(sources, copy_sources, parent_token)

        # ---- Stage 1: read-only source snapshot ---------------------------
        try:
            snapshots = _source_intake.read_source_snapshot(
                sources, reader=reader, clock=clock)
        except _source_intake.SourceIntakeError as exc:
            code = str(getattr(exc, "code", "") or _source_intake.SourceIntakeError.code)
            message = str(exc) or "来源读取失败，未生成快照"
            error: dict[str, Any] = {"code": code, "message": message}
            source_id = getattr(exc, "source_id", None)
            if source_id:
                error["source_id"] = source_id
            return _failure(
                stage=STAGE_SOURCE_INTAKE, completed_stages=(), plan_only=plan_only,
                code=code, message=message, errors=[error], secrets=secrets)
        except Exception as exc:  # noqa: BLE001 - mapped to a typed, redacted failure
            code = AUTHORING_SOURCE_INTAKE_ERROR
            message = "来源读取阶段发生未预期异常，未生成快照，未进入草案构建"
            return _failure(
                stage=STAGE_SOURCE_INTAKE, completed_stages=(), plan_only=plan_only,
                code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message, "error_type": type(exc).__name__}])
        if not isinstance(snapshots, Mapping) or snapshots.get("ok") is not True:
            code = AUTHORING_SOURCE_INTAKE_ERROR
            message = "来源读取未返回有效快照，未进入草案构建"
            return _failure(
                stage=STAGE_SOURCE_INTAKE, completed_stages=(), plan_only=plan_only,
                code=code, message=message, errors=[{"code": code, "message": message}],
                secrets=secrets)
        completed_after_intake = (STAGE_SOURCE_INTAKE,)

        # ---- Stage 2: injected draft builder + seal/QualityGuard gate -----
        try:
            gate = _draft_gate.seal_draft(
                snapshots, model_builder=model_builder, policy=policy,
                guard_factory=guard_factory, required_fields=required_fields)
            gate_dict = gate.to_dict()
        except Exception as exc:  # noqa: BLE001 - mapped to a typed, redacted failure
            code = AUTHORING_DRAFT_GATE_ERROR
            message = "草案审核阶段发生未预期异常，未进入新副本规划"
            return _failure(
                stage=STAGE_DRAFT_GATE, completed_stages=completed_after_intake,
                plan_only=plan_only, code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message, "error_type": type(exc).__name__}])
        if not isinstance(gate_dict, dict):
            code = AUTHORING_DRAFT_GATE_ERROR
            message = "草案审核阶段未返回有效结果，未进入新副本规划"
            return _failure(
                stage=STAGE_DRAFT_GATE, completed_stages=completed_after_intake,
                plan_only=plan_only, code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message}])
        sealed_draft = gate_dict.pop("draft", None)
        if not (gate_dict.get("ok") is True and gate_dict.get("passed") is True
                and isinstance(sealed_draft, dict)):
            code = str(gate_dict.get("code") or AUTHORING_DRAFT_GATE_NOT_PASSED)
            gate_errors = gate_dict.get("errors")
            errors = gate_errors if isinstance(gate_errors, list) and gate_errors else [
                {"code": code, "message": "草案审核未通过，未生成新副本 config"}]
            return _failure(
                stage=STAGE_DRAFT_GATE, completed_stages=completed_after_intake,
                plan_only=plan_only, code=code,
                message="草案审核未通过，未进入新副本规划", errors=errors, secrets=secrets)
        completed_after_gate = (STAGE_SOURCE_INTAKE, STAGE_DRAFT_GATE)

        # ---- plan_only: stop before any copy callbacks --------------------
        if plan_only:
            preview = _build_preview(
                snapshots, create_folder=create_folder, copy_file=copy_file,
                parent_token=parent_token, folder_name=folder_name, run_name=run_name,
                request_id=request_id)
            return _success(
                stage=STAGE_PLAN_ONLY, completed_stages=completed_after_gate,
                plan_only=True, snapshots=snapshots, gate_dict=gate_dict,
                draft=sealed_draft, new_copy_plan=preview)

        # ---- Stage 3: new-copy planning via injected callbacks ------------
        try:
            copy_sources_map = (_derive_copy_sources(sources)
                                if copy_sources is None else copy_sources)
            new_copy = _new_copy_plan.plan_new_copy(
                copy_sources_map,
                create_folder=create_folder,
                copy_file=copy_file,
                parent_token=parent_token,
                folder_name=folder_name,
                run_name=run_name,
                target_names=target_names,
                request_id=request_id,
                memo=memo,
            )
        except _new_copy_plan.NewCopyError as exc:
            code = str(getattr(exc, "code", "") or AUTHORING_NEW_COPY_ERROR)
            message = str(exc) or "新副本规划失败，未生成新副本 config"
            error = {"code": code, "message": message}
            target = getattr(exc, "target", None)
            if target is not None:
                error["target"] = str(target)
            return _failure(
                stage=STAGE_NEW_COPY_PLAN, completed_stages=completed_after_gate,
                plan_only=False, code=code, message=message, errors=[error],
                secrets=secrets)
        except _source_intake.SourceIntakeError as exc:
            code = str(getattr(exc, "code", "") or AUTHORING_NEW_COPY_ERROR)
            message = str(exc) or "新副本来源清单无效，未生成新副本 config"
            return _failure(
                stage=STAGE_NEW_COPY_PLAN, completed_stages=completed_after_gate,
                plan_only=False, code=code, message=message,
                errors=[{"code": code, "message": message}], secrets=secrets)
        except Exception as exc:  # noqa: BLE001 - mapped to a typed, redacted failure
            code = AUTHORING_NEW_COPY_ERROR
            message = "新副本规划阶段发生未预期异常，未生成新副本 config"
            return _failure(
                stage=STAGE_NEW_COPY_PLAN, completed_stages=completed_after_gate,
                plan_only=False, code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message, "error_type": type(exc).__name__}])

        folder = new_copy.get("folder") if isinstance(new_copy, dict) else None
        if not (isinstance(new_copy, dict) and new_copy.get("new_copy_proven") is True
                and isinstance(folder, Mapping) and bool(folder.get("token"))):
            code = AUTHORING_NEW_COPY_INVALID
            message = "新副本规划未返回已证明的新副本 config，拒绝返回部分结果"
            return _failure(
                stage=STAGE_NEW_COPY_PLAN, completed_stages=completed_after_gate,
                plan_only=False, code=code, message=message, secrets=secrets,
                errors=[{"code": code, "message": message}])

        return _success(
            stage=STAGE_COMPLETE,
            completed_stages=(STAGE_SOURCE_INTAKE, STAGE_DRAFT_GATE, STAGE_NEW_COPY_PLAN),
            plan_only=False, snapshots=snapshots, gate_dict=gate_dict,
            draft=sealed_draft, new_copy_plan=new_copy)


def plan_source_authoring(sources: Any, *, plan_only: bool = False,
                          **dependencies: Any) -> dict[str, Any]:
    """Functional helper: build a :class:`SourceAuthoringPlanner` and run it."""
    planner = SourceAuthoringPlanner(**dependencies)
    return planner.plan(sources, plan_only=plan_only)


__all__ = [
    "SOURCE_AUTHORING_SCHEMA",
    "NEW_COPY_PREVIEW_SCHEMA",
    "STAGE_SOURCE_INTAKE",
    "STAGE_DRAFT_GATE",
    "STAGE_NEW_COPY_PLAN",
    "STAGE_PLAN_ONLY",
    "STAGE_COMPLETE",
    "AUTHORING_SOURCE_INTAKE_ERROR",
    "AUTHORING_DRAFT_GATE_ERROR",
    "AUTHORING_DRAFT_GATE_NOT_PASSED",
    "AUTHORING_NEW_COPY_ERROR",
    "AUTHORING_NEW_COPY_INVALID",
    "SourceAuthoringPlanner",
    "plan_source_authoring",
]
