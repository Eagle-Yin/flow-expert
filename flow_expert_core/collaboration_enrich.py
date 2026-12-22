"""Stage-3 enrichment after user edits: roles, KCP/PPI, chart and gap analysis.

Pure injected-completion module. It does not overwrite the user-confirmed
scenarios/activities; proposed changes go to gap_analysis/pending for review.
This still is NOT the final FlowModel quality gate.
"""
from __future__ import annotations

import json
import copy
import uuid
from typing import Any, Callable, Mapping

from .source_model_builder import _parse_response_text


def normalize_bi_options(items: Any) -> None:
    """Map verbose BI descriptions to the template's enum vocabulary in place.

    Original model wording is preserved in ``extras`` for audit/review; no
    business fact is dropped and values already legal remain untouched.
    """
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        extras = item.get("extras")
        if not isinstance(extras, dict):
            extras = {}; item["extras"] = extras
        fmt = str(item.get("field_format") or "").strip()
        if fmt not in ("数字", "文本", "日期") and fmt:
            extras["original_field_format"] = fmt
            item["field_format"] = ("数字" if any(x in fmt for x in ("金额", "数量", "数值", "数字"))
                                    else "日期" if any(x in fmt for x in ("日期", "时间")) else "文本")
        method = str(item.get("edit_method") or "").strip()
        if method not in ("下拉", "不可编辑", "弹出", "直接编辑") and method:
            extras["original_edit_method"] = method
            item["edit_method"] = (
                "下拉" if any(x in method for x in ("下拉", "选择", "点选"))
                else "弹出" if any(x in method for x in ("上传", "附件", "弹出"))
                else "不可编辑" if any(x in method for x in (
                    "自动带出", "自动回写", "自动计算", "自动判定", "自动比对", "自动校验",
                    "系统生成", "系统根据", "引用或系统", "不可编辑", "不可修改", "不可直接修改", "不可手工", "不可手工修改",
                    "仅可核对", "只读"))
                else "直接编辑")
        src = str(item.get("source_type") or "").strip()
        if src not in ("引用", "新增") and src:
            extras["original_source_type"] = src
            item["source_type"] = "新增"

ENRICH_SCHEMA = {
    "type": "object",
    "required": ["roles", "kcps", "ppis", "flowchart", "gap_analysis", "assumptions_pending_confirmation"],
    "properties": {
        "roles": {"type": "array", "items": {"type": "object"}},
        "kcps": {"type": "array", "items": {"type": "object"}},
        "ppis": {"type": "array", "items": {"type": "object"}},
        "metrics": {"type": "array", "items": {"type": "object"}},
        "l6_tasks": {"type": "array", "items": {"type": "object"}},
        "business_rules": {"type": "array", "items": {"type": "object"}},
        "bi_items": {"type": "array", "items": {"type": "object"}},
        "flowchart": {"type": "object"},
        "gap_analysis": {"type": "array", "items": {"type": "string"}},
        "assumptions_pending_confirmation": {"type": "array", "items": {"type": "string"}},
    },
}
SYSTEM_PROMPT = (
    "你是流程专家补全助手。用户已审阅并修改场景/活动描述；用户明确修改优先于来源原文，不得改回用户确认内容。"
    "只输出一个JSON对象：roles（角色职责表，含code/name/duties/activities）、kcps（关键控制点，含code/name/description/activity_ref/ppi_refs）、"
    "ppis（过程绩效指标，含code/name/definition/formula/data_source/kcp_refs/metrics）、"
    "flowchart（与确认版活动一致的节点与边）、gap_analysis（缺失、冲突、待补业务点，不自行改定确认内容）、"
    "assumptions_pending_confirmation（待用户确认问题）。仅依据来源和已确认草案，不编造；无依据的指标写待确认，不填占位。"
)


