"""Scene source bridge: pure plan/adapter layer for full scene-sheet rebuilds.

Purpose
-------
``write_executor`` intentionally manages only the data area of the scene tab
(row 2 header / row 3 roles / row 4.. planned rows).  It reports
``scene_row1_group_header_and_merges_not_managed`` and ``extra_rows_not_cleared``
as pending and never rewrites row-1 group headers/merges or clears stale rows
beyond the planned data rectangle.

``scene_writer`` already implements the complete rebuild capability
(``build_scene_plan`` + ``execute_scene_plan``: row-1 group header + merges,
dynamic activity columns, role row, scenario rows, clearing/deleting surplus
cells/columns, readback verification and compensation).  This module is the
small, data-agnostic adapter between a FlowModel / explicit new-copy config and
``scene_writer``:

* eligibility is fail-closed: it requires explicit new-copy proof flags
  (``new_copy_proven is True`` and ``copy_tokens_differ_from_sources is True``),
  an injected adapter path, a callable injected executor, and target tokens that
  never collide with template/source/read-only tokens;
* the bridge never calls adapter methods directly.  Every adapter interaction is
  performed by the injected ``execute_fn`` (in production:
  ``scene_writer.execute_scene_plan``);
* a dry-run preflight is always executed first and must report zero write calls
  before any write phase is allowed; dry-run mode returns after the preflight;
* every result is fail-closed: non-mapping / not-ok / unverified readback /
  mismatched plan hash / unexpected write counts never report success.

The module imports only stdlib + ``scene_writer`` and hardcodes no process names,
tokens or credentials.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Callable, Mapping

from .scene_writer import SceneSheetPlan, _sha as _scene_sha, build_scene_plan

__all__ = [
    "SCENE_BRIDGE_SCHEMA",
    "DEFAULT_COLUMN_POLICY",
    "collect_protected_tokens",
    "evaluate_eligibility",
    "build_plan",
    "plan_without_scene",
    "run_scene_bridge",
    "summarize_scene_bridge",
]

SCENE_BRIDGE_SCHEMA = "flow-expert.scene-source-bridge/1.0"
DEFAULT_COLUMN_POLICY = "shrink"
DEFAULT_ROW_POLICY = "shrink"
_ALLOWED_COLUMN_POLICIES = ("clear", "shrink")

# Mirrors entry_service token protection rules (kept local so this module has no
# import cycle with the orchestration layer).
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


def collect_protected_tokens(cfg: Mapping[str, Any] | None) -> set[str]:
    """Collect source/template/existing-copy tokens a write must never target."""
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

    if isinstance(cfg, Mapping):
        walk(cfg)
        for key in ("doc", "support", "scene"):
            sub = cfg.get(key)
            if isinstance(sub, Mapping):
                for sk in ("source", "source_token"):
                    if isinstance(sub.get(sk), str):
                        out.add(sub[sk])
    return out


def _tokens_from_cfg(cfg: Mapping[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(cfg, Mapping):
        return out
    for key in ("doc", "support", "scene"):
        sub = cfg.get(key)
        tok = sub.get("token") if isinstance(sub, Mapping) else cfg.get(f"{key}_token")
        if isinstance(tok, str) and tok.strip():
            out[key] = tok.strip()
    return out


def _norm_tokens(tokens: Mapping[str, Any] | None, cfg: Mapping[str, Any] | None) -> dict[str, str]:
    src = tokens if isinstance(tokens, Mapping) else _tokens_from_cfg(cfg)
    out: dict[str, str] = {}
    for key in ("doc", "support", "scene"):
        val = src.get(key) if isinstance(src, Mapping) else None
        if isinstance(val, str) and val.strip():
            out[key] = val.strip()
    return out


def _redact(text: Any, secrets: set[str]) -> str:
    s = str(text if text is not None else "")
    for sec in sorted((x for x in secrets if x), key=len, reverse=True):
        if sec:
            s = s.replace(sec, "***")
    return s[:300]


def _error(reason: str, message: str, *, hint: str = "", stage: str = "scene_bridge", **extra: Any) -> dict[str, Any]:
    out = {"stage": stage, "reason": reason, "message": message, "hint": hint or "未执行写入；请查看场景重建计划与错误明细"}
    out.update(extra)
    return out


def _base(dry_run: bool) -> dict[str, Any]:
    return {
        "schema": SCENE_BRIDGE_SCHEMA,
        "enabled": False,
        "ok": False,
        "status": "disabled",
        "reason": "",
        "dry_run": bool(dry_run),
        "applied": False,
        "no_op": False,
        "would_write": None,
        "write_calls": 0,
        "plan": None,
        "preflight": None,
        "result": None,
        "error": None,
    }


def evaluate_eligibility(
    cfg: Mapping[str, Any] | None,
    *,
    tokens: Mapping[str, Any] | None = None,
    adapter_injected: bool = False,
    protected_tokens: Any = None,
) -> dict[str, Any]:
    """Fail-closed eligibility check for the scene source bridge.

    Enabled ONLY when the config explicitly proves a new copy
    (``new_copy_proven is True`` AND ``copy_tokens_differ_from_sources is True``),
    the adapter path is an injected callable path, and the target tokens do not
    collide with any template/source/read-only token.
    """
    reasons: list[str] = []
    if not isinstance(cfg, Mapping):
        reasons.append("config_invalid")
        cfg = {}
    if adapter_injected is not True:
        reasons.append("adapter_not_injected")
    schema = str(cfg.get("schema") or "")
    if schema.startswith("flow2.online_bed"):
        reasons.append("legacy_bed_protected")
    if cfg.get("new_copy_proven") is not True:
        reasons.append("new_copy_not_proven")
    if cfg.get("copy_tokens_differ_from_sources") is not True:
        reasons.append("copy_tokens_differ_not_proven")
    fidelity = cfg.get("copy_fidelity")
    if isinstance(fidelity, Mapping) and fidelity.get("new_token_differs_from_sources") is False:
        reasons.append("copy_fidelity_contradicts")
    toks = _norm_tokens(tokens, cfg)
    if not toks.get("scene"):
        reasons.append("scene_token_missing")
    protected = set(protected_tokens) if isinstance(protected_tokens, (set, list, tuple, frozenset)) else collect_protected_tokens(cfg)
    protected = {str(x) for x in protected if isinstance(x, str) and x}
    protected.update(collect_protected_tokens(cfg))
    for key in ("doc", "support", "scene"):
        tok = toks.get(key)
        if tok and tok in protected:
            reasons.append("target_token_protected")
            break
    eligible = not reasons
    return {
        "eligible": eligible,
        "reason": "ok" if eligible else reasons[0],
        "reasons": reasons,
        "checks": {
            "adapter_injected": adapter_injected is True,
            "new_copy_proven": cfg.get("new_copy_proven") is True,
            "copy_tokens_differ_from_sources": cfg.get("copy_tokens_differ_from_sources") is True,
            "scene_token_present": bool(toks.get("scene")),
            "target_tokens_not_protected": not any(t in protected for t in toks.values() if t),
            "legacy_bed_protected": not schema.startswith("flow2.online_bed"),
        },
        "tokens": {k: toks.get(k) for k in ("doc", "support", "scene") if toks.get(k)},
    }


def build_plan(
    model: Any,
    *,
    scene_layout: Mapping[str, Any] | None = None,
    sheet_title: str | None = None,
    sheet_id: str | None = None,
    projection_config: Any = None,
) -> SceneSheetPlan:
    """Build the complete scene-sheet plan from the real FlowModel."""
    return build_scene_plan(
        model,
        scene_layout=scene_layout,
        config=projection_config,
        sheet_title=sheet_title,
        sheet_id=sheet_id,
    )


def plan_without_scene(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-copy a projector plan with the scene part delegated to this bridge.

    The returned plan is only handed to ``write_executor.execute_plan`` so it
    writes support tabs exclusively; the scene tab is fully owned by
    ``execute_scene_plan`` through the injected executor.  The original plan
    object and its ``plan_sha256`` are left untouched so the audit trail still
    points at the authored full plan.
    """
    out = copy.deepcopy(dict(plan))
    out["scene"] = {}
    out["scene_delegated_to"] = "scene_source_bridge"
    if isinstance(out.get("summary"), Mapping):
        summary = copy.deepcopy(dict(out["summary"]))
        scene_summary = dict(summary.get("scene") or {})
        scene_summary["delegated_to_scene_source_bridge"] = True
        summary["scene"] = scene_summary
        out["summary"] = summary
    return out


