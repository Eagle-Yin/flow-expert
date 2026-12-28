"""Formal product entry for the four Flow Expert business intents.

This module is the orchestration layer behind ``python -m flow_expert_core.cli``
and the host plugin bundles.  It only composes existing core modules;
it never replaces their guards and never reports an unsupported capability as
success.  The core is a pure-tool package and never calls a model.

Intents:
  * ``author_or_update``      caller-provided FlowModel -> QualityGuard -> write plan -> doc/support/scene
  * ``sync_collaboration``    read online snapshot -> diff/intent -> independent no-op receipt
  * ``review``                deterministic read-only review reuse; write mode requires
                              model-generated per-chapter reviews and returns a
                              structured unavailable error with zero writes
  * ``finalize``              human confirmation gate -> resolve active comments ->
                              immutable FinalSnapshot -> KB ingestion -> freeze

Safety defaults: dry-run / read-only; online writes require an explicit
``allow_write`` and (for authoring) a testbed config proven to point at a NEW copy.
All returned/logged JSON and job/audit files are redacted for tokens and secrets.
"""
from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from . import __version__ as _PACKAGE_VERSION
from . import runtime_provenance as _runtime_provenance
from . import doc_writer
from .activity_codes import normalize_model_activity_codes as _normalize_model_activity_codes
from .naming import InvalidDeliverableName as _InvalidDeliverableName
from .naming import expected_deliverable_names as _expected_deliverable_names
from .naming import validate_deliverable_names as _validate_deliverable_names
from .owner_policy import clean_owner_name as _clean_owner_name
from .owner_policy import is_valid_owner_name
from .authoring_guidance import (
    build_authoring_guidance,
    preflight_author_model,
    write_guidance_snapshot,
)
from . import collaboration_state as _cs
from .collaboration_draft import (
    canonicalize_initial_draft as _canonicalize_initial_draft,
    evaluate_initial_draft as _evaluate_initial_draft,
)
from .collaboration_enrich import (
    apply_ppi_details_and_project_metrics as _apply_ppi_details_and_project_metrics,
    canonicalize_enrichment as _canonicalize_enrichment,
)
from .collaboration_quality import (
    REQUIRED_NON_SUPPORT_OBJECTS as _REQUIRED_NON_SUPPORT_OBJECTS,
    build_review_context,
    build_static_evaluation,
    evaluate_four_part_quality as _evaluate_four_part_quality,
    evaluate_non_support_quality as _evaluate_non_support_quality,
)
from .l5_semantics import check_segments as _check_l5_segments
from .doc_writer import (
    build_doc_table_plan,
    execute_doc_plan,
    read_doc_document,
    verify_doc_readback,
)
from .document_platforms import (
    DocumentPlatformError,
    active_document_platform,
    create_comment_gateway,
    create_online_adapter,
    credentials_configured,
    is_formal_writable_adapter,
    is_read_only_adapter,
    oauth_store_path,
)
from .loaders import from_baseline, from_flow2, load_model, sanitize_legacy_visible_markers
from .model import (
    FlowModel,
    activity_flow_graph_from_flowchart as _activity_flow_graph_from_flowchart,
    derive_activity_flow_graph as _derive_activity_flow_graph,
)
from .online_review import (
    OnlineReviewService,
    ThreadRecord,
    resolve_mention_open_id,
)
from .policy import GuardPolicy, resolve_stage1_role_fallback_label
from .projector import build_write_plan
from .quality_guard import QualityGuard
from .reply import ReplyFacts, validate_reply
from .review import (
    FinalizeConfirmation,
    ReviewService,
    _review_from_mapping,
    plan_comments,
)
from .schema_guard import SchemaPolicy
from .sync import sync_check
from .write_executor import execute_plan
from .scene_source_bridge import (
    evaluate_eligibility as _bridge_eligibility,
    plan_without_scene as _bridge_plan_without_scene,
    run_scene_bridge as _bridge_run,
    summarize_scene_bridge as _bridge_summarize,
)

ENTRY_SCHEMA = "flow.expert.entry/1.0"
JOB_SCHEMA = "flow.expert.entry.job/1.0"
ENTRY_VERSION = _PACKAGE_VERSION
THREE_STAGE_SCHEMA = "flow.expert.three-stage/1.0"
INTENT_NAMES = ("author_or_update", "sync_collaboration", "review", "finalize")
# Legacy model-generation intent name kept only for structured rejection; it is
# not part of any public tool/intent list and has no implementation path.
SOURCE_PREVIEW_INTENT = "create_from_sources"
LEGACY_MODEL_INTENTS = (SOURCE_PREVIEW_INTENT,)
PREVIEW_INTENT_NAMES: tuple[str, ...] = ()
ALL_INTENT_NAMES = INTENT_NAMES

INTENT_CAPABILITIES = {
    "author_or_update": {
        "mode": "validate_only | dry_run | apply (plus staged mode via request.stage)",
        "read_only_dry_run": True,
        "online_write": "support/scene + doc tables + image blocks only with allow_write on a verified NEW-copy config; folder create/copy and image embedding are available through the product adapters",
        "three_stage": {
            "schema": THREE_STAGE_SCHEMA,
            "request_fields": {
                "stage": "1|2|3 (or stage1|stage2|stage3)",
                "action": "submit (default) | confirm",
                "workflow_id": "flow/workflow identifier persisted under state_dir/collaboration; or process_code",
                "content": "stage1 four-part draft / stage2 non-support enrichment / stage3 support_files content (caller supplied)",
                "model_content": "alias content field (and full final FlowModel at stage3; optional stage3 override)",
                "support_files": "stage3 caller-supplied support file content (non-empty, no placeholders)",
                "testbed_config": "new-copy config proving doc token + template hashes + copy proof (or explicit online_document binding)",
                "confirmation": "confirmed_by/confirm_by + confirm_evidence/evidence (+ confirm_role user|business_owner)",
            },
            "gates": "stage1 four parts -> stage quality (deferred not PASS) -> user confirm -> stage2 non-support -> stage quality (deferred not PASS) -> user confirm -> stage3 support files + full final QualityGuard with zero deferred -> user confirm (finalize) -> FinalSnapshot",
            "online_apply": "stage1 apply (new-copy + allow_write=true, before confirmation) writes business definition chapter, scene sheet (stage1 rows/activity relation), L5 doc table selected columns and a real plugin-rendered diagram into the same doc; stage2 apply (only after real human confirmation of stage1) updates roles/KCP/L5(role column)/KPI doc tables, scene sheet role row, BI/L6/business-rule support tabs and re-embeds the diagram into the same doc; untouched stage1/stage2 objects are preserved and verified by readback; stage3 full FlowModel uses existing apply; host supplies all content, plugin never calls a model",
            "role_fallback_label": "optional stage1 draft-diagram fallback role label; defaults to organization policy (FLOW_EXPERT_ORG_POLICY / FLOW_EXPERT_STAGE1_ROLE_FALLBACK_LABEL)",
            "not_implemented": "stage1 diagram needs a primary role lane; when the host draft supplies no roles/role_text the plugin renders a clearly-labelled configurable fallback lane (role_fallback_label / organization policy) for the draft diagram and replaces it in stage2 with real roles",
        },
        "not_implemented": [
            "fully automatic new testbed creation from process/materials inside this single intent (caller supplies or pre-creates the new-copy config; create_folder/copy_file and diagram_service are available)",
            "message delivery",
        ],
    },
    "sync_collaboration": {
        "mode": "check (read-only, default) | apply collaborative changes with explicit allow_write",
        "read_only_dry_run": True,
        "online_write": "real diff of scene list/support/doc snapshots + intent hint -> FlowModel update -> schema guard -> re-projection -> write with readback, hash-chain ChangeLog, optimistic fence/rebase, rollback/replay; only with allow_write on a safe testbed",
        "not_implemented": [],
        "limitations": [
            "The online spreadsheet platform has no public revision field; table revisions are content-derived",
            "docx historical block history is not exposed; self-stored snapshot block projection is used",
            "some ambiguous/unsupported derived references are surfaced as NeedsReview instead of silently modified",
        ],
    },
    "review": {
        "mode": "read_only (default) | write (structured unavailable)",
        "read_only_dry_run": True,
        "online_write": "none for model-generated review comments: the pure-tool core never calls a model; write mode returns structured MODEL_GENERATION_NOT_SUPPORTED with zero model calls and zero writes. read_only reuses existing per-chapter review evidence and performs deterministic readback/validation; adapter-provided message delivery with message_id readback is available only when explicitly configured",
        "not_implemented": ["comment deletion (platform has no delete API)", "model-generated per-chapter review/comments in write mode (pure-tool core never calls a model)"],
        "limitations": [
            "write review returns structured MODEL_GENERATION_NOT_SUPPORTED with zero model calls and zero writes",
            "a failed/partial review is reported as incomplete/red, never as all-passed",
        ],
    },
    "finalize": {
        "mode": "human-confirmed finalize: confirmation gate -> resolve active comments -> immutable FinalSnapshot -> knowledge-base ingestion -> freeze",
        "read_only_dry_run": True,
        "online_write": "only active comments are resolved after a valid human/business-owner confirmation; no document content is rewritten; FinalSnapshot and KB entries are persisted locally with hash verification",
        "not_implemented": [],
        "limitations": ["AI/self confirmation is rejected; missing evidence or invalid role is blocked with zero writes"],
    },
}

# Model capabilities are owned by the host platform.  The core offers no model
# configuration/provider surface; these request fields are rejected with zero
# side effects for the model-related intents.
_FORBIDDEN_MODEL_CONFIG_KEYS = frozenset({
    "model", "model_id", "model_endpoint", "model_api_key", "model_provider",
    "provider", "api_key", "endpoint", "base_url",
    "review_endpoint", "review_model", "review_api_key", "review_base_url",
})

_SENSITIVE_KEY_PARTS = (
    "secret", "password", "passwd", "authorization", "credential",
    "private_key", "access_token", "refresh_token", "bearer", "cookie",
)
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def default_state_dir() -> Path:
    env = os.environ.get("FLOW_EXPERT_STATE_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".flow-expert" / "state"


def mask_value(value: Any) -> str:
    s = str(value)
    if len(s) <= 8:
        return "***"
    return f"{s[:4]}…{s[-4:]}"


def _collect_token_values(obj: Any, out: set[str]) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            kl = str(k).lower()
            is_hash_key = "sha256" in kl or kl.endswith("_hash") or "hash_" in kl
            if any(p in kl for p in ("token", "secret", "password", "credential")) and not is_hash_key:
                if isinstance(v, str) and len(v) >= 6:
                    out.add(v)
            _collect_token_values(v, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_token_values(item, out)


def _scrub_string(text: str, secrets: set[str] | None) -> str:
    if not secrets:
        return text
    out = text
    for sec in sorted(secrets, key=len, reverse=True):
        if sec and len(sec) >= 6 and sec in out:
            out = out.replace(sec, mask_value(sec))
    return out


def sanitize(obj: Any, secrets: set[str] | None = None) -> Any:
    """Recursively mask credentials/tokens and scrub known secret values in strings."""
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            kl = ks.lower()
            is_hash_key = "sha256" in kl or kl.endswith("_hash") or kl.startswith("hash")
            if any(p in kl for p in _SENSITIVE_KEY_PARTS):
                if isinstance(v, bool) or kl.endswith("_configured"):
                    out[ks] = v
                else:
                    out[ks] = "***"
            elif is_hash_key:
                out[ks] = sanitize(v, secrets)
            elif "token" in kl and not isinstance(v, (dict, list, tuple)):
                if isinstance(v, str):
                    out[ks] = mask_value(_scrub_string(v, secrets))
                elif isinstance(v, (int, float, bool)) or v is None:
                    out[ks] = v
                else:
                    out[ks] = "***"
            elif "token" in kl and isinstance(v, Mapping):
                out[ks] = {str(kk): (mask_value(vv) if isinstance(vv, str) else sanitize(vv, secrets))
                           for kk, vv in v.items()}
            elif "token" in kl and isinstance(v, (list, tuple)):
                out[ks] = [mask_value(x) if isinstance(x, str) else sanitize(x, secrets) for x in v]
            else:
                out[ks] = sanitize(v, secrets)
        return out
    if isinstance(obj, (list, tuple)):
        return [sanitize(v, secrets) for v in obj]
    if isinstance(obj, str):
        return _scrub_string(obj, secrets)
    return obj


def error_envelope(stage: str, reason: str, hint: str, *,
                   error_code: str | None = None, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "stage": stage,
        "reason": reason,
        "hint": hint,
        "error_code": error_code or reason,
    }
    out.update(extra)
    return out


def model_config_request_error(intent: str, request: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Reject self-owned model-config fields on any intent with zero side effects."""
    if not isinstance(request, Mapping):
        return None
    rejected = sorted(str(k) for k in request.keys() if str(k) in _FORBIDDEN_MODEL_CONFIG_KEYS)
    if not rejected:
        return None
    out = error_envelope(
        "request", "MODEL_CONFIG_NOT_SUPPORTED",
        "流程专家是纯工具插件，不配置、不调用、不代理任何模型；请求不接受模型端点/模型ID/密钥等字段（"
        + ", ".join(rejected) + "）；已拒绝且未调用模型、未写评论、未产生副作用",
        error_code="MODEL_CONFIG_NOT_SUPPORTED",
        rejected_fields=rejected, write_calls=0, applied=False, delivered=False,
    )
    out.update({"schema": ENTRY_SCHEMA, "intent": intent, "ok": False})
    return out


class EntryError(Exception):
    def __init__(self, stage: str, reason: str, hint: str, *,
                 error_code: str | None = None, message: str | None = None,
                 extra: Mapping[str, Any] | None = None, status: str | None = None):
        super().__init__(message or reason)
        self.stage = stage
        self.reason = reason
        self.hint = hint
        self.error_code = error_code or reason
        self.message = message or ""
        self.extra = dict(extra or {})
        self.status = status

    def to_dict(self) -> dict[str, Any]:
        extra = copy.deepcopy(self.extra)
        if self.message:
            extra.setdefault("message", self.message)
        if self.status:
            extra.setdefault("status", self.status)
        return error_envelope(self.stage, self.reason, self.hint,
                              error_code=self.error_code, **extra)


def _json_load(path: Path, *, stage: str, missing_reason: str, invalid_reason: str,
               what: str) -> Any:
    if not path.is_file():
        raise EntryError(stage, missing_reason, f"文件不存在：{path}；请核对 {what} 路径")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise EntryError(stage, invalid_reason,
                         f"{what} 不是合法 UTF-8 JSON：{path}（{type(exc).__name__}）") from None


def _policy_from_schema(schema: Mapping[str, Any] | None) -> SchemaPolicy | None:
    if not isinstance(schema, Mapping):
        return None
    raw = schema.get("policy")
    if not isinstance(raw, Mapping):
        return None
    try:
        return SchemaPolicy(
            data_area_tabs=tuple(raw.get("data_area_tabs") or ()),
            data_start_row=int(raw.get("data_start_row", 2)),
            dv_max_rows=int(raw.get("dv_max_rows", 1000)),
            require_column_widths=bool(raw.get("require_column_widths", False)),
            compare_grid_rows=str(raw.get("compare_grid_rows", "shrink_only")),
        )
    except Exception:  # noqa: BLE001
        return None


def _runtime_support_policy(provided_schema: Mapping[str, Any] | None,
                            base_policy: SchemaPolicy | None = None) -> SchemaPolicy:
    """Policy for runtime support captures: only data tabs may gain merges.

    The static template capture uses data_area_tabs=[] (strict config).  A
    runtime snapshot after projecting multi-row BI groups or several L6 tasks
    per L5 must classify those projected merges as data-area, otherwise
    SchemaGuard reports them as protected config changes.
    """
    base = base_policy or _policy_from_schema(provided_schema) or SchemaPolicy()
    fixed_title = "文件说明"
    data_titles = tuple(
        str(t.get("title")).strip()
        for t in (((provided_schema or {}).get("support") or {}).get("tabs") or [])
        if isinstance(t, Mapping) and str(t.get("title") or "").strip()
        and str(t.get("title")).strip() != fixed_title
    )
    return SchemaPolicy(
        data_area_tabs=data_titles,
        data_start_row=base.data_start_row,
        dv_max_rows=base.dv_max_rows,
        require_column_widths=base.require_column_widths,
        compare_grid_rows=base.compare_grid_rows,
    )


def _guard_summary(report: Any) -> dict[str, Any]:
    return {
        "ok": bool(getattr(report, "ok", False)),
        "count": int(getattr(report, "count", 0)),
        "model_hash": getattr(report, "model_hash", None),
        "policy_hash": getattr(report, "policy_hash", None),
        "checked_rules": list(getattr(report, "checked_rules", []) or []),
    }


# ---------------------------------------------------------------------------
# Pure-tool three-stage collaboration (host supplies content; plugin never
# calls a model).  Stage scope changes only: the same final QualityGuard rules
# are evaluated per scope; violations whose objects do not exist yet are
# reported as deferred and are never counted as passed.  The final stage runs
# the full rule set with no deferred scope and requires an explicit human
# confirmation before finalize.
# ---------------------------------------------------------------------------
_STAGE_ALIASES = {
    "1": "stage1", "stage1": "stage1", "stage_1": "stage1", "s1": "stage1",
    "four_parts": "stage1", "draft": "stage1", "initial": "stage1",
    "2": "stage2", "stage2": "stage2", "stage_2": "stage2", "s2": "stage2",
    "non_support": "stage2", "enrich": "stage2", "enrichment": "stage2",
    "3": "stage3", "stage3": "stage3", "stage_3": "stage3", "s3": "stage3",
    "support": "stage3", "support_files": "stage3", "final": "stage3",
}
_STAGE_NUMBERS = {"stage1": 1, "stage2": 2, "stage3": 3}
_STAGE1_PARTS = ("business_definition", "scenario_list", "activity_descriptions", "flowchart")
_STAGE_CONFIRM_SCOPES = {
    "stage1": "four_parts",
    "stage2": "all_except_support_files",
    "stage3": "final_with_support_files",
}
_PLACEHOLDER_TEXTS = frozenset({
    "", "待补充", "待补", "略", "无", "无内容", "待定", "待确认", "占位", "占位符",
    "placeholder", "tbd", "todo", "...", "……", "-", "—", "/", "n/a", "na",
    "none", "null",
})
_CONFIRMATION_ATTEMPT_KEYS = (
    "confirmation", "confirm_by", "confirmed_by", "confirm_evidence", "evidence",
    "confirm_role", "confirmed_role", "confirm_at", "confirmed_at", "actor_type",
    "declared_by",
)


def _normalize_stage(raw: Any) -> str | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        raw = str(raw)
    if not isinstance(raw, str):
        return None
    return _STAGE_ALIASES.get(raw.strip().lower())


def _staged_requested(req: Mapping[str, Any]) -> bool:
    if req.get("three_stage") is True or req.get("staged") is True:
        return True
    raw = req.get("stage")
    return raw is not None and str(raw).strip() != ""


def _first_present(req: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in req and req.get(key) is not None:
            return req.get(key)
    return None


def _meaningful_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        return value.strip().casefold() not in _PLACEHOLDER_TEXTS
    if isinstance(value, Mapping):
        return any(_meaningful_value(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_meaningful_value(v) for v in value)
    return False


def _has_object_items(value: Any) -> bool:
    return isinstance(value, list) and any(isinstance(x, Mapping) for x in value)


# ---------------------------------------------------------------------------
# Current-user Feishu account display name + stage extras/interfaces helpers
# ---------------------------------------------------------------------------

_OWNER_NAME_FIELDS = ("operator_name", "owner_name", "user_display_name")


def _owner_env_file(req: Mapping[str, Any], *, env: Mapping[str, str] | None = None,
                    env_file: str | Path | None = None) -> Path | None:
    fp: Path | None = None
    if env_file is not None:
        try:
            fp = Path(str(env_file)).expanduser()
        except Exception:  # noqa: BLE001
            fp = None
    else:
        raw = req.get("env_file")
        isolated = env is not None
        src = env if isolated else os.environ
        if raw:
            fp = Path(str(raw)).expanduser()
        else:
            override = str(src.get("FLOW_EXPERT_ENV_FILE") or "").strip()
            home = str(src.get("FLOW_EXPERT_HOME") or "").strip()
            if override:
                fp = Path(override).expanduser()
            elif home:
                fp = Path(home).expanduser() / ".env"
            elif isolated:
                # Explicit env mapping (tests / host injection) must stay
                # isolated from ambient ~/.flow-expert/.env credentials.
                fp = None
            else:
                fp = Path.home() / ".flow-expert" / ".env"
    return fp


def _merged_owner_env(req: Mapping[str, Any], *, env: Mapping[str, str] | None = None,
                      env_file: str | Path | None = None) -> dict[str, str]:
    """Merge dotenv + explicit env mapping + process env for identity lookup only."""
    merged: dict[str, str] = {}
    fp = _owner_env_file(req, env=env, env_file=env_file)
    if fp is not None and fp.is_file():
        try:
            from .feishu_online import load_env_file
            merged.update({str(k): str(v) for k, v in load_env_file(fp).items()})
        except Exception:  # noqa: BLE001 - unreadable dotenv only means no resolved identity
            pass
    source = os.environ if env is None else env
    merged.update({str(k): str(v) for k, v in source.items() if v is not None})
    return merged


OWNER_SOURCE_FEISHU = "feishu_account"
OWNER_SOURCE_REQUEST = "request_explicit"


def resolve_owner_identity(req: Mapping[str, Any], *, env: Mapping[str, str] | None = None,
                           env_file: str | Path | None = None,
                           lookup: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Resolve owner name + provenance with fail-closed account authentication.

    When any open_id context exists (``operator_open_id``/``owner_open_id`` or
    ``FEISHU_OWNER_OPEN_ID``), the Feishu account lookup is the ONLY accepted
    source: lookup failure/timeout/invalid-name returns no name and the caller
    must block writes (never fall back to an unauthenticated self-reported
    operator_name). Only with NO open_id context (e.g. pure CLI explicit
    operator_name) is a verified non-placeholder explicit name accepted and
    marked ``request_explicit``. Resolved account names are marked
    ``feishu_account``. No open_id/credential is returned.
    """
    req = req if isinstance(req, Mapping) else {}
    merged = _merged_owner_env(req, env=env, env_file=env_file)
    lookup_env_file = _owner_env_file(req, env=env, env_file=env_file)
    explicit = ""
    for key in _OWNER_NAME_FIELDS:
        candidate = _clean_owner_name(req.get(key))
        if is_valid_owner_name(candidate):
            explicit = candidate
            break
    open_id = ""
    for key in ("operator_open_id", "owner_open_id"):
        val = req.get(key)
        if isinstance(val, str) and val.strip():
            open_id = val.strip()
            break
    if not open_id:
        open_id = str(merged.get("FEISHU_OWNER_OPEN_ID") or "").strip()
    if open_id:
        fn = lookup
        if fn is None:
            try:
                from .document_platforms.feishu import lookup_feishu_user_name
                fn = lookup_feishu_user_name
            except Exception:  # noqa: BLE001
                fn = None
        if fn is not None:
            resolved: Any = None
            try:
                try:
                    resolved = fn(open_id, env=env, env_file=lookup_env_file)
                except TypeError:
                    resolved = fn(open_id)
            except Exception:  # noqa: BLE001 - network/permission/timeout -> unresolved (fail closed)
                resolved = None
            resolved_name = _clean_owner_name(resolved)
            if is_valid_owner_name(resolved_name):
                return {"name": resolved_name, "source": OWNER_SOURCE_FEISHU,
                        "open_id_context": True}
        # open_id context exists: never trust self-reported explicit names if
        # the verified Feishu account lookup did not return a valid real name.
        return {"name": None, "source": "", "open_id_context": True}
    if explicit:
        return {"name": explicit, "source": OWNER_SOURCE_REQUEST, "open_id_context": False}
    env_name = _clean_owner_name(merged.get("FLOW_EXPERT_OWNER_NAME"))
    if is_valid_owner_name(env_name):
        return {"name": env_name, "source": OWNER_SOURCE_REQUEST, "open_id_context": False}
    return {"name": None, "source": "", "open_id_context": False}


def resolve_owner_name(req: Mapping[str, Any], *, env: Mapping[str, str] | None = None,
                       env_file: str | Path | None = None,
                       lookup: Callable[..., Any] | None = None) -> str | None:
    """Return only the resolved owner display name (or None) via resolve_owner_identity."""
    return resolve_owner_identity(req, env=env, env_file=env_file, lookup=lookup).get("name")


def _collect_stage_extras(*containers: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Collect extras/diagram interfaces/upstream-downstream from stage payloads.

    Reads top-level ``extras``/``diagram_confirmed_interfaces``/
    ``upstream_downstream``, nested ``process`` and ``flowchart.extras`` (with
    ``flowchart.diagram_confirmed_interfaces``/``flowchart.upstream_downstream``).
    Later containers override earlier values; nothing business-specific is
    synthesised here.
    """
    extras: dict[str, Any] = {}
    upstream_downstream: dict[str, Any] = {}
    for src in containers:
        if not isinstance(src, Mapping):
            continue
        raw_extras = src.get("extras")
        if isinstance(raw_extras, Mapping):
            for k, v in copy.deepcopy(dict(raw_extras)).items():
                if k == "upstream_downstream" and isinstance(v, Mapping) and not upstream_downstream:
                    upstream_downstream = copy.deepcopy(dict(v))
                extras[k] = v
        if isinstance(src.get("diagram_confirmed_interfaces"), Mapping):
            extras["diagram_confirmed_interfaces"] = copy.deepcopy(src["diagram_confirmed_interfaces"])
        if isinstance(src.get("upstream_downstream"), Mapping) and src.get("upstream_downstream"):
            upstream_downstream = copy.deepcopy(dict(src["upstream_downstream"]))
        proc = src.get("process")
        if isinstance(proc, Mapping):
            if isinstance(proc.get("upstream_downstream"), Mapping) and proc.get("upstream_downstream"):
                upstream_downstream = copy.deepcopy(dict(proc["upstream_downstream"]))
            if isinstance(proc.get("extras"), Mapping):
                for k, v in copy.deepcopy(dict(proc["extras"])).items():
                    extras.setdefault(k, v)
        fc = src.get("flowchart")
        if isinstance(fc, Mapping):
            fc_extras = fc.get("extras")
            if isinstance(fc_extras, Mapping):
                for k, v in copy.deepcopy(dict(fc_extras)).items():
                    if k == "upstream_downstream" and isinstance(v, Mapping) and not upstream_downstream:
                        upstream_downstream = copy.deepcopy(dict(v))
                    extras[k] = v
            if isinstance(fc.get("diagram_confirmed_interfaces"), Mapping):
                extras["diagram_confirmed_interfaces"] = copy.deepcopy(fc["diagram_confirmed_interfaces"])
            if isinstance(fc.get("upstream_downstream"), Mapping) and fc.get("upstream_downstream"):
                upstream_downstream = copy.deepcopy(dict(fc["upstream_downstream"]))
    if not upstream_downstream and isinstance(extras.get("upstream_downstream"), Mapping):
        upstream_downstream = copy.deepcopy(dict(extras["upstream_downstream"]))
    return extras, upstream_downstream


def _canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _parse_stage_content(value: Any, *, stage: str) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return copy.deepcopy(dict(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise EntryError("collaboration", "STAGE_CONTENT_REQUIRED",
                             f"{stage} 内容为空；请由调用方提供已完成的阶段内容；零写入",
                             extra={"collaboration_stage": stage, "write_calls": 0,
                                    "online_writes": 0, "applied": False, "delivered": False})
        try:
            data = json.loads(text)
        except Exception as exc:  # noqa: BLE001
            raise EntryError("collaboration", "STAGE_CONTENT_INVALID",
                             f"{stage} 内容不是合法 JSON（{type(exc).__name__}）；零写入",
                             extra={"collaboration_stage": stage, "write_calls": 0,
                                    "online_writes": 0, "applied": False, "delivered": False}) from None
        if isinstance(data, Mapping):
            return copy.deepcopy(dict(data))
    raise EntryError("collaboration", "STAGE_CONTENT_INVALID",
                     f"{stage} 内容必须是 JSON 对象；零写入",
                     extra={"collaboration_stage": stage, "write_calls": 0,
                            "online_writes": 0, "applied": False, "delivered": False})


def _stage_quality_view(raw: Mapping[str, Any], stage_number: int) -> dict[str, Any]:
    """Normalise a stage quality report so deferred rules are never shown as passed."""
    out = copy.deepcopy(dict(raw or {}))
    stage_number = int(stage_number)
    out["schema"] = "flow.expert.stage-quality/1.0"
    out["stage"] = stage_number
    out["authoritative"] = True
    deferred_by_rule = out.get("deferred_by_rule") if isinstance(out.get("deferred_by_rule"), Mapping) else {}
    deferred_count = int(out.get("deferred_count") or 0)
    active_count = int(out.get("active_count") or 0)
    full_rules = stage_number == 3
    out["full_rules"] = full_rules
    out["deferred_by_rule"] = copy.deepcopy(dict(deferred_by_rule))
    out["deferred_rules"] = sorted(str(k) for k in deferred_by_rule.keys())
    out["scope_not_generated"] = list(out["deferred_rules"])
    out["deferred_count"] = deferred_count
    out["active_count"] = active_count
    out["deferred_as_pass"] = False
    out["deferred_not_pass"] = True
    if full_rules:
        # Final stage has no deferred scope; any deferred declaration is a failure.
        out["passed"] = bool(raw.get("passed")) and active_count == 0 and deferred_count == 0 and not deferred_by_rule
        out["final_quality_pass"] = out["passed"]
    else:
        out["passed"] = bool(raw.get("passed")) and active_count == 0
        out["final_quality_pass"] = False
    out["deferred_note"] = ("最终阶段全量规则必须全部通过，不得带 deferred"
                            if full_rules else "deferred 规则依赖对象尚未生成，不计作 PASS；最终阶段必须全量通过")
    if not out.get("evaluation"):
        out.update(build_static_evaluation(
            stage=stage_number, active_violations=out.get("active_violations") or [],
            deferred_count=deferred_count, missing_required_objects=out.get("missing_required_objects") or [],
            final_quality_pass=bool(out.get("final_quality_pass")),
            error=(str(out.get("error")) if out.get("error") else None),
        ))
    return out


def _confirmation_fields(req: Mapping[str, Any]) -> dict[str, str]:
    conf = req.get("confirmation") if isinstance(req.get("confirmation"), Mapping) else {}

    def pick(*keys: str) -> Any:
        for key in keys:
            if key in conf and conf.get(key) not in (None, ""):
                return conf.get(key)
        for key in keys:
            if key in req and req.get(key) not in (None, ""):
                return req.get(key)
        return ""

    return {
        "confirmed_by": str(pick("confirmed_by", "confirm_by")).strip(),
        "evidence": str(pick("evidence", "confirm_evidence")).strip(),
        "role": str(pick("role", "confirm_role") or "user").strip(),
        "confirmed_at": str(pick("confirmed_at", "confirm_at")).strip(),
        "actor_type": str(pick("actor_type", "declared_by", "source")).strip(),
    }


def _has_confirmation_attempt(req: Mapping[str, Any]) -> bool:
    conf = req.get("confirmation")
    if isinstance(conf, Mapping) and conf:
        return True
    return any(key in req and req.get(key) not in (None, "") for key in _CONFIRMATION_ATTEMPT_KEYS if key != "confirmation")


_PROTECTED_CONTAINER_KEYS = (
    "sources", "template_originals", "template_origins", "template_original_tokens",
    "flow2_bed", "flow2_bed_tokens", "existing_copies_readonly", "existing_copies",
    "readonly_copies", "protected_tokens",
)
_PROTECTED_CONTAINER_PREFIXES = (
    "source_", "template_", "flow2_", "existing_copy", "readonly_", "protected_",
    "round4_", "old_copy", "legacy_",
)
_PROTECTED_TOKEN_KEYS = (
    "doc", "support", "scene", "token", "tokens", "source", "source_token",
    "doc_token", "support_token", "scene_token", "source_doc", "source_support", "source_scene",
)
_TOKENISH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{12,}$")


def _collect_protected_tokens(cfg: Mapping[str, Any]) -> set[str]:
    """Collect source/template/existing-copy tokens that a write must never target.

    Handles both flat references (``source_doc`` / ``template_doc`` ...) and
    nested containers (``sources.doc.token`` / ``template_originals`` /
    ``flow2_bed`` / ``existing_copies_readonly`` lists/strings).  Target tokens
    under the top-level ``doc`` / ``support`` / ``scene`` objects are NOT
    protected unless they are also referenced as a source somewhere.
    """
    out: set[str] = set()

    def add(v: Any) -> None:
        if isinstance(v, str):
            if len(v) >= 6:
                out.add(v)
        elif isinstance(v, Mapping):
            for kk, vv in v.items():
                kl = str(kk).lower()
                if "token" in kl or kl in ("doc", "support", "scene", "source"):
                    add(vv)
        elif isinstance(v, (list, tuple)):
            for item in v:
                add(item)

    def walk(obj: Any, protected: bool = False) -> None:
        if isinstance(obj, Mapping):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in _PROTECTED_CONTAINER_KEYS or kl.startswith(_PROTECTED_CONTAINER_PREFIXES):
                    if isinstance(v, str):
                        add(v)
                    elif isinstance(v, (Mapping, list, tuple)):
                        walk(v, True)
                elif protected and kl in _PROTECTED_TOKEN_KEYS:
                    add(v)
                elif protected:
                    if isinstance(v, str):
                        if _TOKENISH_ID_RE.match(v):
                            out.add(v)
                    elif isinstance(v, (Mapping, list, tuple)):
                        walk(v, True)
                else:
                    walk(v, False)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                if isinstance(item, str):
                    if protected and len(item) >= 6:
                        out.add(item)
                elif isinstance(item, (Mapping, list, tuple)):
                    walk(item, protected)

    walk(cfg)
    # Explicit source references nested under doc/support/scene objects.
    for key in ("doc", "support", "scene"):
        sub = cfg.get(key)
        if isinstance(sub, Mapping):
            for sk in ("source", "source_token"):
                if isinstance(sub.get(sk), str):
                    out.add(sub[sk])
    return out


def _pure_tool_quality_review_outcome(req: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Apply-side quality review outcome for the pure-tool product.

    Direct ``review`` write mode remains a structured unsupported capability.
    Inside author apply it must not turn fully written/read-back deliverables
    into partial: report the missing model comments truthfully as a
    non-blocking advisory and never fabricate comments or call a model.
    """
    if req.get("auto_quality_review", True) is False:
        return {"ok": True, "skipped": True, "reason": "disabled_by_request"}, None
    auto_quality = {
        "ok": False, "skipped": True, "supported": False, "blocking": False,
        "status": "unsupported", "mode": "write", "delivered": False, "write_calls": 0,
        "reason": "MODEL_GENERATION_NOT_SUPPORTED",
        "error_code": "MODEL_GENERATION_NOT_SUPPORTED",
        "hint": "流程专家是纯工具插件，不调用模型生成逐章质检评价/评论；apply已跳过该不可用步骤。正文/流程图/场景/支撑表写入、所有权与回读独立校验，质检评论未生成，不伪称已交付。",
    }
    advisory = {
        "scope": "quality_review", "code": "QUALITY_COMMENTS_NOT_SUPPORTED",
        "blocking": False, "detail": "MODEL_GENERATION_NOT_SUPPORTED",
        "message": "质检评论未生成：纯工具插件不调用模型；不影响正文/图/表写入回读与所有权校验。",
    }
    return auto_quality, advisory


def _apply_core_delivery_ok(base_delivery_ok: bool, ownership: Mapping[str, Any]) -> bool:
    """Mandatory delivery verdict: all real writes/readbacks/diagram + ownership."""
    return bool(base_delivery_ok and ownership.get("ok"))


class EntryService:
    """Synchronous four-intent entry with local job/audit state and redacted output."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        env_file: str | Path | None = None,
        adapter_factory: Callable[[], Any] | None = None,
        comment_gateway_factory: Callable[[Any], Any] | None = None,
        comment_reader_factory: Callable[[Any], Any] | None = None,
        clock: Callable[[], str] | None = None,
        diagram_renderer: Callable[[Any, Path], Mapping[str, Any]] | None = None,
    ):
        self.state_dir = Path(state_dir).expanduser().resolve() if state_dir else default_state_dir().expanduser().resolve()
        self.env = env
        self.env_file = Path(env_file).expanduser() if env_file else None
        self.adapter_factory = adapter_factory
        self.comment_gateway_factory = comment_gateway_factory
        self.comment_reader_factory = comment_reader_factory
        self._clock = clock or now_iso
        self.diagram_renderer = diagram_renderer
        self._secrets: set[str] = set()

    # ------------------------------------------------------------------
    # generic state / redaction helpers
    # ------------------------------------------------------------------
    def _now(self) -> str:
        return str(self._clock())

    def _add_secrets_from(self, obj: Any) -> None:
        _collect_token_values(obj, self._secrets)

    def _atomic_write_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp, path)

    def _safe_error(self, intent: str, exc: BaseException) -> dict[str, Any]:
        if isinstance(exc, EntryError):
            return exc.to_dict()
        if isinstance(exc, DocumentPlatformError):
            reason = str(getattr(exc, "reason", "") or "ONLINE_ERROR").upper()
            stage = "online:" + str(getattr(exc, "stage", "") or "api")
            hint = str(getattr(exc, "hint", "") or "核对在线文档平台凭据、权限与网络后重试；本次失败不视为成功")
            return error_envelope(stage, reason, hint, error_code=reason, message=str(exc)[:500])
        if isinstance(exc, doc_writer.DocWriterError):
            d = exc.to_dict()
            return error_envelope(str(d.get("stage") or "doc_writer"),
                                  str(d.get("reason") or "DOC_WRITER_ERROR").upper(),
                                  str(d.get("hint") or "检查文档副本与写计划后重试；本次失败不视为成功"),
                                  error_code=str(d.get("reason") or "DOC_WRITER_ERROR").upper(),
                                  message=str(d.get("message") or "")[:500])
        if isinstance(exc, (ValueError, FileNotFoundError, PermissionError)):
            reason = type(exc).__name__.upper()
            return error_envelope(intent, reason,
                                  "检查请求参数、文件路径与权限；本次未完成，不视为成功",
                                  error_code=reason, message=str(exc)[:500])
        reason = type(exc).__name__.upper()
        return error_envelope(intent, reason,
                              "未预期的错误：请查看本机审计记录并重试；本次未完成，不视为成功",
                              error_code=reason, message=str(exc)[:300])

    # ------------------------------------------------------------------
    # configuration / adapter helpers
    # ------------------------------------------------------------------
    def _load_testbed_config(self, path_value: Any, *, what: str = "testbed_config",
                             require: tuple[str, ...] = ("doc", "support")) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        if not isinstance(path_value, (str, Path)) or not str(path_value).strip():
            raise EntryError("request", "INVALID_ARGUMENTS",
                             f"缺少 {what}（测试副本 config.json 路径）")
        p = Path(path_value).expanduser()
        if not p.is_absolute():
            p = (Path.cwd() / p).resolve()
        cfg = _json_load(p, stage="config", missing_reason="TESTBED_CONFIG_NOT_FOUND",
                         invalid_reason="TESTBED_CONFIG_INVALID", what=what)
        return p, *self._load_testbed_config_obj(cfg, require=require, what=what)

    def _load_testbed_config_obj(self, cfg: Any, *, what: str = "testbed_config",
                                 require: tuple[str, ...] = ("doc", "support")) -> tuple[dict[str, Any], dict[str, Any]]:
        """Load an in-memory config without persisting tokens; shared by path mode."""
        if not isinstance(cfg, dict):
            raise EntryError("config", "TESTBED_CONFIG_INVALID", "testbed config 顶层必须是 JSON 对象")
        self._add_secrets_from(cfg)
        tokens: dict[str, Any] = {}
        for key in ("doc", "support", "scene"):
            sub = cfg.get(key)
            tok = sub.get("token") if isinstance(sub, Mapping) else cfg.get(f"{key}_token")
            if tok is not None and isinstance(tok, str) and tok.strip():
                tokens[key] = tok.strip()
                self._secrets.add(tok.strip())
        missing = [k for k in require if not tokens.get(k)]
        if missing:
            raise EntryError("config", "INVALID_TESTBED_CONFIG",
                             "testbed config 缺少必需 token：" + "、".join(f"{k}.token" for k in missing))
        return cfg, tokens

    def _resolve_template_schema(self, req: Mapping[str, Any], cfg_path: Path | None,
                                 cfg: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
        candidates: list[Any] = []
        for k in ("template_schema", "schema_expected", "schema_path", "template_schema_path"):
            if req.get(k) is not None:
                candidates.append(req[k])
        if cfg:
            for k in ("template_schema", "schema_expected", "schema_expected_path", "template_schema_path"):
                if cfg.get(k) is not None:
                    candidates.append(cfg[k])
        for cand in candidates:
            if isinstance(cand, Mapping):
                obj: Any = cand
            else:
                schema_path = Path(str(cand)).expanduser()
                if not schema_path.is_absolute():
                    if cfg_path is not None and (cfg_path.parent / schema_path).is_file():
                        schema_path = (cfg_path.parent / schema_path).resolve()
                    elif not schema_path.is_file():
                        schema_path = (Path.cwd() / schema_path).resolve()
                obj = _json_load(schema_path, stage="template_schema",
                                 missing_reason="TEMPLATE_SCHEMA_NOT_FOUND",
                                 invalid_reason="TEMPLATE_SCHEMA_INVALID", what="template schema")
                if not isinstance(obj, dict):
                    raise EntryError("template_schema", "TEMPLATE_SCHEMA_INVALID",
                                     "template schema 顶层必须是 JSON 对象")
            if not isinstance(obj, Mapping) or "doc" not in obj or "support" not in obj:
                raise EntryError("template_schema", "TEMPLATE_SCHEMA_INVALID",
                                 "template schema 缺少 doc/support 受保护结构；请传入 SchemaGuard capture")
            self._add_secrets_from(obj)
            return copy.deepcopy(dict(obj))
        # Sibling default is used only when it exists; a missing sibling means
        # "no schema supplied", while explicit paths above fail loudly if absent.
        if cfg_path is not None:
            sibling = cfg_path.parent / "schema_expected.json"
            if sibling.is_file():
                obj = _json_load(sibling, stage="template_schema",
                                 missing_reason="TEMPLATE_SCHEMA_NOT_FOUND",
                                 invalid_reason="TEMPLATE_SCHEMA_INVALID", what="template schema")
                if not isinstance(obj, dict) or "doc" not in obj or "support" not in obj:
                    raise EntryError("template_schema", "TEMPLATE_SCHEMA_INVALID",
                                     "template schema 缺少 doc/support 受保护结构；请传入 SchemaGuard capture")
                self._add_secrets_from(obj)
                return copy.deepcopy(obj)
        return None

    def _credential_default_file(self) -> Path | None:
        if self.env is not None:
            return None
        if self.env_file is not None:
            return self.env_file
        override = os.environ.get("FLOW_EXPERT_ENV_FILE") or os.environ.get("FLOW_EXPERT_HOME")
        if override:
            op = Path(override).expanduser()
            if os.environ.get("FLOW_EXPERT_HOME") and not os.environ.get("FLOW_EXPERT_ENV_FILE"):
                op = op / ".env"
            if op.is_file():
                return op
        default = Path.home() / ".flow-expert" / ".env"
        return default if default.is_file() else None

    def _credentials_configured(self) -> bool:
        try:
            return credentials_configured(env=self.env, env_file=self._credential_default_file())
        except Exception:  # noqa: BLE001
            return False

    def _make_adapter(self, req: Mapping[str, Any]) -> Any:
        if self.adapter_factory is not None:
            adapter = self.adapter_factory()
            return adapter
        env_file: Path | None
        if req.get("env_file"):
            env_file = Path(str(req["env_file"])).expanduser()
        else:
            env_file = self._credential_default_file()
        try:
            adapter, fcfg = create_online_adapter(env=self.env, env_file=env_file)
        except DocumentPlatformError as exc:
            reason = str(getattr(exc, "reason", "") or "missing_credentials").upper()
            hint = str(getattr(exc, "hint", "") or "配置文档平台凭据，或通过 --env-file 指定凭据文件")
            raise EntryError("credentials", reason, hint, error_code=reason,
                             message=str(exc)[:300],
                             extra={"write_calls": 0, "applied": False, "delivered": False}) from None
        self._secrets.add(str(getattr(fcfg, "app_secret", "")))
        if len(str(getattr(fcfg, "app_id", ""))) >= 6:
            self._secrets.add(str(getattr(fcfg, "app_id", "")))
        return adapter

    def _comment_gateway(self, adapter: Any) -> Any:
        if self.comment_gateway_factory is not None:
            return self.comment_gateway_factory(adapter)
        if not hasattr(adapter, "client"):
            raise EntryError("online:comments", "COMMENT_GATEWAY_UNAVAILABLE",
                             "当前 adapter 不暴露 .client，无法构造真实评论网关")
        return create_comment_gateway(adapter)

    def _runtime_owner_open_id(self, req: Mapping[str, Any], adapter: Any = None) -> str:
        """Current human identity: OAuth or a real user verified from bot messages."""
        pref = str(req.get("mention_open_id") or "").strip()
        if pref:
            return pref
        env_file = Path(str(req["env_file"])).expanduser() if req.get("env_file") else self._credential_default_file()
        try:
            platform = active_document_platform(
                env_file=env_file if env_file and Path(env_file).is_file() else None,
                store_path=oauth_store_path(),
            )
            if adapter is not None:
                return platform.resolve_current_user(adapter, str(platform.configured_user_open_id or ""))[0]
            return platform.current_user_open_id()
        except Exception:  # noqa: BLE001
            return ""

    def _preferred_owner_open_id(self, req: Mapping[str, Any], cfg: Mapping[str, Any] | None,
                                 adapter: Any = None) -> str:
        """Prefer the current requester; config mention is only a fallback.

        Comment mentions may name a different person. They must never displace
        the authenticated requester when deciding who receives edit access.
        """
        preferred = self._runtime_owner_open_id(req, adapter)
        if preferred:
            return preferred
        cfg_mention = (cfg or {}).get("mention_open_id")
        if not cfg_mention and isinstance((cfg or {}).get("mention"), Mapping):
            cfg_mention = (cfg or {}).get("mention", {}).get("open_id")
        return str(cfg_mention or "").strip()

    def _ensure_staged_user_edit_access(self, req: Mapping[str, Any], adapter: Any,
                                        cfg: Mapping[str, Any] | None,
                                        resources: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
        """Make every generated stage resource editable by the verified human.

        Only real writable provider adapters are touched; injected unit-test
        adapters keep their legacy call sequences. No content is modified here,
        and a missing identity/permission can never fall through to a write.
        """
        if not is_formal_writable_adapter(adapter):
            return {"ok": True, "skipped": True, "reason": "not_real_formal_adapter",
                    "write_calls": 0, "readback_verified": False, "resources": {}}
        env_file = (Path(str(req["env_file"])).expanduser()
                    if req.get("env_file") else self._credential_default_file())
        platform = active_document_platform(
            env_file=env_file if env_file and Path(env_file).is_file() else None,
            store_path=oauth_store_path(),
        )
        preferred = self._preferred_owner_open_id(req, cfg, adapter)
        owner_open, identity_source = platform.resolve_current_user(
            adapter, preferred or str(getattr(platform, "configured_user_open_id", "") or ""))
        if not owner_open:
            return {"ok": False, "reason": "USER_AUTHORIZATION_REQUIRED",
                    "identity_source": identity_source, "write_calls": 0,
                    "readback_verified": False, "resources": {}}
        ensure = getattr(platform, "ensure_document_edit_access", None)
        if not callable(ensure):
            return {"ok": False, "reason": "EDIT_ACCESS_CAPABILITY_UNAVAILABLE",
                    "identity_source": identity_source, "write_calls": 0,
                    "readback_verified": False, "resources": {}}
        by_res: dict[str, Any] = {}
        for name, (rtype, rtoken) in resources.items():
            try:
                by_res[name] = {"resource_type": rtype,
                                **ensure(adapter, rtype, str(rtoken), owner_open)}
            except Exception as exc:  # noqa: BLE001
                # Transport errors can embed the raw member id in the request
                # path; a reason is also caller-defined and not a safe output
                # channel. Expose only the fixed status and exception class.
                by_res[name] = {"ok": False, "resource_type": rtype,
                                 "reason": "EDIT_ACCESS_API_FAILED", "write_calls": 0,
                                 "readback_verified": False, "error_type": type(exc).__name__}
        ok = bool(by_res) and all(bool(v.get("ok")) and bool(v.get("readback_verified")) for v in by_res.values())
        return {"ok": ok, "skipped": False,
                "authorization_source": identity_source,
                "target_sha256": hashlib.sha256(owner_open.encode("utf-8")).hexdigest()[:12],
                "write_calls": sum(int(v.get("write_calls") or 0) for v in by_res.values()),
                "readback_verified": ok, "resources": by_res,
                "reason": None if ok else next((str(v.get("reason")) for v in by_res.values()
                                                if not v.get("ok")), "EDIT_ACCESS_READBACK_FAILED")}

    def resolve_owner_identity(self, req: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve owner display name + owner_source (feishu_account/request_explicit)."""
        if req.get("env_file"):
            env_file: Path | None = Path(str(req["env_file"])).expanduser()
        else:
            env_file = self._credential_default_file()
        return resolve_owner_identity(req, env=self.env, env_file=env_file)

    def resolve_owner_name(self, req: Mapping[str, Any]) -> str | None:
        """Resolve 文件说明责任人 to the real current Feishu account display name."""
        return self.resolve_owner_identity(req).get("name")

    def _require_owner_identity(self, req: Mapping[str, Any]) -> dict[str, str]:
        ident = self.resolve_owner_identity(req)
        if ident.get("name"):
            return {"name": str(ident["name"]), "source": str(ident.get("source") or OWNER_SOURCE_REQUEST)}
        open_id_context = bool(ident.get("open_id_context"))
        raw_candidates = [_clean_owner_name(req.get(k)) for k in _OWNER_NAME_FIELDS]
        env_file: Path | None = Path(str(req["env_file"])).expanduser() if req.get("env_file") else self._credential_default_file()
        merged_env = _merged_owner_env(req, env=self.env, env_file=env_file)
        raw_candidates.append(_clean_owner_name(merged_env.get("FLOW_EXPERT_OWNER_NAME")))
        provided_invalid = any(bool(x) for x in raw_candidates)
        common = {"write_calls": 0, "online_writes": 0, "applied": False, "delivered": False,
                  "stage_writes": 0, "stage_state_saved": False,
                  "owner_name_resolved": False, "owner_source": None}
        if open_id_context:
            raise EntryError(
                "owner_identity", "OWNER_IDENTITY_UNRESOLVED",
                "已提供当前用户在线文档平台 open_id 上下文，但无法通过在线文档账号资料解析真实显示名（无权限/网络/超时或账号名无效）；"
                "不得回退采信请求自报的姓名；请检查 contact 读取权限后重试；零写入",
                error_code="OWNER_IDENTITY_UNRESOLVED", status="blocked",
                extra={**common, "owner_name_required": True, "owner_open_id_present": True,
                       "hint_code": "resolve_current_feishu_account_display_name"},
            )
        if provided_invalid:
            raise EntryError(
                "owner_identity", "OWNER_NAME_INVALID",
                "当前用户在线文档账号显示名无效：不得使用“用户/流程专家/助手/AI/系统/测试用户/机器人名”等占位标签，或部署配置禁止的昵称；"
                "请提供已认证的真实在线文档账号显示名（operator_name）或当前授权在线文档平台用户 open_id；零写入",
                error_code="OWNER_NAME_INVALID", status="blocked",
                extra={**common, "owner_name_required": True, "owner_open_id_present": False,
                       "hint_code": "provide_verified_owner_display_name"},
            )
        raise EntryError(
            "owner_identity", "OWNER_NAME_REQUIRED",
            "无法解析当前用户在线文档账号显示名：请由宿主传递已认证的 operator_name/owner_name，或当前授权在线文档平台用户 open_id"
            "（可通过 tenant_access_token 读取 contact 用户资料）；不得回落为“用户”；零写入",
            error_code="OWNER_NAME_REQUIRED", status="blocked",
            extra={**common, "owner_name_required": True, "owner_open_id_present": False,
                   "hint_code": "provide_verified_owner_display_name"},
        )

    def _require_owner_name(self, req: Mapping[str, Any]) -> str:
        return self._require_owner_identity(req)["name"]

    def _comment_reader(self, adapter: Any) -> Any:
        if self.comment_reader_factory is not None:
            return self.comment_reader_factory(adapter)
        cg = self._comment_gateway(adapter)

        def read(doc_token: str) -> list[dict[str, Any]]:
            items = cg.list_comments(doc_token)
            out: list[dict[str, Any]] = []
            for p in items:
                out.append(p.to_evidence() if hasattr(p, "to_evidence") else dict(p))
            return out

        return read

    # ------------------------------------------------------------------
    # public runner
    # ------------------------------------------------------------------
    def run_intent(self, intent: str, request: Mapping[str, Any] | None = None, *,
                   allow_write: bool = False, job_id: str | None = None) -> dict[str, Any]:
        self._secrets = set()
        started = self._now()
        if intent in LEGACY_MODEL_INTENTS:
            result = error_envelope(
                "cli", "MODEL_GENERATION_NOT_SUPPORTED",
                "来源自动生成/模型生成入口已移除；流程专家是纯工具插件，不调用模型、不生成业务内容。"
                "请由调用方（宿主模型）在插件外生成已完成的 FlowModel，再调用 author_or_update 做确定性校验/投影/写入。",
                error_code="MODEL_GENERATION_NOT_SUPPORTED",
                status="blocked", write_calls=0, online_writes=0, applied=False, delivered=False,
            )
            return sanitize(result, self._secrets)
        if intent not in ALL_INTENT_NAMES:
            result = error_envelope(
                "cli", "UNKNOWN_INTENT",
                f"未知业务意图 {intent!r}；仅支持：{', '.join(ALL_INTENT_NAMES)}",
                error_code="UNKNOWN_INTENT",
            )
            return sanitize(result, self._secrets)
        raw_request = dict(request or {})
        req = copy.deepcopy(raw_request)
        if not isinstance(req, dict):
            req = {}
        model_cfg_error = model_config_request_error(intent, req)
        if model_cfg_error is not None:
            return sanitize(model_cfg_error, set())
        jid = str(job_id or req.get("job_id") or f"{intent}-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}")
        if not _SAFE_ID.match(jid):
            return sanitize(error_envelope(
                "cli", "INVALID_JOB_ID", "job_id 仅允许字母/数字/点/下划线/短横，长度 1-81",
                error_code="INVALID_JOB_ID"), self._secrets)

        req_allow = req.get("allow_write")
        if req_allow is not None and not isinstance(req_allow, bool):
            result = error_envelope("request", "INVALID_ARGUMENTS",
                                    "allow_write 必须是 JSON 布尔值 true/false",
                                    error_code="INVALID_ARGUMENTS")
        else:
            effective_allow = bool(allow_write or req_allow is True)
            try:
                if intent == "author_or_update":
                    result = self._op_author(req, effective_allow, jid)
                elif intent == "sync_collaboration":
                    result = self._op_sync(req, effective_allow, jid)
                elif intent == "review":
                    result = self._op_review(req, effective_allow, jid)
                else:
                    result = self._op_finalize(req, effective_allow, jid)
            except EntryError as exc:
                result = exc.to_dict()
            except Exception as exc:  # noqa: BLE001
                result = self._safe_error(intent, exc)
        result = dict(result or {})
        result.setdefault("schema", ENTRY_SCHEMA)
        result["intent"] = intent
        result["job_id"] = jid
        finished = self._now()
        result.setdefault("finished_at", finished)
        safe_result = sanitize(result, self._secrets)

        if safe_result.get("ok"):
            status = ("awaiting_user_confirmation"
                      if str(safe_result.get("status") or "") == "awaiting_user_confirmation"
                      else "completed")
        else:
            status = "blocked" if safe_result.get("status") in ("blocked", "UNSUPPORTED", "UNSUPPORTED_FINALIZE") \
                or str(safe_result.get("error_code", "")).startswith("UNSUPPORTED") else "failed"
        job_record = {
            "schema": JOB_SCHEMA,
            "job_id": jid,
            "intent": intent,
            "status": status,
            "ok": bool(safe_result.get("ok")),
            "started_at": started,
            "finished_at": finished,
            "request": sanitize(req, self._secrets),
            "allow_write": bool(allow_write or req_allow is True),
            "result": safe_result,
        }
        job_path = self.state_dir / "jobs" / f"{jid}.json"
        try:
            self._atomic_write_json(job_path, job_record)
            safe_result["job_path"] = str(job_path)
            audit = self.state_dir / "audit.jsonl"
            audit.parent.mkdir(parents=True, exist_ok=True)
            audit_line = {
                "at": finished, "job_id": jid, "intent": intent, "status": status,
                "ok": bool(safe_result.get("ok")),
                "stage": safe_result.get("stage"), "reason": safe_result.get("reason"),
                "error_code": safe_result.get("error_code"),
                "job_path": str(job_path),
            }
            with audit.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(sanitize(audit_line, self._secrets), ensure_ascii=False) + "\n")
        except OSError as exc:
            # A state write failure must not be hidden; the business result is kept
            # but marked as not fully persisted when it claimed success.
            safe_result["state_write_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
            if safe_result.get("ok"):
                safe_result["state_persisted"] = False
        return sanitize(safe_result, self._secrets)

    # ------------------------------------------------------------------
    # author_or_update
    # ------------------------------------------------------------------
    def _load_flow_model(self, path_value: Any, content_value: Any = None) -> Any:
        source_label = "model_path"
        if content_value is not None and content_value != "" and content_value != {}:
            source_label = "model_content"
            if isinstance(content_value, Mapping):
                data: Any = copy.deepcopy(dict(content_value))
            elif isinstance(content_value, str):
                try:
                    data = json.loads(content_value)
                except Exception as exc:  # noqa: BLE001
                    raise EntryError("load_model", "MODEL_INVALID",
                                     f"model_content 不是合法 JSON（{type(exc).__name__}）") from None
            else:
                raise EntryError("request", "INVALID_ARGUMENTS",
                                 "model_content 必须是 FlowModel/闭合模型 JSON 对象或 JSON 字符串")
        else:
            if not isinstance(path_value, (str, Path)) or not str(path_value).strip():
                raise EntryError("request", "INVALID_ARGUMENTS",
                                 "author_or_update 需要 model_path（FlowModel 或闭合模型 JSON 文件）或 model_content（直接提供模型 JSON 内容）")
            p = Path(path_value).expanduser()
            if not p.is_absolute():
                p = (Path.cwd() / p).resolve()
            data = _json_load(p, stage="load_model", missing_reason="MODEL_NOT_FOUND",
                              invalid_reason="MODEL_INVALID", what="model_path")
        if not isinstance(data, dict):
            raise EntryError("load_model", "MODEL_INVALID", "模型 JSON 顶层必须是对象")
        schema = str(data.get("schema_version", ""))
        known_flow2 = any(k in data for k in ("process_code", "process_name", "activities"))
        known_baseline = any(k in data for k in (
            "baseline", "snapshot", "baseline_snapshot", "flow_spec", "sheets", "tables",
            "process", "processes", "workflow", "workflows", "data",
        ))
        if not (schema.startswith("flow-expert.flow-model/") or known_flow2 or known_baseline):
            raise EntryError("load_model", "MODEL_INVALID",
                             "模型 JSON 缺少 FlowModel/flow2/baseline 可识别字段；请传入闭合模型或规范 FlowModel")
        try:
            if schema.startswith("flow-expert.flow-model/"):
                model = sanitize_legacy_visible_markers(FlowModel.from_dict(data))
            elif known_flow2:
                model = from_flow2(data)
            else:
                model = from_baseline(data)
        except Exception as exc:  # noqa: BLE001
            raise EntryError("load_model", "MODEL_INVALID",
                             f"模型无法加载或缺少必要字段（{type(exc).__name__}）；请检查 {source_label}",
                             message=str(exc)[:300]) from None
        # Legacy product-generated models (<=r6) leaked internal closure flags
        # into BI.remark, which the support projection copied into visible column M.
        # Migrate only that machine-only pollution; provenance stays in extras.
        import re as _re
        _internal = _re.compile(
            r"closure_generated|pending_confirmation|closure_kind|generated_values|"
            r"source_l5_ref|source_l5_code|source_row\b", _re.IGNORECASE)
        for _bi in getattr(model, "bi_items", []) or []:
            if isinstance(getattr(_bi, "remark", None), str) and _internal.search(_bi.remark):
                _bi.remark = ""
        return model

    def _assert_new_copy_target(self, cfg_path: Path, cfg: Mapping[str, Any],
                                tokens: Mapping[str, Any]) -> None:
        schema = str(cfg.get("schema") or "")
        if schema.startswith("flow2.online_bed"):
            raise EntryError("safety_guard", "WRITE_TARGET_PROTECTED",
                             "拒绝写入：config 是既有 flow2 测试床，不是新建副本；只读或另建新副本")
        protected = _collect_protected_tokens(cfg)
        target_tokens = {k: v for k, v in tokens.items() if v}
        clash = [k for k, v in target_tokens.items() if v in protected]
        if clash:
            raise EntryError("safety_guard", "WRITE_TARGET_PROTECTED",
                             f"拒绝写入：目标 {','.join(clash)} token 出现在模板/来源/只读副本引用中；只允许写新副本")
        positive = (
            cfg.get("copy_tokens_differ_from_sources") is True
            or (isinstance(cfg.get("copy_fidelity"), Mapping)
                and cfg["copy_fidelity"].get("new_token_differs_from_sources") is True)
        )
        if not positive:
            raise EntryError("safety_guard", "WRITE_TARGET_UNVERIFIED",
                             "拒绝写入：config 未证明目标 token 与模板/来源/既有副本全部不同（缺新副本标志）；仅 dry_run 可用")
        # A config with its own template_originals list is acceptable only when the
        # positive new-copy flag above is present AND targets differ from sources.

    @staticmethod
    def _guidance_brief(guidance: Mapping[str, Any], snap: Mapping[str, Any]) -> dict[str, Any]:
        fp = guidance.get("asset_fingerprint") or {}
        return {
            "schema": guidance.get("schema"),
            "guidance_id": guidance.get("guidance_id"),
            "guidance_sha256": guidance.get("guidance_sha256"),
            "prompt_sha256": guidance.get("prompt_sha256"),
            "standard_version": guidance.get("standard_version"),
            "asset_fingerprint": {
                "combined_sha256": fp.get("combined_sha256"),
                "standard_sha256": fp.get("standard_sha256"),
                "rules_sha256": fp.get("rules_sha256"),
                "rubric_sha256": fp.get("rubric_sha256"),
                "rule_count": fp.get("rule_count"),
                "rule_ids": list(fp.get("rule_ids") or []),
            },
            "checklist_ids": [c.get("id") for c in (guidance.get("checklist") or [])],
            "checklist_count": len(guidance.get("checklist") or []),
            "prompt_path": snap.get("prompt_path"),
            "meta_path": snap.get("meta_path"),
            "prompt_exists": snap.get("prompt_exists"),
            "stage": "pre_model_load",
            "generated_before_model_load": True,
        }

    def _op_author(self, req: Mapping[str, Any], allow_write: bool, job_id: str) -> dict[str, Any]:
        """UAT-R11: compute guidance BEFORE the author model is loaded/projected."""
        if _staged_requested(req):
            # Pure-tool three-stage path: caller already produced the stage
            # content.  It only validates/canonicalises/projects that content,
            # persists confirmation-bound state and enforces the human gates;
            # the legacy authoring-guidance prompt snapshot is not needed here.
            return self._op_author_staged(req, allow_write, job_id)
        flow_title = str(req.get("flow_title") or req.get("flow") or "").strip()
        process_code = str(req.get("process_code") or req.get("process_id") or "").strip()
        guidance = build_authoring_guidance(flow_title=flow_title, process_code=process_code)
        snap = write_guidance_snapshot(guidance, self.state_dir)
        brief = self._guidance_brief(guidance, snap)
        try:
            out = self._op_author_impl(req, allow_write, job_id)
        except EntryError as exc:
            pf = exc.extra.pop("authoring_preflight", None)
            if pf is None:
                pf = exc.extra.get("preflight")
            if pf is not None:
                brief["preflight"] = pf
            exc.extra["authoring_guidance"] = copy.deepcopy(brief)
            exc.extra["authoring_guidance_hash"] = brief["guidance_sha256"]
            raise
        if isinstance(out, dict):
            if out.get("authoring_preflight") is not None:
                brief["preflight"] = out.pop("authoring_preflight")
            out["authoring_guidance"] = brief
            out["authoring_guidance_hash"] = brief["guidance_sha256"]
        return out

    # ------------------------------------------------------------------
    # pure-tool three-stage collaboration (host supplies content)
    # ------------------------------------------------------------------
    @staticmethod
    def _stage_error(stage: str, reason: str, hint: str, *, blocked: bool = False,
                     extra: Mapping[str, Any] | None = None) -> EntryError:
        payload = {"write_calls": 0, "online_writes": 0, "applied": False, "delivered": False}
        payload.update(dict(extra or {}))
        return EntryError(stage, reason, hint, error_code=reason,
                          extra=payload, status="blocked" if blocked else None)

    @staticmethod
    def _validate_formal_deliverable_names(cfg: Mapping[str, Any] | None,
                                           flow_name: object) -> None:
        cfg = cfg if isinstance(cfg, Mapping) else {}
        names = {
            kind: ((cfg.get(kind) or {}).get("name") if isinstance(cfg.get(kind), Mapping) else "")
            for kind in ("doc", "support", "scene")
        }
        try:
            _validate_deliverable_names(names, flow_name)
        except _InvalidDeliverableName as exc:
            raise EntryError(
                "naming", "DELIVERABLE_NAME_NONCOMPLIANT", str(exc),
                error_code="DELIVERABLE_NAME_NONCOMPLIANT",
                extra={"write_calls": 0, "applied": False, "delivered": False,
                       "online_writes": 0, "naming": {"actual": names,
                       "expected": _expected_deliverable_names(flow_name)}},
            ) from exc

    def _collab_state_path(self, workflow_id: str) -> Path:
        raw = str(workflow_id or "").strip()
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")[:48] or "flow"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
        return self.state_dir / "collaboration" / f"{safe}-{digest}.json"

    def _load_staged_state(self, workflow_id: str) -> tuple[dict[str, Any] | None, Path]:
        path = self._collab_state_path(workflow_id)
        if not path.is_file():
            return None, path
        try:
            return _cs.load_state(path), path
        except _cs.CollaborationStateError as exc:
            raise self._stage_error("collaboration", exc.code,
                                    f"三阶段状态文件不可用：{exc.message}；零写入",
                                    blocked=True, extra={"workflow_id": workflow_id}) from None

    def _save_staged_state(self, state: Mapping[str, Any], path: Path) -> None:
        try:
            _cs.save_state(dict(state), path)
        except _cs.CollaborationStateError as exc:
            raise self._stage_error("collaboration", exc.code,
                                    f"三阶段状态保存失败：{exc.message}", blocked=True) from None

    def _find_staged_states_for_doc(self, doc_token: str) -> list[tuple[Path, dict[str, Any]]]:
        root = self.state_dir / "collaboration"
        if not doc_token or not root.is_dir():
            return []
        matches: list[tuple[Path, dict[str, Any]]] = []
        for path in sorted(root.glob("*.json")):
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(state, dict) or state.get("schema") != _cs.COLLAB_SCHEMA:
                continue
            if state.get("stage") not in _cs.NEXT_ACTIONS:
                continue
            od = state.get("online_document") if isinstance(state.get("online_document"), Mapping) else {}
            if str(od.get("document_token") or "") == doc_token:
                matches.append((path, state))
        return matches

    def _staged_workflow_id(self, req: Mapping[str, Any], cfg: Mapping[str, Any] | None = None) -> str:
        for key in ("workflow_id", "process_code", "process_id", "flow"):
            value = req.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        if isinstance(cfg, Mapping):
            for key in ("workflow_id", "process_code", "process_id", "run_id_name", "run_id"):
                value = cfg.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    def _assert_state_binding(self, state: Mapping[str, Any],
                              binding: Mapping[str, Any]) -> None:
        od = state.get("online_document") if isinstance(state.get("online_document"), Mapping) else {}
        mismatched = [key for key in ("document_token", "template_hash_before",
                                      "template_hash_after", "copy_proof")
                      if str(od.get(key) or "") != str(binding.get(key) or "")]
        if mismatched:
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_MISMATCH",
                "阶段请求绑定的唯一在线副本/模板哈希/副本证明与阶段1记录不一致："
                + ", ".join(mismatched) + "；拒绝越权推进，零写入",
                blocked=True, extra={"workflow_id": str(state.get("process_code") or ""),
                                     "mismatched_binding_fields": mismatched},
            )

    @staticmethod
    def _staged_binding_from_state(state: Mapping[str, Any]) -> dict[str, str]:
        od = state.get("online_document") if isinstance(state.get("online_document"), Mapping) else {}
        return {k: str(od.get(k) or "") for k in
                ("document_token", "template_hash_before", "template_hash_after", "copy_proof")}

    def _staged_online_binding(self, req: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Any], Path | None]:
        cfg: dict[str, Any] | None = None
        tokens: dict[str, Any] = {}
        cfg_path: Path | None = None
        tc = req.get("testbed_config")
        if isinstance(tc, Mapping):
            cfg, tokens = self._load_testbed_config_obj(copy.deepcopy(dict(tc)), require=("doc",))
        elif isinstance(tc, (str, Path)) and str(tc).strip():
            cfg_path, cfg, tokens = self._load_testbed_config(tc, require=("doc",))
        od_req = req.get("online_document") if isinstance(req.get("online_document"), Mapping) else {}
        doc_token = str(req.get("online_document_token") or req.get("document_token")
                        or od_req.get("document_token") or tokens.get("doc") or "").strip()
        if tokens.get("doc") and doc_token and doc_token != str(tokens.get("doc")):
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_MISMATCH",
                "请求声明的在线文档 token 与 testbed_config 的 doc.token 不一致；只允许同一已证明新副本，零写入",
                blocked=True, extra={"binding_field": "document_token"})
        before = str(req.get("template_hash_before") or od_req.get("template_hash_before")
                     or (cfg or {}).get("template_hash_before") or "").strip()
        after = str(req.get("template_hash_after") or od_req.get("template_hash_after")
                    or (cfg or {}).get("template_hash_after") or "").strip()
        proof = str(req.get("copy_proof") or od_req.get("copy_proof")
                    or (cfg or {}).get("copy_proof") or "").strip()
        if cfg is not None:
            self._assert_new_copy_target(cfg_path or self._collab_state_path("config"), cfg, tokens)
            if not proof:
                seed = json.dumps({
                    "doc": tokens.get("doc"), "support": tokens.get("support"), "scene": tokens.get("scene"),
                    "protected": sorted(_collect_protected_tokens(cfg)),
                }, ensure_ascii=False, sort_keys=True)
                proof = "new-copy-config:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
        if not doc_token:
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_REQUIRED",
                "三阶段必须绑定唯一模板新副本在线文档：请提供已证明新副本的 testbed_config（含 doc.token）或 online_document 绑定；零写入")
        if not before or before != after:
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_REQUIRED",
                "三阶段需要模板只读哈希绑定证据：请求或 config 提供 template_hash_before/template_hash_after，二者必须非空且相等；零写入")
        if not proof:
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_REQUIRED",
                "三阶段需要新副本证明 copy_proof（或带新副本标志的 testbed_config）；零写入")
        binding = {"document_token": doc_token, "template_hash_before": before,
                   "template_hash_after": after, "copy_proof": proof}
        return binding, cfg, tokens, cfg_path

    def _assert_same_copy_tokens(self, state: Mapping[str, Any] | None,
                                 binding: Mapping[str, Any], tokens: Mapping[str, Any],
                                 *, require: tuple[str, ...] = ()) -> None:
        """Enforce the single proven copy's doc/support/scene tokens across stages."""
        tokens = dict(tokens or {})
        doc_token = str(tokens.get("doc") or binding.get("document_token") or "")
        if not doc_token or doc_token != str(binding.get("document_token") or ""):
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_MISMATCH",
                "写入目标文档与阶段绑定不一致；只允许同一已证明新副本，零写入", blocked=True)
        missing = [k for k in require if not str(tokens.get(k) or "").strip()]
        if missing:
            raise self._stage_error(
                "collaboration", "STAGE_ONLINE_BINDING_REQUIRED",
                "该阶段在线写入需要同一新副本的 token：" + "、".join(f"{k}.token" for k in missing) + "；零写入",
                blocked=True, extra={"missing_tokens": missing})
        if state is not None:
            od = state.get("online_document") if isinstance(state.get("online_document"), Mapping) else {}
            for k in ("support", "scene"):
                saved = str(od.get(f"{k}_token") or "").strip()
                cur = str(tokens.get(k) or "").strip()
                if saved and cur and saved != cur:
                    raise self._stage_error(
                        "collaboration", "STAGE_ONLINE_TOKEN_MISMATCH",
                        f"阶段请求的 {k} token 与阶段1绑定的同一新副本不一致；禁止跨副本写入，零写入",
                        blocked=True, extra={"mismatched_token": k})

    # ------------------------------------------------------------------
    # staged online partial apply (stage1 four parts / stage2 non-support)
    # ------------------------------------------------------------------
    @staticmethod
    def _stage_adapter_writable(adapter: Any) -> bool:
        if adapter is None or is_read_only_adapter(adapter):
            return False
        need = (
            "get_doc_meta", "list_doc_blocks", "patch_block_text",
            "insert_table_row", "delete_table_rows",
            "create_root_image_block", "replace_doc_image", "delete_root_children",
            "download_media", "get_sheets", "get_values", "batch_update_values",
            "merge_cells", "unmerge_cells",
        )
        if any(not callable(getattr(adapter, n, None)) for n in need):
            return False
        return getattr(adapter, "client", None) is not None

    @staticmethod
    def _stage_work_dir(workflow_id: str) -> str:
        raw = str(workflow_id or "flow")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")[:48] or "flow"
        return safe + "-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]

    def _build_stage1_model(self, canonical: Mapping[str, Any], workflow_id: str,
                            req: Mapping[str, Any]) -> Any:
        bd = canonical.get("business_definition") if isinstance(canonical.get("business_definition"), Mapping) else {}
        definition_text = next((str(bd.get(k) or "").strip() for k in
                                ("definition", "purpose", "essence", "management_purpose",
                                 "value_proposition", "name") if str(bd.get(k) or "").strip()), "")
        activities: list[dict[str, Any]] = []
        for idx, raw in enumerate(canonical.get("activity_descriptions") or []):
            if not isinstance(raw, Mapping):
                continue
            item = copy.deepcopy(dict(raw))
            if not item.get("id"):
                item["id"] = f"activity-{item.get('code') or idx}"
            item.setdefault("seq", idx + 1)
            item["inputs"] = [str(x) for x in (item.get("inputs") or [])]
            item["outputs"] = [str(x) for x in (item.get("outputs") or [])]
            item["scenario_refs"] = [str(x) for x in (item.get("scenario_refs") or [])]
            activities.append(item)
        roles, role_ids = self._provisional_roles(activities)
        for item in activities:
            toks = self._role_tokens(item.get("role_text"))
            item["role_text"] = "/".join(toks)
            item["role_refs"] = [role_ids[t] for t in toks]
        scene_columns = copy.deepcopy(list(canonical.get("scene_columns") or []))
        by_code = {str(a.get("code")): a for a in activities}
        by_id = {str(a.get("id")): a for a in activities}
        for sc in scene_columns:
            if not isinstance(sc, dict):
                continue
            act = by_code.get(str(sc.get("code") or sc.get("activity_code") or "")) or by_id.get(str(sc.get("activity_ref") or ""))
            if act is not None:
                sc["role_text"] = str(act.get("role_text") or "")
        process_code = str(req.get("process_code") or workflow_id or "FLOW")
        explicit = _activity_flow_graph_from_flowchart(
            process_code, activities, canonical.get("flowchart"), roles=roles)
        derived = explicit if explicit is not None else _derive_activity_flow_graph(process_code, activities)
        nodes = copy.deepcopy(derived.get("nodes") or [])
        edges = copy.deepcopy(derived.get("edges") or [])
        extras, upstream_downstream = _collect_stage_extras(canonical)
        raw_process = canonical.get("process") if isinstance(canonical.get("process"), Mapping) else {}
        process_extras = copy.deepcopy(extras)
        data = {
            "schema_version": "flow-expert.flow-model/1.0",
            "process": {
                "code": process_code,
                "name": str(bd.get("name") or workflow_id or ""),
                "definition": definition_text,
                "scope": str(bd.get("scope") or ""),
                "status": "draft",
                "upstream_downstream": copy.deepcopy(upstream_downstream),
                "extras": process_extras,
            },
            "roles": roles,
            "activities": activities,
            "scenes": copy.deepcopy(list(canonical.get("scenario_list") or [])),
            "scene_columns": scene_columns,
            "kcps": [], "ppis": [], "metrics": [], "l6_tasks": [], "bi_items": [],
            "business_rules": [], "flow_nodes": nodes, "flow_edges": edges,
            "assumptions_pending_confirmation": copy.deepcopy(
                list(canonical.get("assumptions_pending_confirmation") or [])),
            "scenario_elements": [], "extras": copy.deepcopy(extras),
            "meta": {"captured_sections": ["activities"], "flow_source": derived.get("derivation", "")},
        }
        model = FlowModel.from_dict(data)
        _normalize_model_activity_codes(model)
        return model, definition_text

    @staticmethod
    def _role_tokens(value: Any) -> list[str]:
        out: list[str] = []
        for tok in re.split(r"[、,，/;；]+", str(value or "")):
            tok = tok.strip()
            if tok and tok not in out:
                out.append(tok)
        return out

    @classmethod
    def _provisional_roles(cls, activities: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """INC-0633 single pure derivation shared by L5/scene/diagram."""
        names: list[str] = []
        for a in activities:
            for tok in cls._role_tokens(a.get("role_text")):
                if tok not in names:
                    names.append(tok)
        roles = [{"id": f"stage1-role-{i + 1}", "code": f"R{i + 1}", "name": nm}
                 for i, nm in enumerate(names)]
        return roles, {nm: r["id"] for r, nm in zip(roles, names)}

    @staticmethod
    def _copy_url(kind: str, token: str, cfg: Mapping[str, Any] | None) -> str:
        from .doc_render import platform_url
        entry = (cfg or {}).get(kind) if isinstance(cfg, Mapping) else None
        url = str((entry or {}).get("url") or "").strip() if isinstance(entry, Mapping) else ""
        if url and token and token in url:
            return url
        # never accept a configured URL that points at another token (old template)
        platform = platform_url(kind, token, url if (url and token and token in url) else None)
        if platform:
            return platform if (not token or token in platform) else ""
        doc_entry = (cfg or {}).get("doc") if isinstance(cfg, Mapping) else None
        doc_url = str((doc_entry or {}).get("url") or "").strip() if isinstance(doc_entry, Mapping) else ""
        if doc_url and "://" in doc_url and token:
            origin = doc_url.split("://", 1)[0] + "://" + doc_url.split("://", 1)[1].split("/", 1)[0]
            built = f"{origin}/{'docx' if kind == 'doc' else 'sheets'}/{token}"
            return built if token in built else ""
        return ""

    @staticmethod
    def _stage1_diagram_input(model: Any, canonical: Mapping[str, Any], *,
                              role_fallback_label: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        data = model.to_dict()
        acts = [a for a in (data.get("activities") or []) if isinstance(a, Mapping)]
        prov, _ = EntryService._provisional_roles(acts)
        names: list[str] = [str(r["name"]) for r in prov]
        for raw in canonical.get("roles") or []:
            if isinstance(raw, Mapping) and str(raw.get("name") or "").strip():
                nm = str(raw["name"]).strip()
                if nm not in names:
                    names.append(nm)
        fallback = False
        fallback_label = resolve_stage1_role_fallback_label(role_fallback_label)
        if not names:
            names = [fallback_label]
            fallback = True
        roles = [{"id": f"stage1-role-{i + 1}", "code": f"R{i + 1}", "name": nm}
                 for i, nm in enumerate(names)]
        role_id = {nm: r["id"] for r, nm in zip(roles, names)}
        for a in acts:
            toks = EntryService._role_tokens(a.get("role_text"))
            primary = toks[0] if toks else names[0]
            if primary not in role_id:
                primary = names[0]
            a["role_text"] = primary
            a["role_refs"] = [role_id[primary]]
        data["roles"] = roles
        return data, {"role_fallback": fallback, "role_fallback_label": fallback_label if fallback else None,
                      "roles": names}

    def _run_stage_diagram(self, diagram_input: Mapping[str, Any], outdir: Path) -> dict[str, Any]:
        try:
            from .diagram_presentation import render_original_once
            if self.diagram_renderer is not None:
                render_once = self.diagram_renderer
            else:
                from .diagram_service import render_source_flow_diagram
                render_once = render_source_flow_diagram
            res = render_original_once(render_once, dict(diagram_input), outdir)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "ready_for_embed": False, "reason": "DIAGRAM_RENDER_FAILED",
                    "error": f"{type(exc).__name__}: {str(exc)[:260]}"}
        if not isinstance(res, Mapping):
            return {"ok": False, "ready_for_embed": False, "reason": "DIAGRAM_RESULT_INVALID"}
        png_path = str(res.get("png_path") or "")
        # Hash the artifact ourselves.  A renderer-declared digest is only a
        # claim: an injected renderer or a file replaced after rendering must
        # never be accepted as the diagram that was actually reviewed.
        actual_sha: str | None = None
        if png_path and Path(png_path).is_file():
            try:
                actual_sha = hashlib.sha256(Path(png_path).read_bytes()).hexdigest()
            except OSError:
                actual_sha = None
        declared_sha = res.get("png_sha256")
        hash_declared = isinstance(declared_sha, str) and bool(declared_sha.strip())
        hash_ok = bool(hash_declared and actual_sha and declared_sha.strip().lower() == actual_sha)
        # Flowchart is a core deliverable: a renderer must return a real PNG
        # that passed the complete current rule set and is ready for embedding.
        # A generic ok=true or a partial audit is never sufficient.
        presentation = res.get("presentation") if isinstance(res.get("presentation"), Mapping) else {}
        # A renderer's generic ok/ready flag is not proof of a complete
        # original artifact.  The entry gate requires explicit full-rule, PNG,
        # artifact-integrity and byte-hash verdicts, and preserves diagnostics
        # instead of reducing every refusal to one opaque reason.  Projected
        # font size at online document width is advisory and never gates entry.
        ready = bool(
            res.get("ready_for_embed") is True
            and res.get("real_full_pass") is True
            and res.get("full_rules_pass") is True
            and res.get("png_ok") is True
            and res.get("presentation_ok") is True
            and presentation.get("ok") is True
            and isinstance(res.get("png_path"), str) and res.get("png_path")
            and Path(str(res.get("png_path"))).is_file()
            and hash_ok
        )
        failures: list[str] = []
        for key in ("ready_for_embed", "real_full_pass", "full_rules_pass", "png_ok",
                    "presentation_ok", "png_path", "presentation"):
            value = res.get(key)
            if key == "presentation":
                if not isinstance(value, Mapping):
                    failures.append("presentation")
                elif value.get("ok") is not True:
                    failures.append("presentation.ok")
            elif value is not True and not (key == "png_path" and isinstance(value, str) and value):
                failures.append(key)
        if png_path and not Path(png_path).is_file():
            failures.append("png_missing_on_disk")
        if not hash_declared:
            failures.append("png_sha256")
        elif actual_sha and declared_sha.strip().lower() != actual_sha:
            failures.append("png_sha256_mismatch")
        diagnostics = {
            "presentation_ok": res.get("presentation_ok"),
            "presentation": res.get("presentation"),
            "readiness_failures": res.get("readiness_failures"),
            "remediation": (presentation.get("remediation") if isinstance(presentation, Mapping) else None),
            "failures": failures,
            "png_sha256": actual_sha,
            "declared_png_sha256": declared_sha if hash_declared else None,
            "auto_policy": res.get("auto_policy"),
        }
        if not ready or not png_path or not Path(png_path).is_file():
            if not diagnostics["failures"]:
                diagnostics["failures"] = ["DIAGRAM_READINESS_UNSPECIFIED"]
            return {
                "ok": False, "ready_for_embed": ready, "reason": "DIAGRAM_NOT_READY",
                "png_path": png_path, "png_sha256": actual_sha,
                "engine_version": res.get("engine_version"),
                "audit": {k: res.get(k) for k in ("real_pass53", "real_full_pass",
                                                  "full_rules_pass", "flowaudit")},
                "diagnostics": diagnostics, **diagnostics,
            }
        return {
            "ok": True, "ready_for_embed": True, "png_path": png_path,
            "png_sha256": actual_sha,
            "engine_version": res.get("engine_version"),
            "audit": {k: res.get(k) for k in ("real_pass53", "real_full_pass",
                                              "full_rules_pass", "flowaudit")},
            "diagnostics": diagnostics, **diagnostics,
        }

    @staticmethod
    def _doc_rows_by_kind(readback: Mapping[str, Any], skip: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for kind in ("kcp", "roles", "l5", "kpi"):
            if kind == skip:
                continue
            try:
                tab = doc_writer.find_doc_table(readback, kind)
                out[kind] = [[str(x) for x in row] for row in (tab.get("rows") or [])]
            except Exception as exc:  # noqa: BLE001
                out[kind] = {"error": str(exc)[:200]}
        return out

    @staticmethod
    def _snapshot_diagram_slot(adapter: Any, doc_token: str) -> dict[str, Any]:
        from . import document_assets as _da
        try:
            blocks = adapter.list_doc_blocks(doc_token) or []
            children = _da.root_children(blocks, doc_token)
            chapter = _da.chapter_slot(children, "3.2")
            images: list[dict[str, Any]] = []
            for im in chapter.get("images") or []:
                tok = str(im.get("image_token") or "")
                blob = None
                if tok:
                    try:
                        blob = adapter.download_media(tok)
                    except Exception:  # noqa: BLE001
                        blob = None
                images.append({"block_id": im.get("block_id"), "token": tok, "blob": blob})
            return {
                "found": bool(chapter.get("found")),
                "block_ids": [c["block_id"] for c in chapter.get("slot_blocks") or []],
                "images": images,
            }
        except Exception as exc:  # noqa: BLE001
            return {"found": False, "block_ids": [], "images": [], "error": str(exc)[:200]}

    def _rollback_diagram_slot(self, adapter: Any, doc_token: str, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        actions: list[dict[str, Any]] = []
        writes = 0
        try:
            from . import document_assets as _da
            old_ids = set(snapshot.get("block_ids") or [])
            old_images = {str(i.get("block_id")): i for i in (snapshot.get("images") or [])}
            blocks = adapter.list_doc_blocks(doc_token) or []
            children = _da.root_children(blocks, doc_token)
            chapter = _da.chapter_slot(children, "3.2")
            for im in chapter.get("images") or []:
                bid = str(im.get("block_id") or "")
                idx = int(im.get("index") or 0)
                if bid not in old_ids:
                    adapter.delete_root_children(doc_token, idx, idx + 1)
                    writes += 1
                    actions.append({"op": "delete_new_image_block", "block_id": bid})
                elif bid in old_images and old_images[bid].get("blob") is not None:
                    old_tok = str(old_images[bid].get("token") or "")
                    if str(im.get("image_token") or "") != old_tok:
                        adapter.replace_doc_image(doc_token, bid, "restore.png", old_images[bid]["blob"])
                        writes += 1
                        actions.append({"op": "restore_old_image", "block_id": bid})
            return {"ok": True, "write_calls": writes, "actions": actions}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "write_calls": writes, "actions": actions,
                    "error": f"{type(exc).__name__}: {str(exc)[:260]}"}

    @staticmethod
    def _merge_range_a1(m: Any) -> str:
        r1, c1, r2, c2 = [int(x) for x in m[:4]]
        from .schema_guard import col_letter
        return f"{col_letter(c1 + 1)}{r1 + 1}:{col_letter(c2 + 1)}{r2 + 1}"

    def _support_snapshot(self, adapter: Any, support_token: str,
                          titles: Iterable[str]) -> list[dict[str, Any]]:
        from .schema_guard import col_letter, normalize_merges
        sheets = adapter.get_sheets(support_token) or []
        by_title = {str(s.get("title") or ""): s for s in sheets}
        out: list[dict[str, Any]] = []
        for title in titles:
            info = by_title.get(str(title))
            if not info:
                continue
            sid = str(info.get("sheet_id") or "")
            gp = info.get("grid_properties") or {}
            cols = int(gp.get("column_count") or 0)
            rows = int(gp.get("row_count") or 0)
            if not sid or cols < 1 or rows < 1:
                continue
            raw = adapter.get_values(support_token, sid, f"A1:{col_letter(cols)}{rows}") or []
            matrix = []
            for r in raw:
                row = [str(x) if x is not None else "" for x in (r or [])]
                matrix.append((row + [""] * cols)[:cols])
            while len(matrix) < rows:
                matrix.append([""] * cols)
            try:
                fn = getattr(adapter, "get_sheet_merges", None)
                merges = normalize_merges(fn(support_token, sid) if callable(fn) else info.get("merges") or [])
            except Exception:  # noqa: BLE001
                merges = normalize_merges(info.get("merges") or [])
            out.append({"title": title, "sheet_id": sid, "cols": cols, "rows": rows,
                        "values": matrix, "merges": merges})
        return out

    def _restore_support_snapshot(self, adapter: Any, support_token: str,
                                  snapshots: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        from .schema_guard import col_letter, normalize_merges
        actions: list[dict[str, Any]] = []
        writes = 0
        ok = True
        for snap in snapshots:
            sid = str(snap.get("sheet_id") or "")
            cols, rows = int(snap.get("cols") or 0), int(snap.get("rows") or 0)
            try:
                fn = getattr(adapter, "get_sheet_merges", None)
                cur_merges = normalize_merges(fn(support_token, sid) if callable(fn) else [])
                for m in cur_merges:
                    if m not in list(snap.get("merges") or []):
                        adapter.unmerge_cells(support_token, f"{sid}!{self._merge_range_a1(m)}")
                        writes += 1
                        actions.append({"op": "unmerge", "sheet": snap.get("title"), "range": self._merge_range_a1(m)})
                adapter.batch_update_values(
                    support_token,
                    [(f"{sid}!A1:{col_letter(cols)}{rows}", copy.deepcopy(snap.get("values") or []))])
                writes += 1
                actions.append({"op": "restore_values", "sheet": snap.get("title")})
                fn2 = getattr(adapter, "get_sheet_merges", None)
                now_merges = normalize_merges(fn2(support_token, sid) if callable(fn2) else [])
                for m in list(snap.get("merges") or []):
                    if m not in now_merges:
                        adapter.merge_cells(support_token, f"{sid}!{self._merge_range_a1(m)}")
                        writes += 1
                        actions.append({"op": "merge", "sheet": snap.get("title"), "range": self._merge_range_a1(m)})
                raw = adapter.get_values(support_token, sid, f"A1:{col_letter(cols)}{rows}") or []
                got = []
                for r in raw:
                    row = [str(x) if x is not None else "" for x in (r or [])]
                    got.append((row + [""] * cols)[:cols])
                while len(got) < rows:
                    got.append([""] * cols)
                fn3 = getattr(adapter, "get_sheet_merges", None)
                fin_merges = normalize_merges(fn3(support_token, sid) if callable(fn3) else [])
                same_vals = got[:rows] == [list(r) for r in (snap.get("values") or [])]
                same_merges = fin_merges == list(snap.get("merges") or [])
                if not (same_vals and same_merges):
                    ok = False
                    actions.append({"op": "verify_restore", "sheet": snap.get("title"),
                                    "same_values": same_vals, "same_merges": same_merges})
            except Exception as exc:  # noqa: BLE001
                ok = False
                actions.append({"op": "restore_failed", "sheet": snap.get("title"),
                                "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
        return {"ok": ok, "write_calls": writes, "actions": actions}

    def _rollback_definition_writes(self, adapter: Any, doc_token: str,
                                    actions: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        from . import doc_render as _dr
        writes = 0
        ok = True
        done: list[dict[str, Any]] = []
        for act in reversed(list(actions or [])):
            bid = str(act.get("block_id") or "")
            before = str(act.get("before_text") or "")
            try:
                if bid:
                    adapter.patch_block_text(doc_token, bid, before)
                    writes += 1
                    done.append({"block_id": bid, "restored": before[:80]})
            except Exception as exc:  # noqa: BLE001
                ok = False
                done.append({"block_id": bid, "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        return {"ok": ok, "write_calls": writes, "actions": done}

    @staticmethod
    def _restore_doc_table_rows(adapter: Any, doc_token: str, schema: Mapping[str, Any],
                                kind: str, original_rows: list[list[str]]) -> dict[str, Any]:
        """Restore original cell texts after a row-count rollback reintroduced rows."""
        try:
            cur = read_doc_document(adapter, doc_token)
            tab = doc_writer.find_doc_table(cur, kind)
            cols = int(tab.get("col_size") or 0)
            cells: list[dict[str, Any]] = []
            for r_idx, row in enumerate(original_rows):
                for c_idx in range(cols):
                    old = str(row[c_idx]) if c_idx < len(row) else ""
                    cells.append({
                        "table": kind, "table_block_id": tab.get("block_id"),
                        "row": r_idx + 1, "col": c_idx + 1, "header": "",
                        "old_text": old,
                    })
            res = doc_writer.restore_from_backup(
                adapter, doc_token, {"cells": cells}, expected_schema=schema)
            return {"ok": bool(res.get("ok")), "status": res.get("status"),
                    "write_calls": len(res.get("write_calls") or []),
                    "remaining_mismatches": len(res.get("remaining_mismatches") or [])}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "restore_rows_failed",
                    "error": f"{type(exc).__name__}: {str(exc)[:220]}"}

    def _apply_stage1_online(self, req: Mapping[str, Any], canonical: Mapping[str, Any],
                             binding: Mapping[str, Any], workflow_id: str,
                             cfg: Mapping[str, Any] | None, tokens: Mapping[str, Any],
                             cfg_path: Path | None, existing: Mapping[str, Any] | None,
                             job_id: str) -> dict[str, Any]:
        tokens = dict(tokens or {})
        self._assert_same_copy_tokens(existing, binding, tokens, require=("doc", "support", "scene"))
        adapter = self._make_adapter(req)
        if not self._stage_adapter_writable(adapter):
            raise self._stage_error(
                "collaboration", "STAGE_PARTIAL_APPLY_NOT_SUPPORTED",
                "阶段1在线apply需要可写的新副本适配器；当前 adapter 只读或缺少 doc/sheet/image 写入能力；零写入",
                blocked=True, extra={"collaboration_stage": "stage1", "stage_writes": 0})
        from . import doc_render as _dr
        from . import scene_writer as _sw
        from . import document_assets as _da
        from . import stage_audit as _sa
        from .schema_guard import col_letter
        doc = str(tokens["doc"])
        scene = str(tokens["scene"])
        support = str(tokens.get("support") or "")
        protected = _collect_protected_tokens(cfg or {})
        if not support:
            raise self._stage_error(
                "collaboration", "STAGE1_SUPPORT_TOKEN_REQUIRED",
                "阶段1需要新副本空白支撑工作簿token用于格式化挂载（不得挂载旧模板链接）；零写入",
                extra={"collaboration_stage": "stage1", "write_calls": 0,
                       "online_writes": 0, "applied": False, "delivered": False,
                       "stage_state_saved": False})
        if doc in protected or (scene and scene in protected) or (support and support in protected):
            raise self._stage_error("collaboration", "WRITE_TARGET_PROTECTED",
                                    "拒绝写入：目标 token 出现在模板/来源原件引用中；零写入", blocked=True)
        try:
            model, definition_text = self._build_stage1_model(canonical, workflow_id, req)
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error("collaboration", "STAGE1_MODEL_INVALID",
                                    f"阶段1四部分无法投影为局部模型（{type(exc).__name__}）；零写入") from None
        self._validate_formal_deliverable_names(cfg, getattr(getattr(model, "process", None), "name", ""))
        bd = canonical.get("business_definition") if isinstance(canonical.get("business_definition"), Mapping) else {}
        scope_text = str(bd.get("scope") or "").strip()
        if not definition_text:
            raise self._stage_error("collaboration", "DEFINITION_REQUIRED",
                                    "阶段1业务定义正文为空；拒绝写入模板占位；零写入", extra={"collaboration_stage": "stage1"})
        work_dir = self.state_dir / "collaboration" / "apply" / self._stage_work_dir(workflow_id) / f"{job_id}-stage1"
        work_dir.mkdir(parents=True, exist_ok=True)
        diagram_input, diagram_roles = self._stage1_diagram_input(
            model, canonical, role_fallback_label=req.get("role_fallback_label"))
        diagram = self._run_stage_diagram(diagram_input, work_dir / "diagram")
        if not diagram.get("ok"):
            err = self._stage_error(
                "collaboration", str(diagram.get("reason") or "STAGE1_DIAGRAM_NOT_READY"),
                "阶段1真实流程图未生成/未通过审图，禁止跳过流程图写入；本次零在线写入",
                extra={"collaboration_stage": "stage1", "diagram": diagram,
                       "diagram_roles": diagram_roles, "write_calls": 0, "online_writes": 0,
                       "applied": False, "delivered": False, "stage_state_saved": False})
            raise err
        expected_schema = self._resolve_template_schema(req, cfg_path, cfg)
        if expected_schema is None:
            expected_schema = doc_writer.capture_doc_schema(adapter, doc)
        policy = _policy_from_schema(expected_schema)
        initial_readback = read_doc_document(adapter, doc)
        # ---- preflight (zero writes) ----
        def_plan = _dr.write_definition_scope(
            adapter, doc, definition=definition_text, scope=scope_text or None,
            allow_write=False, protected_tokens=protected)
        if not def_plan.get("ok"):
            raise self._stage_error(
                "collaboration", "STAGE1_DEFINITION_PLAN_FAILED",
                "阶段1业务定义章节未定位/规划失败；本次零在线写入",
                extra={"collaboration_stage": "stage1", "definition_plan": def_plan,
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        stage1_l5_fields = ("code", "name", "description", "role_text", "inputs", "outputs")
        provisional = build_doc_table_plan(
            model, schema=expected_schema, actual_doc_readback=initial_readback,
            targets=("l5",), selected_fields={"l5": stage1_l5_fields})
        blocking = [it for it in (provisional.needs_review or [])
                    if it.get("code") != "data_row_count_mismatch"]
        if blocking or not any(t.get("found") for t in (provisional.tables or [])):
            raise self._stage_error(
                "collaboration", "DOC_PLAN_NEEDS_REVIEW",
                "阶段1 L5活动说明表写计划未通过（表结构/列头/SchemaGuard）；本次零在线写入",
                extra={"collaboration_stage": "stage1", "doc_plan": provisional.to_dict(),
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        try:
            scene_before = _sw.read_scene_layout(adapter, scene)
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error(
                "collaboration", "STAGE1_SCENE_READ_FAILED",
                f"阶段1读取场景清单失败（{type(exc).__name__}）；本次零在线写入",
                extra={"collaboration_stage": "stage1", "write_calls": 0,
                       "online_writes": 0, "applied": False, "delivered": False,
                       "stage_state_saved": False}) from None
        scene_plan = _sw.build_scene_plan(
            model, scene_layout=scene_before, preserve_role_row=False)
        if not scene_plan.ok:
            raise self._stage_error(
                "collaboration", "SCENE_PLAN_NEEDS_REVIEW",
                "阶段1场景清单写计划未通过（表头/场景/活动关系）；本次零在线写入",
                extra={"collaboration_stage": "stage1",
                       "scene_plan": scene_plan.to_dict(),
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        # ---- INC-0633 stage1 template cleanliness preflight (zero writes) ----
        flow_title = str(getattr(getattr(model, "process", None), "name", "") or "")
        scene_url = self._copy_url("scene", scene, cfg)
        support_url = self._copy_url("support", support, cfg)
        pre_issues: dict[str, Any] = {}
        try:
            pre_xml = str((_dr._doc_ai_fetch(adapter, doc) or {}).get("content") or "")
            pre_blocks = adapter.list_doc_blocks(doc) or []
            doc_blank = _sa.audit_blank_document(pre_xml, pre_blocks)
            if not doc_blank.get("ok"):
                pre_issues["document"] = doc_blank.get("issues")
            scene_blank = _sa.audit_blank_scene(scene_before.get("values") or [])
            if not scene_blank.get("ok"):
                pre_issues["scene"] = scene_blank.get("issues")
            sup_vals: dict[str, Any] = {}
            from .support_format import col_letter as _sf_col
            for sh in (adapter.get_sheets(support) or []):
                title = str(sh.get("title") or "")
                sid = str(sh.get("sheet_id") or "")
                gp = sh.get("grid_properties") or {}
                cols = int(gp.get("column_count") or 1)
                rows_n = int(gp.get("row_count") or 1)
                try:
                    sup_vals[title] = adapter.get_values(
                        support, sid, f"A1:{_sf_col(cols)}{rows_n}") or []
                except Exception:
                    sup_vals[title] = []
            sup_blank = _sa.audit_blank_support(sup_vals)
            if not sup_blank.get("ok"):
                pre_issues["support"] = sup_blank.get("issues")
        except Exception as exc:  # noqa: BLE001
            pre_issues["preflight_error"] = [f"{type(exc).__name__}: {str(exc)[:180]}"]
        if pre_issues:
            raise self._stage_error(
                "collaboration", "TEMPLATE_RESIDUE_OR_NOT_BLANK",
                "阶段1目标副本不是空白结构模板（禁止携带旧流程/模板旧内容）；请使用空白模板新副本；本次零在线写入",
                extra={"collaboration_stage": "stage1", "stage1_template_preflight": pre_issues,
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        # ---- make the user an editor before any content can be generated ----
        user_edit_access = self._ensure_staged_user_edit_access(
            req, adapter, cfg, {"doc": ("docx", doc), "support": ("sheet", support),
                                "scene": ("sheet", scene)})
        if not user_edit_access.get("ok"):
            raise self._stage_error(
                "collaboration", "STAGE1_USER_EDIT_ACCESS_UNCONFIRMED",
                "阶段1无法确认已验证用户对新副本具备可编辑权限；已停止，不写入任何流程内容",
                blocked=True,
                extra={"collaboration_stage": "stage1", "user_edit_access": user_edit_access,
                       "write_calls": int(user_edit_access.get("write_calls") or 0),
                       "online_writes": int(user_edit_access.get("write_calls") or 0),
                       "stage_writes": int(user_edit_access.get("write_calls") or 0),
                       "permission_write_calls": int(user_edit_access.get("write_calls") or 0),
                       "content_write_calls": 0, "applied": False, "delivered": False,
                       "stage_state_saved": False})
        # ---- apply with best-effort cross-component rollback ----
        forward_writes = int(user_edit_access.get("write_calls") or 0)
        row_align: dict[str, Any] | None = None
        row_align_original = 0
        row_align_original_rows: list[list[str]] = []
        defres: dict[str, Any] | None = None
        doc_wr: Any = None
        doc_plan: Any = None
        doc_state: dict[str, Any] = {}
        scene_res: dict[str, Any] | None = None
        scene_attempted = False
        diagram_before = self._snapshot_diagram_slot(adapter, doc)
        diagram_embed: dict[str, Any] | None = None
        diagram_attempted = False
        links_attempted = False
        links_before: list[dict[str, Any]] = []
        for _b in (pre_blocks if isinstance(locals().get("pre_blocks"), list) else []):
            if int(_b.get("block_type") or 0) == 12:
                _el = (_b.get("bullet") or {}).get("elements") or []
                links_before.append({"block_id": str(_b.get("block_id") or ""),
                                     "elements": copy.deepcopy(_el)})
        failure_info: dict[str, Any] = {}

        def rollback() -> dict[str, Any]:
            rb_actions: list[dict[str, Any]] = []
            rb_writes = 0
            rb_ok = True
            if diagram_attempted:
                r = self._rollback_diagram_slot(adapter, doc, diagram_before)
                rb_actions.append({"component": "diagram", **r})
                rb_writes += int(r.get("write_calls") or 0)
                rb_ok = rb_ok and bool(r.get("ok"))
            if links_attempted:
                _lw = 0
                _lok = True
                for _item in links_before:
                    try:
                        if hasattr(adapter, "_patch_block"):
                            adapter._patch_block(doc, _item["block_id"],
                                                 {"update_text_elements": {"elements": copy.deepcopy(_item["elements"])}},
                                                 "restore delivery reference link")
                            _lw += 1
                    except Exception:  # noqa: BLE001
                        _lok = False
                rb_actions.append({"component": "links", "ok": _lok, "write_calls": _lw})
                rb_writes += _lw
                rb_ok = rb_ok and _lok
            if defres and defres.get("actions"):
                r = self._rollback_definition_writes(adapter, doc, defres.get("actions") or [])
                rb_actions.append({"component": "definition", **r})
                rb_writes += int(r.get("write_calls") or 0)
                rb_ok = rb_ok and bool(r.get("ok"))
            if doc_wr is not None and getattr(doc_wr, "backup", None):
                try:
                    res = doc_writer.restore_from_backup(
                        adapter, doc, doc_wr.backup, expected_schema=expected_schema)
                    wc = len(res.get("write_calls") or [])
                    rb_actions.append({"component": "doc_tables", "ok": bool(res.get("ok")),
                                       "status": res.get("status"), "write_calls": wc,
                                       "remaining_mismatches": len(res.get("remaining_mismatches") or [])})
                    rb_writes += wc
                    rb_ok = rb_ok and bool(res.get("ok"))
                except Exception as exc:  # noqa: BLE001
                    rb_ok = False
                    rb_actions.append({"component": "doc_tables", "ok": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:220]}"})
            if row_align and (row_align.get("changed") or row_align.get("operations")):
                try:
                    rb_align = doc_writer.ensure_doc_table_rows(
                        adapter, doc, read_doc_document(adapter, doc), "l5", row_align_original)
                    rb_writes += int(rb_align.get("write_calls") or 0)
                    rb_actions.append({"component": "doc_row_align", **rb_align})
                    rb_ok = rb_ok and bool(rb_align.get("ok"))
                    if rb_align.get("ok") and row_align_original_rows:
                        rb_rows = self._restore_doc_table_rows(
                            adapter, doc, expected_schema, "l5", row_align_original_rows)
                        rb_writes += int(rb_rows.get("write_calls") or 0)
                        rb_actions.append({"component": "doc_row_values", **rb_rows})
                        rb_ok = rb_ok and bool(rb_rows.get("ok"))
                except Exception as exc:  # noqa: BLE001
                    rb_ok = False
                    rb_actions.append({"component": "doc_row_align", "ok": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:220]}"})
            if scene_attempted:
                try:
                    r = _sw.restore_scene_layout(adapter, scene, scene_before)
                    rb_actions.append({"component": "scene", **r})
                    rb_writes += int(r.get("write_calls") or 0)
                    rb_ok = rb_ok and bool(r.get("ok"))
                except Exception as exc:  # noqa: BLE001
                    rb_ok = False
                    rb_actions.append({"component": "scene", "ok": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:220]}"})
            return {"ok": bool(rb_ok), "write_calls": rb_writes, "actions": rb_actions}

        def fail(code: str, hint: str, **detail: Any) -> None:
            rb = rollback()
            total = forward_writes + int(rb.get("write_calls") or 0)
            summary = {
                "ok": False, "status": "failed_rolled_back" if rb.get("ok") else "failed_rollback_incomplete",
                "failure": {"code": code, "hint": hint, **detail},
                "write_calls": total, "forward_write_calls": forward_writes,
                "rollback_write_calls": int(rb.get("write_calls") or 0),
                "online_writes": total, "applied": False, "delivered": False,
                "stage_state_saved": False, "rollback": rb,
                "doc_token": doc, "support_token": support, "scene_token": scene,
                "user_edit_access": user_edit_access,
            }
            raise EntryError(
                "collaboration", code, hint, error_code=code,
                extra={"collaboration_stage": "stage1", "apply_result": summary,
                       "stage_state_saved": False, "applied": False, "delivered": False,
                       "write_calls": total, "online_writes": total, "rollback": rb,
                       "rolled_back": bool(rb.get("ok"))})

        try:
            # 1) row alignment for the selected L5 table only
            l5_table = doc_writer.find_doc_table(initial_readback, "l5")
            row_align_original = max(0, int(l5_table.get("row_size") or 0) - 1)
            row_align_original_rows = [[str(x) for x in r]
                                       for r in (l5_table.get("rows") or [])[1:]]
            if row_align_original != len(model.activities):
                row_align = doc_writer.ensure_doc_table_rows(
                    adapter, doc, initial_readback, "l5", len(model.activities))
                forward_writes += int(row_align.get("write_calls") or 0)
                if not row_align.get("ok"):
                    fail("DOC_ROW_ALIGN_FAILED", "阶段1 L5活动说明表行数对齐失败", row_align=row_align)
            readback = read_doc_document(adapter, doc)
            doc_plan = build_doc_table_plan(
                model, schema=expected_schema, actual_doc_readback=readback,
                targets=("l5",), selected_fields={"l5": stage1_l5_fields})
            if not doc_plan.ok or doc_plan.status != "ready":
                fail("DOC_PLAN_NEEDS_REVIEW", "阶段1 L5活动说明表写计划未通过",
                     doc_plan={"needs_review": doc_plan.needs_review, "summary": doc_plan.summary})
            baseline_after_align = readback
            # 2) definition chapter
            defres = _dr.write_definition_scope(
                adapter, doc, definition=definition_text, scope=scope_text or None,
                allow_write=True, protected_tokens=protected)
            forward_writes += int(defres.get("write_calls") or 0)
            if not defres.get("ok"):
                fail("STAGE1_DEFINITION_WRITE_FAILED",
                     "阶段1业务定义章节写入或回读失败；已尽力回滚", definition=defres)
            # 3) L5 doc table
            doc_wr = execute_doc_plan(
                adapter, doc, doc_plan, expected_schema, dry_run=False,
                backup_path=work_dir / "doc_backup.json")
            doc_stats = doc_wr.stats or {}
            doc_state = {
                "status": doc_wr.status, "ok": bool(doc_wr.ok),
                "write_calls": int(doc_stats.get("write_calls") or 0),
                "changed_cells": int(doc_stats.get("changed_cells") or 0),
                "selected_fields": list(stage1_l5_fields),
            }
            forward_writes += int(doc_stats.get("write_calls") or 0)
            if not doc_wr.ok:
                fail("STAGE1_DOC_TABLE_WRITE_FAILED",
                     "阶段1 L5活动说明表写入/回读失败；已由写后补偿恢复",
                     doc_apply={**doc_state, "issues": doc_wr.issues,
                                "compensation": (doc_wr.compensation or {}).get("verified")})
            rb_l5 = read_doc_document(adapter, doc)
            ver_l5 = verify_doc_readback(doc_plan, rb_l5)
            if not ver_l5.get("ok"):
                fail("STAGE1_DOC_READBACK_MISMATCH",
                     "阶段1 L5活动说明表独立回读不一致", verification=ver_l5)
            # untouched doc tables must be byte/text identical to before
            before_untouched = self._doc_rows_by_kind(initial_readback, skip="l5")
            after_untouched = self._doc_rows_by_kind(rb_l5, skip="l5")
            if before_untouched != after_untouched:
                fail("STAGE1_UNTOUCHED_DOC_CHANGED",
                     "阶段1写入波及了未选中的文档表（KCP/角色/KPI）；已回滚",
                     before=before_untouched, after=after_untouched)
            # 4) scene sheet: current headers + responsibility roles (no old row)
            scene_attempted = True
            scene_res = _sw.execute_scene_plan(adapter, scene, scene_plan, dry_run=False,
                                               column_policy="clear", row_policy="clear")
            sc_writes = int(scene_res.get("write_calls") or 0)
            forward_writes += sc_writes
            if not (scene_res.get("ok") and scene_res.get("status") in ("applied", "no_op")):
                fail("STAGE1_SCENE_WRITE_FAILED",
                     "阶段1场景清单写入或回读失败；场景写已自带补偿",
                     scene_apply={"status": scene_res.get("status"), "ok": scene_res.get("ok"),
                                  "write_calls": sc_writes, "issues": scene_res.get("issues"),
                                  "error": scene_res.get("error"),
                                  "rollback": scene_res.get("rollback")})
            # 4b) rebind 3.1/7.1 links to THIS new copy (never template links)
            links_attempted = True
            link_res = _dr.patch_reference_links(
                adapter, doc, flow_title=flow_title, scene_url=scene_url,
                support_url=support_url, allow_write=True,
                protected_tokens=protected)
            link_writes = int(link_res.get("write_calls") or 0)
            forward_writes += link_writes
            if not link_res.get("ok"):
                fail("STAGE1_LINK_SYNC_FAILED",
                     "阶段1文档3.1/7.1与当前新副本场景/支撑链接同步失败；已回滚",
                     link_sync={"ok": link_res.get("ok"), "readback": link_res.get("readback"),
                                "targets": link_res.get("targets")})
            # 5) real flowchart embed into the SAME online document
            diagram_attempted = True
            try:
                diagram_embed = _da.embed_image_file(
                    adapter, doc, diagram["png_path"],
                    flow_title=str(getattr(getattr(model, "process", None), "name", "") or ""),
                    evidence_dir=work_dir / "diagram_embed",
                    expected_sha256=str(diagram.get("png_sha256") or ""))
            except Exception as exc:  # noqa: BLE001
                fail("STAGE1_DIAGRAM_EMBED_FAILED",
                     f"阶段1流程图嵌入失败（{type(exc).__name__}）；已尽力回滚",
                     diagram={"ready_for_embed": diagram.get("ready_for_embed"), "png_sha256": diagram.get("png_sha256")},
                     error=f"{type(exc).__name__}: {str(exc)[:220]}")
            embed_actions = list(diagram_embed.get("actions") or [])
            embed_writes = len([a for a in embed_actions if a.get("op") != "cleanup_skipped_non_contiguous"])
            forward_writes += embed_writes
            if not diagram_embed.get("ok"):
                fail("STAGE1_DIAGRAM_EMBED_VERIFY_FAILED",
                     "阶段1流程图嵌入后回读校验未通过（图/评论保持）；已尽力回滚",
                     diagram_embed=diagram_embed)
            _expected_png_sha = str(diagram.get("png_sha256") or "").strip().lower()
            _embed_png_sha = str(((diagram_embed.get("png") or {}).get("sha256")) or "").strip().lower()
            _download_png_sha = str(((diagram_embed.get("download") or {}).get("sha256")) or "").strip().lower()
            if (not _expected_png_sha or _embed_png_sha != _expected_png_sha
                    or _download_png_sha != _expected_png_sha):
                fail("STAGE1_DIAGRAM_EMBED_HASH_MISMATCH",
                     "阶段1嵌图证据与已审流程图哈希不一致；已尽力回滚",
                     expected_png_sha256=_expected_png_sha, embed_png_sha256=_embed_png_sha,
                     downloaded_png_sha256=_download_png_sha)
            # 6) final independent readback checks
            final_doc = read_doc_document(adapter, doc)
            ver_final = verify_doc_readback(doc_plan, final_doc)
            after_final_untouched = self._doc_rows_by_kind(final_doc, skip="l5")
            definition_final: dict[str, Any]
            try:
                xml_now = _dr._doc_ai_fetch(adapter, doc)
                definition_final = _dr.verify_definition_scope(
                    str(xml_now.get("content") or ""), definition=definition_text,
                    scope=scope_text or None)
            except Exception as exc:  # noqa: BLE001
                definition_final = {"ok": False, "issues": [f"verify_failed:{type(exc).__name__}"]}
            if (not ver_final.get("ok") or after_final_untouched != before_untouched
                    or not definition_final.get("ok")):
                fail("STAGE1_FINAL_READBACK_MISMATCH",
                     "阶段1最终回读校验失败（表/定义/未涉及内容保持）",
                     verification=ver_final, untouched_equal=after_final_untouched == before_untouched,
                     definition=definition_final)
            # 6b) INC-0633 single content-ownership audit (doc/scene/support/links/roles)
            audit_issues: list[str] = []
            try:
                final_blocks = adapter.list_doc_blocks(doc) or []
                final_xml = str((_dr._doc_ai_fetch(adapter, doc) or {}).get("content") or "")
                table_rows = {
                    kind: [[str(x) for x in row] for row in
                           (doc_writer.find_doc_table(final_doc, kind).get("rows") or [])]
                    for kind in ("roles", "kcp", "l5", "kpi")
                }
                fresh_l5 = build_doc_table_plan(
                    model, schema=expected_schema, actual_doc_readback=final_doc, targets=("l5",))
                activity_rows = next(
                    (t.get("rows") for t in fresh_l5.tables if t.get("key") == "l5"), None)
                if not activity_rows and not fresh_l5.ok:
                    audit_issues.append("l5_expected_rows_missing")
                doc_aud = _sa.audit_stage1_document(
                    final_xml, final_blocks, table_rows,
                    tokens={"doc": doc, "scene": scene, "support": support},
                    urls={"doc": self._copy_url("doc", doc, cfg), "scene": scene_url,
                          "support": support_url},
                    flow_title=flow_title, definition=definition_text,
                    scope=scope_text or "", activity_rows=activity_rows)
                if not doc_aud.get("ok"):
                    audit_issues.extend(f"doc:{x}" for x in (doc_aud.get("issues") or []))
                sid_now = str(scene_res.get("sheet") .get("sheet_id") if isinstance(scene_res.get("sheet"), Mapping) else scene_before.get("sheet_id") or "")
                gp_now = (scene_before.get("grid_properties") or {}) if isinstance(scene_before.get("grid_properties"), Mapping) else {}
                live_scene = _sw.read_scene_layout(adapter, scene)
                exp_scene = scene_plan.desired_matrix()
                # desired rows: row1/row2/row3/data; live readback may pad fewer cols
                sc_aud = _sa.audit_scene_matrix(live_scene.get("values") or [], exp_scene)
                if not sc_aud.get("ok"):
                    audit_issues.extend(f"scene:{x}" for x in (sc_aud.get("issues") or []))
                sup_now: dict[str, Any] = {}
                for sh in (adapter.get_sheets(support) or []):
                    title_now = str(sh.get("title") or "")
                    sid_sup = str(sh.get("sheet_id") or "")
                    gp_sup = sh.get("grid_properties") or {}
                    cols_sup = int(gp_sup.get("column_count") or 1)
                    rows_sup = int(gp_sup.get("row_count") or 1)
                    sup_now[title_now] = adapter.get_values(
                        support, sid_sup, f"A1:{_sf_col(cols_sup)}{rows_sup}") or []
                sup_aud = _sa.audit_blank_support(sup_now)
                if not sup_aud.get("ok"):
                    audit_issues.extend(f"support:{x}" for x in (sup_aud.get("issues") or []))
                fmt_recs = scene_res.get("format_receipts") or []
                _st = [r for r in fmt_recs if r.get("op") == "set_cell_range_format"
                       or (r.get("op") == "set_cell_style" and r.get("scope") == "new_activity_columns")]
                _wd = [r for r in fmt_recs if r.get("op") == "set_column_width"]
                _rh = [r for r in fmt_recs if r.get("op") == "set_row_height"]
                _is_new_format = any(r.get("op") == "set_cell_range_format" for r in fmt_recs)
                if not _st or not _wd or (_is_new_format and not _rh):
                    audit_issues.append("scene_format_receipts_missing")
                else:
                    def _fk(o: Any, k: str) -> Any:
                        if isinstance(o, Mapping):
                            if k in o: return o[k]
                            for v in o.values():
                                r = _fk(v, k)
                                if r is not None: return r
                        return None
                    _srec = _st[-1].get("receipt") or {}
                    _wrec = _wd[-1].get("receipt") or {}
                    _srec_data = _srec.get("data") if isinstance(_srec.get("data"), Mapping) else {}
                    _style_upd = int(_srec_data.get("updated_cells_count")
                                     or _fk(_srec, "updatedCells") or 0)
                    if _srec.get("code") != 0 or _style_upd <= 0:
                        audit_issues.append("scene_format_style_receipt_invalid")
                    if any((r.get("receipt") or {}).get("code") != 0 for r in _wd):
                        audit_issues.append("scene_format_width_receipt_invalid")
                    if any((r.get("receipt") or {}).get("code") != 0 for r in _rh):
                        audit_issues.append("scene_format_row_height_receipt_invalid")
                    _fmtv = scene_res.get("format_verification") or {}
                    if _is_new_format and not _fmtv.get("ok"):
                        audit_issues.append("scene_format_readback_mismatch")
            except Exception as exc:  # noqa: BLE001
                audit_issues.append(f"stage1_audit_failed:{type(exc).__name__}:{str(exc)[:160]}")
            if audit_issues:
                fail("STAGE1_CONTENT_AUDIT_FAILED",
                     "阶段1最终全内容审计失败（模板残留/旧链接/角色/格式/支撑非空白）；已尽力回滚",
                     audit_issues=audit_issues)
            summary = {
                "schema": "flow.expert.stage-apply-result/1.0", "ok": True,
                "status": "applied", "collaboration_stage": "stage1",
                "applied": True, "delivered": False, "no_model_calls": True,
                "stage_state_saved": False,
                "doc_token": doc, "support_token": support, "scene_token": scene,
                "user_edit_access": user_edit_access,
                "write_calls": forward_writes, "online_writes": forward_writes,
                "definition": {"ok": True, "write_calls": int(defres.get("write_calls") or 0),
                               "status": defres.get("status"), "verified": definition_final.get("ok")},
                "doc_tables": {**doc_state, "verification_ok": ver_final.get("ok"),
                               "role_column_written": True},
                "scene": {"ok": True, "status": scene_res.get("status"), "write_calls": sc_writes,
                          "readback_ok": bool((scene_res.get("readback") or {}).get("ok")),
                          "role_row_written": True,
                          "format_receipts": scene_res.get("format_receipts"),
                          "format_verification": scene_res.get("format_verification")},
                "links": {"ok": True, "write_calls": link_writes,
                          "scene_url": scene_url, "support_url": support_url},
                "support_blank": {"ok": True, "verified": True, "support_token": support},
                "stage1_content_audit": {"ok": True, "issues": []},
                "diagram": {
                    "ok": True, "generator": "diagram_service.render_source_flow_diagram"
                    if self.diagram_renderer is None else "injected_diagram_renderer",
                    "ready_for_embed": True, "png_sha256": diagram.get("png_sha256"),
                    "engine_version": diagram.get("engine_version"),
                    "auto_policy": diagram.get("auto_policy"),
                    "roles": diagram_roles, "embed_ok": bool(diagram_embed.get("ok")),
                    "embed_verdict": diagram_embed.get("verdict"),
                    "actions": embed_actions,
                },
                "readbacks": {
                    "ok": True, "definition_verified": bool(definition_final.get("ok")),
                    "l5_verified": bool(ver_final.get("ok")),
                    "untouched_doc_tables_preserved": before_untouched == after_final_untouched,
                    "l5_role_column_written": True,
                    "same_doc_token": True,
                    "row_alignment": row_align,
                },
            }
            return summary
        except EntryError:
            raise
        except Exception as exc:  # noqa: BLE001
            fail("STAGE1_APPLY_EXCEPTION", f"阶段1在线写入异常（{type(exc).__name__}）；已尽力回滚",
                 error=f"{type(exc).__name__}: {str(exc)[:260]}")
            raise

    def _apply_stage2_online(self, req: Mapping[str, Any], state: Mapping[str, Any],
                             draft_refs: Mapping[str, Any], canon: Mapping[str, Any],
                             binding: Mapping[str, Any], workflow_id: str,
                             cfg: Mapping[str, Any] | None, tokens: Mapping[str, Any],
                             cfg_path: Path | None, job_id: str) -> dict[str, Any]:
        tokens = dict(tokens or {})
        self._assert_same_copy_tokens(state, binding, tokens, require=("doc", "support", "scene"))
        # 文件说明责任人 must be the real Feishu account display name and is
        # resolved before ANY online write/adapter call; zero writes on failure.
        owner_identity = self._require_owner_identity(req)
        owner_name = owner_identity["name"]
        owner_source = owner_identity["source"]
        adapter = self._make_adapter(req)
        if not self._stage_adapter_writable(adapter):
            raise self._stage_error(
                "collaboration", "STAGE_PARTIAL_APPLY_NOT_SUPPORTED",
                "阶段2在线apply需要可写的新副本适配器；当前 adapter 只读或缺少 doc/sheet/image 写入能力；零写入",
                blocked=True, extra={"collaboration_stage": "stage2", "stage_writes": 0})
        from . import doc_render as _dr
        from . import scene_writer as _sw
        from . import document_assets as _da
        from . import stage_audit as _sa
        from .schema_guard import capture_schema
        flow_title = str(getattr(getattr(model, "process", None), "name", "") or "") if "model" in locals() else ""
        doc = str(tokens["doc"])
        support = str(tokens["support"])
        scene = str(tokens["scene"])
        protected = _collect_protected_tokens(cfg or {})
        if doc in protected or support in protected or scene in protected:
            raise self._stage_error("collaboration", "WRITE_TARGET_PROTECTED",
                                    "拒绝写入：目标 token 出现在模板/来源原件引用中；零写入", blocked=True)
        draft = state.get("draft") if isinstance(state.get("draft"), Mapping) else {}
        bd = draft.get("business_definition") if isinstance(draft.get("business_definition"), Mapping) else {}
        definition_text = next((str(bd.get(k) or "").strip() for k in
                                ("definition", "purpose", "essence", "management_purpose",
                                 "value_proposition", "name") if str(bd.get(k) or "").strip()), "")
        scope_text = str(bd.get("scope") or "").strip()
        enriched_for_model = copy.deepcopy(dict(canon))
        enriched_for_model["confirmed_draft_with_refs"] = copy.deepcopy(dict(draft_refs))
        try:
            model = self._assemble_final_model(
                {"draft": draft, "enriched": enriched_for_model}, workflow_id, req)
        except EntryError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error("collaboration", "STAGE2_MODEL_INVALID",
                                    f"阶段2补全内容无法装配局部模型（{type(exc).__name__}）；零写入") from None
        self._validate_formal_deliverable_names(cfg, getattr(getattr(model, "process", None), "name", ""))
        stage1_model, _def_text = self._build_stage1_model(draft, workflow_id, req)
        work_dir = self.state_dir / "collaboration" / "apply" / self._stage_work_dir(workflow_id) / f"{job_id}-stage2"
        work_dir.mkdir(parents=True, exist_ok=True)
        diagram_input = model.to_dict()
        diagram = self._run_stage_diagram(diagram_input, work_dir / "diagram")
        if not diagram.get("ok"):
            raise self._stage_error(
                "collaboration", str(diagram.get("reason") or "STAGE2_DIAGRAM_NOT_READY"),
                "阶段2真实流程图未生成/未过审图，禁止跳过流程图更新；本次零在线写入",
                extra={"collaboration_stage": "stage2", "diagram": diagram,
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        # ---- schema / policy for support workbook + doc tables ----
        provided_schema = self._resolve_template_schema(req, cfg_path, cfg)
        if provided_schema is not None:
            base_policy = _policy_from_schema(provided_schema) or SchemaPolicy()
            # Dynamic BI/L6/business-rule merges live in the data area.  The
            # static template capture (policy.data_area_tabs=[]) must not be
            # used to classify the post-write support snapshot: doing so
            # misfiles every projected merge as a protected config change.
            # Recapture the pre-write baseline with the same data-area policy
            # used by the phase2 writer.
            policy = _runtime_support_policy(provided_schema, base_policy)
            schema = capture_schema(adapter, doc, support, policy=policy)
        else:
            from .schema_guard import SchemaPolicy as _SP
            tabs_probe = adapter.get_sheets(support) or []
            titles_probe = tuple(str(s.get("title") or "") for s in tabs_probe
                                 if str(s.get("title") or "") and str(s.get("title") or "") != "文件说明")
            policy = _SP(data_area_tabs=titles_probe, data_start_row=2)
            schema = capture_schema(adapter, doc, support, policy=policy)
        initial_doc = read_doc_document(adapter, doc)
        # ---- preflight: doc plan (ignore only row count mismatch until aligned) ----
        provisional = build_doc_table_plan(
            model, schema=schema, actual_doc_readback=initial_doc,
            targets=("roles", "kcp", "l5", "kpi"))
        blocking = [it for it in (provisional.needs_review or [])
                    if it.get("code") != "data_row_count_mismatch"]
        if blocking or len([t for t in (provisional.tables or []) if t.get("found")]) != 4:
            raise self._stage_error(
                "collaboration", "DOC_PLAN_NEEDS_REVIEW",
                "阶段2文档四表写计划未通过（表结构/列头/SchemaGuard）；本次零在线写入",
                extra={"collaboration_stage": "stage2", "doc_plan": provisional.to_dict(),
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        # ---- preflight: support workbook plan (BI/L6/业务规则 only) ----
        full_plan = build_write_plan(model, schema)
        if not full_plan.get("ok") or full_plan.get("status") != "ready":
            raise self._stage_error(
                "collaboration", "SUPPORT_PLAN_NEEDS_REVIEW",
                "阶段2支撑文件（BI/L6/业务规则）写计划未通过；本次零在线写入",
                extra={"collaboration_stage": "stage2",
                       "support_plan": {"status": full_plan.get("status"),
                                        "needs_review": full_plan.get("needs_review"),
                                        "advisories": full_plan.get("advisories")},
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        support_plan = copy.deepcopy(full_plan)
        support_plan["doc"] = {"tables": []}
        support_plan["scene"] = {}
        support_plan["summary"] = {**(full_plan.get("summary") or {}),
                                   "write_ops": sum(len(t.get("writes") or []) for t in
                                                    (support_plan.get("support") or {}).get("tabs") or [])}
        support_tabs = list((support_plan.get("support") or {}).get("tabs") or [])
        support_titles = [str(t.get("title") or "") for t in support_tabs if t.get("title")]
        if len([t for t in support_tabs if t.get("found")]) != 3:
            raise self._stage_error(
                "collaboration", "SUPPORT_PLAN_NEEDS_REVIEW",
                "阶段2支撑表需同时定位 BI清单 / L6清单 / 业务规则 三个受控页签；本次零在线写入",
                extra={"collaboration_stage": "stage2", "write_calls": 0,
                       "online_writes": 0, "applied": False, "delivered": False,
                       "stage_state_saved": False})
        # ---- preflight: scene plan (full roles + stage1 content preserved) ----
        try:
            scene_before = _sw.read_scene_layout(adapter, scene)
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error(
                "collaboration", "STAGE2_SCENE_READ_FAILED",
                f"阶段2读取场景清单失败（{type(exc).__name__}）；本次零在线写入",
                extra={"collaboration_stage": "stage2", "write_calls": 0,
                       "online_writes": 0, "applied": False, "delivered": False,
                       "stage_state_saved": False}) from None
        scene_plan = _sw.build_scene_plan(model, scene_layout=scene_before, preserve_role_row=False)
        if not scene_plan.ok:
            raise self._stage_error(
                "collaboration", "SCENE_PLAN_NEEDS_REVIEW",
                "阶段2场景清单写计划未通过；本次零在线写入",
                extra={"collaboration_stage": "stage2", "scene_plan": scene_plan.to_dict(),
                       "write_calls": 0, "online_writes": 0, "applied": False,
                       "delivered": False, "stage_state_saved": False})
        # ---- snapshots for best-effort rollback + preservation checks ----
        support_before_all = self._support_snapshot(
            adapter, support, [str(s.get("title") or "") for s in (adapter.get_sheets(support) or [])])
        support_target_before = copy.deepcopy(support_before_all)
        support_rollback_limitations = ["width/style/freeze/DV not restorable via public API; values+merges restored"]
        diagram_before = self._snapshot_diagram_slot(adapter, doc)
        row_aligns: list[dict[str, Any]] = []
        row_originals: dict[str, int] = {}
        original_rows_by_kind: dict[str, list[list[str]]] = {}
        doc_wr: Any = None
        doc_plan: Any = None
        doc_attempted = False
        scene_res: dict[str, Any] | None = None
        scene_attempted = False
        support_wr: Any = None
        support_attempted = False
        diagram_embed: dict[str, Any] | None = None
        diagram_attempted = False
        # ---- restore edit access before each later-stage content write ----
        user_edit_access = self._ensure_staged_user_edit_access(
            req, adapter, cfg, {"doc": ("docx", doc), "support": ("sheet", support),
                                "scene": ("sheet", scene)})
        if not user_edit_access.get("ok"):
            raise self._stage_error(
                "collaboration", "STAGE2_USER_EDIT_ACCESS_UNCONFIRMED",
                "阶段2无法确认已验证用户对新副本具备可编辑权限；已停止，不写入任何流程内容",
                blocked=True,
                extra={"collaboration_stage": "stage2", "user_edit_access": user_edit_access,
                       "write_calls": int(user_edit_access.get("write_calls") or 0),
                       "online_writes": int(user_edit_access.get("write_calls") or 0),
                       "stage_writes": int(user_edit_access.get("write_calls") or 0),
                       "permission_write_calls": int(user_edit_access.get("write_calls") or 0),
                       "content_write_calls": 0, "applied": False, "delivered": False,
                       "stage_state_saved": False})
        forward_writes = int(user_edit_access.get("write_calls") or 0)

        def rollback() -> dict[str, Any]:
            rb_actions: list[dict[str, Any]] = []
            rb_writes = 0
            rb_ok = True
            if diagram_attempted:
                r = self._rollback_diagram_slot(adapter, doc, diagram_before)
                rb_actions.append({"component": "diagram", **r})
                rb_writes += int(r.get("write_calls") or 0)
                rb_ok = rb_ok and bool(r.get("ok"))
            if doc_wr is not None and getattr(doc_wr, "backup", None):
                try:
                    cur_rb = read_doc_document(adapter, doc)
                    res = doc_writer.restore_from_backup(
                        adapter, doc, doc_wr.backup, expected_schema=schema)
                    wc = len(res.get("write_calls") or [])
                    rb_actions.append({"component": "doc_tables", "ok": bool(res.get("ok")),
                                       "status": res.get("status"), "write_calls": wc,
                                       "remaining_mismatches": len(res.get("remaining_mismatches") or [])})
                    rb_writes += wc
                    rb_ok = rb_ok and bool(res.get("ok"))
                except Exception as exc:  # noqa: BLE001
                    rb_ok = False
                    rb_actions.append({"component": "doc_tables", "ok": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:220]}"})
            # restore row counts/values to template/original (row alignment sits
            # outside doc_writer compensation, so always undo it on failure)
            for kind in ("roles", "kcp", "l5", "kpi"):
                if kind not in row_originals:
                    continue
                try:
                    cur = read_doc_document(adapter, doc)
                    cur_rows = max(0, int(doc_writer.find_doc_table(cur, kind).get("row_size") or 0) - 1)
                    if cur_rows != row_originals[kind] and row_originals[kind] > 0:
                        ra = doc_writer.ensure_doc_table_rows(
                            adapter, doc, cur, kind, row_originals[kind])
                        rb_writes += int(ra.get("write_calls") or 0)
                        rb_actions.append({"component": f"doc_rows_{kind}", **ra})
                        rb_ok = rb_ok and bool(ra.get("ok"))
                    if original_rows_by_kind.get(kind) is not None:
                        rv = self._restore_doc_table_rows(
                            adapter, doc, schema, kind, original_rows_by_kind[kind])
                        rb_writes += int(rv.get("write_calls") or 0)
                        rb_actions.append({"component": f"doc_row_values_{kind}", **rv})
                        rb_ok = rb_ok and bool(rv.get("ok"))
                except Exception as exc:  # noqa: BLE001
                    rb_ok = False
                    rb_actions.append({"component": f"doc_rows_{kind}", "ok": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:220]}"})
            if scene_attempted:
                try:
                    r = _sw.restore_scene_layout(adapter, scene, scene_before)
                    rb_actions.append({"component": "scene", **r})
                    rb_writes += int(r.get("write_calls") or 0)
                    rb_ok = rb_ok and bool(r.get("ok"))
                except Exception as exc:  # noqa: BLE001
                    rb_ok = False
                    rb_actions.append({"component": "scene", "ok": False,
                                       "error": f"{type(exc).__name__}: {str(exc)[:220]}"})
            if support_attempted:
                r = self._restore_support_snapshot(adapter, support, support_target_before)
                rb_actions.append({"component": "support", **r})
                rb_writes += int(r.get("write_calls") or 0)
                rb_ok = rb_ok and bool(r.get("ok"))
            return {"ok": bool(rb_ok), "write_calls": rb_writes, "actions": rb_actions,
                    "limitations": list(support_rollback_limitations)}

        def fail(code: str, hint: str, **detail: Any) -> None:
            rb = rollback()
            total = forward_writes + int(rb.get("write_calls") or 0)
            summary = {
                "ok": False, "status": "failed_rolled_back" if rb.get("ok") else "failed_rollback_incomplete",
                "failure": {"code": code, "hint": hint, **detail},
                "write_calls": total, "forward_write_calls": forward_writes,
                "rollback_write_calls": int(rb.get("write_calls") or 0),
                "online_writes": total, "applied": False, "delivered": False,
                "stage_state_saved": False, "rollback": rb,
                "rollback_limitations": list(support_rollback_limitations),
                "doc_token": doc, "support_token": support, "scene_token": scene,
                "user_edit_access": user_edit_access,
            }
            raise EntryError(
                "collaboration", code, hint, error_code=code,
                extra={"collaboration_stage": "stage2", "apply_result": summary,
                       "stage_state_saved": False, "applied": False, "delivered": False,
                       "write_calls": total, "online_writes": total, "rollback": rb,
                       "rollback_limitations": list(support_rollback_limitations),
                       "rolled_back": bool(rb.get("ok"))})

        try:
            # 1) doc row alignment for the four protected tables
            counts = {"roles": len(model.roles), "kcp": len(model.kcps),
                      "l5": len(model.activities), "kpi": len(model.metrics)}
            current_readback = initial_doc
            for kind in ("roles", "kcp", "l5", "kpi"):
                tab = doc_writer.find_doc_table(current_readback, kind)
                original = max(0, int(tab.get("row_size") or 0) - 1)
                row_originals[kind] = original
                original_rows_by_kind[kind] = [[str(x) for x in r]
                                               for r in (tab.get("rows") or [])[1:]]
                if original != counts[kind]:
                    ra = doc_writer.ensure_doc_table_rows(
                        adapter, doc, current_readback, kind, counts[kind])
                    row_aligns.append(ra)
                    forward_writes += int(ra.get("write_calls") or 0)
                    if not ra.get("ok"):
                        fail("DOC_ROW_ALIGN_FAILED", f"阶段2 {kind} 表行数对齐失败", row_align=ra)
                    current_readback = read_doc_document(adapter, doc)
            readback = read_doc_document(adapter, doc)
            doc_plan = build_doc_table_plan(
                model, schema=schema, actual_doc_readback=readback,
                targets=("roles", "kcp", "l5", "kpi"))
            if not doc_plan.ok or doc_plan.status != "ready":
                fail("DOC_PLAN_NEEDS_REVIEW", "阶段2文档四表写计划未通过",
                     doc_plan={"needs_review": doc_plan.needs_review, "summary": doc_plan.summary})
            # 2) doc tables (roles/KCP/L5/KPI)
            doc_attempted = True
            doc_wr = execute_doc_plan(
                adapter, doc, doc_plan, schema, dry_run=False,
                backup_path=work_dir / "doc_backup.json")
            d_stats = doc_wr.stats or {}
            forward_writes += int(d_stats.get("write_calls") or 0)
            if not doc_wr.ok:
                fail("STAGE2_DOC_TABLE_WRITE_FAILED",
                     "阶段2文档四表写入/回读失败；已由写后补偿恢复",
                     doc_apply={"status": doc_wr.status, "issues": doc_wr.issues,
                                "compensation": (doc_wr.compensation or {}).get("verified"),
                                "write_calls": int(d_stats.get("write_calls") or 0)})
            rb_doc = read_doc_document(adapter, doc)
            ver_doc = verify_doc_readback(doc_plan, rb_doc)
            if not ver_doc.get("ok"):
                fail("STAGE2_DOC_READBACK_MISMATCH",
                     "阶段2文档四表独立回读不一致", verification=ver_doc)
            # 3) scene sheet (adds role responsibilities, keeps stage1 rows/ticks)
            scene_attempted = True
            scene_res = _sw.execute_scene_plan(adapter, scene, scene_plan, dry_run=False,
                                               column_policy="clear", row_policy="clear")
            forward_writes += int(scene_res.get("write_calls") or 0)
            if not (scene_res.get("ok") and scene_res.get("status") in ("applied", "no_op")):
                fail("STAGE2_SCENE_WRITE_FAILED",
                     "阶段2场景清单写入或回读失败；场景写已自带补偿",
                     scene_apply={"status": scene_res.get("status"), "ok": scene_res.get("ok"),
                                  "write_calls": int(scene_res.get("write_calls") or 0),
                                  "issues": scene_res.get("issues"), "error": scene_res.get("error"),
                                  "rollback": scene_res.get("rollback")})
            # 4) support workbook tabs BI/L6/business rules only
            support_attempted = True
            support_wr = execute_plan(
                adapter, doc, support, scene, support_plan, schema,
                dry_run=False, allow_content_write=True, state_dir=None,
                policy=policy, run_id=f"{job_id}-stage2-support", external_doc_tables=True)
            sw_stats = getattr(support_wr, "stats", {}) or {}
            support_calls = int(getattr(support_wr, "write_calls", 0) or 0)
            forward_writes += support_calls
            support_applied = bool(getattr(support_wr, "ok", False))
            if not support_applied:
                fail("STAGE2_SUPPORT_WRITE_FAILED",
                     "阶段2支撑文件（BI/L6/业务规则）写入或回读失败",
                     support_apply={"status": getattr(support_wr, "status", None),
                                    "error": getattr(support_wr, "error", None),
                                    "pending": getattr(support_wr, "pending", None),
                                    "write_calls": support_calls})
            # 4b) INC-0633: normalize support formatting + personalize 文件说明
            support_fmt: dict[str, Any] = {"ok": True, "skipped": True}
            try:
                from .support_format import format_support_after_write
                support_fmt = format_support_after_write(
                    adapter, {"doc": doc, "support": support, "scene": scene}, model,
                    allow_write=True, personalize_file_info=True,
                    revision_date=dt.date.today().isoformat(), owner_name=owner_name)
            except Exception as exc:  # noqa: BLE001
                support_fmt = {"ok": False, "error": {"type": type(exc).__name__,
                                                      "message": str(exc)[:220]}}
            forward_writes += int(support_fmt.get("write_calls") or 0)
            if not support_fmt.get("ok"):
                fail("STAGE2_SUPPORT_FORMAT_FAILED",
                     "阶段2支撑表格式化/文件说明个性化/回读未通过",
                     support_format={"ok": support_fmt.get("ok"),
                                     "error": support_fmt.get("error"),
                                     "verify": support_fmt.get("verify")})
            # 5) re-render and replace the flowchart in the SAME document
            diagram_attempted = True
            try:
                diagram_embed = _da.embed_image_file(
                    adapter, doc, diagram["png_path"],
                    flow_title=str(getattr(getattr(model, "process", None), "name", "") or ""),
                    evidence_dir=work_dir / "diagram_embed",
                    expected_sha256=str(diagram.get("png_sha256") or ""))
            except Exception as exc:  # noqa: BLE001
                fail("STAGE2_DIAGRAM_EMBED_FAILED",
                     f"阶段2流程图更新嵌入失败（{type(exc).__name__}）；已尽力回滚",
                     diagram={"png_sha256": diagram.get("png_sha256")},
                     error=f"{type(exc).__name__}: {str(exc)[:220]}")
            embed_actions = list(diagram_embed.get("actions") or [])
            forward_writes += len([a for a in embed_actions if a.get("op") != "cleanup_skipped_non_contiguous"])
            if not diagram_embed.get("ok"):
                fail("STAGE2_DIAGRAM_EMBED_VERIFY_FAILED",
                     "阶段2流程图更新后回读校验未通过；已尽力回滚",
                     diagram_embed=diagram_embed)
            _expected_png_sha = str(diagram.get("png_sha256") or "").strip().lower()
            _embed_png_sha = str(((diagram_embed.get("png") or {}).get("sha256")) or "").strip().lower()
            _download_png_sha = str(((diagram_embed.get("download") or {}).get("sha256")) or "").strip().lower()
            if (not _expected_png_sha or _embed_png_sha != _expected_png_sha
                    or _download_png_sha != _expected_png_sha):
                fail("STAGE2_DIAGRAM_EMBED_HASH_MISMATCH",
                     "阶段2嵌图证据与已审流程图哈希不一致；已尽力回滚",
                     expected_png_sha256=_expected_png_sha, embed_png_sha256=_embed_png_sha,
                     downloaded_png_sha256=_download_png_sha)
            # 6) final independent readback & preservation checks
            final_doc = read_doc_document(adapter, doc)
            ver_final = verify_doc_readback(doc_plan, final_doc)
            try:
                xml_now = _dr._doc_ai_fetch(adapter, doc)
                definition_final = _dr.verify_definition_scope(
                    str(xml_now.get("content") or ""), definition=definition_text,
                    scope=scope_text or None)
            except Exception as exc:  # noqa: BLE001
                definition_final = {"ok": False, "issues": [f"verify_failed:{type(exc).__name__}"]}
            # stage1 L5 content (description/input/output) must remain unchanged
            stage1_plan = build_doc_table_plan(
                stage1_model, schema=schema, actual_doc_readback=final_doc,
                targets=("l5",), selected_fields={"l5": ("code", "name", "description", "inputs", "outputs")})
            stage1_l5_preserved = bool(stage1_plan.ok and
                                       sum(int(t.get("changed_cells") or 0) for t in stage1_plan.tables) == 0)
            # stage1 scene content (non-role rows) must remain
            try:
                final_scene_layout = _sw.read_scene_layout(adapter, scene)
                stage1_scene_plan = _sw.build_scene_plan(
                    stage1_model, scene_layout=final_scene_layout, preserve_role_row=True)
                s1m = stage1_scene_plan.desired_matrix()
                finm = [[str(x) for x in row] for row in (final_scene_layout.get("values") or [])]
                scene_stage1_preserved = bool(stage1_scene_plan.ok)
                if scene_stage1_preserved:
                    for r_i in range(len(s1m)):
                        if r_i == 2:  # role row is stage2-owned
                            continue
                        for c_i in range(len(s1m[r_i])):
                            got = finm[r_i][c_i] if r_i < len(finm) and c_i < len(finm[r_i]) else ""
                            exp = s1m[r_i][c_i]
                            if r_i >= 1 and r_i != 2 and c_i >= 4:
                                # checkmark identity normalized
                                if bool(str(got).strip()) != bool(str(exp).strip()):
                                    scene_stage1_preserved = False
                            elif str(got).strip() != str(exp).strip():
                                scene_stage1_preserved = False
            except Exception as exc:  # noqa: BLE001
                scene_stage1_preserved = False
                final_scene_layout = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            # non-文件说明 support tabs outside plan must remain identical;
            # 文件说明 must now be formatted/personalized (expected change).
            support_after_all = self._support_snapshot(
                adapter, support, [str(s.get("title") or "") for s in (adapter.get_sheets(support) or [])])
            other_before = [s for s in support_before_all
                            if s["title"] not in support_titles and s["title"] != "文件说明"]
            other_after = [s for s in support_after_all
                           if s["title"] not in support_titles and s["title"] != "文件说明"]
            other_support_preserved = other_before == other_after
            file_info_before = next((s for s in support_before_all if s["title"] == "文件说明"), None)
            file_info_after = next((s for s in support_after_all if s["title"] == "文件说明"), None)
            file_info_rows = (file_info_after or {}).get("values") or []
            file_info_personalized = bool(
                file_info_after and file_info_before and file_info_after != file_info_before
                and len(file_info_rows) >= 2 and all(any(str(x or "").strip() for x in r)
                                                     for r in file_info_rows[1:4]))
            # links must still point to this new copy (read-only verify / repair)
            link_verify = _dr.patch_reference_links(
                adapter, doc,
                flow_title=str(getattr(getattr(model, "process", None), "name", "") or ""),
                scene_url=self._copy_url("scene", scene, cfg),
                support_url=self._copy_url("support", support, cfg),
                allow_write=False, protected_tokens=protected)
            _link_targets = link_verify.get("targets") or []
            links_ok = bool(link_verify.get("ok") and len(_link_targets) == 2
                            and all(t.get("action") == "no_op" for t in _link_targets))
            # unified stage2 content audit: current model tables/L5/links/definition
            s2_issues: list[str] = []
            try:
                s2_flow_title = str(getattr(getattr(model, "process", None), "name", "") or "")
                s2_blocks = adapter.list_doc_blocks(doc) or []
                s2_tables = {k: [[str(x) for x in row] for row in
                                 (doc_writer.find_doc_table(final_doc, k).get("rows") or [])]
                             for k in ("roles", "kcp", "l5", "kpi")}
                fresh2 = build_doc_table_plan(model, schema=schema, actual_doc_readback=final_doc,
                                              targets=("roles", "kcp", "l5", "kpi"))
                exp_tables = {t.get("key"): t.get("rows") or [] for t in fresh2.tables}
                s2doc = _sa.audit_stage1_document(
                    str(xml_now.get("content") or ""), s2_blocks, s2_tables,
                    tokens={"doc": doc, "scene": scene, "support": support},
                    urls={"doc": self._copy_url("doc", doc, cfg),
                          "scene": self._copy_url("scene", scene, cfg),
                          "support": self._copy_url("support", support, cfg)},
                    flow_title=s2_flow_title, definition=definition_text,
                    scope=scope_text or "", activity_rows=exp_tables.get("l5"),
                    expected_table_rows={k: exp_tables.get(k, []) for k in ("roles", "kcp", "kpi")})
                if not s2doc.get("ok"):
                    s2_issues.extend(f"doc:{x}" for x in (s2doc.get("issues") or []))
                s2scene = _sa.audit_scene_matrix(final_scene_layout.get("values") or [],
                                                 scene_plan.desired_matrix())
                if not s2scene.get("ok"):
                    s2_issues.extend(f"scene:{x}" for x in (s2scene.get("issues") or []))
                hdr_exp = _sa.load_support_headers().get("文件说明") or []
                if [str(x).strip() for x in ((file_info_rows[0] if file_info_rows else [])[:len(hdr_exp)])] != hdr_exp:
                    s2_issues.append("support:file_info_header_mismatch")
                if len(file_info_rows) < 4 or not all(any(str(x or "").strip() for x in r) for r in file_info_rows[1:4]):
                    s2_issues.append("support:file_info_rows_empty")
            except Exception as exc:  # noqa: BLE001
                s2_issues.append(f"stage2_audit_failed:{type(exc).__name__}:{str(exc)[:140]}")
            if (not ver_final.get("ok") or not definition_final.get("ok")
                    or not stage1_l5_preserved or not scene_stage1_preserved
                    or not other_support_preserved or not file_info_personalized
                    or not links_ok or s2_issues):
                fail("STAGE2_FINAL_READBACK_MISMATCH",
                     "阶段2最终回读/阶段1内容保持校验失败",
                     verification=ver_final, definition=definition_final,
                     stage1_l5_preserved=stage1_l5_preserved,
                     scene_stage1_preserved=scene_stage1_preserved,
                     other_support_preserved=other_support_preserved,
                     file_info_personalized=file_info_personalized,
                     links_ok=links_ok, stage2_audit_issues=s2_issues)
            summary = {
                "schema": "flow.expert.stage-apply-result/1.0", "ok": True,
                "status": "applied", "collaboration_stage": "stage2",
                "applied": True, "delivered": False, "no_model_calls": True,
                "stage_state_saved": True,
                "doc_token": doc, "support_token": support, "scene_token": scene,
                "user_edit_access": user_edit_access,
                "owner_name": owner_name, "owner_source": owner_source,
                "write_calls": forward_writes, "online_writes": forward_writes,
                "doc_tables": {"ok": True, "status": doc_wr.status,
                               "write_calls": int(d_stats.get("write_calls") or 0),
                               "changed_cells": int(d_stats.get("changed_cells") or 0),
                               "verification_ok": bool(ver_final.get("ok")),
                               "stage1_l5_preserved": stage1_l5_preserved},
                "scene": {"ok": True, "status": scene_res.get("status"),
                          "write_calls": int(scene_res.get("write_calls") or 0),
                          "readback_ok": bool((scene_res.get("readback") or {}).get("ok")),
                          "stage1_content_preserved": scene_stage1_preserved},
                "support": {"ok": True, "status": getattr(support_wr, "status", None),
                            "write_calls": support_calls, "tabs": support_titles,
                            "other_tabs_preserved": other_support_preserved,
                            "file_info_personalized": file_info_personalized,
                            "format_ok": bool(support_fmt.get("ok")),
                            "format_write_calls": int(support_fmt.get("write_calls") or 0)},
                "links": {"ok": links_ok,
                          "scene_url": self._copy_url("scene", scene, cfg),
                          "support_url": self._copy_url("support", support, cfg)},
                "stage2_content_audit": {"ok": not s2_issues, "issues": s2_issues},
                "diagram": {
                    "ok": True, "generator": "diagram_service.render_source_flow_diagram"
                    if self.diagram_renderer is None else "injected_diagram_renderer",
                    "ready_for_embed": True, "png_sha256": diagram.get("png_sha256"),
                    "engine_version": diagram.get("engine_version"),
                    "auto_policy": diagram.get("auto_policy"),
                    "embed_ok": bool(diagram_embed.get("ok")),
                    "embed_verdict": diagram_embed.get("verdict"),
                    "actions": embed_actions,
                },
                "readbacks": {
                    "ok": True, "doc_tables_verified": bool(ver_final.get("ok")),
                    "definition_preserved": bool(definition_final.get("ok")),
                    "stage1_l5_preserved": stage1_l5_preserved,
                    "stage1_scene_preserved": scene_stage1_preserved,
                    "other_support_tabs_preserved": other_support_preserved,
                    "file_info_personalized": file_info_personalized,
                    "links_bound_to_new_copy": links_ok,
                    "stage2_content_audit_ok": not s2_issues,
                    "same_doc_token": True,
                    "row_alignment": row_aligns,
                },
            }
            return summary
        except EntryError:
            raise
        except Exception as exc:  # noqa: BLE001
            fail("STAGE2_APPLY_EXCEPTION", f"阶段2在线写入异常（{type(exc).__name__}）；已尽力回滚",
                 error=f"{type(exc).__name__}: {str(exc)[:260]}")
            raise

    def _staged_author_mode(self, req: Mapping[str, Any], stage: str, action: str,
                            allow_write: bool) -> str:
        raw = req.get("mode")
        if raw is None or str(raw).strip() == "":
            return "stage_validate"
        mode = str(raw).strip().lower()
        if mode in ("validate", "validate_only", "dry_run", "stage", "submit", "stage_validate"):
            return "stage_validate"
        if mode in ("apply", "write", "new", "revise", "new_or_revise"):
            if action == "confirm":
                raise self._stage_error("collaboration", "STAGE_CONFIRM_ONLY",
                                        "confirm 动作只记录人工确认，不接受写入 mode；零写入")
            if not allow_write:
                raise EntryError("author_or_update", "WRITE_NOT_ALLOWED",
                                 "实际写必须显式 allow_write=true；三阶段默认只校验/规范化投影/确认闸，零在线写入",
                                 extra={"write_calls": 0, "dry_run": True, "applied": False, "delivered": False})
            return "apply"
        raise EntryError("request", "INVALID_ARGUMENTS",
                         "author_or_update mode 仅支持 validate_only / dry_run / apply / new / revise")

    def _validate_human_confirmation(self, req: Mapping[str, Any], *,
                                     for_finalize: bool = False) -> dict[str, str]:
        fields = _confirmation_fields(req)
        who, evidence, role, at = (fields["confirmed_by"], fields["evidence"],
                                   fields["role"], fields["confirmed_at"])
        stage_name = "finalize" if for_finalize else "collaboration"
        common = {"confirmed_by": who, "confirm_role": role, "write_calls": 0,
                  "online_writes": 0, "applied": False, "delivered": False}
        if not who:
            raise EntryError(stage_name, "USER_CONFIRMATION_REQUIRED",
                             "必须由真实用户/业务负责人明确确认（confirmed_by/confirm_by + confirm_evidence）；当前未确认，零写入",
                             error_code="USER_CONFIRMATION_REQUIRED", status="blocked",
                             extra={**common, "blockers": ["user_confirmation_required"]})
        if not evidence:
            raise EntryError(stage_name, "CONFIRMATION_EVIDENCE_REQUIRED",
                             "已给确认人但缺少 confirm_evidence（用户确认原文/工单/消息号）；确认不完整，零写入",
                             error_code="CONFIRMATION_EVIDENCE_REQUIRED", status="blocked",
                             extra={**common, "blockers": ["confirmation_evidence_required"]})
        role_map = {"user": "user", "用户": "user", "business_owner": "business_owner",
                    "business owner": "business_owner", "业务定稿人": "business_owner",
                    "定稿人": "business_owner"}
        if role_map.get(role.strip().lower()) is None:
            raise EntryError(stage_name, "CONFIRMATION_INVALID",
                             "确认角色仅允许 user 或 business_owner；AI/其他角色不能确认或封板，零写入",
                             error_code="CONFIRMATION_INVALID", status="blocked",
                             extra={**common, "blockers": ["confirmation_invalid"]})
        raw_conf = {"confirmed": True, "confirmed_by": who, "role": role, "confirmed_at": at}
        if fields["actor_type"]:
            raw_conf["actor_type"] = fields["actor_type"]
        gate = plan_comments([], (), raw_conf, finalize=True)
        blockers = list(gate.blockers or [])
        if "ai_cannot_finalize" in blockers:
            code = "AI_CANNOT_FINALIZE" if for_finalize else "AI_CANNOT_CONFIRM"
            raise EntryError(stage_name, code,
                             "AI/助手/流程专家/系统自动确认无效；必须由真实用户或业务负责人明确确认；零写入",
                             error_code=code, status="blocked",
                             extra={**common, "blockers": blockers, "confirmation_valid": False})
        if not gate.can_finalize or gate.confirmation is None:
            raise EntryError(stage_name, "CONFIRMATION_INVALID",
                             "人工确认闸未通过（确认人/角色/来源无效）；零写入",
                             error_code="CONFIRMATION_INVALID", status="blocked",
                             extra={**common, "blockers": blockers or ["confirmation_invalid"],
                                    "confirmation_valid": False})
        norm = dict(gate.confirmation)
        norm["confirmed_by"] = who
        norm["evidence"] = evidence
        return {k: str(v) for k, v in norm.items()}

    def _canonicalize_stage1_draft(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raw_desc = {
            str(a.get("code") or ""): str(a.get("description") or "")
            for a in (payload.get("activity_descriptions") or []) if isinstance(a, Mapping)
        }
        try:
            draft = _canonicalize_initial_draft(payload)
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error(
                "collaboration", "STAGE_CONTENT_INVALID",
                f"阶段1四部分初稿无法规范化投影（{type(exc).__name__}: {str(exc)[:160]}）；零写入") from None
        activities: list[Any] = []
        for item in draft.get("activity_descriptions") or []:
            if not isinstance(item, Mapping):
                activities.append(item)
                continue
            activity = dict(item)
            judgment = str(activity.get("judgment_condition") or activity.get("criteria")
                           or activity.get("判定条件") or "").strip()
            completion = str(activity.get("completion_standard") or activity.get("completion")
                             or activity.get("完成标准") or "").strip()
            time_limit = str(activity.get("time_limit") or activity.get("时限")
                             or activity.get("timeframe") or "").strip()
            activity["judgment_condition"] = judgment
            activity["completion_standard"] = completion
            activity["time_limit"] = time_limit
            original = raw_desc.get(str(activity.get("code") or ""), "").strip()
            if original and _check_l5_segments(original, str(activity.get("code") or ""))["ok"]:
                activity["description"] = original
            else:
                activity["description"] = (
                    "触发：" + str(activity.get("trigger") or "").strip()
                    + "\n动作：" + str(activity.get("action") or "").strip()
                    + "\n完成标准：" + completion
                    + "\n判定条件：" + judgment
                    + "\n时限：" + time_limit
                )
            activities.append(activity)
        draft["activity_descriptions"] = activities
        extras, upstream_downstream = _collect_stage_extras(payload, draft)
        draft["extras"] = copy.deepcopy(extras)
        if upstream_downstream or isinstance(draft.get("process"), Mapping):
            proc = copy.deepcopy(dict(draft.get("process"))) if isinstance(draft.get("process"), Mapping) else {}
            proc["upstream_downstream"] = copy.deepcopy(upstream_downstream)
            draft["process"] = proc
        return draft

    def _stage2_flowchart_update(self, payload: Mapping[str, Any], draft_refs: Mapping[str, Any],
                                 workflow_id: str) -> dict[str, Any] | None:
        """Validate/canonicalize optional stage-2 flowchart update; omission => None."""
        fc = payload.get("flowchart")
        if fc is None:
            return None
        def _bad(detail: str) -> EntryError:
            return self._stage_error("collaboration", "STAGE2_FLOWCHART_UPDATE_INVALID",
                                     f"阶段2可选流程图更新不合法：{detail}；未推进、零写入")
        if not isinstance(fc, Mapping):
            raise _bad("flowchart 必须是对象")
        fn_raw = fc.get("flow_nodes", fc.get("nodes"))
        fe_raw = fc.get("flow_edges", fc.get("edges"))
        if fn_raw is None and fe_raw is None:
            if not fc:
                return None
            allowed_extra_keys = {"extras", "diagram_confirmed_interfaces", "upstream_downstream", "process"}
            if not set(fc.keys()).issubset(allowed_extra_keys):
                raise _bad("需同时提供 flowchart.flow_nodes 与 flowchart.flow_edges")
            ex, ud = _collect_stage_extras({"flowchart": fc})
            if not ex and not ud:
                return None
            out: dict[str, Any] = {"source": "stage2_caller_interfaces"}
            if ex:
                out["extras"] = ex
            if ud:
                out["upstream_downstream"] = ud
            return out
        if not isinstance(fn_raw, list) or not fn_raw:
            raise _bad("flowchart.flow_nodes 必须是非空数组")
        if not isinstance(fe_raw, list):
            raise _bad("flowchart.flow_edges 必须是数组")
        acts = [a for a in (draft_refs.get("activity_descriptions") or []) if isinstance(a, Mapping)]
        by_code = {str(a.get("code")): a for a in acts if a.get("code")}
        by_id = {str(a.get("id")): a for a in acts if a.get("id")}
        nodes: list[dict[str, Any]] = []
        id_map: dict[str, str] = {}
        seen: set[str] = set()
        for raw in fn_raw:
            if not isinstance(raw, Mapping):
                raise _bad("flow_nodes 元素必须是对象")
            node = copy.deepcopy(dict(raw))
            raw_id = str(node.get("id") or "").strip()
            raw_nid = str(node.get("node_id") or "").strip()
            raw_code = str(node.get("code") or "").strip()
            aref = str(node.get("activity_ref") or "").strip()
            act = (by_id.get(aref) if aref in by_id else None) or by_code.get(raw_id) or by_id.get(raw_id) \
                or by_code.get(raw_nid) or by_id.get(raw_nid) or by_code.get(raw_code) or by_code.get(aref)
            if not raw_id and not raw_nid and act is None:
                raise _bad("flow_nodes 元素缺少 id/node_id")
            canonical_activity = str(act.get("code")) if act is not None else ""
            node_ident = raw_id or canonical_activity or raw_nid
            node_nid = canonical_activity or raw_nid or node_ident
            if node_nid in seen:
                raise _bad(f"flow_nodes 节点重复：{node_nid}")
            seen.add(node_nid)
            node["id"] = node_ident
            node["node_id"] = node_nid
            if act is not None:
                node["activity_ref"] = str(act.get("id") or "")
                if not str(node.get("kind") or "").strip():
                    node["kind"] = "activity"
            for alias in (raw_id, raw_nid, raw_code, aref, canonical_activity, node_ident,
                          node_nid, str(act.get("id") or "") if act is not None else ""):
                if alias:
                    id_map[alias] = node_nid
            nodes.append(node)
        edges: list[dict[str, Any]] = []
        for idx, raw in enumerate(fe_raw, start=1):
            if not isinstance(raw, Mapping):
                raise _bad("flow_edges 元素必须是对象")
            edge = copy.deepcopy(dict(raw))
            src = str(edge.get("source_node_id") or edge.get("source") or "").strip()
            tgt = str(edge.get("target_node_id") or edge.get("target") or "").strip()
            if not src or not tgt or src not in id_map or tgt not in id_map:
                raise _bad(f"flow_edges 端点未匹配到节点：{src}->{tgt}")
            edge["source_node_id"] = id_map[src]
            edge["target_node_id"] = id_map[tgt]
            if not str(edge.get("code") or "").strip():
                edge["code"] = f"E{idx:03d}"
            if not str(edge.get("id") or "").strip():
                edge["id"] = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                            "flow-expert:stage2-flow-edge:" + str(workflow_id) + ":" + str(edge["code"])))
            if not str(edge.get("kind") or "").strip():
                edge["kind"] = "sequence"
            edges.append(edge)
        ex, ud = _collect_stage_extras({"flowchart": fc})
        out = {"flow_nodes": nodes, "flow_edges": edges, "source": "stage2_caller_update"}
        if ex:
            out["extras"] = ex
        if ud:
            out["upstream_downstream"] = ud
        return out

    def _project_stage2(self, draft: Mapping[str, Any], payload: Mapping[str, Any],
                        workflow_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            draft_refs, canon = _canonicalize_enrichment(draft, payload)
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error(
                "collaboration", "STAGE2_CONTENT_INVALID",
                f"阶段2补全内容无法规范化投影（{type(exc).__name__}: {str(exc)[:160]}）；零写入") from None
        if not isinstance(canon, dict):
            raise self._stage_error("collaboration", "STAGE2_CONTENT_INVALID",
                                    "阶段2规范化结果必须是对象；零写入")
        activities = [a for a in (draft_refs.get("activity_descriptions") or []) if isinstance(a, Mapping)]
        acts = {str(a.get("code")): str(a.get("id")) for a in activities
                if a.get("code") and a.get("id")}
        act_names_by_id = {str(a.get("id")): str(a.get("name") or "") for a in activities if a.get("id")}
        roles = {str(r.get("code")): str(r.get("id")) for r in (canon.get("roles") or [])
                 if isinstance(r, Mapping) and r.get("code") and r.get("id")}
        role_names_by_id = {str(r.get("id")): str(r.get("name") or "") for r in (canon.get("roles") or [])
                            if isinstance(r, Mapping) and r.get("id")}
        scenes = {str(s.get("code")): str(s.get("id")) for s in (draft_refs.get("scenario_list") or [])
                  if isinstance(s, Mapping) and s.get("code") and s.get("id")}
        bd = draft_refs.get("business_definition") if isinstance(draft_refs.get("business_definition"), Mapping) else {}
        ns = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert:stage2:"
                        + str(bd.get("name") or workflow_id or "draft"))

        def map_ref(value: Any, mapping: Mapping[str, str]) -> Any:
            text = str(value or "")
            return mapping.get(text, text) if text else value

        def map_refs(values: Any, mapping: Mapping[str, str]) -> Any:
            if values is None:
                return []
            if not isinstance(values, (list, tuple)):
                return values
            return [map_ref(x, mapping) for x in values]

        l6_ids: dict[str, str] = {}
        l6_out: list[Any] = []
        for idx, raw in enumerate(canon.get("l6_tasks") or []):
            if not isinstance(raw, Mapping):
                l6_out.append(raw)
                continue
            item = dict(raw)
            code = str(item.get("code") or "")
            if not item.get("id"):
                item["id"] = str(uuid.uuid5(ns, "l6:" + (code or str(idx))))
            if not item.get("seq"):
                item["seq"] = idx + 1
            if code and code not in l6_ids:
                l6_ids[code] = str(item["id"])
            item["l5_ref"] = map_ref(item.get("l5_ref"), acts)
            if not str(item.get("l5_name") or "").strip() and str(item.get("l5_ref")) in act_names_by_id:
                item["l5_name"] = act_names_by_id[str(item.get("l5_ref"))]
            item["responsible_role_ref"] = map_ref(item.get("responsible_role_ref"), roles)
            if (not str(item.get("responsible_role_text") or "").strip()
                    and str(item.get("responsible_role_ref")) in role_names_by_id):
                item["responsible_role_text"] = role_names_by_id[str(item.get("responsible_role_ref"))]
            item["notify_role_refs"] = map_refs(item.get("notify_role_refs"), roles)
            item["scenario_refs"] = map_refs(item.get("scenario_refs"), scenes)
            l6_out.append(item)
        canon["l6_tasks"] = l6_out

        br_out: list[Any] = []
        for idx, raw in enumerate(canon.get("business_rules") or []):
            if not isinstance(raw, Mapping):
                br_out.append(raw)
                continue
            item = dict(raw)
            code = str(item.get("code") or "")
            if not item.get("id"):
                item["id"] = str(uuid.uuid5(ns, "business_rule:" + (code or str(idx))))
            item["owning_l5_ref"] = map_ref(item.get("owning_l5_ref"), acts)
            item["owning_l6_ref"] = map_ref(item.get("owning_l6_ref"), l6_ids)
            item["applies_to_activity_refs"] = map_refs(item.get("applies_to_activity_refs"), acts)
            br_out.append(item)
        canon["business_rules"] = br_out

        bi_out: list[Any] = []
        for idx, raw in enumerate(canon.get("bi_items") or []):
            if not isinstance(raw, Mapping):
                bi_out.append(raw)
                continue
            item = dict(raw)
            seq = item.get("seq")
            if not isinstance(seq, int) or isinstance(seq, bool) or seq <= 0:
                item["seq"] = idx + 1
            if not item.get("id"):
                item["id"] = str(uuid.uuid5(ns, "bi:" + str(item["seq"]) + ":" + str(item.get("field_name") or idx)))
            item["l5_ref"] = map_ref(item.get("l5_ref"), acts)
            if not str(item.get("l5_name") or "").strip() and str(item.get("l5_ref")) in act_names_by_id:
                item["l5_name"] = act_names_by_id[str(item.get("l5_ref"))]
            bi_out.append(item)
        canon["bi_items"] = bi_out

        flow_update = self._stage2_flowchart_update(payload, draft_refs, workflow_id)
        if flow_update is not None:
            canon["flowchart_update"] = flow_update
        # Preserve caller-confirmed interfaces/extras/upstream-downstream
        # through stage 2 and the final assembly (never dropped silently).
        merge_sources: list[Mapping[str, Any] | None] = [draft_refs, canon, payload]
        if isinstance(flow_update, Mapping):
            merge_sources.append({
                "extras": flow_update.get("extras"),
                "upstream_downstream": flow_update.get("upstream_downstream"),
            })
        extra_values, upstream_downstream = _collect_stage_extras(*merge_sources)
        canon["extras"] = copy.deepcopy(extra_values)
        draft_refs["extras"] = copy.deepcopy(extra_values)
        proc: dict[str, Any] = {}
        for container in (draft_refs.get("process"), canon.get("process")):
            if isinstance(container, Mapping):
                proc.update(copy.deepcopy(dict(container)))
        proc["upstream_downstream"] = copy.deepcopy(upstream_downstream)
        if (upstream_downstream or isinstance(draft_refs.get("process"), Mapping)
                or isinstance(canon.get("process"), Mapping)):
            canon["process"] = copy.deepcopy(proc)
            draft_refs["process"] = copy.deepcopy(proc)

        if not _has_object_items(canon.get("metrics")):
            # Deterministic technical projection from caller-supplied complete PPI
            # fields (never invents business content; missing fields simply skip).
            canon = _apply_ppi_details_and_project_metrics(
                draft_refs, canon, [dict(p) for p in (canon.get("ppis") or []) if isinstance(p, Mapping)])
            draft_refs, canon = _canonicalize_enrichment(draft_refs, canon)
        return draft_refs, canon

    def _assemble_final_model(self, state: Mapping[str, Any], workflow_id: str,
                              req: Mapping[str, Any]) -> Any:
        draft = state.get("draft")
        enriched = state.get("enriched")
        if not isinstance(draft, Mapping) or not isinstance(enriched, Mapping):
            raise self._stage_error(
                "collaboration", "STAGE_PREREQUISITE_MISSING",
                "阶段3需要已确认的阶段1四部分与阶段2非支撑内容记录；缺失时不能装配最终模型或跑全量质检；零写入",
                blocked=True)
        draft_final = (enriched.get("confirmed_draft_with_refs")
                       if isinstance(enriched.get("confirmed_draft_with_refs"), Mapping) else draft)
        bd = draft_final.get("business_definition") if isinstance(draft_final.get("business_definition"), Mapping) else {}
        acts = [a for a in (draft_final.get("activity_descriptions") or []) if isinstance(a, Mapping)]
        act_by_code = {str(a.get("code")): a for a in acts if a.get("code")}
        act_by_id = {str(a.get("id")): a for a in acts if a.get("id")}
        roles = copy.deepcopy(enriched.get("roles") or [])
        kcps = copy.deepcopy(enriched.get("kcps") or [])
        process_code = str(req.get("process_code") or req.get("workflow_id") or workflow_id or "FLOW")
        derived = _derive_activity_flow_graph(process_code, acts, roles=roles, kcps=kcps)
        explicit = _activity_flow_graph_from_flowchart(
            process_code, acts, draft_final.get("flowchart"), roles=roles, kcps=kcps)
        selected = explicit if explicit is not None else derived
        flow_nodes = copy.deepcopy(selected.get("nodes") or [])
        flow_edges = copy.deepcopy(selected.get("edges") or [])
        derived_by_id = {str(n.get("node_id") or n.get("id") or ""): n for n in flow_nodes if isinstance(n, Mapping)}
        flow_source = str(selected.get("derivation") or "deterministic_activity_order_io_binding")
        update = enriched.get("flowchart_update")
        if isinstance(update, Mapping) and update.get("flow_nodes"):
            updated_nodes: list[dict[str, Any]] = []
            for raw in update.get("flow_nodes") or []:
                if not isinstance(raw, Mapping):
                    continue
                node = copy.deepcopy(dict(raw))
                base = derived_by_id.get(str(node.get("node_id") or node.get("id") or ""))
                if base:
                    for key in ("kind", "name", "role_text", "activity_ref", "kcp_ref"):
                        if not str(node.get(key) or "").strip():
                            node[key] = base.get(key)
                    if "kcp_flag" not in node:
                        node["kcp_flag"] = bool(base.get("kcp_flag"))
                updated_nodes.append(node)
            if updated_nodes:
                flow_nodes = updated_nodes
                flow_edges = copy.deepcopy(update.get("flow_edges") or [])
                flow_source = "stage2_caller_update"
        captured = ["activities", "roles", "kcps", "ppis", "metrics", "l6", "l6_tasks",
                    "bi_items", "business_rules"]
        if flow_nodes:
            captured.append("flow")
        extras, upstream_downstream = _collect_stage_extras(draft_final, enriched)
        if isinstance(update, Mapping):
            upd_extras, upd_ud = _collect_stage_extras({
                "extras": update.get("extras"),
                "upstream_downstream": update.get("upstream_downstream"),
            })
            extras.update(upd_extras)
            if upd_ud:
                upstream_downstream = upd_ud
        # Keep generic extras (confirmed interfaces, KCP profile, exemptions,
        # source metadata...) on both model.extras and process.extras.
        process_extras: dict[str, Any] = copy.deepcopy(extras)
        data = {
            "schema_version": "flow-expert.flow-model/1.0",
            "process": {
                "code": process_code,
                "name": str(bd.get("name") or ""),
                "definition": str(bd.get("definition") or bd.get("purpose") or ""),
                "scope": str(bd.get("scope") or ""),
                "status": "active",
                "upstream_downstream": copy.deepcopy(upstream_downstream),
                "extras": process_extras,
            },
            "roles": roles,
            "activities": copy.deepcopy(acts),
            "scenes": copy.deepcopy(draft_final.get("scenario_list") or []),
            "scene_columns": copy.deepcopy(
                enriched.get("scene_columns") or draft_final.get("scene_columns") or []),
            "kcps": kcps,
            "ppis": copy.deepcopy(enriched.get("ppis") or []),
            "metrics": copy.deepcopy(enriched.get("metrics") or []),
            "l6_tasks": copy.deepcopy(enriched.get("l6_tasks") or []),
            "bi_items": copy.deepcopy(enriched.get("bi_items") or []),
            "business_rules": copy.deepcopy(enriched.get("business_rules") or []),
            "flow_nodes": flow_nodes,
            "flow_edges": flow_edges,
            "assumptions_pending_confirmation": copy.deepcopy(
                draft_final.get("assumptions_pending_confirmation")
                or draft.get("assumptions_pending_confirmation") or []),
            "scenario_elements": copy.deepcopy(enriched.get("scenario_elements") or []),
            "extras": copy.deepcopy(extras),
            "meta": {"captured_sections": captured, "flow_source": flow_source},
        }
        try:
            model = FlowModel.from_dict(copy.deepcopy(data))
            _normalize_model_activity_codes(model)
            return model
        except Exception as exc:  # noqa: BLE001
            raise self._stage_error(
                "collaboration", "STAGE3_FINAL_MODEL_INVALID",
                f"阶段3最终模型无法装配或加载（{type(exc).__name__}: {str(exc)[:160]}）；零写入") from None

    def _submit_stage1(self, req: Mapping[str, Any], binding: Mapping[str, str],
                       workflow_id: str, path: Path, existing: Mapping[str, Any] | None,
                       *, mode: str = "stage_validate", job_id: str = "",
                       cfg: Mapping[str, Any] | None = None,
                       tokens: Mapping[str, Any] | None = None,
                       cfg_path: Path | None = None) -> dict[str, Any]:
        stages = "stage1"
        if existing is not None and existing.get("stage") == _cs.S1_DRAFT:
            self._assert_state_binding(existing, binding)
        payload_raw = _first_present(req, ("stage_content", "content", "draft", "model_content", "flow_model"))
        if payload_raw is None or payload_raw == "" or payload_raw == {}:
            raise self._stage_error(
                "collaboration", "STAGE_CONTENT_REQUIRED",
                "阶段1需要调用方提供四部分初稿内容（content/draft/model_content）：business_definition、scenario_list、activity_descriptions、flowchart；零写入",
                extra={"collaboration_stage": stages, "missing_parts": list(_STAGE1_PARTS)})
        payload = _parse_stage_content(payload_raw, stage=stages)
        missing: list[str] = []
        bd = payload.get("business_definition")
        if not isinstance(bd, Mapping) or not _meaningful_value(bd):
            missing.append("business_definition")
        for key in ("scenario_list", "activity_descriptions"):
            value = payload.get(key)
            if not isinstance(value, list) or not value or not all(isinstance(x, Mapping) for x in value):
                missing.append(key)
        fc = payload.get("flowchart")
        if not isinstance(fc, Mapping) or not _meaningful_value(fc):
            missing.append("flowchart")
        if missing:
            raise self._stage_error(
                "collaboration", "STAGE_CONTENT_INCOMPLETE",
                "阶段1四部分初稿缺范围/缺内容或结构不合法：" + ", ".join(missing) + "；未推进、零写入",
                extra={"collaboration_stage": stages, "missing_parts": missing})
        canonical = self._canonicalize_stage1_draft(payload)
        basic = _evaluate_initial_draft(canonical)
        auth = _stage_quality_view(_evaluate_four_part_quality(canonical), 1)
        structure_problems = list(basic.get("problems") or [])
        if structure_problems or auth.get("passed") is not True or int(auth.get("active_count") or 0) != 0:
            err_qc = dict(basic)
            err_qc.update({
                "status": "draft_needs_improvement", "final_quality_pass": False,
                "stage_quality_pass": False,
                "active_count": auth.get("active_count"),
                "deferred_count": auth.get("deferred_count"),
                "deferred_by_rule": auth.get("deferred_by_rule") or {},
                "deferred_as_pass": False, "deferred_not_pass": True,
                "evaluation": auth.get("evaluation"),
                "evaluation_sections": auth.get("evaluation_sections"),
                "static_evaluation": auth.get("static_evaluation"),
            })
            raise self._stage_error(
                "quality_guard", "STAGE1_QUALITY_VIOLATIONS",
                f"阶段1四部分未通过最终规则范围检查（active={auth.get('active_count')}，结构问题={len(structure_problems)}）；"
                "deferred 不代表 PASS；未推进、零写入",
                extra={"collaboration_stage": stages, "stage_quality": auth,
                       "structure_problems": structure_problems,
                       "violations": list(auth.get("active_violations") or []),
                       "qc_evaluation": err_qc, "evaluation": err_qc.get("evaluation")})
        qc_eval = dict(basic)
        qc_eval.update({
            "status": "draft_for_user_review", "final_quality_pass": False,
            "stage_quality_pass": True, "authoritative_active_count": 0,
            "active_count": 0,
            "deferred_count": auth.get("deferred_count"),
            "deferred_by_rule": auth.get("deferred_by_rule") or {},
            "deferred_as_pass": False, "deferred_not_pass": True,
            "evaluation": auth.get("evaluation"),
            "evaluation_sections": auth.get("evaluation_sections"),
            "static_evaluation": auth.get("static_evaluation"),
        })
        canonical["qc_evaluation"] = qc_eval
        canonical["authoritative_stage_quality"] = auth
        apply_summary: dict[str, Any] | None = None
        if mode == "apply":
            apply_summary = self._apply_stage1_online(
                req, canonical, binding, workflow_id, cfg, tokens or {},
                cfg_path, existing, job_id or f"stage1-{workflow_id}")
        try:
            state = _cs.new_collaboration(workflow_id)
            state = _cs.bind_online_document(state, **binding)
            if tokens:
                state["online_document"]["support_token"] = str(tokens.get("support") or "")
                state["online_document"]["scene_token"] = str(tokens.get("scene") or "")
            state = _cs.submit_initial_draft(
                state, parts=canonical, summary=str(req.get("summary") or "阶段1四部分初稿"))
        except _cs.CollaborationStateError as exc:
            raise self._stage_error("collaboration", exc.code, exc.message, blocked=True) from None
        if existing is not None:
            state["resubmitted_before_confirmation"] = True
        if apply_summary is not None:
            state["apply_result"] = apply_summary
            if isinstance(existing, Mapping) and existing.get("apply_result"):
                state["previous_apply_result"] = copy.deepcopy(existing.get("apply_result"))
        self._save_staged_state(state, path)
        applied = bool(apply_summary and apply_summary.get("applied"))
        write_calls = int((apply_summary or {}).get("write_calls") or 0)
        return {
            "ok": True, "status": "awaiting_user_confirmation", "stage": "author_or_update",
            "mode": "stage_apply" if apply_summary is not None else "stage_validate",
            "collaboration_stage": stages, "workflow_id": workflow_id,
            "state_stage": state["stage"], "state_version": state["version"],
            "content_hash": state["draft_sha256"], "state_file": str(path),
            "canonical_content": canonical, "qc_evaluation": qc_eval, "stage_quality": auth,
            "evaluation": qc_eval.get("evaluation"),
            "apply_result": apply_summary,
            "awaiting_confirmation": {
                "stage": stages, "scope": _STAGE_CONFIRM_SCOPES[stages], "workflow_id": workflow_id,
                "state_version": state["version"], "content_hash": state["draft_sha256"],
                "required": {"confirmed_by": "真实用户/业务负责人姓名",
                             "confirm_role": "user|business_owner（默认 user）",
                             "confirm_evidence": "用户确认原文/工单/消息号"},
                "how": "调用 author_or_update：request.stage=1, request.action=confirm, confirm_by, confirm_evidence（或携带 confirmation 对象）；确认后才可进入阶段2",
            },
            "next_action": _cs.next_action(state),
            "write_calls": write_calls, "online_writes": write_calls if apply_summary is not None else 0,
            "dry_run": apply_summary is None,
            "applied": applied, "delivered": False,
            "stage_state_saved": True,
            "deferred_as_pass": False, "final_quality_pass": False,
        }

    def _submit_stage2(self, req: Mapping[str, Any], state: Mapping[str, Any],
                       path: Path, workflow_id: str,
                       *, mode: str = "stage_validate", job_id: str = "",
                       cfg: Mapping[str, Any] | None = None,
                       tokens: Mapping[str, Any] | None = None,
                       cfg_path: Path | None = None) -> dict[str, Any]:
        stages = "stage2"
        cur = str(state.get("stage") or "")
        confirmed_state: Mapping[str, Any] = state
        if cur == _cs.S1_DRAFT:
            if not _has_confirmation_attempt(req):
                raise self._stage_error(
                    "collaboration", "STAGE_CONFIRMATION_REQUIRED",
                    "阶段1四部分尚未经用户明确确认；无确认进入阶段2被阻断，零阶段2写入/零在线写入。"
                    "请先由真实用户/业务负责人确认：author_or_update stage=1 action=confirm confirm_by=... confirm_evidence=...",
                    blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur,
                                         "required_confirmation": "stage1", "stage_writes": 0})
            conf = self._validate_human_confirmation(req)
            try:
                confirmed_state = _cs.confirm_four_parts(
                    state, confirmed_by=conf["confirmed_by"], evidence=conf["evidence"])
            except _cs.CollaborationStateError as exc:
                raise self._stage_error("collaboration", exc.code, exc.message, blocked=True,
                                        extra={"workflow_id": workflow_id, "current_state_stage": cur}) from None
        elif cur == _cs.S2_ENRICH:
            pass
        elif cur == _cs.S3_ENRICHED:
            raise self._stage_error(
                "collaboration", "STAGE_ALREADY_AWAITING_CONFIRMATION",
                "阶段2非支撑内容已提交，正在等待用户明确确认；请先确认（action=confirm, stage=2）再进入阶段3；零写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur})
        else:
            raise self._stage_error(
                "collaboration", "STAGE_SEQUENCE_VIOLATION",
                f"当前阶段 {cur} 不允许提交阶段2内容；阶段1→确认→阶段2按序推进；零写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur,
                                     "requested_stage": stages})
        payload_raw = _first_present(req, ("stage_content", "content", "enriched", "model_content", "flow_model"))
        if payload_raw is None or payload_raw == "" or payload_raw == {}:
            raise self._stage_error(
                "collaboration", "STAGE2_CONTENT_REQUIRED",
                "阶段2需要调用方提供除支撑文件外的补全内容（content/enriched/model_content）：roles、kcps、ppis、l6_tasks、business_rules、bi_items 等；未推进、零写入",
                extra={"collaboration_stage": stages,
                       "missing_required_objects": ["roles", "kcps", "ppis", "l6_tasks",
                                                    "business_rules", "bi_items", "metrics"]})
        payload = _parse_stage_content(payload_raw, stage=stages)
        prelim_missing = [k for k in ("roles", "kcps", "ppis", "l6_tasks", "business_rules", "bi_items")
                          if not _has_object_items(payload.get(k))]
        draft_refs, canon = self._project_stage2(state["draft"], payload, workflow_id)
        missing = sorted(set(prelim_missing) | {
            k for k in _REQUIRED_NON_SUPPORT_OBJECTS if not _has_object_items(canon.get(k))
        })
        if missing:
            raise self._stage_error(
                "collaboration", "STAGE_CONTENT_INCOMPLETE",
                "阶段2补全内容缺必需对象/内容为空：" + ", ".join(missing) + "；未推进、零写入",
                extra={"collaboration_stage": stages, "missing_required_objects": missing})
        raw_quality = _evaluate_non_support_quality(draft_refs, canon)
        qc_view = _stage_quality_view(raw_quality, 2)
        missing_quality = list(raw_quality.get("missing_required_objects") or [])
        if (raw_quality.get("passed") is not True or int(qc_view.get("active_count") or 0) != 0
                or missing_quality or raw_quality.get("error")):
            err_qc = {
                "schema": "flow.expert.collaboration-enrichment-qc/1.0",
                "status": "enriched_needs_improvement", "final_quality_pass": False,
                "stage_quality_pass": False,
                "active_count": qc_view.get("active_count"),
                "deferred_count": qc_view.get("deferred_count"),
                "deferred_by_rule": qc_view.get("deferred_by_rule") or {},
                "deferred_as_pass": False, "deferred_not_pass": True,
                "evaluation": qc_view.get("evaluation"),
                "evaluation_sections": qc_view.get("evaluation_sections"),
                "static_evaluation": qc_view.get("static_evaluation"),
            }
            raise self._stage_error(
                "quality_guard", "STAGE2_QUALITY_VIOLATIONS",
                f"阶段2非支撑内容未通过最终规则范围检查（active={qc_view.get('active_count')}，缺对象={len(missing_quality)}）；"
                "deferred 不代表 PASS；未推进、零写入",
                extra={"collaboration_stage": stages, "stage_quality": qc_view,
                       "missing_required_objects": missing_quality,
                       "violations": list(qc_view.get("active_violations") or []),
                       "qc_evaluation": err_qc, "evaluation": err_qc.get("evaluation")})
        qc_eval = {
            "schema": "flow.expert.collaboration-enrichment-qc/1.0",
            "status": "enriched_for_user_review", "final_quality_pass": False,
            "stage_quality_pass": True, "authoritative_active_count": 0,
            "active_count": 0,
            "deferred_count": qc_view.get("deferred_count"),
            "deferred_by_rule": qc_view.get("deferred_by_rule") or {},
            "deferred_as_pass": False, "deferred_not_pass": True,
            "evaluation": qc_view.get("evaluation"),
            "evaluation_sections": qc_view.get("evaluation_sections"),
            "static_evaluation": qc_view.get("static_evaluation"),
        }
        canon["qc_evaluation"] = qc_eval
        canon["authoritative_stage_quality"] = qc_view
        canon["confirmed_draft_with_refs"] = draft_refs
        apply_summary: dict[str, Any] | None = None
        if mode == "apply":
            apply_summary = self._apply_stage2_online(
                req, confirmed_state, draft_refs, canon, self._staged_binding_from_state(confirmed_state),
                workflow_id, cfg, tokens or {}, cfg_path,
                job_id or f"stage2-{workflow_id}")
        try:
            state_next = _cs.submit_enrichment(
                confirmed_state, enriched=canon, summary=str(req.get("summary") or "阶段2非支撑内容补全"))
        except _cs.CollaborationStateError as exc:
            raise self._stage_error("collaboration", exc.code, exc.message, blocked=True,
                                    extra={"workflow_id": workflow_id, "current_state_stage": cur}) from None
        if apply_summary is not None:
            state_next["apply_result"] = apply_summary
            hi = state_next.get("history")
            if isinstance(hi, list):
                hi[-1]["apply_result"] = {
                    "ok": True, "status": apply_summary.get("status"),
                    "applied": apply_summary.get("applied"),
                    "write_calls": apply_summary.get("write_calls"),
                }
        self._save_staged_state(state_next, path)
        counts = {
            "roles": len(canon.get("roles") or []), "kcps": len(canon.get("kcps") or []),
            "ppis": len(canon.get("ppis") or []), "metrics": len(canon.get("metrics") or []),
            "l6_tasks": len(canon.get("l6_tasks") or []), "bi_items": len(canon.get("bi_items") or []),
            "business_rules": len(canon.get("business_rules") or []),
        }
        out = {
            "ok": True, "status": "awaiting_user_confirmation", "stage": "author_or_update",
            "mode": "stage_apply" if apply_summary is not None else "stage_validate",
            "collaboration_stage": stages, "workflow_id": workflow_id,
            "state_stage": state_next["stage"], "state_version": state_next["version"],
            "content_hash": state_next["draft_sha256"], "state_file": str(path),
            "canonical_content": canon, "canonical_counts": counts,
            "qc_evaluation": qc_eval, "stage_quality": qc_view,
            "evaluation": qc_eval.get("evaluation"),
            "apply_result": apply_summary,
            "awaiting_confirmation": {
                "stage": stages, "scope": _STAGE_CONFIRM_SCOPES[stages], "workflow_id": workflow_id,
                "state_version": state_next["version"], "content_hash": state_next["draft_sha256"],
                "required": {"confirmed_by": "真实用户/业务负责人姓名",
                             "confirm_role": "user|business_owner（默认 user）",
                             "confirm_evidence": "用户确认原文/工单/消息号"},
                "how": "调用 author_or_update：request.stage=2, request.action=confirm, confirm_by, confirm_evidence；确认后才可进入阶段3",
            },
            "next_action": _cs.next_action(state_next),
            "write_calls": int((apply_summary or {}).get("write_calls") or 0),
            "online_writes": int((apply_summary or {}).get("write_calls") or 0) if apply_summary is not None else 0,
            "dry_run": apply_summary is None,
            "applied": bool(apply_summary and apply_summary.get("applied")),
            "delivered": False,
            "stage_state_saved": True,
            "deferred_as_pass": False, "final_quality_pass": False,
        }
        if apply_summary and apply_summary.get("owner_name"):
            out["owner_name"] = apply_summary.get("owner_name")
        if apply_summary and apply_summary.get("owner_source"):
            out["owner_source"] = apply_summary.get("owner_source")
        return out

    def _submit_stage3(self, req: Mapping[str, Any], state: Mapping[str, Any],
                       path: Path, workflow_id: str, allow_write: bool,
                       job_id: str, mode: str) -> dict[str, Any]:
        stages = "stage3"
        cur = str(state.get("stage") or "")
        confirmed_state: Mapping[str, Any] = state
        if cur == _cs.S3_ENRICHED:
            if not _has_confirmation_attempt(req):
                raise self._stage_error(
                    "collaboration", "STAGE_CONFIRMATION_REQUIRED",
                    "阶段2非支撑内容尚未经用户明确确认；无确认进入阶段3被阻断，零阶段3写入/零在线写入。"
                    "请先由真实用户/业务负责人确认：author_or_update stage=2 action=confirm confirm_by=... confirm_evidence=...",
                    blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur,
                                         "required_confirmation": "stage2", "stage_writes": 0})
            conf = self._validate_human_confirmation(req)
            try:
                confirmed_state = _cs.confirm_non_support(
                    state, confirmed_by=conf["confirmed_by"], evidence=conf["evidence"])
            except _cs.CollaborationStateError as exc:
                raise self._stage_error("collaboration", exc.code, exc.message, blocked=True,
                                        extra={"workflow_id": workflow_id, "current_state_stage": cur}) from None
        elif cur == _cs.S4_SUPPORT:
            pass
        elif cur in (_cs.S1_DRAFT, _cs.S2_ENRICH):
            raise self._stage_error(
                "collaboration", "STAGE_CONFIRMATION_REQUIRED",
                "阶段1/阶段2尚未依次完成并经用户确认；无确认不得进入阶段3，零写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur,
                                     "required_confirmation": "stage1+stage2", "stage_writes": 0})
        elif cur in (_cs.S5_SUPPORT, _cs.S6_CONFIRMED, _cs.S7_FROZEN):
            raise self._stage_error(
                "collaboration", "STAGE_ALREADY_AWAITING_CONFIRMATION",
                "阶段3支撑文件与最终全量质检已提交，正在等待用户最终确认/封板；不重复推进；零写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur})
        else:
            raise self._stage_error(
                "collaboration", "STAGE_SEQUENCE_VIOLATION",
                f"当前阶段 {cur} 不允许提交阶段3内容；按阶段1→确认→阶段2→确认→阶段3推进；零写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur})

        content = req.get("content") if isinstance(req.get("content"), Mapping) else None
        support_files: Any
        if req.get("support_files") is not None:
            support_files = req.get("support_files")
        elif isinstance(req.get("stage_content"), Mapping):
            stage_content = req.get("stage_content")
            support_files = stage_content.get("support_files") if "support_files" in stage_content else stage_content
        elif content is not None:
            if "support_files" in content:
                support_files = content.get("support_files")
            else:
                support_files = content
        else:
            support_files = None
        if not _meaningful_value(support_files):
            raise self._stage_error(
                "collaboration", "STAGE_CONTENT_INCOMPLETE",
                "阶段3缺少流程支撑文件内容（support_files 或 content）或内容为空/占位；未推进、零写入",
                extra={"collaboration_stage": stages, "missing_parts": ["support_files"]})

        deferred_declared: list[dict[str, Any]] = []
        sources: list[Mapping[str, Any]] = [req]
        if content is not None:
            sources.append(content)
        if isinstance(req.get("model_content"), Mapping):
            sources.append(req["model_content"])
        if isinstance(req.get("support_files"), Mapping):
            sources.append(req["support_files"])
        for source in sources:
            for key in ("deferred", "deferred_rules", "scope_not_generated"):
                if source.get(key):
                    deferred_declared.append({key: copy.deepcopy(source.get(key))})
        if deferred_declared:
            raise self._stage_error(
                "collaboration", "FINAL_STAGE_DEFERRED_NOT_ALLOWED",
                "最终阶段不得携带 deferred/scope_not_generated：依赖未生成对象的规则不能记作通过，必须全量通过后才可封板；未推进、零写入",
                extra={"collaboration_stage": stages, "deferred_declared": deferred_declared})

        model_content = req.get("model_content") if req.get("model_content") is not None else req.get("flow_model")
        if isinstance(content, Mapping):
            if model_content is None:
                model_content = content.get("model_content") if content.get("model_content") is not None else content.get("final_model")
        model: Any
        model_source = "caller_model_content"
        if model_content is not None:
            model = self._load_flow_model(req.get("model_path"), model_content)
        elif req.get("model_path"):
            model = self._load_flow_model(req.get("model_path"), None)
            model_source = "caller_model_path"
        else:
            model = self._assemble_final_model(confirmed_state, workflow_id, req)
            model_source = "confirmed_stage2_projection"
        definition_text = str(getattr(getattr(model, "process", None), "definition", "") or "").strip()
        if not definition_text:
            raise self._stage_error(
                "quality_guard", "DEFINITION_REQUIRED",
                "最终流程模型业务定义为空：禁止以模板占位交付；请补齐业务定义后重试；未推进、零写入",
                extra={"collaboration_stage": stages})
        report = QualityGuard(GuardPolicy.load_default()).check(model)
        guard = _guard_summary(report)
        violations_all = [v.to_dict() for v in list(report.violations)]
        violations = violations_all[:50]
        model_hash = model.content_hash()
        if not report.ok or int(report.count or 0) != 0:
            static3_err = build_static_evaluation(
                stage=3, active_violations=violations_all, deferred_count=0,
                final_quality_pass=False)
            qview = _stage_quality_view({
                "schema": "flow.expert.stage-quality/1.0", "stage": 3, "passed": False,
                "active_count": int(report.count or 0), "deferred_count": 0,
                "deferred_by_rule": {}, "active_violations": violations,
                "checked_rules": guard.get("checked_rules") or [], "model_hash": model_hash,
            }, 3)
            qview.update(static3_err)
            err_qc = {
                "schema": "flow.expert.final-qc/1.0",
                "status": "final_needs_improvement", "final_quality_pass": False,
                "stage_quality_pass": False, "active_count": int(report.count or 0),
                "deferred_count": 0, "deferred_by_rule": {},
                "deferred_as_pass": False, "deferred_not_pass": True,
                "evaluation": static3_err.get("evaluation"),
                "evaluation_sections": static3_err.get("evaluation_sections"),
                "static_evaluation": static3_err.get("static_evaluation"),
            }
            raise self._stage_error(
                "quality_guard", "STAGE3_QUALITY_VIOLATIONS",
                f"阶段3最终全量质检失败：{report.count} 项违规；deferred 不得记作通过；未推进、零写入",
                extra={"collaboration_stage": stages, "stage_quality": qview, "guard": guard,
                       "violations": violations, "qc_evaluation": err_qc,
                       "evaluation": err_qc.get("evaluation")})
        final_quality = _stage_quality_view({
            "schema": "flow.expert.stage-quality/1.0", "stage": 3, "passed": True,
            "active_count": 0, "deferred_count": 0, "deferred_by_rule": {},
            "active_violations": [], "checked_rules": guard.get("checked_rules") or [],
            "model_hash": model_hash,
        }, 3)
        static3_ok = build_static_evaluation(
            stage=3, active_violations=[], deferred_count=0, final_quality_pass=True,
            review_context=build_review_context(
                model, checks={"template": bool(guard.get("ok"))}))
        final_quality.update(static3_ok)
        qc_eval = {
            "schema": "flow.expert.final-qc/1.0",
            "status": "final_for_user_review", "final_quality_pass": True,
            "stage_quality_pass": True, "active_count": 0, "authoritative_active_count": 0,
            "deferred_count": 0, "deferred_by_rule": {},
            "deferred_as_pass": False, "deferred_not_pass": True,
            "evaluation": static3_ok.get("evaluation"),
            "evaluation_sections": static3_ok.get("evaluation_sections"),
            "static_evaluation": static3_ok.get("static_evaluation"),
        }
        try:
            state_s5 = _cs.submit_support_files(
                confirmed_state, support_files=copy.deepcopy(support_files),
                summary=str(req.get("summary") or "阶段3流程支撑文件"))
        except _cs.CollaborationStateError as exc:
            raise self._stage_error("collaboration", exc.code, exc.message, blocked=True,
                                    extra={"workflow_id": workflow_id, "current_state_stage": cur}) from None
        state_s5["final_model"] = model.to_dict()
        state_s5["final_model_hash"] = model_hash
        state_s5["final_model_source"] = model_source
        state_s5["final_quality"] = final_quality
        state_s5["qc_evaluation"] = qc_eval
        state_s5["support_files_sha256"] = _canonical_sha256(support_files)
        apply_summary: dict[str, Any] | None = None
        if mode == "apply":
            apply_req = {k: v for k, v in req.items() if k not in {
                "stage", "action", "workflow_id", "three_stage", "staged", "confirmation",
                "confirmed_by", "confirm_by", "confirm_evidence", "evidence", "confirm_role",
                "confirmed_role", "confirm_at", "confirmed_at", "actor_type", "declared_by",
                "deferred", "deferred_rules", "scope_not_generated", "summary",
            }}
            apply_req["model_content"] = model.to_dict()
            apply_req["mode"] = "apply"
            apply_req["allow_write"] = True
            try:
                # The outer _op_author_staged already holds the per-copy write
                # lock; re-entering _op_author_impl would deadlock against our
                # own lock (non-reentrant cross-process file lock).  Run the
                # inner full-model apply unlocked inside the held lock.
                apply_res = self._op_author_impl_unlocked(apply_req, True, f"{job_id}-stage3-apply")
            except EntryError as exc:
                exc.extra.setdefault("collaboration_stage", stages)
                exc.extra.setdefault("stage3_state_saved", False)
                raise
            if not apply_res.get("ok"):
                raise EntryError(
                    "author_or_update", str(apply_res.get("error_code") or "STAGE3_APPLY_INCOMPLETE"),
                    "阶段3完整质检已通过，但新副本在线写入/回读未全部通过；阶段3未标记完成，请查看 apply_result；失败不视为成功",
                    error_code=str(apply_res.get("error_code") or "STAGE3_APPLY_INCOMPLETE"),
                    extra={"apply_result": apply_res, "collaboration_stage": stages,
                           "stage3_state_saved": False, "write_calls": apply_res.get("write_calls"),
                           "applied": False, "delivered": False})
            apply_summary = {
                "ok": True, "status": apply_res.get("status"),
                "applied": bool(apply_res.get("applied")),
                "write_calls": int(apply_res.get("write_calls") or 0),
                "readbacks_ok": bool((apply_res.get("readbacks") or {}).get("doc_verify", {}).get("ok")),
                "owner_name": apply_res.get("owner_name"),
                "owner_source": apply_res.get("owner_source"),
            }
            state_s5["apply_result"] = apply_summary
        self._save_staged_state(state_s5, path)
        write_calls = int((apply_summary or {}).get("write_calls") or 0)
        out = {
            "ok": True, "status": "awaiting_user_confirmation", "stage": "author_or_update",
            "mode": "stage_apply" if mode == "apply" else "stage_validate",
            "collaboration_stage": stages, "workflow_id": workflow_id,
            "state_stage": state_s5["stage"], "state_version": state_s5["version"],
            "content_hash": state_s5["draft_sha256"], "state_file": str(path),
            "canonical_content": {"support_files": support_files,
                                  "final_model_hash": model_hash,
                                  "final_model_source": model_source},
            "support_files_sha256": state_s5["support_files_sha256"],
            "guard": guard, "final_quality": final_quality, "stage_quality": final_quality,
            "qc_evaluation": qc_eval, "evaluation": qc_eval.get("evaluation"),
            "apply_result": apply_summary,
            "awaiting_confirmation": {
                "stage": stages, "scope": _STAGE_CONFIRM_SCOPES[stages], "workflow_id": workflow_id,
                "state_version": state_s5["version"], "content_hash": state_s5["draft_sha256"],
                "final_model_hash": model_hash,
                "required": {"confirmed_by": "真实用户/业务负责人姓名",
                             "confirm_role": "user|business_owner（默认 user）",
                             "confirm_evidence": "用户确认原文/工单/消息号"},
                "how": "最终全量质检已通过；请由真实用户/业务负责人在 finalize 请求中提供 confirm_by/confirm_role/confirm_evidence 封板；AI 不得代确认",
            },
            "next_action": _cs.next_action(state_s5)
            + " 最终确认后调用 finalize（confirm_by + confirm_evidence 由真实用户/业务负责人提供）。",
            "write_calls": write_calls,
            "online_writes": write_calls if apply_summary else 0,
            "dry_run": mode != "apply",
            "applied": bool((apply_summary or {}).get("applied")),
            "delivered": False,
            "deferred_as_pass": False, "final_quality_pass": True,
        }
        if apply_summary and apply_summary.get("owner_name"):
            out["owner_name"] = apply_summary.get("owner_name")
        if apply_summary and apply_summary.get("owner_source"):
            out["owner_source"] = apply_summary.get("owner_source")
        return out

    def _confirm_staged(self, req: Mapping[str, Any], stage: str,
                        workflow_id: str) -> dict[str, Any]:
        if not workflow_id:
            raise self._stage_error(
                "collaboration", "STAGE_WORKFLOW_ID_REQUIRED",
                "阶段确认需要 workflow_id/process_code 定位三阶段记录；零写入", blocked=True)
        state, path = self._load_staged_state(workflow_id)
        if state is None:
            raise self._stage_error(
                "collaboration", "STAGE_STATE_NOT_FOUND",
                f"未找到 workflow_id={workflow_id!r} 的三阶段记录，无法确认；零写入",
                blocked=True, extra={"workflow_id": workflow_id})
        conf = self._validate_human_confirmation(req)
        expected = {
            "stage1": (_cs.S1_DRAFT, _cs.S2_ENRICH, "confirmation"),
            "stage2": (_cs.S3_ENRICHED, _cs.S4_SUPPORT, "non_support_confirmation"),
            "stage3": (_cs.S5_SUPPORT, _cs.S6_CONFIRMED, "confirmation"),
        }[stage]
        awaiting, next_stage, stored_key = expected
        cur = str(state.get("stage") or "")
        if cur == awaiting:
            try:
                if stage == "stage1":
                    state_next = _cs.confirm_four_parts(state, confirmed_by=conf["confirmed_by"],
                                                        evidence=conf["evidence"])
                elif stage == "stage2":
                    state_next = _cs.confirm_non_support(state, confirmed_by=conf["confirmed_by"],
                                                         evidence=conf["evidence"])
                else:
                    state_next = _cs.confirm_final(state, confirmed_by=conf["confirmed_by"],
                                                   evidence=conf["evidence"])
            except _cs.CollaborationStateError as exc:
                raise self._stage_error("collaboration", exc.code, exc.message, blocked=True,
                                        extra={"workflow_id": workflow_id, "current_state_stage": cur}) from None
            self._save_staged_state(state_next, path)
            return {
                "ok": True, "status": "confirmed", "stage": "author_or_update",
                "mode": "stage_validate", "collaboration_stage": stage,
                "confirmed_stage": stage, "workflow_id": workflow_id,
                "state_stage": state_next["stage"], "state_version": state_next["version"],
                "content_hash": state_next["draft_sha256"], "state_file": str(path),
                "confirmation": {
                    "scope": _STAGE_CONFIRM_SCOPES[stage],
                    "confirmed_by": conf["confirmed_by"], "role": conf.get("role"),
                    "confirmed_at": conf.get("confirmed_at") or "",
                    "version": state_next["version"], "content_hash": state_next["draft_sha256"],
                },
                "next_action": _cs.next_action(state_next),
                "write_calls": 0, "online_writes": 0, "dry_run": True,
                "applied": False, "delivered": False,
            }
        if cur == next_stage:
            stored = state.get(stored_key) if isinstance(state.get(stored_key), Mapping) else {}
            if (str(stored.get("confirmed_by") or "") == conf["confirmed_by"]
                    and str(stored.get("evidence") or "") == conf["evidence"]):
                return {
                    "ok": True, "status": "already_confirmed", "stage": "author_or_update",
                    "mode": "stage_validate", "collaboration_stage": stage,
                    "confirmed_stage": stage, "workflow_id": workflow_id,
                    "state_stage": cur, "state_version": state.get("version"),
                    "content_hash": state.get("draft_sha256"), "state_file": str(path),
                    "next_action": _cs.next_action(state),
                    "write_calls": 0, "online_writes": 0, "dry_run": True,
                    "applied": False, "delivered": False,
                }
            raise self._stage_error(
                "collaboration", "STAGE_NOT_AWAITING_CONFIRMATION",
                f"阶段 {stage} 已由其他确认记录确认，当前确认人与证据不一致；不覆盖已记录确认；零写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur})
        raise self._stage_error(
            "collaboration", "STAGE_MISMATCH",
            f"当前阶段 {cur} 不等待 {stage} 确认；请按阶段1→确认→阶段2→确认→阶段3→最终确认顺序推进；零写入",
            blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur,
                                 "requested_stage": stage})

    def _op_author_staged(self, req: Mapping[str, Any], allow_write: bool, job_id: str) -> dict[str, Any]:
        """Formal three-stage entry guarded by the same per-doc write lock."""
        lock = None
        try:
            stage = _normalize_stage(req.get("stage"))
            action_raw = str(req.get("action") or "submit").strip().lower()
            action = "confirm" if action_raw in ("confirm", "confirm_stage") else action_raw
            if stage is not None and action == "submit":
                if self._staged_author_mode(req, stage, action, allow_write) == "apply":
                    try:
                        _, _, tokens, _ = self._staged_online_binding(req)
                    except EntryError as exc:
                        exc.extra.setdefault("write_calls", 0)
                        exc.extra.setdefault("online_writes", 0)
                        exc.extra.setdefault("applied", False)
                        exc.extra.setdefault("delivered", False)
                        exc.extra.setdefault("stage_state_saved", False)
                        raise
                    from .write_lock import ConcurrentWriteError as _ConcurrentWriteError
                    from .write_lock import WriteLock as _WriteLock
                    from .write_lock import copy_lock_key as _copy_lock_key
                    try:
                        lock = _WriteLock(_copy_lock_key(tokens),
                                          owner=f"{job_id}:staged:{os.getpid()}")
                        lock.acquire()
                    except _ConcurrentWriteError as exc:
                        raise self._stage_error(
                            "write_lock", "CONCURRENT_APPLY_IN_PROGRESS",
                            "同一测试副本正在被另一作业写入，已停止且零写入；请等待现有作业完成并读取其回执，禁止重复/并发写入",
                            extra={"lock": exc.info, "stage_writes": 0,
                                   "stage_state_saved": False}) from exc
            return self._op_author_staged_unlocked(req, allow_write, job_id)
        finally:
            if lock is not None:
                lock.release()

    def _op_author_staged_unlocked(self, req: Mapping[str, Any], allow_write: bool, job_id: str) -> dict[str, Any]:
        raw_stage = req.get("stage")
        stage = _normalize_stage(raw_stage)
        if stage is None:
            raise self._stage_error(
                "collaboration", "STAGE_REQUIRED",
                "三阶段模式需要明确 stage=1|2|3（或 stage1/stage2/stage3）；不接受空/未知阶段；未推进、零写入",
                extra={"requested_stage": raw_stage})
        action_raw = str(req.get("action") or "submit").strip().lower()
        action = "confirm" if action_raw in ("confirm", "confirm_stage") else action_raw
        if action not in ("submit", "confirm"):
            raise EntryError("request", "INVALID_ARGUMENTS",
                             "三阶段 action 仅支持 submit（默认）或 confirm")
        mode = self._staged_author_mode(req, stage, action, allow_write)
        workflow_id = self._staged_workflow_id(req)
        if action == "confirm":
            return self._confirm_staged(req, stage, workflow_id)
        try:
            binding, cfg, tokens, cfg_path = self._staged_online_binding(req)
        except EntryError as exc:
            exc.extra.setdefault("write_calls", 0)
            exc.extra.setdefault("online_writes", 0)
            exc.extra.setdefault("applied", False)
            exc.extra.setdefault("delivered", False)
            exc.extra.setdefault("stage_state_saved", False)
            raise
        if not workflow_id:
            workflow_id = self._staged_workflow_id(req, cfg)
        existing: Mapping[str, Any] | None = None
        path: Path
        if workflow_id:
            existing, path = self._load_staged_state(workflow_id)
        else:
            path = self._collab_state_path("flow")
        if stage == "stage1":
            if existing is not None:
                cur = str(existing.get("stage") or "")
                if cur == _cs.S1_DRAFT:
                    self._assert_state_binding(existing, binding)
                else:
                    raise self._stage_error(
                        "collaboration", "STAGE_SEQUENCE_VIOLATION",
                        f"该流程已处于 {cur}（阶段1已确认或已推进）；重新提交阶段1会作废旧确认，当前不自动重置；零写入",
                        blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": cur})
            if not workflow_id:
                raise self._stage_error(
                    "collaboration", "STAGE_WORKFLOW_ID_REQUIRED",
                    "阶段1需要 workflow_id/process_code（或 config 的 process_id/run_id_name）标识唯一流程与状态文件；零写入")
            if existing is None:
                path = self._collab_state_path(workflow_id)
            return self._submit_stage1(req, binding, workflow_id, path, existing,
                                       mode=mode, job_id=job_id, cfg=cfg, tokens=tokens,
                                       cfg_path=cfg_path)
        if not workflow_id:
            matches = self._find_staged_states_for_doc(binding["document_token"])
            if len(matches) == 1:
                path, existing = matches[0]
                workflow_id = str(existing.get("process_code") or "")
            elif len(matches) > 1:
                raise self._stage_error(
                    "collaboration", "STAGE_STATE_AMBIGUOUS",
                    "同一在线文档存在多条三阶段记录；请显式传 workflow_id；零写入", blocked=True)
        if not workflow_id or existing is None:
            raise self._stage_error(
                "collaboration", "STAGE_CONFIRMATION_REQUIRED",
                f"未找到可推进到{stage}的三阶段记录：阶段1四部分尚未提交/确认；无确认不得越阶段，零阶段写入；零在线写入",
                blocked=True, extra={"workflow_id": workflow_id, "current_state_stage": None,
                                     "required_confirmation": "stage1" if stage == "stage2" else "stage1+stage2",
                                     "stage_writes": 0})
        self._assert_state_binding(existing, binding)
        self._assert_same_copy_tokens(existing, binding, tokens, require=())
        path = self._collab_state_path(workflow_id)
        if stage == "stage2":
            return self._submit_stage2(
                req, existing, path, workflow_id, mode=mode, job_id=job_id, cfg=cfg,
                tokens=tokens, cfg_path=cfg_path)
        return self._submit_stage3(req, existing, path, workflow_id, allow_write, job_id, mode)

    def _op_author_impl(self, req: Mapping[str, Any], allow_write: bool, job_id: str, *,
                        _preloaded_model: Any = None, _preloaded_config: Any = None,
                        _preloaded_schema: Any = None) -> dict[str, Any]:
        """Formal author entry with a cross-process per-copy write lock.

        Only write modes take the lock; read-only validate/dry_run never block.
        The lock is keyed by the document token in a shared directory so
        sessions using different state_dir/support/scene tokens still exclude
        each other for the same document.
        """
        raw_mode = req.get("mode")
        mode = ("apply" if allow_write else "dry_run") if raw_mode is None or str(raw_mode).strip() == "" else str(raw_mode).strip().lower()
        write_mode = bool(allow_write) and mode in ("apply", "new", "revise")
        if not write_mode:
            return self._op_author_impl_unlocked(
                req, allow_write, job_id, _preloaded_model=_preloaded_model,
                _preloaded_config=_preloaded_config, _preloaded_schema=_preloaded_schema)
        tokens: Any = None
        try:
            if _preloaded_config is not None:
                _, _, tokens = self._load_testbed_config_obj(_preloaded_config)
            elif req.get("testbed_config"):
                _, _, tokens = self._load_testbed_config(req.get("testbed_config"), require=())
        except Exception:
            tokens = None
        if not tokens:
            return self._op_author_impl_unlocked(
                req, allow_write, job_id, _preloaded_model=_preloaded_model,
                _preloaded_config=_preloaded_config, _preloaded_schema=_preloaded_schema)
        from .write_lock import ConcurrentWriteError as _ConcurrentWriteError
        from .write_lock import WriteLock as _WriteLock
        from .write_lock import copy_lock_key as _copy_lock_key
        try:
            lock = _WriteLock(_copy_lock_key(tokens), owner=f"{job_id}:{os.getpid()}")
            lock.acquire()
        except _ConcurrentWriteError as exc:
            raise EntryError(
                "write_lock", "CONCURRENT_APPLY_IN_PROGRESS",
                "同一测试副本正在被另一作业写入，已停止且零写入；请等待现有作业完成并读取其回执，禁止重复/并发写入",
                error_code="CONCURRENT_APPLY_IN_PROGRESS",
                extra={"write_calls": 0, "applied": False, "delivered": False,
                       "online_writes": 0, "lock": exc.info},
            ) from exc
        try:
            return self._op_author_impl_unlocked(
                req, allow_write, job_id, _preloaded_model=_preloaded_model,
                _preloaded_config=_preloaded_config, _preloaded_schema=_preloaded_schema)
        finally:
            lock.release()

    def _op_author_impl_unlocked(self, req: Mapping[str, Any], allow_write: bool, job_id: str, *,
                        _preloaded_model: Any = None, _preloaded_config: Any = None,
                        _preloaded_schema: Any = None) -> dict[str, Any]:
        _t_start = time.monotonic()
        _last_lap = [_t_start]
        timings_ms: dict[str, int] = {}

        def _lap(name: str) -> None:
            now = time.monotonic()
            timings_ms[name] = timings_ms.get(name, 0) + int(round((now - _last_lap[0]) * 1000))
            _last_lap[0] = now

        if _preloaded_schema is not None:
            req = dict(req)
            req["template_schema"] = _preloaded_schema
        from .schema_guard import capture_schema as _capture_schema
        raw_mode = req.get("mode")
        if raw_mode is None or str(raw_mode).strip() == "":
            mode = "apply" if allow_write else "dry_run"
        else:
            mode = str(raw_mode).strip().lower()
        aliases = {"validate": "validate_only", "validate_only": "validate_only",
                   "dry_run": "dry_run", "new": "new", "revise": "revise",
                   "apply": "apply", "write": "apply", "new_or_revise": "new"}
        if mode not in aliases:
            raise EntryError("request", "INVALID_ARGUMENTS",
                             "author_or_update mode 仅支持 validate_only / dry_run / apply / new / revise")
        mode = aliases[mode]
        if mode in ("new", "revise"):
            mode = "apply" if allow_write else "dry_run"
        if mode == "apply" and not allow_write:
            raise EntryError("author_or_update", "WRITE_NOT_ALLOWED",
                             "实际写必须显式 --allow-write（allow_write=true）；默认请用 mode=dry_run",
                             extra={"write_calls": 0, "dry_run": True, "applied": False, "delivered": False})

        model = (_preloaded_model if _preloaded_model is not None
                 else self._load_flow_model(req.get("model_path"),
                                            req.get("model_content") if req.get("model_content") is not None else req.get("flow_model")))
        _normalize_model_activity_codes(model)
        # Human-facing 文件说明 responsible person: the current Feishu account
        # display name resolved from verified identity; only required for a
        # real apply (dry-run/validate never personalise or write). Never falls
        # back to "用户"/"流程专家"/nicknames; failure is a structured EntryError
        # before any online write.
        owner_name: str | None = None
        owner_source: str | None = None
        if mode == "apply":
            owner_identity = self._require_owner_identity(req)
            owner_name = owner_identity["name"]
            owner_source = owner_identity["source"]
        preflight = preflight_author_model(model)
        if not str(getattr(getattr(model, "process", None), "definition", "") or "").strip():
            raise EntryError(
                "quality_guard", "DEFINITION_REQUIRED",
                "模型业务定义为空：禁止沿用模板旧正文/占位内容交付；请从用户提供文件或初稿恢复真实业务定义后重试",
                error_code="DEFINITION_REQUIRED",
                extra={"write_calls": 0, "applied": False, "delivered": False,
                       "authoring_preflight": preflight},
            )
        report = QualityGuard(GuardPolicy.load_default()).check(model)
        guard = _guard_summary(report)
        violations_all = [v.to_dict() for v in list(report.violations)]
        if not report.ok or report.count:
            static_fail = build_static_evaluation(
                stage=3, active_violations=violations_all, deferred_count=0,
                final_quality_pass=False)
            qc_fail = {
                "schema": "flow.expert.final-qc/1.0",
                "status": "final_needs_improvement", "final_quality_pass": False,
                "stage_quality_pass": False, "active_count": int(report.count or 0),
                "deferred_count": 0, "deferred_as_pass": False,
                "deferred_not_pass": True,
                "evaluation": static_fail.get("evaluation"),
                "evaluation_sections": static_fail.get("evaluation_sections"),
                "static_evaluation": static_fail.get("static_evaluation"),
            }
            raise EntryError(
                "quality_guard", "QUALITY_VIOLATIONS",
                f"模型存在 {report.count} 项质量违规，已停止：未生成写计划、零写入；请先修复模型",
                error_code="QUALITY_VIOLATIONS",
                extra={"guard": guard,
                       "violations": violations_all[:50],
                       "qc_evaluation": qc_fail,
                       "evaluation": static_fail.get("evaluation"),
                       "evaluation_sections": static_fail.get("evaluation_sections"),
                       "static_evaluation": static_fail.get("static_evaluation"),
                       "write_calls": 0, "applied": False, "delivered": False,
                       "preflight": preflight, "authoring_preflight": preflight},
            )
        model_summary = model.summary()

        if mode == "validate_only":
            out: dict[str, Any] = {
                "ok": True, "status": "validated", "stage": "validate_only",
                "mode": mode, "flow": {"process_code": model_summary.get("process_code"),
                                       "process_name": model_summary.get("process_name")},
                "model": model_summary, "guard": guard, "write_calls": 0,
                "dry_run": True, "applied": False, "delivered": False,
                "needs_review": [],
                "authoring_preflight": preflight,
            }
            # If a template schema is supplied/resolvable, also build the pure plan.
            cfg_path = cfg = None
            if req.get("testbed_config"):
                cfg_path, cfg, _tokens = self._load_testbed_config(req.get("testbed_config"), require=())
            schema = self._resolve_template_schema(req, cfg_path, cfg)
            if schema is not None:
                plan = build_write_plan(model, schema)
                out["plan"] = {
                    "status": plan.get("status"), "ok": bool(plan.get("ok")),
                    "plan_sha256": plan.get("plan_sha256"), "summary": plan.get("summary"),
                    "needs_review": plan.get("needs_review") or [],
                    "advisories": len(plan.get("advisories") or []),
                }
            return out

        if _preloaded_config is not None:
            cfg_path = None
            cfg, tokens = self._load_testbed_config_obj(_preloaded_config)
        else:
            cfg_path, cfg, tokens = self._load_testbed_config(req.get("testbed_config"))
        # User-confirmed naming rule: official applies must use process name +
        # template name (e.g. XX流程文件 / XX流程场景清单 / XX流程支撑文件).
        if mode == "apply" and allow_write:
            self._validate_formal_deliverable_names(cfg, getattr(getattr(model, "process", None), "name", ""))
        schema = self._resolve_template_schema(req, cfg_path, cfg)
        if schema is None:
            raise EntryError("template_schema", "TEMPLATE_SCHEMA_REQUIRED",
                             "未找到模板 SchemaGuard capture；请传 --template-schema 或在 config 同目录提供 schema_expected.json")
        runtime_schema_baseline = None
        if mode in ("apply", "dry_run"):
            from .schema_lifecycle import load_runtime_baseline
            try:
                runtime_schema_baseline = load_runtime_baseline(self.state_dir, tokens)
            except Exception as exc:  # corrupt/mismatched baseline must fail closed
                raise EntryError("template_schema", "RUNTIME_SCHEMA_BASELINE_INVALID",
                                 f"新副本运行schema基线不可用：{str(exc)[:160]}",
                                 extra={"write_calls": 0, "applied": False})
            if runtime_schema_baseline is not None:
                schema = runtime_schema_baseline["schema"]
        initial_template_schema = copy.deepcopy(schema)
        policy = _policy_from_schema(schema)
        # Runtime captures must classify content-dependent merges on the
        # actual data tabs from the template (never fixed 「文件说明」). An empty
        # default data_area_tabs would misfile dynamic BI/L6 merges as config.
        runtime_capture_policy = policy
        if policy is not None:
            from .schema_guard import SchemaPolicy
            _fixed_title = "文件说明"
            _data_titles = tuple(
                str(t.get("title")).strip()
                for t in ((initial_template_schema.get("support") or {}).get("tabs") or [])
                if isinstance(t, Mapping) and str(t.get("title") or "").strip()
                and str(t.get("title")).strip() != _fixed_title
            )
            runtime_capture_policy = SchemaPolicy(
                data_area_tabs=_data_titles, data_start_row=policy.data_start_row,
                dv_max_rows=policy.dv_max_rows, require_column_widths=policy.require_column_widths,
                compare_grid_rows=policy.compare_grid_rows,
            )
        plan = build_write_plan(model, schema)
        plan_summary = {
            "status": plan.get("status"), "ok": bool(plan.get("ok")),
            "plan_sha256": plan.get("plan_sha256"), "summary": plan.get("summary"),
            "needs_review": plan.get("needs_review") or [],
            "advisories": plan.get("advisories") or [],
            "write_ops": (plan.get("summary") or {}).get("write_ops"),
        }
        if not plan.get("ok") or plan.get("status") != "ready":
            raise EntryError("projector", "PLAN_NEEDS_REVIEW",
                             "projector 写计划不是 ready（存在待确认/阻断项）；未执行任何写入",
                             error_code="PLAN_NEEDS_REVIEW",
                             extra={"plan": plan_summary, "write_calls": 0, "applied": False,
                                    "delivered": False, "needs_review": plan.get("needs_review") or []})
        if mode == "apply":
            self._assert_new_copy_target(cfg_path, cfg, tokens)

        adapter = self._make_adapter(req)
        doc, support, scene = tokens.get("doc"), tokens.get("support"), tokens.get("scene")

        # Scene source bridge (opt-in, fail-closed): only for a NEW-copy testbed
        # that explicitly proves a new copy AND is reached through an injected
        # adapter path. Everything else keeps the legacy write path unchanged.
        scene_bridge_eligibility: dict[str, Any] = {"eligible": False, "reason": "adapter_not_injected"}
        # The formal host/CLI entry reaches this method with the concrete
        # provider adapter constructed by _make_adapter (no adapter_factory).
        # Treat that real path as writable while still rejecting read-only
        # adapters and test doubles unless explicitly injected via adapter_factory.
        writable_formal_adapter = is_formal_writable_adapter(adapter)
        # ADR-0007 / R-FLOW-001: the template's blank 3.2 artboard is only a
        # container. Every formal apply must render the flowchart through the
        # single DiagramPort, pass the complete vendor audit, and later embed +
        # read back the real PNG. Fail closed before ANY online write.
        diagram_required = bool(mode == "apply" and (writable_formal_adapter or self.diagram_renderer is not None))
        mandatory_diagram: dict[str, Any] | None = None
        if diagram_required:
            _diag_dir = self.state_dir / "author_apply_diagram" / str(job_id).replace("/", "_").replace("\\", "_")
            mandatory_diagram = self._run_stage_diagram(model.to_dict(), _diag_dir)
            if not mandatory_diagram.get("ok"):
                reason = str(mandatory_diagram.get("reason") or "DIAGRAM_NOT_READY")
                raise EntryError(
                    "diagram", "DIAGRAM_AUDIT_NOT_READY",
                    "流程图强制门禁未通过：模板3.2空白画板不得交付；真实生成/完整审图未通过或未产出可嵌入PNG，已停止，零在线写入",
                    error_code="DIAGRAM_AUDIT_NOT_READY",
                    extra={"diagram": mandatory_diagram, "write_calls": 0, "applied": False,
                           "delivered": False, "online_writes": 0, "diagram_required": True,
                           "remediation_hint": "按完整图审失败规则修正业务模型（包括活动顺序、不规范的并行分叉/判断分支）；不要手调坐标或布局提示、不要读取或修改流程专家源码来绕过门禁；疑似引擎缺陷请用flow_expert_feedback登记并附job_id。"},
                )
        _lap("diagram_gate")
        if (self.adapter_factory is not None and callable(self.adapter_factory)) or writable_formal_adapter:
            scene_bridge_eligibility = _bridge_eligibility(
                cfg, tokens=tokens, adapter_injected=True,
                protected_tokens=_collect_protected_tokens(cfg),
            )
        scene_bridge_enabled = bool(scene_bridge_eligibility.get("eligible"))
        scene_bridge_output: dict[str, Any] | None = None

        # New-copy schema lifecycle (ADR-0001): certify a runtime baseline only
        # from a fully verified product-owned support normalization. Initial
        # template schema remains the provenance baseline; arbitrary actual
        # state is never accepted.
        deferred_pre_normalization = False
        pending_doc_resize_audit: dict[str, Any] | None = None
        if (mode == "apply" and scene_bridge_enabled and runtime_schema_baseline is None
                and hasattr(getattr(adapter, "client", None), "api_data")):
            from .support_format import format_support_after_write
            from .schema_guard import capture_schema
            from .schema_lifecycle import certify_support_normalization, persist_runtime_baseline
            try:
                boot_format = format_support_after_write(
                    adapter, {"doc": doc, "support": support, "scene": scene}, model,
                    allow_write=True, personalize_file_info=True,
                    revision_date=dt.date.today().isoformat(),
                    owner_name=owner_name,
                )
                actual_schema = capture_schema(adapter, doc, support, policy=runtime_capture_policy)
                record = certify_support_normalization(
                    initial_schema=initial_template_schema, actual_schema=actual_schema,
                    format_result=boot_format, tokens=tokens,
                    model_content_hash=(model.content_hash() if hasattr(model, "content_hash") else ""),
                )
                persist_runtime_baseline(self.state_dir, record)
                runtime_schema_baseline = record
                schema = actual_schema
                policy = _policy_from_schema(schema)
            except Exception as exc:  # noqa: BLE001 - fail closed before main writer
                fr = locals().get("boot_format") if isinstance(locals().get("boot_format"), Mapping) else {}
                vr = fr.get("verify") if isinstance(fr.get("verify"), Mapping) else {}
                rules = vr.get("rules") if isinstance(vr.get("rules"), Mapping) else {}
                # A truly blank template still contains old template example
                # data. R06-R08 can only pass after the formal writer projects
                # the model's content. Defer certification to the staged
                # writer path; every other failure remains fail-closed here.
                if (fr.get("ok") is False and not vr.get("before_after_issues")
                        and isinstance(rules.get("R05"), Mapping) and rules["R05"].get("ok") is True
                        and any(isinstance(rules.get(k), Mapping) and rules[k].get("ok") is not True
                                for k in ("R06", "R07", "R08"))):
                    deferred_pre_normalization = True
                else:
                    raise EntryError(
                        "template_schema", "RUNTIME_SCHEMA_BASELINE_NOT_CERTIFIED",
                        f"新副本支撑规范化未通过认证，未建立运行schema基线：{str(exc)[:180]}",
                        extra={"support_normalization": {
                            "ok": fr.get("ok"), "rules": {k: (v or {}).get("ok") for k, v in (vr.get("rules") or {}).items()},
                            "rule_issues": {k: (v or {}).get("issues") for k, v in (vr.get("rules") or {}).items()
                                            if isinstance(v, Mapping) and v.get("ok") is not True},
                            "before_after_issues": vr.get("before_after_issues"),
                            "write_calls": fr.get("content_write_calls"),
                        }, "applied": False},
                    )

        def _scene_bridge_call(allow_write: bool) -> dict[str, Any]:
            from .scene_writer import execute_scene_plan as _execute_scene_plan
            return _bridge_run(
                model, adapter, str(scene or ""),
                execute_fn=_execute_scene_plan,
                cfg=cfg, tokens=tokens, adapter_injected=True, allow_write=allow_write,
                protected_tokens=_collect_protected_tokens(cfg),
            )

        # ------------------------------------------------------------------
        # dry-run: real SchemaGuard + live read + plan assessment, zero write
        # ------------------------------------------------------------------
        if mode == "dry_run":
            wr_plan = _bridge_plan_without_scene(plan) if scene_bridge_enabled else plan
            wr = execute_plan(
                adapter, doc, support, scene, wr_plan, schema,
                dry_run=True, allow_content_write=False, state_dir=None,
                policy=policy, run_id=job_id, external_doc_tables=True,
            )
            wr_dict = wr.to_dict()
            wr_summary = {
                "status": wr.status, "ok": bool(wr.ok), "dry_run": bool(wr.dry_run),
                "write_calls": int(wr.write_calls or 0),
                "schema_decision": (wr.schema_gate.get("pre") or {}).get("decision"),
                "schema_violations": len((wr.schema_gate.get("pre") or {}).get("violations") or []),
                "schema_pending": len((wr.schema_gate.get("pre") or {}).get("pending") or []),
                "ops": [{"scope": a.get("scope"), "action": a.get("action"), "sheet": a.get("sheet")}
                        for a in (wr.ops or [])],
                "pending": copy.deepcopy(wr.pending),
                "risk_codes": sorted({r.get("code") for r in (wr.risk_list or []) if r.get("code")}),
                "error": wr.error,
            }
            if not wr.ok:
                err = wr.error or {}
                code = str(err.get("code") or wr.status or "WRITER_FAILED").upper()
                raise EntryError("write_executor", code,
                                 "support/scene 只读 dry-run 被门禁或读取失败拦截；零写入。请检查 schema/告警明细",
                                 error_code=code,
                                 extra={"writer": wr_summary, "plan": plan_summary,
                                        "write_calls": 0, "dry_run": True, "applied": False,
                                        "delivered": False})
            actual_doc = read_doc_document(adapter, doc)
            doc_plan = build_doc_table_plan(model, schema=schema, actual_doc_readback=actual_doc)
            doc_plan_summary = {
                "status": doc_plan.status, "ok": bool(doc_plan.ok),
                "plan_sha256": doc_plan.plan_sha256, "summary": doc_plan.summary,
                "needs_review": doc_plan.needs_review or [],
                "advisories": doc_plan.advisories or [],
            }
            doc_dry_summary: dict[str, Any] = {"status": "not_run", "ok": False}
            doc_issues: list[Any] = []
            needs_review: list[Any] = list(plan_summary["needs_review"]) + list(doc_plan.needs_review or [])
            if doc_plan.ok:
                dd = execute_doc_plan(adapter, doc, doc_plan.to_dict(), schema, dry_run=True)
                doc_dry_summary = {
                    "status": dd.status, "ok": bool(dd.ok), "dry_run": bool(dd.dry_run),
                    "stats": dd.stats, "issues": dd.issues,
                    "schema_before": (dd.schema_guard.get("before") or {}).get("decision"),
                    "changed_cells": len(dd.changes),
                    "changed": [{k: c.get(k) for k in ("table", "row", "col", "header", "field")}
                                for c in dd.changes[:50]],
                }
                doc_issues = list(dd.issues or [])
                needs_review.extend(doc_issues)
            else:
                needs_review.extend(doc_plan.needs_review or [])
            # Writer pending entries for doc.* are handled by doc_writer above; only
            # report a scene structural limitation when scene actually needs changes.
            scene_updates = [a for a in (wr.ops or [])
                             if a.get("scope") == "scene" and a.get("action") == "update"]
            if scene_updates:
                for p in wr.pending or []:
                    if p.get("scope") == "scene":
                        needs_review.append({"scope": "scene", "code": p.get("code"),
                                             "message": p.get("message")})
            bridge_ok = True
            if scene_bridge_enabled:
                sb = _scene_bridge_call(False)
                scene_bridge_output = _bridge_summarize(sb)
                bridge_ok = bool(
                    sb.get("ok") and sb.get("dry_run") is True
                    and int(sb.get("write_calls") or 0) == 0
                )
                if not bridge_ok:
                    needs_review.append({
                        "scope": "scene",
                        "code": "SCENE_BRIDGE_" + str(sb.get("reason") or "PREFLIGHT_FAILED").upper(),
                        "message": str((sb.get("error") or {}).get("message") or "场景重建写前 dry-run 未通过"),
                    })
            overall_ok = bool(wr.ok and doc_plan.ok and doc_dry_summary.get("ok")
                              and not needs_review and bridge_ok)
            _would_change = [a["scope"] for a in wr.ops if a.get("action") == "update"]
            if scene_bridge_enabled and ((scene_bridge_output or {}).get("preflight") or {}).get("would_write"):
                _would_change.append("scene")
            out = {
                "ok": overall_ok,
                "status": "dry_run" if overall_ok else "needs_review",
                "stage": "author_or_update",
                "mode": "dry_run",
                "flow": {"process_code": model_summary.get("process_code"),
                         "process_name": model_summary.get("process_name")},
                "model": model_summary,
                "guard": guard,
                "plan": {k: v for k, v in plan_summary.items() if k != "advisories"},
                "plan_advisories_count": len(plan_summary["advisories"]),
                "doc_plan": doc_plan_summary,
                "writer": wr_summary,
                "doc_dry_run": doc_dry_summary,
                "readbacks": {
                    "doc_token": doc,
                    "support_token": support,
                    "scene_token": scene,
                    "doc_revision": actual_doc.get("revision_id"),
                    "doc_table_count": len(actual_doc.get("tables") or []),
                    "doc_checksum_before_write": None,
                    "doc_changed_cells": doc_dry_summary.get("changed_cells"),
                    "writer_content_hash_before": wr.before.get("readback_hash"),
                    "would_change_scopes": _would_change,
                },
                "write_calls": int(wr.write_calls or 0) + int((scene_bridge_output or {}).get("write_calls") or 0),
                "dry_run": True,
                "applied": False,
                "delivered": False,
                "needs_review": needs_review,
                "pending": wr.pending,
                "authoring_preflight": preflight,
            }
            if scene_bridge_output is not None:
                out["scene_bridge"] = scene_bridge_output
            if not overall_ok:
                out["reason"] = "DRY_RUN_NEEDS_REVIEW"
                out["hint"] = "dry-run 发现待确认项或步骤未通过；零写入，请查看 needs_review/pending/doc_dry_run"
                out["error_code"] = "DRY_RUN_NEEDS_REVIEW"
            return out

        # ------------------------------------------------------------------
        # apply (explicit allow_write + verified NEW copy)
        # ------------------------------------------------------------------
        # First-run new-copy template normalization: expand/trim protected doc
        # tables to model size through the product resize planner, then extend
        # the certified runtime schema baseline with the verified plan/receipt.
        if (mode == "apply" and scene_bridge_enabled
                and hasattr(getattr(adapter, "client", None), "api_data")):
            from .doc_table_resize import (
                plan_doc_table_resize, execute_doc_table_resize,
            )
            from .schema_guard import capture_schema as _capture_schema
            from .schema_lifecycle import (
                certify_owned_doc_resize, persist_runtime_baseline, build_doc_resize_audit,
            )
            # Table block ids are per-document and change on copy. Always plan
            # against the live captured schema of THIS new copy, never a static
            # expected-schema snapshot from another document (stale block ids
            # caused not-found errors on real user copies).
            resize_live_schema = _capture_schema(
                adapter, doc, support, policy=runtime_capture_policy)
            resize_plan = plan_doc_table_resize(
                model, resize_live_schema, doc_token=doc,
                protected_tokens=_collect_protected_tokens(cfg),
            )
            resize_has_ops = any(
                bool((t or {}).get("operations")) for t in (resize_plan.get("tables") or [])
                if isinstance(t, Mapping)
            )
            if resize_plan.get("status") == "ready" and resize_has_ops:
                pre = execute_doc_table_resize(resize_plan, None, dry_run=True)
                if pre.get("ok") is not True:
                    raise EntryError("template_normalize", "DOC_RESIZE_DRY_RUN_FAILED",
                                     "新副本文档表扩缩计划dry-run失败；未执行主写入",
                                     extra={"applied": False, "write_calls": 0})
                rres = execute_doc_table_resize(resize_plan, adapter, dry_run=False)
                if rres.get("ok") is not True or rres.get("remaining"):
                    raise EntryError("template_normalize", "DOC_RESIZE_APPLY_FAILED",
                                     "新副本文档表扩缩未完整执行；不继续author主写入",
                                     extra={"applied": False, "completed": len(rres.get("completed") or []),
                                            "remaining": len(rres.get("remaining") or [])})
                pending_doc_resize_audit = build_doc_resize_audit(resize_plan, rres)
                fresh_schema = _capture_schema(adapter, doc, support, policy=runtime_capture_policy)
                if runtime_schema_baseline is not None:
                    runtime_schema_baseline = certify_owned_doc_resize(
                        runtime_schema_baseline, actual_schema=fresh_schema,
                        resize_plan=resize_plan, resize_result=rres,
                    )
                    persist_runtime_baseline(self.state_dir, runtime_schema_baseline)
                schema = fresh_schema
                policy = _policy_from_schema(schema)
        actual_doc_before = read_doc_document(adapter, doc)
        doc_plan = build_doc_table_plan(model, schema=schema, actual_doc_readback=actual_doc_before)
        doc_plan_summary = {
            "status": doc_plan.status, "ok": bool(doc_plan.ok),
            "plan_sha256": doc_plan.plan_sha256, "summary": doc_plan.summary,
            "needs_review": doc_plan.needs_review or [],
            "advisories": doc_plan.advisories or [],
        }
        if not doc_plan.ok:
            raise EntryError("doc_writer", "DOC_PLAN_NEEDS_REVIEW",
                             "文档四表计划不是 ready；为避免部分写入，本次零写入（support/scene/doc 均未写）",
                             error_code="DOC_PLAN_NEEDS_REVIEW",
                                 extra={"plan": plan_summary, "doc_plan": doc_plan_summary,
                                        "needs_review": doc_plan.needs_review or [],
                                        "write_calls": 0, "applied": False, "delivered": False})
        if scene_bridge_enabled:
            pre_sb = _scene_bridge_call(False)
            if not (pre_sb.get("ok") and pre_sb.get("dry_run") is True
                    and int(pre_sb.get("write_calls") or 0) == 0):
                code = "SCENE_BRIDGE_" + str(pre_sb.get("reason") or "PREFLIGHT_FAILED").upper()
                raise EntryError(
                    "scene_bridge", code,
                    "场景重建写前 dry-run 未通过或出现非零写入调用；本次零写入（support/scene/doc 均未写）",
                    error_code=code,
                    extra={"scene_bridge": _bridge_summarize(pre_sb), "plan": plan_summary,
                           "doc_plan": doc_plan_summary, "write_calls": 0,
                           "applied": False, "delivered": False})
        work_state = self.state_dir / "author_write" / job_id
        wr_plan = _bridge_plan_without_scene(plan) if scene_bridge_enabled else plan
        first_run_live_override = None
        if (mode == "apply" and cfg.get("new_copy_proven") is True
                and runtime_schema_baseline is None):
            # First-run formatter may already have reshaped this new copy.
            # The writer must start from that live structure, while post-check
            # and independent R05-R08 certification still govern the result.
            first_run_live_override = _capture_schema(
                adapter, doc, support, policy=runtime_capture_policy)
        if os.environ.get("FLOW_EXPERT_TRACE_FIRST_RUN") == "1":
            Path(work_state).mkdir(parents=True, exist_ok=True)
            (Path(work_state) / "first_run_trace.json").write_text(json.dumps({
                "mode": mode, "new_copy_proven": cfg.get("new_copy_proven") is True,
                "scene_bridge_enabled": bool(scene_bridge_enabled),
                "runtime_baseline_present": runtime_schema_baseline is not None,
                "live_override_present": first_run_live_override is not None,
                "first_run_owned_pre": bool(first_run_live_override is not None),
            }, ensure_ascii=False), encoding="utf-8")
        wr = execute_plan(
            adapter, doc, support, scene, wr_plan, schema,
            dry_run=False, allow_content_write=True, state_dir=work_state,
            policy=policy, run_id=job_id, external_doc_tables=True,
            schema_expected_override=first_run_live_override,
            first_run_owned_pre=bool(first_run_live_override is not None),
        )
        _lap("support_write")
        wr_summary = {
            "status": wr.status, "ok": bool(wr.ok), "dry_run": bool(wr.dry_run),
            "no_op": bool(wr.no_op), "write_calls": int(wr.write_calls or 0),
            "schema_decision": (wr.schema_gate.get("post") or wr.schema_gate.get("pre") or {}).get("decision"),
            "pending": copy.deepcopy(wr.pending),
            "error": wr.error,
            "after_readback_hash": (wr.after or {}).get("readback_hash") if isinstance(wr.after, Mapping) else None,
        }
        if not wr.ok:
            err = wr.error or {}
            code = str(err.get("code") or wr.status or "WRITER_FAILED").upper()
            # Stage 2 of first-run normalization: the formal writer projected
            # model content and normalized support structure. Accept ONLY the
            # post-check's planned structural differences as a trigger to run
            # the independent R05-R08 certification, persist a per-copy runtime
            # baseline, then re-run the writer strictly under that baseline.
            viols = err.get("violations") if isinstance(err.get("violations"), list) else []
            pending_after = err.get("pending") if isinstance(err.get("pending"), list) else []
            def _owned_normalization_violation(v: Any) -> bool:
                if not isinstance(v, Mapping):
                    return False
                t = v.get("type")
                if t == "support_grid_rows_shrunk":
                    return True
                if t == "support_merges_config":
                    # Dynamic activity projections legitimately rebuild header
                    # merges; independent support_format R05-R08 must certify.
                    return True
                if t in ("support_dv_changed", "support_frozen_changed"):
                    # Owned normalization may resize dropdown ranges/freeze panes
                    # to the projected data region; R05-R08 verify final state.
                    return True
                return False
            if (code in ("SCHEMA_POST_CHECK_FAILED", "SCHEMA_VIOLATION")
                    and mode == "apply" and scene_bridge_enabled
                    and runtime_schema_baseline is None
                    and ((viols and all(_owned_normalization_violation(v) for v in viols))
                         or (not viols and pending_after
                             and all(isinstance(v, Mapping) and v.get("type") == "support_merges_data_area_mismatch"
                                     for v in pending_after)))):
                from .support_format import format_support_after_write
                from .schema_guard import capture_schema as _capture_schema
                from .schema_lifecycle import certify_support_normalization, persist_runtime_baseline
                stage2 = format_support_after_write(
                    adapter, {"doc": doc, "support": support, "scene": scene}, model,
                    allow_write=True, personalize_file_info=True,
                    revision_date=dt.date.today().isoformat(),
                    owner_name=owner_name,
                )
                stage2_schema = _capture_schema(adapter, doc, support, policy=runtime_capture_policy)
                record = certify_support_normalization(
                    initial_schema=initial_template_schema, actual_schema=stage2_schema,
                    format_result=stage2, tokens=tokens,
                    model_content_hash=(model.content_hash() if hasattr(model, "content_hash") else ""),
                )
                if pending_doc_resize_audit is not None and record.get("doc_resize_audit") is None:
                    record["doc_resize_audit"] = copy.deepcopy(pending_doc_resize_audit)
                persist_runtime_baseline(self.state_dir, record)
                runtime_schema_baseline = record
                schema = stage2_schema
                policy = _policy_from_schema(schema)
                wr = execute_plan(
                    adapter, doc, support, scene, wr_plan, schema,
                    dry_run=False, allow_content_write=True, state_dir=work_state,
                    policy=policy, run_id=job_id + "_certified", external_doc_tables=True,
                )
                wr_summary = {
                    "status": wr.status, "ok": bool(wr.ok), "dry_run": bool(wr.dry_run),
                    "no_op": bool(wr.no_op), "write_calls": int(wr.write_calls or 0),
                    "schema_decision": (wr.schema_gate.get("post") or wr.schema_gate.get("pre") or {}).get("decision"),
                    "pending": copy.deepcopy(wr.pending), "error": wr.error,
                    "after_readback_hash": (wr.after or {}).get("readback_hash") if isinstance(wr.after, Mapping) else None,
                }
        if not wr.ok:
            err = wr.error or {}
            code = str(err.get("code") or wr.status or "WRITER_FAILED").upper()
            raise EntryError("author_or_update", code,
                             "support/scene 写入未通过；未继续写文档表；请查看 writer/备份与结构化错误",
                             error_code=code,
                             extra={"writer": wr_summary, "plan": plan_summary,
                                    "write_calls": int(wr.write_calls or 0),
                                    "applied": False, "delivered": False})
        # A successful first writer on a blank template may already pass its
        # post-check (schema_decision=pass); previously only the failure branch
        # performed R05-R08 certification, so no runtime baseline was created.
        # Certify now under the derived data-area policy before scene/doc work.
        if (wr.ok and mode == "apply"
                and scene_bridge_enabled
                and hasattr(getattr(adapter, "client", None), "api_data")):
            from .support_format import format_support_after_write
            from .schema_guard import capture_schema as _capture_schema
            from .schema_lifecycle import certify_support_normalization, persist_runtime_baseline
            certified = format_support_after_write(
                adapter, {"doc": doc, "support": support, "scene": scene}, model,
                allow_write=True, personalize_file_info=True,
                revision_date=dt.date.today().isoformat(),
                owner_name=owner_name,
            )
            certified_schema = _capture_schema(adapter, doc, support, policy=runtime_capture_policy)
            record = certify_support_normalization(
                initial_schema=initial_template_schema, actual_schema=certified_schema,
                format_result=certified, tokens=tokens,
                model_content_hash=(model.content_hash() if hasattr(model, "content_hash") else ""),
            )
            if pending_doc_resize_audit is not None and record.get("doc_resize_audit") is None:
                record["doc_resize_audit"] = copy.deepcopy(pending_doc_resize_audit)
            persist_runtime_baseline(self.state_dir, record)
            runtime_schema_baseline = record
            schema = certified_schema
            policy = _policy_from_schema(schema)
        scene_bridge_write_calls = 0
        if scene_bridge_enabled:
            sb = _scene_bridge_call(True)
            scene_bridge_output = _bridge_summarize(sb)
            scene_bridge_write_calls = int(sb.get("write_calls") or 0)
            if not (sb.get("ok") and sb.get("applied") is True and sb.get("dry_run") is False):
                code = "SCENE_BRIDGE_" + str(sb.get("reason") or "APPLY_FAILED").upper()
                raise EntryError(
                    "scene_bridge", code,
                    "场景重建写入未通过回读校验；support 已由 write_executor 处理，已停止后续 support 格式修复与文档写入，不视为成功",
                    error_code=code,
                    extra={"scene_bridge": scene_bridge_output, "writer": wr_summary,
                           "plan": plan_summary, "doc_plan": doc_plan_summary,
                           "write_calls": int(wr.write_calls or 0) + scene_bridge_write_calls,
                           "applied": False, "delivered": False})
        _lap("scene_write")
        needs_review: list[Any] = []
        # Round17 UAT-R05..R08: every author write path must normalize support
        # formatting through the same product hook used by sync collaboration.
        support_format: dict[str, Any] = {"ok": True, "skipped": True, "reason": "no_adapter_api"}
        if wr.ok and hasattr(getattr(adapter, "client", None), "api_data"):
            from .support_format import format_support_after_write
            try:
                support_format = format_support_after_write(
                    adapter, {"doc": doc, "support": support, "scene": scene}, model,
                    allow_write=True, personalize_file_info=scene_bridge_enabled,
                    revision_date=(dt.date.today().isoformat() if scene_bridge_enabled else None),
                    owner_name=owner_name,
                )
            except Exception as exc:  # noqa: BLE001
                support_format = {"ok": False, "stage": "support_format", "reason": type(exc).__name__, "error": str(exc)[:240]}
            if not support_format.get("ok"):
                needs_review.append({"scope": "support", "code": "SUPPORT_FORMAT_NOT_OK",
                                     "message": "支撑表格式修复（E列宽/wrap、BI排序、L6合并、业务规则冻结/列宽/空行）未通过回读"})
        _lap("support_format")
        dd = execute_doc_plan(
            adapter, doc, doc_plan.to_dict(), schema, dry_run=False,
            backup_path=work_state / "doc_backup.json",
        )
        _lap("doc_write")
        doc_apply_summary = {
            "status": dd.status, "ok": bool(dd.ok), "write_calls": len(dd.write_calls or []),
            "stats": dd.stats, "issues": dd.issues, "failed": dd.failed,
            "schema_before": (dd.schema_guard.get("before") or {}).get("decision"),
            "schema_after": (dd.schema_guard.get("after") or {}).get("decision"),
        }
        verify: dict[str, Any] = {"ok": False, "skipped": True}
        if dd.ok:
            rb_after = read_doc_document(adapter, doc)
            verify = verify_doc_readback(doc_plan, rb_after)
        # Round17 UAT-R01/R02/R03/R04/R09: after the table content write, normalize the
        # document presentation through the product doc_render path (hyperlink bullets,
        # template-instruction removal, data-row style normalization, red-row clearing).
        doc_presentation: dict[str, Any] = {"ok": True, "skipped": True, "reason": "doc_not_written"}
        if dd.ok and verify.get("ok") and hasattr(getattr(adapter, "client", None), "api_data"):
            from . import doc_render as _doc_render
            flow_title = str(model_summary.get("process_name") or "").strip()
            try:
                doc_presentation = _doc_render.normalize_document_presentation(
                    adapter, doc, flow_title=flow_title,
                    scene_url=_doc_render.platform_url(
                        "scene", scene, (cfg.get("scene") or {}).get("url") if isinstance(cfg.get("scene"), Mapping) else None),
                    support_url=_doc_render.platform_url(
                        "support", support, (cfg.get("support") or {}).get("url") if isinstance(cfg.get("support"), Mapping) else None),
                    allow_write=True,
                    definition=(str(getattr(getattr(model, "process", None), "definition", "") or "")
                                if scene_bridge_enabled else None),
                    scope=(str(getattr(getattr(model, "process", None), "scope", "") or "")
                           if scene_bridge_enabled else None),
                )
            except Exception as exc:  # noqa: BLE001
                doc_presentation = {"ok": False, "stage": "doc_presentation", "reason": type(exc).__name__, "error": str(exc)[:240]}
            if not doc_presentation.get("ok"):
                needs_review.append({"scope": "doc", "code": "DOC_PRESENTATION_NOT_OK",
                                     "message": "文档呈现归一（短链接/模板说明/行格式/浅红底/静态QA）未通过回读审计"})
        # Mandatory product diagram embed: when diagram_required, the PNG comes
        # only from the runtime renderer/audit above (never a caller bypass).
        # The official author entry owns the image-block write/readback so
        # callers never patch UAT docs directly.
        if diagram_required:
            diagram_embed: dict[str, Any] = {"ok": False, "stage": "diagram_embed", "reason": "DIAGRAM_NOT_EMBEDDED"}
            _diagram_png = str((mandatory_diagram or {}).get("png_path") or "")
        else:
            diagram_embed = {"ok": True, "skipped": True, "reason": "no_diagram_png_requested"}
            _diagram_png = None
            if req.get("diagram_png"):
                # Caller-supplied images are never a way to bypass the owned
                # renderer + presentation gate.  Reject explicitly before any
                # embed attempt instead of feeding an empty expected hash into
                # embed_image_file (which would look like an accidental mismatch).
                diagram_embed = {
                    "ok": False, "stage": "diagram_embed",
                    "reason": "CALLER_SUPPLIED_DIAGRAM_NOT_ALLOWED",
                    "error": "diagram_png is only accepted when supplied by the owned mandatory diagram pipeline",
                }
                needs_review.append({"scope": "diagram", "code": "CALLER_SUPPLIED_DIAGRAM_NOT_ALLOWED",
                                     "message": "调用方自供图被禁止；流程图必须来自正式渲染与呈现门禁"})
        if _diagram_png and dd.ok and verify.get("ok") and doc_presentation.get("ok") and hasattr(getattr(adapter, "client", None), "api_data"):
            from .document_assets import embed_image_file
            try:
                diagram_embed = embed_image_file(
                    adapter, doc, _diagram_png, flow_title=str(model_summary.get("process_name") or ""),
                    evidence_dir=work_state / "diagram_embed",
                    expected_sha256=str((mandatory_diagram or {}).get("png_sha256") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                diagram_embed = {"ok": False, "stage": "diagram_embed", "reason": type(exc).__name__, "error": str(exc)[:240]}
            if not diagram_embed.get("ok"):
                needs_review.append({"scope": "diagram", "code": "DIAGRAM_EMBED_NOT_OK",
                                     "message": "流程图 PNG 嵌入/回读校验未通过（SHA/尺寸/评论保持）"})
        _lap("presentation")
        base_delivery_ok = bool(wr.ok and dd.ok and verify.get("ok") and doc_presentation.get("ok")
                                and support_format.get("ok") and diagram_embed.get("ok")
                                and (not scene_bridge_enabled or bool((scene_bridge_output or {}).get("ok"))))
        # Post-delivery handoff (real writable provider adapter only): transfer ownership
        # to the verified human user. Pure-tool quality comments are model-generated
        # and unavailable here, so they are surfaced as a non-blocking advisory instead
        # of converting a fully written/read-back delivery into partial/applied=false.
        ownership: dict[str, Any] = {"ok": True, "skipped": True, "reason": "not_real_formal_adapter"}
        auto_quality: dict[str, Any] = {"ok": True, "skipped": True, "reason": "not_real_formal_adapter"}
        advisories: list[dict[str, Any]] = []
        owner_open = ""
        if base_delivery_ok and writable_formal_adapter:
            ownership = {"ok": False, "skipped": False, "reason": "owner_transfer_not_completed"}
            auto_quality, quality_advisory = _pure_tool_quality_review_outcome(req)
            if quality_advisory is not None:
                advisories.append(quality_advisory)
            preferred_owner = self._runtime_owner_open_id(req)
            cfg_mention = cfg.get("mention_open_id")
            if not cfg_mention and isinstance(cfg.get("mention"), Mapping):
                cfg_mention = cfg.get("mention", {}).get("open_id")
            if cfg_mention:
                preferred_owner = str(cfg_mention).strip()
            if is_formal_writable_adapter(adapter):
                # Real provider adapter: only the OAuth-authenticated current human can be
                # owner. Never infer identity from a sole permission member (that
                # member is typically the app/bot and causes "apply for access").
                env_file = Path(str(req["env_file"])).expanduser() if req.get("env_file") else self._credential_default_file()
                platform = active_document_platform(
                    env_file=env_file if env_file and Path(env_file).is_file() else None,
                    store_path=oauth_store_path(),
                )
                owner_open, identity_source = platform.resolve_current_user(
                    adapter, preferred_owner or str(platform.configured_user_open_id or ""))
                if not owner_open:
                    ownership = {"ok": False, "skipped": False,
                                 "reason": "USER_AUTHORIZATION_REQUIRED",
                                 "hint": "需文档平台用户授权，或已授权机器人在真实单聊/群聊中收到当前用户消息以验证人类身份",
                                 "authorization": platform.authorization_status()}
                else:
                    resources = {"doc": ("docx", doc), "support": ("sheet", support)}
                    if scene:
                        resources["scene"] = ("sheet", scene)
                    by_res: dict[str, Any] = {}
                    for rname, (rtype, rtoken) in resources.items():
                        try:
                            by_res[rname] = {"resource_type": rtype,
                                             **platform.ensure_document_owner(adapter, rtype, rtoken, owner_open)}
                        except Exception as exc:  # noqa: BLE001
                            by_res[rname] = {"ok": False, "resource_type": rtype,
                                             "reason": "OWNER_TRANSFER_API_FAILED",
                                             "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
                    ownership = {"ok": bool(by_res) and all(v.get("ok") for v in by_res.values()),
                                 "skipped": False, "authorization_source": identity_source,
                                 "already_user_owned": bool(by_res) and all(v.get("already_user_owned") for v in by_res.values()),
                                 "transferred": any(v.get("transferred") for v in by_res.values()),
                                 "readback_verified": bool(by_res) and all(v.get("readback_verified") for v in by_res.values()),
                                 "owner_matches_user": bool(by_res) and all(v.get("owner_matches_user") for v in by_res.values()),
                                 "owner_sha256": hashlib.sha256(owner_open.encode("utf-8")).hexdigest()[:12],
                                 "resources": by_res}
                    if not ownership["ok"]:
                        ownership["reason"] = "owner_not_user_after_check"
            else:
                # Injected fake adapter compatibility (unit tests only).
                owner_info = resolve_mention_open_id(adapter, doc, preferred_owner)
                owner_open = str(owner_info.get("open_id") or "")
                if not owner_info.get("permission_member_verified") or not owner_open:
                    ownership = {"ok": False, "skipped": False, "reason": "owner_target_unresolved"}
                else:
                    try:
                        before_meta = adapter.doc_owner_status(doc, owner_open)
                        transferred = False
                        if before_meta.get("owner_matches"):
                            after_meta = before_meta
                        else:
                            tr = adapter.transfer_doc_owner(doc, owner_open)
                            transferred = bool(tr.get("ok"))
                            after_meta = adapter.doc_owner_status(doc, owner_open)
                        ownership = {"ok": bool(after_meta.get("verified") and after_meta.get("owner_matches")),
                                     "skipped": False, "already_user_owned": bool(before_meta.get("owner_matches")),
                                     "transferred": transferred, "owner_sha256": after_meta.get("owner_sha256"),
                                     "readback_verified": bool(after_meta.get("verified")),
                                     "owner_matches_user": bool(after_meta.get("owner_matches"))}
                        if not ownership["ok"]:
                            ownership["reason"] = "owner_not_user_after_check"
                    except Exception as exc:  # noqa: BLE001
                        ownership = {"ok": False, "skipped": False, "reason": "owner_check_or_transfer_exception",
                                     "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
            if not ownership.get("ok"):
                needs_review.append({"scope": "ownership", "code": "OWNER_TRANSFER_NOT_DONE",
                                     "message": "真实文档所有权未归当前登录用户或回读未通过，不能视为完整交付",
                                     "detail": ownership.get("reason") or ownership.get("error")})
        _lap("ownership")
        all_ok = _apply_core_delivery_ok(base_delivery_ok, ownership)
        if not dd.ok:
            needs_review.extend(dd.issues or [dd.failed] if dd.failed else dd.issues or [])
        if dd.ok and not verify.get("ok"):
            needs_review.extend(verify.get("diffs") or verify.get("issues") or [])
        out = {
            "ok": all_ok,
            "status": "applied" if all_ok else "partial",
            "stage": "author_or_update",
            "mode": "apply",
            "flow": {"process_code": model_summary.get("process_code"),
                     "process_name": model_summary.get("process_name")},
            "owner_name": owner_name, "owner_source": owner_source,
            "model": model_summary,
            "guard": guard,
            "plan": plan_summary,
            "doc_plan": doc_plan_summary,
            "writer": wr_summary,
            "doc_apply": doc_apply_summary,
            "doc_presentation": doc_presentation,
            "support_format": support_format,
                "diagram": mandatory_diagram,
                "diagram_embed": diagram_embed,
                "ownership": ownership,
                "auto_quality_review": auto_quality,
                "advisories": advisories,
                "observability": {"elapsed_ms": int(round((time.monotonic() - _t_start) * 1000)),
                                   "stage_timings_ms": dict(timings_ms)},
            "readbacks": {
                "doc_token": doc, "support_token": support, "scene_token": scene,
                "doc_verify": verify,
                "writer_after_readback_hash": wr_summary.get("after_readback_hash"),
                "doc_revision_after": verify.get("revision_id") if isinstance(verify, Mapping) else None,
            },
            "deliverable_set": {
                "doc_token": doc, "doc_url": (cfg.get("doc") or {}).get("url") if isinstance(cfg.get("doc"), Mapping) else None,
                "support_token": support,
                "support_url": (cfg.get("support") or {}).get("url") if isinstance(cfg.get("support"), Mapping) else None,
                "scene_token": scene,
                "scene_url": (cfg.get("scene") or {}).get("url") if isinstance(cfg.get("scene"), Mapping) else None,
                "template_version": schema.get("template_version") or cfg.get("template_version"),
                "standard_version": cfg.get("standard_version"),
                "model_revision": model_summary.get("revision"),
            },
            "write_calls": (
                int(wr.write_calls or 0)
                + len(dd.write_calls or [])
                + scene_bridge_write_calls
                + int((support_format or {}).get("write_calls") or 0)
                + int((doc_presentation or {}).get("write_calls") or 0)
            ),
            "dry_run": False,
            "applied": all_ok,
            "delivered": False,
            "needs_review": needs_review,
            "pending": wr.pending,
            "authoring_preflight": preflight,
        }
        if scene_bridge_output is not None:
            out["scene_bridge"] = scene_bridge_output
            out["readbacks"]["scene_bridge_plan_sha256"] = scene_bridge_output.get("plan_sha256")
        if not all_ok:
            out["reason"] = "APPLY_INCOMPLETE_OR_READBACK_MISMATCH"
            out["hint"] = "写入/回读未全部通过；查看 doc_apply/readbacks/writer；可能已部分写入，请按备份与状态核对"
            out["error_code"] = "APPLY_INCOMPLETE_OR_READBACK_MISMATCH"
        # One-shot full apply is the real bot/default product path; expose the
        # same deterministic single static evaluation as staged authoring
        # (V2 one.4/two.8), independent of unavailable model review.
        guard_ok = bool(guard.get("ok")) and int(guard.get("count") or 0) == 0
        overall_ok = bool(guard_ok and all_ok)
        review_ctx = build_review_context(
            model,
            checks={
                "diagram": bool(mandatory_diagram.get("ok") and diagram_embed.get("ok")),
                "template": bool(guard_ok and plan.get("ok")),
                "readback": bool(wr.ok and dd.ok and verify.get("ok")),
                "ownership": bool(ownership.get("ok")),
            },
        )
        static_full = build_static_evaluation(
            stage=3, active_violations=[], deferred_count=0,
            final_quality_pass=overall_ok,
            review_context=(review_ctx if overall_ok else None),
            error=(None if overall_ok else "交付写入/回读/所有权校验未全部通过"))
        out.update(static_full)
        out["qc_evaluation"] = {
            "schema": "flow.expert.final-qc/1.0",
            "status": ("final_for_user_review" if overall_ok
                       else ("apply_incomplete_needs_review" if guard_ok
                             else "final_needs_improvement")),
            "final_quality_pass": overall_ok, "stage_quality_pass": guard_ok,
            "active_count": int(guard.get("count") or 0),
            "authoritative_active_count": int(guard.get("count") or 0),
            "deferred_count": 0, "deferred_by_rule": {},
            "deferred_as_pass": False, "deferred_not_pass": True,
            "evaluation": static_full.get("evaluation"),
            "evaluation_sections": static_full.get("evaluation_sections"),
            "static_evaluation": static_full.get("static_evaluation"),
        }
        # Deterministic Feishu document QA evaluation: one managed right-side
        # comment mentioning the real user. It is not model-generated chapter
        # text; failures are surfaced as incomplete delivery, never silent.
        doc_qa: dict[str, Any] = {"ok": True, "skipped": True, "reason": "not_real_formal_adapter"}
        if base_delivery_ok and writable_formal_adapter and ownership.get("ok"):
            try:
                from .doc_quality_review import ensure_doc_quality_comment
                doc_qa = ensure_doc_quality_comment(
                    self._comment_gateway(adapter), doc,
                    str(static_full.get("evaluation") or ""),
                    mention_open_id=owner_open)
            except Exception as exc:  # noqa: BLE001
                doc_qa = {"ok": False, "created": False, "readback_verified": False,
                          "error": f"{type(exc).__name__}: {str(exc)[:240]}"}
            if doc_qa.get("created"):
                out["write_calls"] = int(out.get("write_calls") or 0) + 1
            if not doc_qa.get("ok"):
                out["needs_review"].append({
                    "scope": "doc_quality_evaluation", "code": "DOC_QA_COMMENT_NOT_OK",
                    "message": "在线文档质检评价未成功写入右侧评论或未通过回读",
                    "detail": doc_qa.get("error") or doc_qa.get("reason")})
                out["ok"] = False
                out["status"] = "partial"
                out["applied"] = False
                out["reason"] = "APPLY_INCOMPLETE_OR_READBACK_MISMATCH"
                out["error_code"] = "APPLY_INCOMPLETE_OR_READBACK_MISMATCH"
                out["hint"] = "在线文档质检评价未成功写入或回读未通过；查看 doc_qa_evaluation"
                static_full = build_static_evaluation(
                    stage=3, active_violations=[], deferred_count=0,
                    final_quality_pass=False,
                    error="在线文档质检评价未成功写入或回读未通过")
                out.update(static_full)
                out["qc_evaluation"].update({
                    "status": "apply_incomplete_needs_review",
                    "final_quality_pass": False,
                    "evaluation": static_full.get("evaluation"),
                    "evaluation_sections": static_full.get("evaluation_sections"),
                    "static_evaluation": static_full.get("static_evaluation"),
                })
        out["doc_qa_evaluation"] = doc_qa
        return out

    # ------------------------------------------------------------------
    # sync_collaboration
    # ------------------------------------------------------------------
    def _prepare_sync_state(self, req: Mapping[str, Any], cfg: Mapping[str, Any],
                            cfg_path: Path, process_id: str) -> tuple[Path, dict[str, Any] | None]:
        explicit = req.get("sync_state_dir")
        if explicit:
            sync_dir = Path(str(explicit)).expanduser()
            if not sync_dir.is_absolute():
                sync_dir = (Path.cwd() / sync_dir).resolve()
        elif (self.state_dir / "write_state.json").is_file():
            sync_dir = self.state_dir
        else:
            safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", process_id)[:60] or "process"
            sync_dir = self.state_dir / "processes" / safe_pid
        sync_dir.mkdir(parents=True, exist_ok=True)
        if (sync_dir / "write_state.json").is_file():
            return sync_dir, None
        seeds: list[tuple[str, Path]] = []
        if req.get("seed_state_dir"):
            seeds.append(("request.seed_state_dir", Path(str(req["seed_state_dir"])).expanduser()))
        for k in ("sync_state_dir", "state_dir"):
            if cfg.get(k):
                seeds.append((f"config.{k}", Path(str(cfg[k])).expanduser()))
        seeds.append(("config_sibling_state", cfg_path.parent / "state"))
        for label, src in seeds:
            if not src.is_absolute():
                src = (Path.cwd() / src).resolve()
            ledger_path = src / "write_state.json"
            if not ledger_path.is_file():
                continue
            ledger_raw = json.loads(ledger_path.read_text(encoding="utf-8"))
            if not isinstance(ledger_raw, dict):
                continue
            ledger = copy.deepcopy(ledger_raw)
            hash_ = ledger.get("latest_snapshot_hash")
            src_latest = ledger.get("latest_snapshot_path")
            src_snap = Path(str(src_latest)) if src_latest else None
            if (src_snap is None or not src_snap.is_file()) and hash_:
                alt = src / "snapshots" / f"{hash_}.json"
                if alt.is_file():
                    src_snap = alt
            if src_snap is None or not src_snap.is_file():
                continue
            dest_snaps = sync_dir / "snapshots"
            dest_snaps.mkdir(parents=True, exist_ok=True)
            # Copy snapshot files referenced by the source state into OUR state dir.
            src_snaps = src / "snapshots"
            if src_snaps.is_dir():
                for f in src_snaps.glob("*.json"):
                    dst = dest_snaps / f.name
                    if not dst.exists():
                        shutil.copyfile(f, dst)
            dst_latest = dest_snaps / f"{hash_ or src_snap.stem}.json"
            if not dst_latest.exists():
                shutil.copyfile(src_snap, dst_latest)
            ledger["latest_snapshot_path"] = str(dst_latest.resolve())
            ledger["latest_snapshot_hash"] = hash_ or ledger.get("latest_snapshot_hash")
            self._atomic_write_json(sync_dir / "write_state.json", ledger)
            return sync_dir, {
                "seeded_from": str(src.resolve()),
                "seed_label": label,
                "baseline_snapshot_hash": ledger.get("latest_snapshot_hash"),
                "baseline_snapshot_path": str(dst_latest.resolve()),
                "source_state_untouched": True,
            }
        return sync_dir, None

    def _op_sync(self, req: Mapping[str, Any], allow_write: bool, job_id: str) -> dict[str, Any]:
        cfg_path, cfg, tokens = self._load_testbed_config(req.get("testbed_config"))
        process_id = str(req.get("process_id") or req.get("flow") or cfg.get("run_id_name")
                         or cfg.get("run_id") or cfg.get("process_id") or "").strip()
        if not process_id:
            raise EntryError("request", "INVALID_ARGUMENTS",
                             "sync_collaboration 需要 process_id（或 config 内 run_id_name/run_id）")
        sync_dir, seed_info = self._prepare_sync_state(req, cfg, cfg_path, process_id)
        schema = self._resolve_template_schema(req, cfg_path, cfg)
        policy = _policy_from_schema(schema)
        adapter = self._make_adapter(req)
        try:
            reader = self._comment_reader(adapter)
        except EntryError:
            reader = None
        hint = req.get("hint") or req.get("intent_hint") or req.get("request_text")
        if isinstance(hint, str):
            hint = hint.strip()
            if hint.lower() in ("", "刷新", "refresh"):
                hint = None
        else:
            hint = None
        # ---- real sync write-back (PRD v4.3 / D12): allow_write=true --------
        if allow_write:
            from .sync_engine import apply_sync

            model_path = req.get("model_path") or cfg.get("model_path")
            if model_path and not Path(str(model_path)).is_absolute():
                cand = (cfg_path.parent / str(model_path))
                model_path = str(cand if cand.is_file() else (Path.cwd() / str(model_path)).resolve())
            try:
                sync_res = apply_sync(
                    adapter, tokens, state_dir=sync_dir, model_path=model_path,
                    template_schema=schema, hint=hint,
                    base_revision=req.get("base_revision"),
                    base_snapshot_hash=req.get("base_snapshot_hash"),
                    allow_write=True, actor=str(req.get("actor") or "user"), job_id=job_id,
                    idempotency_key=req.get("idempotency_key") or job_id,
                    policy=policy, comment_reader=reader,
                    max_rebase=int(req.get("max_rebase", 2) or 2),
                    recompile_diagram=bool(req.get("recompile_diagram", True)),
                    replace_diagram_image=bool(req.get("replace_diagram_image", False)),
                )
            except DocumentPlatformError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise EntryError("sync_collaboration", type(exc).__name__.upper(),
                                 "协同回写失败；未完成的写入已在结果/日志中如实记录",
                                 message=str(exc)[:300]) from None
            sync_res = dict(sync_res or {})
            sync_res["stage"] = "sync_collaboration"
            sync_res["process_id"] = process_id
            sync_res["sync_state_dir"] = str(sync_dir)
            sync_res["seeded_from"] = seed_info
            sync_res["delivered"] = False
            status = str(sync_res.get("status") or "")
            if not sync_res.get("ok"):
                code_map = {"hint_conflict": "HINT_CONFLICT", "schema_violation": "SCHEMA_VIOLATION",
                            "revision_conflict": "REVISION_CONFLICT", "snapshot_conflict": "SNAPSHOT_CONFLICT",
                            "concurrent_edit_conflict": "CONCURRENT_EDIT_CONFLICT",
                            "needs_review": "NEEDS_REVIEW"}
                code = code_map.get(status, str((sync_res.get("error") or {}).get("code") or status or "SYNC_FAILED").upper())
                hint_msg = {
                    "HINT_CONFLICT": "用户提示与线上证据冲突：以线上实测变更/无变更为准，未按提示强改线上",
                    "SCHEMA_VIOLATION": "受保护 schema 被改动：拒绝按内容刷新，本次零写入；请恢复表头/列/DV 等受保护配置",
                    "REVISION_CONFLICT": "baseRevision 与线上不一致：未写入，可重读/rebase 后重试",
                    "SNAPSHOT_CONFLICT": "baseSnapshotHash 与基线不一致：未写入，可重读/rebase 后重试",
                    "CONCURRENT_EDIT_CONFLICT": "写入前重读发现线上再次被编辑且重试耗尽：未覆盖用户编辑，可重试",
                }.get(code, str((sync_res.get("error") or {}).get("detail") or "协同回写未完成；详见结果与 ChangeLog"))
                sync_res.setdefault("error_code", code)
                if not isinstance(sync_res.get("error"), dict):
                    sync_res["error"] = {"code": code, "message": hint_msg}
                else:
                    sync_res["error"].setdefault("message", hint_msg)
                if status == "hint_conflict":
                    sync_res["status"] = "hint_conflict"
            return sync_res
        try:
            res = sync_check(
                adapter, tokens, state_dir=sync_dir, policy=policy,
                run_id=job_id, hint=hint, comment_reader=reader,
                base_revision=req.get("base_revision"),
            )
        except DocumentPlatformError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise EntryError("sync_collaboration", type(exc).__name__.upper(),
                             "在线快照/差异计算失败；未执行任何写入，请检查凭据、网络与 state 基线",
                             message=str(exc)[:300]) from None
        changeset = res.get("changeset") or {}
        decision = changeset.get("decision")
        schema_check = changeset.get("schema_check") or {}
        schema_decision = schema_check.get("decision")
        hint_conflict = bool(changeset.get("hint_conflict")) or decision == "hint_conflict" or res.get("status") == "hint_conflict"
        base_rev = (changeset.get("before") or {}).get("revision")
        head_rev = (changeset.get("after") or {}).get("revision", (res.get("current") or {}).get("revision"))
        no_op = bool(res.get("no_op"))
        # Reconcile the effective status ignoring hint-conflict wording.
        base_ok = bool(res.get("ok"))
        out: dict[str, Any] = {
            "ok": base_ok,
            "status": res.get("status"),
            "stage": "sync_collaboration",
            "process_id": process_id,
            "dry_run": True,
            "applied": False,
            "write_calls": 0,
            "no_op": no_op,
            "revision": (res.get("current") or {}).get("revision"),
            "base_revision": base_rev,
            "head_revision": head_rev,
            "revision_info": {"base": base_rev, "head": head_rev},
            "base_snapshot_hash": (changeset.get("before") or {}).get("content_hash"),
            "head_snapshot_hash": (changeset.get("after") or {}).get("content_hash"),
            "content_hash": (res.get("current") or {}).get("content_hash"),
            "change_set": changeset,
            "changes": changeset.get("changes") or [],
            "changes_count": int(changeset.get("change_count") or 0),
            "needs_review": changeset.get("needs_review") or [],
            "hint_conflict": hint_conflict,
            "hint_unmatched": bool((changeset.get("intent") or {}).get("status") in ("needs_review", "conflict")),
            "intent": changeset.get("intent"),
            "schema_unchanged": schema_decision == "pass",
            "schema_check": schema_check,
            "noop_receipt": res.get("receipt"),
            "noop_receipt_path": res.get("receipt_path"),
            "sync_state_dir": str(sync_dir),
            "seeded_from": seed_info,
            "readback": res.get("current"),
        }
        if not base_ok:
            err = res.get("error") or {}
            reason = str(err.get("code") or res.get("status") or "SYNC_CHECK_FAILED").upper()
            hint_msg = {
                "NO_BASELINE": "state 目录尚无上一份已验证快照；请传 --seed-state-dir 或先建立基线，本次零写入",
                "BASELINE_MISSING": "上一份快照文件缺失；请重新建立基线，本次零写入",
                "REVISION_CONFLICT": "base_revision 与线上 doc revision 不一致；本次零写入，请重新读取后重试",
                "SNAPSHOT_CONFLICT": "base_snapshot_hash 与线上内容哈希不一致；本次零写入",
            }.get(reason, str(err.get("message") or "刷新检查失败；本次零写入"))
            out.update(error_envelope("sync_collaboration", reason, hint_msg, error_code=reason))
            out["ok"] = False
            out["noop_receipt"] = None
            return out
        if hint_conflict:
            out.update(error_envelope(
                "sync_collaboration", "HINT_CONFLICT",
                "用户提示与线上证据冲突：以线上实测变更/无变更为准，本次不写入；请核对提示或直接查看 changes",
                error_code="HINT_CONFLICT", hint_unmatched=True,
            ))
            out["ok"] = False
            out["status"] = "hint_conflict"
            return out
        if schema_decision == "reject":
            out.update(error_envelope(
                "sync_collaboration", "SCHEMA_VIOLATION",
                "受保护 schema 被改动：拒绝按内容刷新，本次不写入；请恢复表头/列/DV 等受保护配置",
                error_code="SCHEMA_VIOLATION",
            ))
            out["ok"] = False
            out["status"] = "schema_violation"
            return out
        if no_op:
            out["status"] = "no_op"
            out["noop_receipt"] = res.get("receipt")
            out["noop_receipt_path"] = res.get("receipt_path")
            return out
        # There are real online changes (or needs_review).
        out["status"] = "changes_detected" if decision in ("changes", "partial", "confirmed") else str(decision or res.get("status"))
        if allow_write:
            out.update(error_envelope(
                "sync_collaboration", "UNSUPPORTED_SYNC_WRITE",
                "检测到协同编辑，但当前入口尚未实现把线上编辑合并进 FlowModel/写计划后回写；未执行任何线上写入。请用 author_or_update 以更新后的模型重新投影",
                error_code="UNSUPPORTED_SYNC_WRITE", status="UNSUPPORTED",
            ))
            out["ok"] = False
            out["applied"] = False
        return out

    # ------------------------------------------------------------------
    # review
    # ------------------------------------------------------------------
    def _load_review_evidence(self, evidence_dir: Path, req: Mapping[str, Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
        names: list[str] = []
        raw = req.get("review_evidence")
        if isinstance(raw, str):
            names = [raw]
        elif isinstance(raw, (list, tuple)):
            names = [str(x) for x in raw]
        if req.get("reviews_path"):
            names.insert(0, str(req["reviews_path"]))
        if not names:
            for name in ("run2_review.json", "run2_retry_review.json", "run3_review.json"):
                if (evidence_dir / name).is_file():
                    names.append(name)
        if not names:
            raise EntryError("review", "REVIEW_EVIDENCE_MISSING",
                             f"在 {evidence_dir} 未找到可复用的逐章质检证据（run2_review/run2_retry_review/run3_review 或 reviews_path）；只读模式不调用模型，请显式 allow_write 在线质检或提供证据")
        merged: dict[str, dict[str, Any]] = {}
        used: list[str] = []
        for name in names:
            p = Path(name).expanduser()
            if not p.is_absolute():
                p = (evidence_dir / p) if (evidence_dir / p).is_file() else (Path.cwd() / p).resolve()
            data = _json_load(p, stage="review", missing_reason="REVIEW_EVIDENCE_NOT_FOUND",
                              invalid_reason="REVIEW_EVIDENCE_INVALID", what="review evidence")
            run = data.get("review_run") if isinstance(data, Mapping) and isinstance(data.get("review_run"), Mapping) else data
            revs = run.get("reviews") if isinstance(run, Mapping) else None
            if not isinstance(revs, list):
                raise EntryError("review", "REVIEW_EVIDENCE_INVALID",
                                 f"质检证据缺少 reviews 列表：{p}")
            used.append(str(p))
            for r in revs:
                if not isinstance(r, Mapping):
                    continue
                key = str(r.get("chapter_key") or r.get("chapter") or "")
                if not key:
                    continue
                if r.get("status") == "ok" or key not in merged:
                    merged[key] = dict(r)
        return merged, used

    def _op_review(self, req: Mapping[str, Any], allow_write: bool, job_id: str) -> dict[str, Any]:
        mode_pre = str(req.get("mode") or "").strip().lower()
        if mode_pre in ("write", "online", "online_review", "apply") and not allow_write:
            raise EntryError("review", "WRITE_NOT_ALLOWED",
                             "review 写模式必须显式 --allow-write；默认请用 mode=read_only 只读校验",
                             extra={"write_calls": 0, "applied": False, "delivered": False})
        mode_raw = str(req.get("mode") or "").strip().lower()
        if mode_raw in ("", "auto"):
            mode = "write" if allow_write else "read_only"
        elif mode_raw in ("read_only", "readonly", "read-only", "dry_run"):
            mode = "read_only"
        elif mode_raw in ("write", "online", "online_review", "apply"):
            mode = "write"
        else:
            raise EntryError("request", "INVALID_ARGUMENTS",
                             "review mode 仅支持 read_only / write（默认按 allow_write 决定）")
        if mode == "write" and not allow_write:
            raise EntryError("review", "WRITE_NOT_ALLOWED",
                             "review 写模式必须显式 --allow-write；默认请用 mode=read_only 只读校验",
                             extra={"write_calls": 0, "applied": False, "delivered": False})
        if mode == "write":
            # Pure-tool core: never calls a model, never fabricates model
            # reviews/comments.  Write mode requires model-generated chapter
            # evaluations, so it is explicitly unavailable with zero side
            # effects (no config load, no adapter, no comment gateway; the
            # failed job record is written by run_intent).
            raise EntryError(
                "quality_review", "MODEL_GENERATION_NOT_SUPPORTED",
                "流程专家是纯工具插件，不调用任何模型；review 写模式需要模型生成逐章评价与评论，当前不可用（未调用模型、未读取文档、未写评论）。"
                "请使用 mode=read_only 获取确定性回读与规则校验事实，或由宿主模型在插件外依据确定性规则结果组织内容。",
                error_code="MODEL_GENERATION_NOT_SUPPORTED",
                extra={"applied": False, "qwen_called": False, "model_called": False,
                       "write_calls": 0, "delivered": False},
            )
        cfg_path, cfg, tokens = self._load_testbed_config(req.get("testbed_config"), require=("doc",))
        doc = tokens["doc"]
        evidence_dir = Path(str(req.get("evidence_dir") or cfg_path.parent)).expanduser()
        if not evidence_dir.is_absolute():
            evidence_dir = (Path.cwd() / evidence_dir).resolve()
        threads_path = Path(str(req.get("threads_path") or (evidence_dir / "threads.json"))).expanduser()
        if not threads_path.is_absolute():
            threads_path = (Path.cwd() / threads_path).resolve()
        adapter = self._make_adapter(req)
        comments = self._comment_gateway(adapter)
        preferred_mention = self._runtime_owner_open_id(req, adapter=adapter)
        cfg_mention = cfg.get("mention_open_id")
        if not cfg_mention and isinstance(cfg.get("mention"), Mapping):
            cfg_mention = cfg.get("mention", {}).get("open_id")
        if cfg_mention:
            preferred_mention = str(cfg_mention).strip()
        mention_info = resolve_mention_open_id(adapter, doc, preferred_mention)
        mention_open = str(mention_info.get("open_id") or "")
        # Read-only validates historical evidence: only enforce @mention when the
        # caller explicitly asks.
        mention_for_service = mention_open if (
            req.get("mention_open_id") or cfg_mention or req.get("require_mention")
        ) else ""
        mention_public: dict[str, Any] = {
            "expected": bool(mention_for_service),
            "open_id_sha256": hashlib.sha256(mention_for_service.encode("utf-8")).hexdigest()[:12] if mention_for_service else "",
            "source": mention_info.get("source"),
            "permission_member_verified": bool(mention_info.get("permission_member_verified")),
            "permission_member_count": mention_info.get("permission_member_count"),
            "api_shape": "person{user_id}+text_run, user_id_type=open_id",
        }
        flow_title = str(req.get("flow_title") or cfg.get("flow_title") or "").strip()
        svc = OnlineReviewService(
            doc, doc_url=str((cfg.get("doc") or {}).get("url") or "") if isinstance(cfg.get("doc"), Mapping) else "",
            flow_title=flow_title, reader=adapter, comments=comments,
            state_path=threads_path, mention_open_id=mention_for_service,
        )
        final = cfg.get("final") if isinstance(cfg.get("final"), Mapping) else {}
        completed = req.get("completed") if req.get("completed") is not None else final.get("completed_facts") or []
        pending = req.get("pending") if req.get("pending") is not None else final.get("pending_facts") or []
        if not isinstance(completed, (list, tuple)):
            raise EntryError("request", "INVALID_ARGUMENTS", "completed 必须是字符串列表")
        if not isinstance(pending, (list, tuple)):
            raise EntryError("request", "INVALID_ARGUMENTS", "pending 必须是字符串列表")
        process_id = str(req.get("process_id") or req.get("flow") or cfg.get("run_id_name") or "").strip() or None

        sections = svc.extract_sections()
        if not sections:
            raise EntryError("review", "NO_SECTIONS", "未能从在线文档提取到任何一级章节；拒绝产出空质检")
        merged, used = self._load_review_evidence(evidence_dir, req)
        missing = [s.title for s in sections if s.chapter_key not in merged]
        reviews = [_review_from_mapping(merged[s.chapter_key], i)
                   for i, s in enumerate(sections) if s.chapter_key in merged]
        readback = svc.readback(sections, reviews=reviews)
        threads = [ThreadRecord.from_dict(t) for t in readback.get("threads") or []]
        reply = svc.build_reply(reviews, completed=list(completed), pending=list(pending),
                                sections=sections, readback_threads=threads)
        raw_reply = reply.text or ""
        existing_val: dict[str, Any] = {"checked": False, "ok": None, "issues": []}
        txt_p, facts_p = evidence_dir / "reply.txt", evidence_dir / "reply_facts.json"
        if txt_p.is_file() and facts_p.is_file():
            try:
                raw_facts = json.loads(facts_p.read_text(encoding="utf-8"))
                if isinstance(raw_facts, Mapping) and isinstance(raw_facts.get("facts"), Mapping):
                    raw_facts = raw_facts["facts"]
                old_facts = ReplyFacts.from_dict(raw_facts)
                old_issues = [i.to_dict() for i in validate_reply(txt_p.read_text(encoding="utf-8"), old_facts)]
                existing_val = {"checked": True, "ok": not old_issues, "issues": old_issues}
            except Exception as exc:  # noqa: BLE001
                existing_val = {"checked": False, "ok": False, "issues": [f"existing_reply_evidence_unreadable:{type(exc).__name__}"]}
        verification = readback.get("verification") or {}
        chapters = []
        for ch in readback.get("chapters") or []:
            chapters.append({
                "chapter_key": ch.get("chapter_key"), "chapter_title": ch.get("chapter_title"),
                "active_count": ch.get("active_count"), "active_comment_ids": ch.get("active_comment_ids") or [],
                "ratings": ch.get("ratings") or [],
                "threads": [{"comment_id": t.get("comment_id"), "status": t.get("status"),
                             "platform_status": t.get("platform_status")}
                            for t in (ch.get("threads") or [])],
            })
        needs_review: list[Any] = []
        if missing:
            needs_review.append({"code": "missing_review_evidence", "chapters": missing})
        needs_review.extend(readback.get("verification", {}).get("issues") or []) if isinstance(readback.get("verification"), Mapping) else []
        if reply.issues:
            needs_review.extend(reply.issues)
        ok = bool(not missing and verification.get("ok") and reply.ok and not reply.issues)
        out: dict[str, Any] = {
            "ok": ok, "status": "read_only_ok" if ok else "needs_review",
            "stage": "review", "mode": "read_only", "process_id": process_id,
            "doc_token": doc, "chapter_count": len(sections),
            "active_count": int(readback.get("active_count") or 0),
            "resolved_count": int(readback.get("resolved_count") or 0),
            "platform_comment_count": readback.get("platform_comment_count"),
            "managed_comment_count": readback.get("managed_comment_count"),
            "foreign_comment_count": readback.get("foreign_comment_count"),
                "comments_created": 0, "write_calls": 0, "model_called": False, "qwen_called": False,
            "chapters": chapters,
            "comments": chapters,
            "reply_md": raw_reply,
            "reply_md_sha256": sha256_text(raw_reply),
            "reply_ok": bool(reply.ok),
            "validate_issues": list(reply.issues or []),
            "existing_reply_validation": existing_val,
            "delivered": False, "delivery_channel": "none",
            "readback_verification": verification,
            "qa_status": (reply.qa or {}).get("status") if isinstance(reply.qa, Mapping) else None,
            "used_existing_reviews": used,
            "threads_path": str(threads_path),
            "needs_review": needs_review,
            "mention": {**mention_public, "readback": readback.get("mention")},
            "quality_basis": copy.deepcopy(getattr(svc.review_service, "quality_basis", {}) or {}),
            "note": "只读模式：复用既有逐章质检证据，重新只读文档/平台评论区并校验回复；未调用模型、未写评论、未发送消息。",
        }
        if not ok:
            out["reason"] = "READBACK_OR_REPLY_INVALID" if not missing else "REVIEW_EVIDENCE_INCOMPLETE"
            out["hint"] = "只读校验未全绿；查看 needs_review / validate_issues / readback_verification，不视为已发布质检"
            out["error_code"] = out["reason"]
        return out

    # ------------------------------------------------------------------
    # finalize (confirmation gate only; persistence explicitly UNSUPPORTED)
    # ------------------------------------------------------------------
    def _finalize_staged_context(self, req: Mapping[str, Any], doc_token: str,
                                 cfg: Mapping[str, Any] | None) -> dict[str, Any] | None:
        explicit = bool(
            req.get("workflow_id") or req.get("three_stage") is True
            or req.get("require_three_stage") is True
            or (req.get("stage") is not None and str(req.get("stage")).strip() != "")
        )
        if explicit:
            workflow_id = str(
                req.get("workflow_id") or req.get("process_code")
                or (cfg or {}).get("workflow_id") or req.get("process_id")
                or req.get("flow") or (cfg or {}).get("process_id")
                or (cfg or {}).get("run_id_name") or ""
            ).strip()
            if not workflow_id:
                return {"error": error_envelope(
                    "finalize", "STAGE_WORKFLOW_ID_REQUIRED",
                    "三阶段封板需要 workflow_id/process_id 定位阶段记录；零在线写入",
                    error_code="STAGE_WORKFLOW_ID_REQUIRED", status="blocked",
                    write_calls=0, online_writes=0, applied=False, delivered=False)}
            state, path = self._load_staged_state(workflow_id)
            if state is None:
                return {"error": error_envelope(
                    "finalize", "STAGE_STATE_NOT_FOUND",
                    f"未找到 workflow_id={workflow_id!r} 的三阶段记录；不能跳过阶段1-3直接封板；零在线写入",
                    error_code="STAGE_STATE_NOT_FOUND", status="blocked",
                    write_calls=0, online_writes=0, applied=False, delivered=False,
                    three_stage={"workflow_id": workflow_id, "state_stage": None})}
            od = state.get("online_document") if isinstance(state.get("online_document"), Mapping) else {}
            if doc_token and str(od.get("document_token") or "") != doc_token:
                return {"error": error_envelope(
                    "finalize", "STAGE_ONLINE_DOCUMENT_MISMATCH",
                    "三阶段记录绑定的在线文档token与本次 finalize 的 testbed_config 不一致；拒绝封板，零在线写入",
                    error_code="STAGE_ONLINE_DOCUMENT_MISMATCH", status="blocked",
                    write_calls=0, online_writes=0, applied=False, delivered=False,
                    three_stage={"workflow_id": workflow_id, "state_stage": state.get("stage")})}
            return {"state": state, "path": str(path),
                    "workflow_id": str(state.get("process_code") or workflow_id)}
        if doc_token:
            matches = self._find_staged_states_for_doc(doc_token)
            if len(matches) == 1:
                path, state = matches[0]
                return {"state": state, "path": str(path),
                        "workflow_id": str(state.get("process_code") or "")}
            if len(matches) > 1:
                return {"error": error_envelope(
                    "finalize", "STAGE_STATE_AMBIGUOUS",
                    "同一在线文档存在多条三阶段记录；请显式传 workflow_id；零在线写入",
                    error_code="STAGE_STATE_AMBIGUOUS", status="blocked",
                    write_calls=0, online_writes=0, applied=False, delivered=False)}
        return None

    @staticmethod
    def _blocked_finalize(code: str, hint: str, *, state: Mapping[str, Any] | None = None,
                          workflow_id: str = "", **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "write_calls": 0, "online_writes": 0, "applied": False, "delivered": False,
            "confirmation_valid": False, "confirmation_recorded": False,
            "snapshot_id": None, "snapshot_hash": None, "active_comments_after": None,
            "finalize_supported": False,
        }
        if state is not None:
            payload["state_stage"] = state.get("stage")
            payload["three_stage"] = {
                "schema": THREE_STAGE_SCHEMA,
                "workflow_id": workflow_id or str(state.get("process_code") or ""),
                "state_stage": state.get("stage"),
                "state_version": state.get("version"),
            }
        payload.update(extra)
        return error_envelope("finalize", code, hint, error_code=code, status="blocked", **payload)

    def _staged_finalize_precheck(self, req: Mapping[str, Any], state: Mapping[str, Any],
                                  path: Path, confirm_by: str, confirm_evidence: str,
                                  confirm_role: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        cur = str(state.get("stage") or "")
        workflow_id = str(state.get("process_code") or "")
        if cur not in (_cs.S5_SUPPORT, _cs.S6_CONFIRMED, _cs.S7_FROZEN):
            return self._blocked_finalize(
                "STAGE_PREREQUISITE_MISSING",
                f"三阶段流程尚未完成阶段3：当前状态 {cur}；须按阶段1→用户确认→阶段2→用户确认→"
                "阶段3（支撑文件+最终全量质检通过、无 deferred）→最终确认后才可封板；零在线写入",
                state=state, workflow_id=workflow_id), dict(state)
        fm = state.get("final_model")
        fq = state.get("final_quality")
        if not isinstance(fm, Mapping) or not isinstance(fq, Mapping):
            return self._blocked_finalize(
                "FINAL_QUALITY_NOT_VERIFIED",
                "三阶段记录缺少最终模型或最终全量质检记录，无法确认全量通过；零在线写入",
                state=state, workflow_id=workflow_id), dict(state)
        try:
            model = self._load_flow_model(None, fm)
        except EntryError as exc:
            return self._blocked_finalize(
                "FINAL_QUALITY_NOT_VERIFIED",
                f"阶段3最终模型不可加载（{exc.reason}）；零在线写入",
                state=state, workflow_id=workflow_id), dict(state)
        report = QualityGuard(GuardPolicy.load_default()).check(model)
        if not report.ok or int(report.count or 0) != 0:
            violations = [v.to_dict() for v in list(report.violations)[:20]]
            return self._blocked_finalize(
                "FINAL_STAGE_QUALITY_VIOLATIONS",
                f"封板前重跑最终全量质检仍有 {report.count} 项违规；不得封板；零在线写入",
                state=state, workflow_id=workflow_id, violations=violations), dict(state)
        deferred_by_rule = fq.get("deferred_by_rule") if isinstance(fq.get("deferred_by_rule"), Mapping) else {}
        deferred_count = fq.get("deferred_count")
        declared = any(state.get(k) for k in ("deferred", "deferred_rules", "scope_not_generated"))
        if (deferred_count not in (0,) or deferred_by_rule or declared
                or fq.get("deferred_as_pass") is True):
            return self._blocked_finalize(
                "FINAL_STAGE_DEFERRED_NOT_ALLOWED",
                "最终阶段不得带 deferred（deferred 不计作 PASS）；请补齐依赖规则并全量通过后重新提交阶段3；零在线写入",
                state=state, workflow_id=workflow_id, deferred_count=deferred_count,
                deferred_by_rule=copy.deepcopy(dict(deferred_by_rule))), dict(state)
        if (fq.get("full_rules") is not True or fq.get("passed") is not True
                or fq.get("final_quality_pass") is not True
                or str(state.get("final_model_hash") or "") != model.content_hash()):
            return self._blocked_finalize(
                "FINAL_QUALITY_NOT_VERIFIED",
                "阶段3最终全量质检记录不是全量通过或与当前最终模型哈希不一致；零在线写入",
                state=state, workflow_id=workflow_id), dict(state)
        if cur == _cs.S5_SUPPORT:
            try:
                state_next = _cs.confirm_final(state, confirmed_by=confirm_by,
                                               evidence=confirm_evidence)
            except _cs.CollaborationStateError as exc:
                return self._blocked_finalize(exc.code, exc.message, state=state,
                                              workflow_id=workflow_id), dict(state)
            try:
                self._save_staged_state(state_next, path)
            except EntryError as exc:
                return exc.to_dict(), dict(state)
            return None, dict(state_next)
        stored = state.get("confirmation") if isinstance(state.get("confirmation"), Mapping) else {}
        if (str(stored.get("confirmed_by") or "") != confirm_by
                or str(stored.get("evidence") or "") != confirm_evidence):
            return self._blocked_finalize(
                "CONFIRMATION_MISMATCH",
                "该最终版本已绑定其他确认记录；当前确认人/证据与已记录最终确认不一致，拒绝替换或冒用确认；零在线写入",
                state=state, workflow_id=workflow_id), dict(state)
        return None, dict(state)

    def _op_finalize(self, req: Mapping[str, Any], allow_write: bool, job_id: str) -> dict[str, Any]:
        threads: list[Any] = []
        threads_source: str | None = None
        cfg: dict[str, Any] | None = None
        _tokens: dict[str, Any] = {}
        cfg_path: Path | None = None
        if req.get("testbed_config"):
            cfg_path, cfg, _tokens = self._load_testbed_config(req.get("testbed_config"), require=())
        evidence_dir: Path | None = None
        if req.get("evidence_dir"):
            evidence_dir = Path(str(req["evidence_dir"])).expanduser()
            if not evidence_dir.is_absolute():
                evidence_dir = (Path.cwd() / evidence_dir).resolve()
        elif cfg_path is not None:
            evidence_dir = cfg_path.parent
        tp_raw = req.get("threads_path") or (str(evidence_dir / "threads.json") if evidence_dir else None)
        if tp_raw:
            tp = Path(str(tp_raw)).expanduser()
            if not tp.is_absolute():
                tp = (Path.cwd() / tp).resolve()
            if tp.is_file():
                data = _json_load(tp, stage="finalize", missing_reason="THREADS_STATE_NOT_FOUND",
                                  invalid_reason="THREADS_STATE_INVALID", what="threads state")
                if isinstance(data, Mapping):
                    raw_threads = data.get("threads")
                else:
                    raw_threads = data
                if not isinstance(raw_threads, list):
                    raise EntryError("finalize", "THREADS_STATE_INVALID",
                                     f"threads 状态文件 threads 必须为列表：{tp}")
                threads = raw_threads
                threads_source = str(tp)
        process_id = str(req.get("process_id") or req.get("flow") or (cfg or {}).get("run_id_name") or "").strip() or None
        flow = str(req.get("flow") or (cfg or {}).get("flow_title") or "").strip() or None
        base = {
            "process_id": process_id, "flow": flow,
            "write_calls": 0, "online_writes": 0, "delivered": False,
            "threads_source": threads_source, "active_comments_after": None,
            "snapshot_id": None, "snapshot_hash": None, "finalize_supported": False,
        }
        staged_ctx = self._finalize_staged_context(
            req, str((_tokens or {}).get("doc") or ""), cfg)
        if isinstance(staged_ctx, Mapping) and staged_ctx.get("error") is not None:
            return staged_ctx["error"]
        staged_state: dict[str, Any] | None = (
            staged_ctx.get("state") if isinstance(staged_ctx, Mapping) else None)
        staged_path: Path | None = (
            Path(str(staged_ctx.get("path"))) if isinstance(staged_ctx, Mapping)
            and staged_ctx.get("path") else None)
        staged_workflow_id = str(staged_ctx.get("workflow_id") or "") if isinstance(staged_ctx, Mapping) else ""
        confirm_by = str(req.get("confirm_by") or "").strip()
        confirm_evidence = str(req.get("confirm_evidence") or "").strip()
        confirm_role = str(req.get("confirm_role") or "user").strip()
        confirm_at = str(req.get("confirm_at") or "").strip()
        gate_blocked = plan_comments(threads, (), None, finalize=True).to_dict()
        if not confirm_by:
            out = error_envelope(
                "finalize", "USER_CONFIRMATION_REQUIRED",
                "封板必须由用户/业务负责人显式确认（confirm_by + confirm_evidence）；当前未确认，状态 blocked，零在线写入/不处理评论",
                error_code="USER_CONFIRMATION_REQUIRED", status="blocked",
                gate=gate_blocked, blockers=list(gate_blocked.get("blockers") or []),
                **base,
            )
            return out
        if confirm_role not in ("user", "business_owner"):
            gate = plan_comments(threads, (), {"confirmed": True, "confirmed_by": confirm_by,
                                               "role": confirm_role, "confirmed_at": confirm_at},
                                 finalize=True).to_dict()
            out = error_envelope(
                "finalize", "CONFIRMATION_INVALID",
                "确认角色仅允许 user 或 business_owner；AI/其他角色不能封板，零在线写入",
                error_code="CONFIRMATION_INVALID", status="blocked", gate=gate,
                blockers=list(gate.get("blockers") or []), **base,
            )
            return out
        if not confirm_evidence:
            out = error_envelope(
                "finalize", "CONFIRMATION_EVIDENCE_REQUIRED",
                "已给 confirm_by 但缺少 confirm_evidence（用户确认原文/工单/消息号）；确认不完整，零在线写入",
                error_code="CONFIRMATION_EVIDENCE_REQUIRED", status="blocked",
                gate=gate_blocked, blockers=["confirm_evidence_required"], **base,
            )
            return out
        confirmation = (FinalizeConfirmation.user(confirm_by, confirm_at)
                        if confirm_role == "user"
                        else FinalizeConfirmation.business_owner(confirm_by, confirm_at))
        gate_obj = plan_comments(threads, (), confirmation, finalize=True)
        gate = gate_obj.to_dict()
        blockers = list(gate.get("blockers") or [])
        if "ai_cannot_finalize" in blockers:
            out = error_envelope(
                "finalize", "AI_CANNOT_FINALIZE",
                "AI/助手不能替用户封板；请由真实用户或业务负责人确认。零在线写入，未处理评论",
                error_code="AI_CANNOT_FINALIZE", status="blocked", gate=gate,
                blockers=blockers, confirmation_valid=False, **base,
            )
            return out
        if not gate_obj.can_finalize:
            out = error_envelope(
                "finalize", "CONFIRMATION_BLOCKED",
                "人工确认闸未通过：查看 blockers；零在线写入，未处理评论",
                error_code="CONFIRMATION_BLOCKED", status="blocked", gate=gate,
                blockers=blockers, confirmation_valid=False, **base,
            )
            return out
        staged_state_after: dict[str, Any] | None = staged_state
        if staged_state is not None and staged_path is not None:
            pre_err, staged_state_after = self._staged_finalize_precheck(
                req, staged_state, staged_path, confirm_by, confirm_evidence, confirm_role)
            if pre_err is not None:
                return pre_err
        # ---- Round13: real finalize via FinalizeService (R-KB-01 / D11-05) ----
        # Confirmation gate passed above; now actually resolve active comments,
        # freeze an immutable FinalSnapshot, ingest the KB record from it, and
        # write the freeze marker that blocks ordinary refreshes.
        from .finalize import FinalizeService

        doc_token = str((_tokens or {}).get("doc") or "")
        if not cfg or not doc_token:
            out = error_envelope(
                "finalize", "INVALID_TESTBED_CONFIG",
                "封板需要新副本 testbed_config（含 doc.token）；未执行任何在线写入",
                error_code="INVALID_TESTBED_CONFIG", gate=gate, blockers=blockers,
                confirmation_valid=True, confirmation_recorded=False, **base,
            )
            return out
        threads_file: Path | None = None
        if tp_raw:
            threads_file = Path(str(tp_raw)).expanduser()
        elif evidence_dir is not None:
            threads_file = evidence_dir / "threads.json"
        if threads_file is not None and not threads_file.is_absolute():
            threads_file = (Path.cwd() / threads_file).resolve()
        adapter = self._make_adapter(req)
        comments = self._comment_gateway(adapter)
        raw_doc = cfg.get("doc") if isinstance(cfg.get("doc"), Mapping) else {}
        from .doc_render import platform_url as _platform_url
        doc_url = _platform_url("doc", doc_token, raw_doc.get("url"))
        flow_title = str(flow or cfg.get("flow_title") or raw_doc.get("name") or "")
        snap_root = Path(str(req.get("snapshot_dir") or (self.state_dir / "finalize_state"))).expanduser()
        if not snap_root.is_absolute():
            snap_root = (Path.cwd() / snap_root).resolve()
        kb_root = Path(str(req.get("kb_dir") or (snap_root / "kb"))).expanduser()
        if not kb_root.is_absolute():
            kb_root = (Path.cwd() / kb_root).resolve()
        freeze_dir = snap_root / "freeze"
        svc = OnlineReviewService(
            doc_token, doc_url=doc_url, flow_title=flow_title,
            reader=adapter, comments=comments,
            state_path=threads_file, freeze_dir=freeze_dir,
        )
        normalized_conf = gate_obj.confirmation or {"role": confirm_role}
        tags_raw = req.get("tags")
        tags = [str(x) for x in tags_raw] if isinstance(tags_raw, (list, tuple)) and tags_raw else [
            str(flow_title or flow or "流程文件"), "封板",
        ]
        fs = FinalizeService(
            svc, snapshot_dir=snap_root, kb_dir=kb_root,
            flow_key=str(process_id or flow or "flow"),
            template_version=str(req.get("template_version") or cfg.get("template_version") or "flow-expert.template/default"),
            standard_version=str(req.get("standard_version") or "flow-expert.quality/default"),
            tags=tags, freeze_dir=freeze_dir,
        )
        conf = {
            "confirmed": True, "confirmed_by": confirm_by,
            "role": str(normalized_conf.get("role") or confirm_role),
            "confirmed_at": str(normalized_conf.get("confirmed_at") or confirm_at),
            "confirm_evidence": confirm_evidence,
        }
        result = fs.finalize(conf, confirm_evidence=confirm_evidence)
        if staged_state_after is not None and result.get("ok") is True:
            snap_hash = str(result.get("snapshot_hash") or "")
            if staged_state_after.get("stage") == _cs.S6_CONFIRMED and snap_hash:
                try:
                    frozen_state = _cs.mark_frozen(staged_state_after, frozen_snapshot_hash=snap_hash)
                    if staged_path is not None:
                        self._save_staged_state(frozen_state, staged_path)
                    staged_state_after = frozen_state
                except _cs.CollaborationStateError as exc:
                    result = dict(result)
                    result["staged_state_sync_error"] = f"{exc.code}: {exc.message[:200]}"
                except EntryError as exc:
                    result = dict(result)
                    result["staged_state_sync_error"] = str(exc.message or exc.reason)[:200]
        staged_record: dict[str, Any] | None = None
        if staged_state_after is not None:
            staged_record = {
                "schema": THREE_STAGE_SCHEMA,
                "workflow_id": staged_workflow_id or str(staged_state_after.get("process_code") or ""),
                "state_stage": staged_state_after.get("stage"),
                "state_version": staged_state_after.get("version"),
                "final_model_hash": staged_state_after.get("final_model_hash"),
                "final_quality": {
                    key: copy.deepcopy((staged_state_after.get("final_quality") or {}).get(key))
                    for key in ("passed", "full_rules", "active_count", "deferred_count",
                                "deferred_by_rule", "final_quality_pass", "deferred_as_pass")
                },
                "confirmation_bound": True,
            }
        release_binding: dict[str, Any] = {
            "schema": _runtime_provenance.SCHEMA, "verified": False,
            "reason": "runtime_release_binding_unavailable",
        }
        try:
            release_binding = _runtime_provenance.installed_release_binding()
        except _runtime_provenance.RuntimeProvenanceError as exc:
            release_binding["reason"] = str(exc)
        record = {
            "schema": "flow.expert.finalize-audit/1.0",
            "job_id": job_id, "intent": "finalize",
            "recorded_at": self._now(),
            "confirm_by": confirm_by, "confirm_role": confirm_role,
            "confirm_at": confirm_at, "confirm_evidence": confirm_evidence,
            "process_id": process_id, "flow": flow,
            "threads_source": threads_source,
            "gate": gate,
            "status": result.get("status"),
            "ok": bool(result.get("ok")),
            "online_writes": result.get("online_writes", 0),
            "snapshot_id": result.get("snapshot_id"),
            "snapshot_hash": result.get("snapshot_hash"),
            "snapshot_path": result.get("snapshot_path"),
            "kb_record_id": result.get("kb_record_id"),
            "kb_path": result.get("kb_path"),
            "active_comments_after": result.get("active_comments_after"),
            "release_binding": release_binding,
            "note": "真实封板：人工确认闸通过后执行 resolve active→0、FinalSnapshot 冻结、知识库从快照入库并回读校验；freeze 标记拦截普通刷新。",
        }
        if staged_record is not None:
            record["three_stage"] = copy.deepcopy(staged_record)
        record_path = self.state_dir / "finalize" / f"{job_id}.json"
        self._atomic_write_json(record_path, sanitize(record, self._secrets))
        out = dict(result)
        out.update({
            "schema": ENTRY_SCHEMA,
            "process_id": process_id, "flow": flow,
            "confirmation_recorded": True, "confirmation_record_path": str(record_path),
            "threads_source": threads_source, "gate": gate, "delivered": False,
        })
        if staged_record is not None:
            out["three_stage"] = copy.deepcopy(staged_record)
        if result.get("ok") is not True:
            out["stage"] = str(result.get("stage") or "finalize")
            out["reason"] = str(result.get("error_code") or result.get("reason") or "FINALIZE_FAILED")
            out["hint"] = str(result.get("hint") or "封板未完成，查看 executed/needs_review 后重试；失败不视为已定版")
            out["error_code"] = out["reason"]
        return out

    # ------------------------------------------------------------------
    # status / selftest
    # ------------------------------------------------------------------
    def status(self, job_id: str | None = None) -> dict[str, Any]:
        if job_id:
            if not _SAFE_ID.match(job_id):
                return error_envelope("status", "INVALID_JOB_ID",
                                      "job_id 仅允许字母/数字/点/下划线/短横，长度 1-81")
            p = self.state_dir / "jobs" / f"{job_id}.json"
            if not p.is_file():
                return error_envelope("status", "JOB_NOT_FOUND",
                                      f"未找到 job {job_id}（state_dir={self.state_dir}）；请检查 --state-dir/job_id")
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                return error_envelope("status", "JOB_FILE_INVALID",
                                      f"job 文件不是合法 JSON（{type(exc).__name__}）")
            if isinstance(data, dict):
                data = dict(data)
                ok = bool(data.get("ok"))
                data["ok"] = ok
                if not ok:
                    res = data.get("result") if isinstance(data.get("result"), dict) else {}
                    data.setdefault("stage", res.get("stage") or "status")
                    data.setdefault("reason", res.get("reason") or "JOB_FAILED")
                    data.setdefault("hint", res.get("hint") or "任务未成功；查看 job.result 明细")
                    data.setdefault("error_code", res.get("error_code") or data["reason"])
                return sanitize(data, self._secrets)
            return error_envelope("status", "JOB_FILE_INVALID", "job 文件顶层必须是对象")
        jobs: list[dict[str, Any]] = []
        jobs_dir = self.state_dir / "jobs"
        if jobs_dir.is_dir():
            for p in jobs_dir.glob("*.json"):
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(d, dict):
                        jobs.append({"job_id": d.get("job_id"), "intent": d.get("intent"),
                                     "status": d.get("status"), "ok": d.get("ok"),
                                     "finished_at": d.get("finished_at")})
                except Exception:  # noqa: BLE001
                    continue
        jobs.sort(key=lambda x: (str(x.get("finished_at") or ""), str(x.get("job_id") or "")))
        return sanitize({
            "ok": True, "schema": ENTRY_SCHEMA, "service": "flow_expert_core",
            "version": ENTRY_VERSION,
            "intents": list(INTENT_NAMES),
            "preview_intents": [],
            "all_intents": list(ALL_INTENT_NAMES),
            "capabilities": copy.deepcopy(INTENT_CAPABILITIES),
            "state_dir": str(self.state_dir),
            "credentials_configured": self._credentials_configured(),
            "jobs_count": len(jobs),
            "jobs": jobs[-10:],
        }, self._secrets)

    def selftest(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []

        def add(name: str, ok: bool, detail: Any = None) -> None:
            item = {"name": name, "ok": bool(ok)}
            if detail is not None:
                item["detail"] = detail
            checks.append(item)

        add("intents_contract", tuple(INTENT_NAMES) == ("author_or_update", "sync_collaboration", "review", "finalize"))
        env = error_envelope("x", "Y", "Z")
        add("error_envelope_shape", env.get("ok") is False and env.get("stage") == "x"
            and env.get("reason") == "Y" and env.get("hint") == "Z")
        red = sanitize({"doc_token": "DOCSECRET1234567890", "nested": {"app_secret": "SUPERSECRET",
                        "url": "https://x/docx/DOCSECRET1234567890"}, "max_tokens": 512},
                       {"DOCSECRET1234567890", "SUPERSECRET"})
        red_text = json.dumps(red, ensure_ascii=False)
        add("redaction_masks_tokens_and_secrets",
            "DOCSECRET1234567890" not in red_text and "SUPERSECRET" not in red_text and red["max_tokens"] == 512)
        gate = plan_comments([], (), None, finalize=True)
        add("finalize_gate_blocks_without_confirmation",
            gate.can_finalize is False and "user_confirmation_required" in gate.blockers)
        ai_gate = plan_comments([{"comment_id": "c1", "chapter": "ch", "status": "active", "rating": "高"}],
                                (), FinalizeConfirmation.user("AI助手"), finalize=True)
        add("finalize_gate_rejects_ai", ai_gate.can_finalize is False and "ai_cannot_finalize" in ai_gate.blockers)
        compliant = Path(__file__).resolve().parent / "fixtures" / "selftest_compliant_model.json"
        if compliant.is_file():
            try:
                policy = GuardPolicy.load_default()
                compliant_model = load_model(compliant)
                report_ok = QualityGuard(policy).check(compliant_model)
                add("quality_guard_compliant_selftest_model_zero_violations",
                    report_ok.ok and report_ok.count == 0, {"count": report_ok.count})
                # Active negative control: derive a pre-closure draft in memory
                # from the packaged compliant fixture (never from research/).
                # A pre-closure model lacks mandatory L5 segments / I/O and the
                # guard must reject it; if the guard silently passes, selftest
                # fails instead of skipping.
                preclosure = compliant_model.copy()
                if preclosure.activities:
                    draft = preclosure.activities[0]
                    first_line = str(draft.description or "").splitlines()[:1]
                    draft.description = (first_line[0] if first_line else "") + "（合成前置草稿，缺少规范必需段）"
                    draft.inputs = []
                report_bad = QualityGuard(policy).check(preclosure)
                add("quality_guard_preclosure_model_must_be_red",
                    (not report_bad.ok) and report_bad.count > 0,
                    {"count": report_bad.count, "fixture": "synthetic-in-memory-preclosure"})
            except Exception as exc:  # noqa: BLE001
                add("quality_guard_probe", False, f"{type(exc).__name__}: {str(exc)[:120]}")
        else:
            add("quality_guard_fixture_present", False, "selftest compliant synthetic model fixture not found")
        import inspect as _inspect
        add("pure_tool_no_model_port",
            "gateway" not in _inspect.signature(ReviewService.__init__).parameters
            and "gateway" not in _inspect.signature(OnlineReviewService.__init__).parameters
            and tuple(INTENT_CAPABILITIES.keys()) == tuple(INTENT_NAMES)
            and not any(name in ALL_INTENT_NAMES for name in LEGACY_MODEL_INTENTS))
        ok = all(c["ok"] for c in checks)
        out: dict[str, Any] = {"ok": ok, "schema": ENTRY_SCHEMA, "service": "flow_expert_core.cli",
                               "version": ENTRY_VERSION, "selftest": checks}
        if not ok:
            out.update({"stage": "selftest", "reason": "SELFTEST_FAILED",
                        "hint": "至少一项 CLI 自检未通过，请查看 selftest 明细", "error_code": "SELFTEST_FAILED"})
        return out


def intent_needs_review(intent: Any) -> bool:  # pragma: no cover - kept for readability
    return isinstance(intent, Mapping) and intent.get("status") in ("needs_review", "conflict")