class EnrichmentError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def canonicalize_enrichment(confirmed_draft: Mapping[str, Any], enriched: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Deterministic technical ids and unique code->id refs; never invents business content."""
    draft = copy.deepcopy(dict(confirmed_draft))
    out = copy.deepcopy(dict(enriched))
    name = str((draft.get("business_definition") or {}).get("name") or "draft")
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert:collaboration-enrichment:" + name)

    def ident(kind: str, code: Any) -> str:
        return str(uuid.uuid5(ns, kind + ":" + str(code)))

    activities = [a for a in (draft.get("activity_descriptions") or []) if isinstance(a, dict)]
    act_by_code = {str(a.get("code")): a for a in activities if a.get("code")}
    roles = [dict(r) for r in (enriched.get("roles") or []) if isinstance(r, Mapping)]
    role_by_code = {}
    for idx, role in enumerate(roles, start=1):
        role["id"] = role.get("id") or ident("role", role.get("code") or idx)
        role["seq"] = idx
        if isinstance(role.get("duties"), str):
            role["duties"] = [role["duties"]] if role["duties"].strip() else []
        role.setdefault("positions", [])
        role_by_code[str(role.get("code"))] = role
    # Deterministically derive activity responsibility from roles.activities.
    assigned: dict[str, list[dict[str, Any]]] = {k: [] for k in act_by_code}
    for role in roles:
        for code in role.get("activities") or []:
            if str(code) in assigned:
                assigned[str(code)].append(role)
    for code, activity in act_by_code.items():
        owners = assigned.get(code, [])
        if owners:
            activity["role_refs"] = [r["id"] for r in owners]
            activity["role_text"] = "；".join(str(r.get("name") or "") for r in owners)
    columns = copy.deepcopy(out.get("scene_columns") or draft.get("scene_columns") or [])
    by_id = {str(a.get("id")): a for a in activities}
    for col in columns:
        if not isinstance(col, dict):
            continue
        act = by_id.get(str(col.get("activity_ref") or "")) or act_by_code.get(str(col.get("code") or ""))
        if act:
            col["activity_ref"] = act.get("id")
            col["role_refs"] = list(act.get("role_refs") or [])
            col["role_text"] = act.get("role_text") or ""
    out["scene_columns"] = columns

    ppis = [dict(p) for p in (enriched.get("ppis") or []) if isinstance(p, Mapping)]
    ppi_by_code = {}
    ppi_ids = set()
    for idx, ppi in enumerate(ppis, start=1):
        ppi["id"] = ppi.get("id") or ident("ppi", ppi.get("code") or idx)
        ppi["seq"] = idx
        ppi_by_code[str(ppi.get("code"))] = ppi
        ppi_ids.add(ppi["id"])
    kcps = [dict(k) for k in (enriched.get("kcps") or []) if isinstance(k, Mapping)]
    kcp_by_code = {}
    kcp_ids = set()
    for idx, kcp in enumerate(kcps, start=1):
        kcp["id"] = kcp.get("id") or ident("kcp", kcp.get("code") or idx)
        kcp["seq"] = idx
        if not kcp.get("control_requirement") and kcp.get("description"):
            kcp["control_requirement"] = kcp["description"]
        kcp_by_code[str(kcp.get("code"))] = kcp
        kcp_ids.add(kcp["id"])
    for kcp in kcps:
        act = act_by_code.get(str(kcp.get("activity_ref") or ""))
        if act:
            kcp["activity_ref"] = act["id"]
            kcp["activity_name"] = act.get("name") or ""
        kcp["ppi_refs"] = [ppi_by_code[str(x)]["id"] if str(x) in ppi_by_code else str(x)
                           for x in (kcp.get("ppi_refs") or []) if str(x) in ppi_by_code or str(x) in ppi_ids]
        owner = role_by_code.get(str(kcp.get("owner_role_ref") or ""))
        if owner:
            kcp["owner_role_ref"] = owner["id"]
            kcp["owner_role_text"] = owner.get("name") or ""
    for ppi in ppis:
        ppi["kcp_refs"] = [kcp_by_code[str(x)]["id"] if str(x) in kcp_by_code else str(x)
                           for x in (ppi.get("kcp_refs") or []) if str(x) in kcp_by_code or str(x) in kcp_ids]
        act = act_by_code.get(str(ppi.get("activity_ref") or ""))
        if act:
            ppi["activity_ref"] = act["id"]
            ppi["activity_name"] = act.get("name") or ""
        owner = role_by_code.get(str(ppi.get("responsible_role_ref") or ""))
        if owner:
            ppi["responsible_role_ref"] = owner["id"]
            ppi["responsible_role_text"] = owner.get("name") or ""
    out["roles"] = roles
    out["kcps"] = kcps
    out["ppis"] = ppis
    normalize_bi_options(out.get("bi_items"))
    draft["activity_descriptions"] = activities
    return draft, out


def apply_ppi_details_and_project_metrics(confirmed_draft: Mapping[str, Any],
                                          enriched: Mapping[str, Any],
                                          details: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Merge small per-PPI detail calls, then deterministically project valid PPI metrics."""
    draft, out = canonicalize_enrichment(confirmed_draft, enriched)
    acts = {str(a.get("code")): a for a in draft.get("activity_descriptions") or [] if isinstance(a, Mapping)}
    roles_by_id = {str(r["id"]): r for r in out.get("roles") or [] if isinstance(r, Mapping) and r.get("id")}
    roles_by_code = {str(r.get("code")): r for r in out.get("roles") or [] if isinstance(r, Mapping) and r.get("code")}
    by_code = {str(d.get("code")): d for d in details or [] if isinstance(d, Mapping) and d.get("code")}
    ppis = [dict(p) for p in out.get("ppis") or [] if isinstance(p, Mapping)]
    kcps = [k for k in out.get("kcps") or [] if isinstance(k, Mapping)]
    projected: list[dict[str, Any]] = []
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert:ppi-metrics-projection")
    for seq, ppi in enumerate(ppis, start=1):
        d = by_code.get(str(ppi.get("code")), {})
        for field in ("purpose", "target"):
            if str(d.get(field) or "").strip():
                ppi[field] = str(d[field]).strip()
        for field in ("responsible_role_ref", "responsible_role_text"):
            if str(d.get(field) or "").strip():
                ppi[field] = str(d[field]).strip()
        if ppi.get("responsible_role_ref") in roles_by_code:
            role = roles_by_code[ppi["responsible_role_ref"]]
            ppi["responsible_role_ref"] = role["id"]
            ppi.setdefault("responsible_role_text", role.get("name", ""))
        act_code = str(d.get("activity_ref") or "").strip()
        if act_code in acts:
            candidate_act_id = acts[act_code]["id"]
            linked_kcp_acts = {
                str(k.get("activity_ref")) for k in kcps
                if ppi.get("id") in (k.get("ppi_refs") or []) and k.get("activity_ref")
            }
            if not linked_kcp_acts or candidate_act_id in linked_kcp_acts:
                ppi["activity_ref"] = candidate_act_id
                ppi["activity_name"] = acts[act_code].get("name", "")
        # Project only when authoritative required source values are present.
        required = ("name", "definition", "purpose", "formula", "target", "data_source")
        role_ok = str(ppi.get("responsible_role_ref") or "") in roles_by_id
        acts_by_id = {str(a.get("id")): a for a in draft.get("activity_descriptions") or [] if isinstance(a, Mapping)}
        owner_act = acts_by_id.get(str(ppi.get("activity_ref") or ""))
        activity_ok = bool(owner_act and ppi.get("responsible_role_ref") in (owner_act.get("role_refs") or []))
        if not role_ok or not activity_ok or any(not str(ppi.get(f) or "").strip() for f in required):
            ppi.pop("metric_ref", None)
            continue
        role = roles_by_id[str(ppi["responsible_role_ref"])]
        ppi["responsible_role_text"] = str(ppi.get("responsible_role_text") or role.get("name") or "")
        mid = str(uuid.uuid5(ns, str(ppi.get("code"))))
        ppi["metric_ref"] = mid
        metric = {
            "id": mid, "code": str(ppi.get("code")) + "-M", "seq": seq, "kind": "PPI",
            "source_ppi_ref": ppi["id"], "responsible_role_ref": ppi["responsible_role_ref"],
            "responsible_role_text": ppi["responsible_role_text"],
        }
        for field in ("name", "definition", "purpose", "formula", "target",
                      "metric_type", "unit", "frequency", "dimension", "data_source"):
            metric[field] = ppi.get(field, "")
        projected.append(metric)
    out["ppis"] = ppis
    out["metrics"] = projected
    return out


def evaluate_enrichment(enriched: Mapping[str, Any], confirmed_draft: Mapping[str, Any]) -> dict[str, Any]:
    problems: list[str] = []
    for key, label in (("roles", "角色职责"), ("kcps", "KCP"), ("ppis", "PPI")):
        items = enriched.get(key)
        if not isinstance(items, list):
            problems.append(f"{label}必须是数组")
        elif not items:
            problems.append(f"{label}为空")
        elif any(not isinstance(x, Mapping) or not str(x.get("code") or "").strip()
                 or not str(x.get("name") or "").strip() for x in items):
            problems.append(f"{label}存在缺code或name项")
    roles = enriched.get("roles") if isinstance(enriched.get("roles"), list) else []
    kcps = enriched.get("kcps") if isinstance(enriched.get("kcps"), list) else []
    ppis = enriched.get("ppis") if isinstance(enriched.get("ppis"), list) else []
    kcp_codes = {str(k.get("code")) for k in kcps if isinstance(k, Mapping) and k.get("code")}
    ppi_codes = {str(p.get("code")) for p in ppis if isinstance(p, Mapping) and p.get("code")}
    for k in kcps:
        if isinstance(k, Mapping):
            for ref in k.get("ppi_refs") or []:
                if str(ref) not in ppi_codes:
                    problems.append(f"KCP {k.get('code')}引用不存在PPI:{ref}")
    for p in ppis:
        if isinstance(p, Mapping):
            for ref in p.get("kcp_refs") or []:
                if str(ref) not in kcp_codes:
                    problems.append(f"PPI {p.get('code')}引用不存在KCP:{ref}")
    chart = enriched.get("flowchart")
    nodes = chart.get("nodes") if isinstance(chart, Mapping) else None
    if not isinstance(nodes, list) or not nodes:
        problems.append("补全流程图缺少节点")
    return {
        "schema": "flow.expert.collaboration-enrichment-qc/1.0", "status": "enriched_for_user_review",
        "final_quality_pass": False, "problems": problems,
        "role_count": len(roles), "kcp_count": len(kcps), "ppi_count": len(ppis),
        "gap_count": len(enriched.get("gap_analysis") or []),
        "pending_confirmation_count": len(enriched.get("assumptions_pending_confirmation") or []),
        "confirmed_activity_count": len(confirmed_draft.get("activity_descriptions") or []),
    }


def build_enrichment(completion_fn: Callable[[str, str, Mapping[str, Any]], Any], *,
                     confirmed_draft: Mapping[str, Any], user_changes: list[Mapping[str, Any]] | None = None,
                     source_text: str = "") -> dict[str, Any]:
    if not isinstance(confirmed_draft, Mapping) or not confirmed_draft:
        raise EnrichmentError("ENRICHMENT_DRAFT_REQUIRED", "补全需要用户确认过的草案")
    payload = {"confirmed_draft": confirmed_draft, "user_changes": list(user_changes or [])}
    prompt = ("已确认草案与用户修改（最高优先，不得覆盖）：\n"
              + json.dumps(payload, ensure_ascii=False) + "\n\n参考来源材料（只读）：\n" + str(source_text or "")[:60000])
    try:
        raw = completion_fn(prompt, SYSTEM_PROMPT, ENRICH_SCHEMA)
        candidate = raw if isinstance(raw, dict) else _parse_response_text(raw)
    except Exception as exc:  # noqa: BLE001
        raise EnrichmentError("ENRICHMENT_GENERATION_FAILED", f"补全模型失败:{type(exc).__name__}") from None
    if not isinstance(candidate, dict):
        raise EnrichmentError("ENRICHMENT_INVALID", "补全结果必须是JSON对象")
    missing = [k for k in ENRICH_SCHEMA["required"] if k not in candidate]
    if missing:
        raise EnrichmentError("ENRICHMENT_INCOMPLETE", "补全缺少:" + ",".join(missing))
    qc = evaluate_enrichment(candidate, confirmed_draft)
    if qc["problems"]:
        raise EnrichmentError("ENRICHMENT_INCOMPLETE", ";".join(qc["problems"]))
    out = {k: candidate[k] for k in ENRICH_SCHEMA["required"]}
    for key in ("metrics", "l6_tasks", "business_rules", "bi_items"):
        if key in candidate:
            out[key] = candidate[key]
    out["qc_evaluation"] = qc
    canonical_draft, canonical_out = canonicalize_enrichment(confirmed_draft, out)
    canonical_out["qc_evaluation"] = qc
    canonical_out["confirmed_draft_with_refs"] = canonical_draft
    return canonical_out


__all__ = ["ENRICH_SCHEMA", "SYSTEM_PROMPT", "EnrichmentError",
           "canonicalize_enrichment", "apply_ppi_details_and_project_metrics",
           "evaluate_enrichment", "build_enrichment"]