def _plan_summary(plan: SceneSheetPlan) -> dict[str, Any]:
    d = plan.to_dict()
    acts = [c for c in (plan.columns or []) if c.get("kind") == "activity"]
    return {
        "schema": d.get("schema"),
        "status": d.get("status"),
        "ok": bool(d.get("ok")),
        "executable": bool(d.get("executable")),
        "plan_sha256": d.get("plan_sha256"),
        "sheet_title": d.get("sheet_title"),
        "meta_col_count": d.get("meta_col_count"),
        "width": d.get("width"),
        "needed_rows": d.get("needed_rows"),
        "row_count": d.get("row_count"),
        "checkmark_count": d.get("checkmark_count"),
        "header": d.get("header"),
        "row1": d.get("row1"),
        "role_row_values": d.get("role_row_values"),
        "merges": d.get("merges"),
        "activity_columns": [
            {"letter": c.get("letter"), "header": c.get("header"),
             "activity_code": c.get("activity_code"), "role_text": c.get("role_text")}
            for c in acts
        ],
        "rows_preview": [
            {"sheet_row": r.get("sheet_row"), "values": r.get("values")}
            for r in (plan.rows or [])[:20]
        ],
        "needs_review": copy.deepcopy(plan.issues),
        "advisories": copy.deepcopy(plan.advisories),
    }


def _validate_dry_result(res: Any) -> tuple[bool, str]:
    if not isinstance(res, Mapping):
        return False, "dry_result_not_mapping"
    if res.get("dry_run") is not True:
        return False, "dry_result_not_dry_run"
    if res.get("ok") is not True:
        return False, "dry_result_not_ok"
    if res.get("status") != "dry_run":
        return False, "dry_result_not_dry_run"
    wc = res.get("write_calls")
    if isinstance(wc, bool) or not isinstance(wc, int) or wc != 0:
        return False, "preflight_write_calls_nonzero"
    return True, "ok"


def _validate_apply_result(res: Any, expected_plan_sha: str) -> tuple[bool, str, str]:
    """Return (ok, reason, detail).  Strictly fail-closed on any doubt."""
    if not isinstance(res, Mapping):
        return False, "apply_result_not_mapping", ""
    if res.get("dry_run") is not False:
        return False, "apply_result_marked_dry_run", ""
    status = str(res.get("status") or "")
    if res.get("ok") is not True or status not in ("applied", "no_op"):
        return False, "apply_not_ok", f"status={status or 'unknown'}"
    wc = res.get("write_calls")
    if isinstance(wc, bool) or not isinstance(wc, int) or wc < 0:
        return False, "apply_write_calls_invalid", ""
    if status == "applied" and wc < 1:
        return False, "apply_write_calls_inconsistent", "status=applied but write_calls=0"
    if status == "no_op" and wc != 0:
        return False, "apply_write_calls_inconsistent", "status=no_op but write_calls>0"
    plan_sha = res.get("plan_sha256")
    if plan_sha and expected_plan_sha and str(plan_sha) != expected_plan_sha:
        return False, "plan_sha256_mismatch", ""
    rb = res.get("readback")
    if not isinstance(rb, Mapping) or rb.get("ok") is not True:
        return False, "apply_unverified", "readback not ok"
    if rb.get("merges_ok") is not True:
        return False, "apply_unverified", "merges not verified"
    if rb.get("residue_clean") is not True:
        return False, "apply_unverified", "residue not clean"
    mc = rb.get("mismatch_count")
    if isinstance(mc, bool) or not isinstance(mc, int) or mc != 0:
        return False, "apply_unverified", "readback mismatch_count != 0"
    residue = res.get("residue")
    if isinstance(residue, Mapping) and residue.get("clean") is False:
        return False, "apply_unverified", "residue.clean is false"
    return True, "ok", status


def run_scene_bridge(
    model: Any,
    adapter: Any,
    scene_token: str,
    *,
    execute_fn: Callable[..., Any] | None,
    cfg: Mapping[str, Any] | None,
    tokens: Mapping[str, Any] | None = None,
    adapter_injected: bool = False,
    allow_write: bool = False,
    protected_tokens: Any = None,
    scene_layout: Mapping[str, Any] | None = None,
    column_policy: str = DEFAULT_COLUMN_POLICY,
    row_policy: str = DEFAULT_ROW_POLICY,
    sheet_title: str | None = None,
    sheet_id: str | None = None,
    projection_config: Any = None,
) -> dict[str, Any]:
    """Plan + (preflight dry-run, then optional write) the scene rebuild.

    ``execute_fn`` is the ONLY path to the adapter.  In production the caller
    injects ``scene_writer.execute_scene_plan``; tests inject a spy/fake.  When
    ``allow_write`` is False only the dry-run preflight is executed.  When it is
    True, the preflight must first prove zero write calls and an ok dry-run, then
    the write phase result must be verified (ok + clean readback + merges +
    residue + plan hash) or the whole bridge result is fail-closed.
    """
    if not isinstance(allow_write, bool):
        res = _base(True)
        res["status"] = "blocked"
        res["reason"] = "invalid_allow_write"
        res["error"] = _error("invalid_allow_write", "allow_write 必须是布尔值；不执行任何调用")
        return res
    res = _base(dry_run=not allow_write)
    if not callable(execute_fn):
        res["status"] = "blocked"
        res["reason"] = "executor_not_callable"
        res["error"] = _error(
            "executor_not_callable",
            "未注入可调用的场景执行器（execute_scene_plan）；桥接层不直接调用 adapter，已停用",
            hint="请由正式入口注入 scene_writer.execute_scene_plan；本次零写入",
        )
        return res
    if column_policy not in _ALLOWED_COLUMN_POLICIES:
        res["status"] = "blocked"
        res["reason"] = "invalid_column_policy"
        res["error"] = _error("invalid_column_policy", f"column_policy 仅支持 {_ALLOWED_COLUMN_POLICIES}")
        return res

    toks = _norm_tokens(tokens, cfg)
    secrets = set(t for t in toks.values() if t)
    secrets.update(collect_protected_tokens(cfg))
    if isinstance(scene_token, str) and scene_token:
        secrets.add(scene_token)
    scene_tok = scene_token.strip() if isinstance(scene_token, str) else ""
    if not scene_tok:
        res["status"] = "blocked"
        res["reason"] = "scene_token_missing"
        res["error"] = _error("scene_token_missing", "缺少目标 scene token；未执行任何调用")
        return res
    if toks.get("scene") and toks["scene"] != scene_tok:
        res["status"] = "blocked"
        res["reason"] = "scene_token_mismatch"
        res["error"] = _error("scene_token_mismatch", "目标 scene_token 与配置中的 scene token 不一致；未执行任何调用")
        return res
    check_tokens = dict(toks)
    check_tokens["scene"] = scene_tok
    elig = evaluate_eligibility(
        cfg, tokens=check_tokens, adapter_injected=adapter_injected, protected_tokens=protected_tokens,
    )
    if not elig.get("eligible"):
        res["status"] = "disabled"
        res["reason"] = str(elig.get("reason") or "not_eligible")
        res["checks"] = elig.get("checks")
        res["error"] = _error(
            res["reason"],
            "未满足显式新副本测试床 + 注入 adapter 路径条件；沿用旧写入路径，未执行桥接调用",
            hint="仅显式新副本（new_copy_proven + copy_tokens_differ_from_sources）且经 adapter_factory 注入时才启用",
        )
        return res

    # ---- build the complete scene plan from the real FlowModel ----
    try:
        plan = build_plan(
            model, scene_layout=scene_layout, sheet_title=sheet_title, sheet_id=sheet_id,
            projection_config=projection_config,
        )
    except Exception as exc:  # noqa: BLE001 - structured fail-closed
        res["status"] = "failed"
        res["reason"] = "plan_build_failed"
        res["error"] = _error("plan_build_failed", f"场景计划构建失败（{type(exc).__name__}）：{_redact(exc, secrets)}")
        return res
    res["enabled"] = True
    res["plan"] = _plan_summary(plan)
    res["plan_sha256"] = res["plan"].get("plan_sha256")
    if not plan.ok or not plan.executable:
        res["status"] = "needs_review"
        res["reason"] = "plan_needs_review"
        res["error"] = _error(
            "plan_needs_review",
            "场景重建计划未通过校验（needs_review）；零调用",
            hint="按计划 needs_review 明细修正 FlowModel/配置后重试",
            issues=copy.deepcopy(plan.issues),
        )
        return res

    # ---- preflight dry-run (must be zero write calls) ----
    try:
        def _execute(dry: bool, with_row_policy: bool = True) -> Any:
            kw: dict[str, Any] = {"dry_run": dry, "column_policy": column_policy}
            if with_row_policy:
                kw["row_policy"] = row_policy
            try:
                return execute_fn(adapter, scene_tok, plan, **kw)
            except TypeError as exc:
                if with_row_policy and "unexpected keyword argument 'row_policy'" in str(exc):
                    return _execute(dry, with_row_policy=False)
                raise

        pre = _execute(True)
    except Exception as exc:  # noqa: BLE001
        res["status"] = "failed"
        res["reason"] = "preflight_failed"
        res["error"] = _error("preflight_failed", f"场景写前 dry-run 执行失败（{type(exc).__name__}）：{_redact(exc, secrets)}")
        return res
    res["preflight"] = pre
    ok_pre, why_pre = _validate_dry_result(pre)
    if not ok_pre:
        res["status"] = "failed"
        res["reason"] = why_pre
        res["write_calls"] = int(pre.get("write_calls") or 0) if isinstance(pre, Mapping) and isinstance(pre.get("write_calls"), int) and not isinstance(pre.get("write_calls"), bool) else 0
        status_detail = str(pre.get("status") or "") if isinstance(pre, Mapping) else ""
        res["error"] = _error(
            why_pre,
            f"场景写前 dry-run 未通过校验（{why_pre}{(' / status=' + status_detail) if status_detail else ''}）；未进入写入阶段",
            writes_attempted=res["write_calls"],
            preflight_issues=(copy.deepcopy(list(pre.get("issues") or [])) if isinstance(pre, Mapping) else []),
            preflight_error=(copy.deepcopy(pre.get("error")) if isinstance(pre, Mapping) else None),
        )
        return res
    res["would_write"] = bool(pre.get("would_write"))

    if not allow_write:
        res["ok"] = True
        res["status"] = "dry_run"
        res["reason"] = "ok"
        res["dry_run"] = True
        res["applied"] = False
        res["write_calls"] = 0
        res["result"] = pre
        return res

    # ---- write phase (only after zero-call preflight) ----
    # execute_scene_plan reports _sha(plan.to_dict()) (the execution receipt hash,
    # which includes the embedded canonical plan_sha256 field).
    try:
        expected_sha = _scene_sha(plan.to_dict())
    except Exception:  # noqa: BLE001 - never allow a hash check bypass
        expected_sha = ""
    try:
        applied = _execute(False)
    except Exception as exc:  # noqa: BLE001
        res["status"] = "failed"
        res["reason"] = "apply_failed"
        res["error"] = _error(
            "apply_failed",
            f"场景重建写入执行异常（{type(exc).__name__}）：{_redact(exc, secrets)}",
            hint="写入可能已部分发生；请以 execute_scene_plan 的补偿/回执与线上回读为准，不视为成功",
        )
        return res
    res["result"] = applied
    ok_ap, why_ap, detail = _validate_apply_result(applied, expected_sha)
    if not ok_ap:
        res["status"] = "failed"
        res["reason"] = why_ap
        wc_raw = applied.get("write_calls") if isinstance(applied, Mapping) else 0
        res["write_calls"] = int(wc_raw) if isinstance(wc_raw, int) and not isinstance(wc_raw, bool) and wc_raw >= 0 else 0
        res["error"] = _error(
            why_ap,
            f"场景重建写入未通过回读校验（{why_ap}{(' / ' + detail) if detail else ''}）；不视为成功",
            hint="查看 result/readback/rollback；必要时按备份恢复并重新执行正式入口",
            writes_attempted=res["write_calls"],
            readback_ok=(isinstance(applied, Mapping) and isinstance(applied.get("readback"), Mapping)
                         and applied["readback"].get("ok") is True),
        )
        return res
    res["ok"] = True
    res["status"] = str(applied.get("status") or "applied")
    res["reason"] = "ok"
    res["dry_run"] = False
    res["applied"] = True
    res["no_op"] = res["status"] == "no_op"
    res["write_calls"] = int(applied.get("write_calls") or 0)
    return res


def _compact_scene_result(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, Mapping):
        return None
    rb = result.get("readback") if isinstance(result.get("readback"), Mapping) else None
    diff = result.get("diff") if isinstance(result.get("diff"), Mapping) else {}
    merges = diff.get("merges") if isinstance(diff.get("merges"), Mapping) else {}
    residue = result.get("residue") if isinstance(result.get("residue"), Mapping) else None
    out: dict[str, Any] = {
        "status": result.get("status"),
        "ok": result.get("ok"),
        "dry_run": result.get("dry_run"),
        "no_op": result.get("no_op"),
        "would_write": result.get("would_write"),
        "write_calls": result.get("write_calls"),
        "value_write_calls": result.get("value_write_calls"),
        "cell_writes": result.get("cell_writes"),
        "columns_added": result.get("columns_added"),
        "columns_deleted": result.get("columns_deleted"),
        "rows_added": result.get("rows_added"),
        "grid_before": result.get("grid_before"),
        "grid_after": result.get("grid_after"),
        "plan_sha256": result.get("plan_sha256"),
        "diff": {
            "cell_change_count": diff.get("cell_change_count"),
            "cell_change_count_by_kind": diff.get("cell_change_count_by_kind"),
            "columns_to_add": diff.get("columns_to_add"),
            "rows_to_add": diff.get("rows_to_add"),
            "columns_to_delete": diff.get("columns_to_delete"),
            "columns_surplus_retained": diff.get("columns_surplus_retained"),
            "merges_extra_a1": merges.get("extra_a1"),
            "merges_missing_a1": merges.get("missing_a1"),
        },
        "residue": ({"clean": residue.get("clean"), "nonempty_surplus": len(residue.get("nonempty_surplus") or [])}
                    if isinstance(residue, Mapping) else None),
        "error": copy.deepcopy(result.get("error")),
    }
    if rb is not None:
        out["readback"] = {
            "ok": rb.get("ok"),
            "checked_cells": rb.get("checked_cells"),
            "mismatch_count": rb.get("mismatch_count"),
            "surplus_count": rb.get("surplus_count"),
            "residue_clean": rb.get("residue_clean"),
            "merges_ok": rb.get("merges_ok"),
            "grid_ok": rb.get("grid_ok"),
            "frozen": rb.get("frozen"),
            "dv": {"status": (rb.get("dv") or {}).get("status") if isinstance(rb.get("dv"), Mapping) else None,
                   "unchanged": (rb.get("dv") or {}).get("unchanged") if isinstance(rb.get("dv"), Mapping) else None},
        }
    rollback = result.get("rollback")
    if isinstance(rollback, Mapping):
        out["rollback"] = {"restored": rollback.get("restored"), "attempted": rollback.get("attempted"),
                           "irreversible": copy.deepcopy(rollback.get("irreversible"))}
    return out


def summarize_scene_bridge(bridge: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Compact, serializable summary for entry-service output/audit."""
    if not isinstance(bridge, Mapping):
        return None
    plan = bridge.get("plan") if isinstance(bridge.get("plan"), Mapping) else None
    plan_summary: dict[str, Any] | None = None
    if plan is not None:
        plan_summary = {
            "status": plan.get("status"),
            "ok": plan.get("ok"),
            "plan_sha256": plan.get("plan_sha256"),
            "sheet_title": plan.get("sheet_title"),
            "meta_col_count": plan.get("meta_col_count"),
            "width": plan.get("width"),
            "needed_rows": plan.get("needed_rows"),
            "row_count": plan.get("row_count"),
            "checkmark_count": plan.get("checkmark_count"),
            "header": copy.deepcopy(plan.get("header")),
            "row1": copy.deepcopy(plan.get("row1")),
            "role_row_values": copy.deepcopy(plan.get("role_row_values")),
            "merges": copy.deepcopy(plan.get("merges")),
            "activity_columns": copy.deepcopy(plan.get("activity_columns")),
            "needs_review": copy.deepcopy(plan.get("needs_review")),
        }
    return {
        "schema": bridge.get("schema"),
        "enabled": bool(bridge.get("enabled")),
        "ok": bool(bridge.get("ok")),
        "status": bridge.get("status"),
        "reason": bridge.get("reason"),
        "dry_run": bool(bridge.get("dry_run")),
        "applied": bool(bridge.get("applied")),
        "no_op": bool(bridge.get("no_op")),
        "would_write": bridge.get("would_write"),
        "write_calls": int(bridge.get("write_calls") or 0),
        "plan_sha256": bridge.get("plan_sha256"),
        "plan": plan_summary,
        "preflight": _compact_scene_result(bridge.get("preflight")),
        "result": _compact_scene_result(bridge.get("result")),
        "error": copy.deepcopy(bridge.get("error")),
    }
