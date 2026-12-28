"""Stage-scoped view of the authoritative FlowModel QualityGuard.

No replacement rules. It runs the existing parser and QualityGuard on the
draft, then separates violations for objects that belong to the current scope
from rules whose dependencies are not generated yet. Deferred rules are never
reported as passed.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .model import MODEL_SCHEMA, FlowModel
from .activity_codes import normalize_model_activity_codes
from .policy import GuardPolicy
from .quality_guard import QualityGuard
from .rules import RULE_CATALOG
from .source_model_builder import REQUIRED_MODEL_FIELDS

# Stage 1 = four parts only. Mixed rules are evaluated by the same QualityGuard;
# any violation emitted for present four-part objects is active, never ignored.
STAGE1_ACTIVE_RULES = frozenset({
    "R-COLLAB-004", "R-COLLAB-005", "R-COLLAB-007", "R-CONTENT-006",
    "R-CONTENT-007", "R-SCENE-002", "R-SCENE-003", "R-SCENE-005", "R-FLOW-009",
})
STAGE2_RULES = frozenset({
    "R-CONTENT-004", "R-CONTENT-008", "R-CONTENT-009", "R-SCENE-004",
    "R-SCENE-005", "R-SCENE-006", "R-SHEET-004", "R-SHEET-005",
    "R-SHEET-006", "R-SHEET-007",
})
STAGE3_RULES = frozenset({"R-TPL-005", "R-SCENE-005", "R-SHEET-007"})
# Only template dropdown/enum validation waits for the final support files in
# stage 3; every other stage-2 rule (including new sheet/scene rules) is active
# as soon as its objects are submitted.
STAGE2_DEFERRED_RULES = frozenset({"R-TPL-005"})
REQUIRED_NON_SUPPORT_OBJECTS = ("roles", "kcps", "ppis", "metrics", "l6_tasks", "business_rules", "bi_items")


def _candidate_from_draft(draft: Mapping[str, Any]) -> dict[str, Any]:
    import uuid
    definition = draft.get("business_definition") if isinstance(draft.get("business_definition"), Mapping) else {}
    definition_text = next((str(definition.get(k)).strip() for k in
                            ("definition", "purpose", "essence", "management_purpose", "value_proposition")
                            if str(definition.get(k) or "").strip()), "")
    chart = draft.get("flowchart") if isinstance(draft.get("flowchart"), Mapping) else {}
    raw_process = draft.get("process") if isinstance(draft.get("process"), Mapping) else {}
    ud = raw_process.get("upstream_downstream")
    if not isinstance(ud, Mapping):
        ud = draft.get("upstream_downstream")
    if not isinstance(ud, Mapping):
        ud = chart.get("upstream_downstream")
    # Merge generic extras from process/flowchart/top-level draft so
    # QualityGuard at stage 1 sees confirmed interfaces and profile flags.
    merged_extras: dict[str, Any] = {}
    for container in (raw_process, chart, draft):
        if isinstance(container, Mapping) and isinstance(container.get("extras"), Mapping):
            merged_extras.update(copy.deepcopy(dict(container["extras"])))
        if isinstance(container, Mapping) and isinstance(container.get("diagram_confirmed_interfaces"), Mapping):
            merged_extras["diagram_confirmed_interfaces"] = copy.deepcopy(
                dict(container["diagram_confirmed_interfaces"]))
    if not isinstance(ud, Mapping) and isinstance(merged_extras.get("upstream_downstream"), Mapping):
        ud = merged_extras["upstream_downstream"]
    process = {
        "code": "DRAFT", "name": str(definition.get("name") or "草稿流程"),
        "l4_code": "", "l4_name": "", "definition": definition_text,
        "scope": str(definition.get("scope") or ""), "status": "draft",
        "upstream_downstream": copy.deepcopy(dict(ud)) if isinstance(ud, Mapping) else {},
        "extras": copy.deepcopy(merged_extras),
    }
    activities_out = copy.deepcopy(draft.get("activity_descriptions") or [])
    nodes = []
    act_codes: set[str] = set()
    for a in activities_out:
        if not isinstance(a, Mapping):
            continue
        role_text = str(a.get("role_text") or "").split("；")[0].strip()
        code = str(a.get("code") or "")
        if code:
            act_codes.add(code)
        nodes.append({"id": code, "node_id": code, "kind": "activity",
                      "name": str(a.get("name") or ""), "role_text": role_text,
                      "activity_ref": str(a.get("id") or ""), "kcp_ref": "", "kcp_flag": False,
                      "extras": {}})
    node_by_code = {n["node_id"]: n for n in nodes}
    aliases: dict[str, str] = {}
    for n in nodes:
        if n["node_id"]:
            aliases[n["node_id"]] = n["node_id"]
        if n.get("id"):
            aliases.setdefault(str(n["id"]), n["node_id"])
        aref = str(n.get("activity_ref") or "")
        if aref:
            aliases.setdefault(aref, n["node_id"])
    node_core = {
        "id", "node_id", "code", "kind", "type", "name", "label", "role_text", "role",
        "activity_ref", "kcp_ref", "kcp", "kcp_flag", "extras",
    }
    raw_nodes: list[Any] = []
    for key in ("flow_nodes", "nodes"):
        value = chart.get(key)
        if isinstance(value, list):
            raw_nodes.extend(value)
    for raw in raw_nodes:
        if not isinstance(raw, Mapping):
            continue
        raw_vals = [str(raw.get(k) or "").strip() for k in ("id", "node_id", "code")]
        matched_code = ""
        for value in (str(raw.get("node_id") or "").strip(), str(raw.get("code") or "").strip(),
                      str(raw.get("id") or "").strip()):
            if value and (value in node_by_code or value in aliases):
                matched_code = value if value in node_by_code else aliases[value]
                break
        raw_kind = str(raw.get("kind") or raw.get("type") or "").strip()
        if matched_code and (not raw_kind or raw_kind.lower() in ("activity", "act")):
            target = node_by_code[matched_code]
            name = str(raw.get("name") or raw.get("label") or "").strip()
            if name and not target.get("name"):
                target["name"] = name
            role = str(raw.get("role_text") or raw.get("role") or "").strip()
            if role and not target.get("role_text"):
                target["role_text"] = role
            ex = target.setdefault("extras", {})
            raw_ex = raw.get("extras")
            if isinstance(raw_ex, Mapping):
                ex.update(copy.deepcopy(dict(raw_ex)))
            for key, val in raw.items():
                if key not in node_core and key not in ex:
                    ex[key] = copy.deepcopy(val)
            for value in raw_vals:
                if value:
                    aliases[value] = matched_code
            aliases[matched_code] = matched_code
            continue
        if not raw_kind:
            continue
        canonical = str(raw.get("node_id") or raw.get("id") or raw.get("code") or "").strip()
        if not canonical:
            continue
        if canonical in node_by_code:
            node = node_by_code[canonical]
            raw_ex = raw.get("extras")
            if isinstance(raw_ex, Mapping):
                node.setdefault("extras", {}).update(copy.deepcopy(dict(raw_ex)))
            for key, val in raw.items():
                if key not in node_core and key not in node.setdefault("extras", {}):
                    node["extras"][key] = copy.deepcopy(val)
            for value in raw_vals:
                if value:
                    aliases[value] = canonical
            continue
        extras: dict[str, Any] = {}
        raw_ex = raw.get("extras")
        if isinstance(raw_ex, Mapping):
            extras.update(copy.deepcopy(dict(raw_ex)))
        for key, val in raw.items():
            if key not in node_core and key not in extras:
                extras[key] = copy.deepcopy(val)
        node = {
            "id": str(raw.get("id") or canonical),
            "node_id": canonical,
            "kind": raw_kind,
            "name": str(raw.get("name") or raw.get("label") or ""),
            "role_text": str(raw.get("role_text") or raw.get("role") or ""),
            "activity_ref": str(raw.get("activity_ref") or ""),
            "kcp_ref": str(raw.get("kcp_ref") or raw.get("kcp") or ""),
            "kcp_flag": bool(raw.get("kcp_flag") or raw.get("kcp")),
            "extras": extras,
        }
        nodes.append(node)
        node_by_code[canonical] = node
        for value in raw_vals:
            if value:
                aliases[value] = canonical
        aliases[canonical] = canonical

    raw_edges: list[Any] = []
    for key in ("flow_edges", "edges"):
        value = chart.get(key)
        if isinstance(value, list):
            raw_edges.extend(value)

    def resolve_node(raw_id: Any) -> str:
        key = str(raw_id or "").strip()
        if not key:
            return ""
        if key in aliases:
            return aliases[key]
        if key in node_by_code:
            return key
        return ""

    resolved: list[tuple[Mapping[str, Any], str, str]] = []
    seen_edges: set[tuple[str, str, str, str, str]] = set()
    for raw in raw_edges:
        if not isinstance(raw, Mapping):
            continue
        src_raw = str(raw.get("source_node_id") or raw.get("source") or raw.get("from") or "").strip()
        tgt_raw = str(raw.get("target_node_id") or raw.get("target") or raw.get("to") or "").strip()
        s, t = resolve_node(src_raw), resolve_node(tgt_raw)
        if not s or not t or s == t:
            continue
        signature = (
            s, t, str(raw.get("kind") or raw.get("type") or "").strip(),
            str(raw.get("condition") or raw.get("label") or ""),
            str(raw.get("label") or raw.get("condition") or ""),
        )
        if signature in seen_edges:
            continue
        seen_edges.add(signature)
        resolved.append((raw, s, t))

    edges = []
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert:draft-graph:" + str(definition.get("name") or "draft"))
    adj: dict[str, list[tuple[str, int]]] = {}
    for ei, (_, s, t) in enumerate(resolved):
        if s in act_codes and t in act_codes:
            adj.setdefault(s, []).append((t, ei))
    back_edges: set[int] = set()
    color: dict[str, int] = {}
    def dfs(u: str) -> None:
        color[u] = 1
        for v, ei in adj.get(u, []):
            if v == u:
                continue
            if color.get(v, 0) == 0:
                dfs(v)
            elif color.get(v) == 1:
                back_edges.add(ei)
        color[u] = 2
    for code in [str(a.get("code") or "") for a in activities_out if isinstance(a, Mapping)]:
        if code and color.get(code, 0) == 0:
            dfs(code)
    edge_core = {
        "id", "code", "source_node_id", "target_node_id", "source", "target", "from", "to",
        "kind", "type", "condition", "label", "extras",
    }
    for i, (raw, s, t) in enumerate(resolved, start=1):
        is_cycle_edge = (i - 1) in back_edges
        raw_kind = str(raw.get("kind") or raw.get("type") or "").strip()
        if not raw_kind:
            kind = "return" if is_cycle_edge else "sequence"
        elif raw_kind == "sequence" and is_cycle_edge:
            kind = "return"
        else:
            kind = raw_kind
        ex: dict[str, Any] = {}
        raw_ex = raw.get("extras")
        if isinstance(raw_ex, Mapping):
            ex.update(copy.deepcopy(dict(raw_ex)))
        for key, val in raw.items():
            if key not in edge_core and key not in ex:
                ex[key] = copy.deepcopy(val)
        edges.append({
            "id": str(uuid.uuid5(ns, str(i))), "code": f"E{i:03d}",
            "source_node_id": s, "target_node_id": t, "kind": kind,
            "condition": str(raw.get("condition") or raw.get("label") or ""),
            "label": str(raw.get("label") or raw.get("condition") or ""),
            "extras": ex,
        })
    candidate: dict[str, Any] = {
        "schema_version": MODEL_SCHEMA, "process": process, "roles": [],
        "activities": activities_out,
        "scenes": copy.deepcopy(draft.get("scenario_list") or []),
        "scene_columns": copy.deepcopy(draft.get("scene_columns") or []), "kcps": [], "ppis": [], "metrics": [], "l6_tasks": [],
        "bi_items": [], "business_rules": [], "flow_nodes": nodes, "flow_edges": edges,
        "assumptions_pending_confirmation": copy.deepcopy(draft.get("assumptions_pending_confirmation") or []),
        "scenario_elements": [], "extras": copy.deepcopy(merged_extras),
        "meta": {"captured_sections": ["activities", "roles", "kcps", "ppis", "metrics", "l6", "l6_tasks", "bi_items", "business_rules"]},
    }
    # FlowModel.from_dict validates only present fields; unknown draft keys stay
    # in extras, which is exactly why missing final-standard fields are exposed.
    return {k: candidate[k] for k in REQUIRED_MODEL_FIELDS}


def evaluate_four_part_quality(draft: Mapping[str, Any]) -> dict[str, Any]:
    candidate = _candidate_from_draft(draft)
    try:
        model = FlowModel.from_dict(copy.deepcopy(candidate))
        normalize_model_activity_codes(model)
    except Exception as exc:  # noqa: BLE001
        out = {"schema": "flow.expert.stage-quality/1.0", "stage": 1, "passed": False,
               "authoritative": True, "error": type(exc).__name__, "active_count": None,
               "deferred_count": None, "active_violations": [], "deferred_by_rule": {}}
        out.update(build_static_evaluation(stage=1, error=str(type(exc).__name__),
                                           final_quality_pass=False))
        return out
    report = QualityGuard(GuardPolicy.load_default()).check(model).to_dict()
    violations = report.get("violations") or []
    active = [v for v in violations if v.get("rule_id") in STAGE1_ACTIVE_RULES]
    deferred = [v for v in violations if v.get("rule_id") not in STAGE1_ACTIVE_RULES]
    deferred_by_rule: dict[str, int] = {}
    for item in deferred:
        rid = str(item.get("rule_id"))
        deferred_by_rule[rid] = deferred_by_rule.get(rid, 0) + 1
    return {
        "schema": "flow.expert.stage-quality/1.0", "stage": 1, "authoritative": True,
        "passed": not active and not report.get("error"), "active_count": len(active),
        "deferred_count": len(deferred), "deferred_by_rule": deferred_by_rule,
        "active_by_rule": {rid: sum(1 for v in active if v.get("rule_id") == rid)
                           for rid in sorted(STAGE1_ACTIVE_RULES)},
        "active_violations": active[:30],
        "deferred_note": "后续对象未生成的规则仅deferred，不代表通过；最终必须全量通过",
        **build_static_evaluation(stage=1, active_violations=active,
                                  deferred_count=len(deferred), final_quality_pass=False),
    }


def evaluate_non_support_quality(draft: Mapping[str, Any], enriched: Mapping[str, Any]) -> dict[str, Any]:
    """Authoritative stage-2 check: all non-support rules active; only R-TPL-005 deferred."""
    candidate = _candidate_from_draft(draft)
    if enriched.get("scene_columns"):
        candidate["scene_columns"] = copy.deepcopy(enriched.get("scene_columns"))
    for key in ("roles", "kcps", "ppis", "metrics", "l6_tasks", "bi_items", "business_rules"):
        candidate[key] = copy.deepcopy(enriched.get(key) or [])
    # Stage-2 caller extras/confirmed interfaces must be visible to the same
    # QualityGuard that will later run on the assembled final model.
    merged_extras: dict[str, Any] = {}
    if isinstance(candidate.get("extras"), Mapping):
        merged_extras.update(copy.deepcopy(dict(candidate["extras"])))
    if isinstance(draft.get("extras"), Mapping):
        merged_extras.update(copy.deepcopy(dict(draft["extras"])))
    if isinstance(enriched.get("extras"), Mapping):
        merged_extras.update(copy.deepcopy(dict(enriched["extras"])))
    chart_src = draft.get("flowchart") if isinstance(draft.get("flowchart"), Mapping) else {}
    for container in (chart_src, enriched):
        fc = container.get("flowchart") if isinstance(container, Mapping) else None
        if isinstance(fc, Mapping):
            if isinstance(fc.get("extras"), Mapping):
                for k, val in copy.deepcopy(dict(fc["extras"])).items():
                    merged_extras.setdefault(k, val)
            if isinstance(fc.get("diagram_confirmed_interfaces"), Mapping):
                merged_extras.setdefault("diagram_confirmed_interfaces",
                                         copy.deepcopy(fc["diagram_confirmed_interfaces"]))
            if isinstance(fc.get("upstream_downstream"), Mapping):
                merged_extras.setdefault("upstream_downstream",
                                         copy.deepcopy(fc["upstream_downstream"]))
    candidate["extras"] = merged_extras
    process = candidate.get("process") if isinstance(candidate.get("process"), Mapping) else {}
    process = copy.deepcopy(dict(process))
    ud = process.get("upstream_downstream") if isinstance(process.get("upstream_downstream"), Mapping) else None
    if not ud:
        for container in (enriched, draft):
            p = container.get("process") if isinstance(container, Mapping) else None
            if isinstance(p, Mapping) and isinstance(p.get("upstream_downstream"), Mapping) and p.get("upstream_downstream"):
                ud = copy.deepcopy(p["upstream_downstream"])
                break
    if not ud:
        for container in (enriched, draft):
            if isinstance(container.get("upstream_downstream"), Mapping) and container.get("upstream_downstream"):
                ud = copy.deepcopy(container["upstream_downstream"])
                break
    if not ud and isinstance(merged_extras.get("upstream_downstream"), Mapping):
        ud = copy.deepcopy(merged_extras["upstream_downstream"])
    process["upstream_downstream"] = copy.deepcopy(dict(ud)) if isinstance(ud, Mapping) else {}
    candidate["process"] = process
    chart = enriched.get("flowchart") if isinstance(enriched.get("flowchart"), Mapping) else {}
    # Accept the same final model fields if supplied; raw flowchart-only is not a substitute.
    for key in ("flow_nodes", "flow_edges", "scenario_elements"):
        if key in chart:
            candidate[key] = copy.deepcopy(chart.get(key) or [])
        elif key in enriched:
            candidate[key] = copy.deepcopy(enriched.get(key) or [])
    try:
        model = FlowModel.from_dict(copy.deepcopy(candidate))
        normalize_model_activity_codes(model)
    except Exception as exc:  # noqa: BLE001
        out = {"schema": "flow.expert.stage-quality/1.0", "stage": 2, "passed": False,
               "authoritative": True, "error": type(exc).__name__, "active_count": None,
               "deferred_count": None, "active_violations": [], "deferred_by_rule": {}}
        out.update(build_static_evaluation(stage=2, error=str(type(exc).__name__),
                                           final_quality_pass=False))
        return out
    report = QualityGuard(GuardPolicy.load_default()).check(model).to_dict()
    violations = report.get("violations") or []
    deferred_rule_ids = STAGE2_DEFERRED_RULES
    active = [v for v in violations if v.get("rule_id") not in deferred_rule_ids]
    deferred = [v for v in violations if v.get("rule_id") in deferred_rule_ids]
    deferred_by_rule: dict[str, int] = {}
    for item in deferred:
        rid = str(item.get("rule_id"))
        deferred_by_rule[rid] = deferred_by_rule.get(rid, 0) + 1
    active_by_rule: dict[str, int] = {}
    for item in active:
        rid = str(item.get("rule_id"))
        active_by_rule[rid] = active_by_rule.get(rid, 0) + 1
    missing_required = [k for k in REQUIRED_NON_SUPPORT_OBJECTS
                        if not isinstance(enriched.get(k), list) or not any(isinstance(x, Mapping) for x in enriched.get(k) or [])]
    out = {
        "schema": "flow.expert.stage-quality/1.0", "stage": 2, "authoritative": True,
        "passed": not active and not report.get("error") and not missing_required, "active_count": len(active),
        "missing_required_objects": missing_required,
        "deferred_count": len(deferred), "deferred_by_rule": deferred_by_rule,
        "active_by_rule": active_by_rule, "active_violations": active[:30],
        "deferred_note": "仅模板DV类后续规则deferred，不代表通过；其余非支撑规则全部active",
    }
    out.update(build_static_evaluation(stage=2, active_violations=active,
                                       deferred_count=len(deferred),
                                       missing_required_objects=missing_required,
                                       final_quality_pass=False))
    return out


# ---------------------------------------------------------------------------
# Deterministic single static evaluation (pure tool; no model, no comments)
# ---------------------------------------------------------------------------

_CHAPTER_ORDER = (
    "业务定义与适用范围", "流程场景清单", "L5活动说明", "流程图", "角色职责",
    "关键风险控制点", "绩效指标", "支撑文件", "其他规范要求",
)
_OBJECT_TYPE_CHAPTER = {
    "kcp": "关键风险控制点", "kcps": "关键风险控制点", "kpi": "绩效指标",
    "ppi": "绩效指标", "ppis": "绩效指标", "metric": "绩效指标",
    "metrics": "绩效指标", "ppi_metric": "绩效指标",
    "role": "角色职责", "roles": "角色职责",
    "activity": "L5活动说明", "activities": "L5活动说明", "l5": "L5活动说明",
    "scene": "流程场景清单", "scenes": "流程场景清单",
    "scene_column": "流程场景清单", "scene_columns": "流程场景清单",
    "l6": "支撑文件", "l6_task": "支撑文件", "l6_tasks": "支撑文件",
    "bi": "支撑文件", "bi_item": "支撑文件", "bi_items": "支撑文件",
    "business_rule": "支撑文件", "business_rules": "支撑文件",
    "support": "支撑文件", "support_file": "支撑文件", "file_info": "支撑文件",
    "support_tab": "支撑文件",
    "flow": "流程图", "flowchart": "流程图", "flow_node": "流程图", "flow_edge": "流程图",
    "business_definition": "业务定义与适用范围", "definition": "业务定义与适用范围",
    "process": "业务定义与适用范围",
}
_REQUIRED_OBJECT_CHAPTER = {
    "roles": "角色职责", "kcps": "关键风险控制点", "ppis": "绩效指标",
    "metrics": "绩效指标", "l6_tasks": "支撑文件", "business_rules": "支撑文件",
    "bi_items": "支撑文件",
}
_RULE_CHAPTER_HINT = {
    "R-CONTENT-004": "关键风险控制点", "Q-SJ-12": "关键风险控制点",
    "R-CONTENT-009": "绩效指标", "Q-SJ-13": "绩效指标",
    "R-CONTENT-005": "角色职责", "Q-SJ-01": "角色职责",
    "R-CONTENT-008": "L5活动说明", "R-CONTENT-008B": "L5活动说明",
    "R-COLLAB-004": "L5活动说明", "R-CONTENT-006": "L5活动说明",
    "R-CONTENT-007": "L5活动说明", "R-COLLAB-005": "L5活动说明",
    "R-CODE-001": "L5活动说明",
    "R-SCENE-002": "流程场景清单", "R-SCENE-003": "流程场景清单",
    "R-SCENE-004": "流程场景清单", "R-SCENE-005": "流程场景清单",
    "R-SCENE-006": "流程场景清单",
    "R-SHEET-004": "支撑文件", "R-SHEET-005": "支撑文件",
    "R-SHEET-006": "支撑文件", "R-SHEET-007": "支撑文件", "R-TPL-005": "支撑文件",
    "R-FLOW-009": "流程图",
    "R-CONTENT-001": "业务定义与适用范围", "R-CONTENT-002": "业务定义与适用范围",
    "R-CONTENT-003": "业务定义与适用范围",
}

# Plain-language requirement / risk / actionable suggestion by rule id. These
# are generic quality-standard statements only (no process-specific business
# content, no internal field names, no rule ids shown to users).
_PLAIN_GUIDANCE: dict[str, tuple[str, str, str]] = {
    "R-COLLAB-004": (
        "活动说明缺少触发、动作、完成标准、判定条件或时限等必需内容",
        "影响执行口径统一与交接", "逐项补齐五段说明并保持顺序规范"),
    "R-CONTENT-006": (
        "活动输入输出存在为空、重复或相互重叠的情况",
        "影响上下游交接的完整性与准确性", "补齐并去重输入输出，确保两者不重叠"),
    "R-CONTENT-007": (
        "活动说明的起止、上下游或结束规则标记不规范或与流程图不一致",
        "导致流程边界和上下游驱动关系难以核对",
        "按规范修正结构化标记并同步流程图节点与连线"),
    "R-COLLAB-005": (
        "活动编号、名称或跨表引用存在重复、失效或不一致",
        "影响清单之间的对应关系与可追溯性", "核对并修正编号、名称及场景等引用关系"),
    "R-COLLAB-007": (
        "对象标识缺失或不唯一", "影响对象关联与数据稳定", "重新生成唯一标识并同步其引用"),
    "R-CONTENT-008": (
        "活动责任角色为空或不在角色职责表中", "导致责任落空或执行主体不清",
        "在角色职责表中补齐角色或修正活动责任角色"),
    "R-CONTENT-008B": (
        "多角色协同活动的责任角色未按主责在前、辅责在后书写",
        "影响协同责任边界", "按主辅责顺序规范填写责任角色"),
    "R-CONTENT-005": (
        "角色职责写成了操作步骤或授权规则不完整", "角色边界与授权依据不清，影响职责落地",
        "按承担什么责任重写职责，并补齐授权依据、对象、变更与撤销规则"),
    "R-SCENE-002": (
        "场景名称、活动列头或表格结构存在缺失或不一致", "影响场景清单的可读性与口径统一",
        "补齐场景名称，按活动清单统一列头并清理空白行列"),
    "R-SCENE-003": (
        "场景勾选集合存在为空、重复、漏覆盖活动或声明与矩阵不一致",
        "导致场景划分重叠或活动责任悬空",
        "合并重复场景、补齐未覆盖活动，并统一声明与勾选矩阵"),
    "R-SCENE-004": (
        "同一角色连续承担多个活动或存在不相容职责未分离", "增加职责冲突与内控风险，影响执行质量",
        "调整连续活动的责任角色或按制度配置不相容职责例外"),
    "R-SCENE-005": (
        "场景清单勾选单元格未独立居中或被跨列合并，或格式、行高列宽、自动换行不符合规范",
        "影响场景清单可读性与版式规范",
        "让每个勾选单元格独立居中显示，仅同列相邻同内容才合并，并核对格式、行高列宽与自动换行"),
    "R-SCENE-006": (
        "场景清单责任角色与活动说明责任角色不一致", "导致同一活动出现不同责任主体",
        "统一场景表角色行与活动说明中的责任角色"),
    "R-SHEET-004": (
        "信息清单未覆盖全部活动，或序号页面不连续，字段分类、说明、格式、编辑方式、是否必填、新增或引用、来源等缺失或矛盾",
        "影响实际录入与数据质量",
        "按活动顺序补齐并规范字段分类、说明、格式、编辑方式、必填与来源，确保下拉有合法选项且内容实质完整"),
    "R-SHEET-005": (
        "任务清单未覆盖全部活动，或编号不连续、任务与步骤照抄活动说明、责任与知会角色不符合角色职责表及填写要求",
        "影响任务可执行性和责任追溯",
        "按活动补齐并细化任务与操作步骤，核对纯数字层级编号的连续性、角色引用和必填列，说明列无依据时留空"),
    "R-SHEET-006": (
        "控制点、指标或业务规则引用的活动、任务或归属不存在或名称不一致，业务规则描述空泛或仅复述流程步骤",
        "形成悬空引用或规则不可执行，难以追溯和落地",
        "修正悬空或名称不一致的引用，并按条件、判断与动作明确可执行的业务规则"),
    "R-SHEET-007": (
        "文件说明的拟制与修订责任人不是当前用户真实在线文档账号显示名，或三行责任人不一致",
        "影响责任追溯与文件合规",
        "按当前用户在线文档账号显示名统一填写三行责任人，不使用占位词、角色名、机器人名或昵称"),
    "R-TPL-005": (
        "模板枚举或下拉字段填写了允许选项之外的值", "导致下拉失效和格式校验失败",
        "按模板允许选项修正取值并保持下拉与格式有效"),
    "R-FLOW-009": (
        "流程图节点或连线缺失，或节点名称、角色、控制点标记与活动和角色清单不一致",
        "影响流程图的完整性和执行指引",
        "按活动清单补齐节点与连线，并统一名称、泳道角色和控制点关联"),
    "R-CONTENT-004": (
        "关键风险控制点的控制要求不完整或格式不统一，责任角色无效，或未与配套绩效指标双向关联",
        "控制要求难以执行和考核，风险管控落空",
        "规范控制要求表述，明确责任角色并关联配套绩效指标"),
    "R-CONTENT-009": (
        "绩效指标的名称、定义、公式、目标、数据来源或责任角色不完整，或与控制点关联不一致",
        "指标口径不清，难以度量和追溯",
        "补齐指标定义、公式、目标、数据来源与责任角色，并核对控制点关联"),
    "Q-SJ-01": (
        "角色职责的必填信息不完整或角色名称不唯一", "影响角色识别与职责落地",
        "补齐角色基本信息和职责，确保名称唯一"),
    "Q-SJ-12": (
        "关键风险控制点未关联配套绩效指标或关联不完整", "导致风险控制缺乏量化跟踪",
        "为每个控制点补齐配套绩效指标并保持双向关联"),
    "Q-SJ-13": (
        "绩效指标缺少定义、公式、目标或数据来源等必要信息", "导致指标无法计算和考核",
        "补齐指标定义、公式、目标和数据来源并保持与源指标一致"),
    "R-CONTENT-001": (
        "业务定义未完整说明流程目的、范围与边界", "影响流程定位与适用边界理解",
        "按规范补全业务定义的目的、定义、范围和边界"),
    "R-CONTENT-002": (
        "适用范围混入流程细节或未限定组织与人员适用边界", "适用范围不清，易误用",
        "将适用范围聚焦组织与人员应遵守的边界，制度已有则引用"),
    "R-CONTENT-003": (
        "正文引用或支撑内容不符合模板约定", "影响文档规范性与引用一致性",
        "按模板约定调整正文引用与支撑内容"),
    "R-DOC-001": (
        "正文引用未使用对应在线表短链接，或出现概述句、重复表与附录",
        "影响正文简洁性与来源一致性", "改为对应的无序列短链接，删除概述句、重复表和附录"),
    "R-NAMING-001": (
        "流程文件、场景清单或支撑文件名称不符合规范命名要求", "影响交付件识别与归档",
        "按流程名加文件类型的规范名称修正交付件名称"),
    "R-CODE-001": (
        "活动编号未采用规范的数字编号", "影响跨表引用一致性",
        "按规范统一为数字活动编号并同步引用"),
}

_RULE_CODE_RE = re.compile(r"(?<![A-Za-z0-9_])[QR]-[A-Z0-9]+(?:-[A-Z0-9]+)*")
_INTERNAL_FIELD_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b|\b[a-z]+(?:[A-Z][a-z0-9]+)+\b")
_PLACEHOLDER_LEAK_RE = re.compile(r"[{}]|Traceback|Exception\b|File \"")
_EXCLUDED_TOPIC_RE = re.compile(r"7\s*[.．]\s*2|制度支撑")


def _rule_registry_meta(rule_id: str) -> tuple[str, str]:
    """Read title/notes only from the single rule registry (never a new rule set)."""
    title = ""
    notes = ""
    catalog = RULE_CATALOG.get(rule_id) if isinstance(RULE_CATALOG, Mapping) else None
    if isinstance(catalog, Mapping):
        title = str(catalog.get("title") or "").strip()
        notes = str(catalog.get("notes") or "").strip()
    try:
        path = Path(__file__).resolve().parent / "standards" / "quality-rules.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        for rule in doc.get("canonical_rules") or []:
            if isinstance(rule, Mapping) and str(rule.get("rule_id") or "") == rule_id:
                title = title or str(rule.get("title") or "").strip()
                notes = notes or str(rule.get("notes") or "").strip()
                break
        for rule in doc.get("rules") or []:
            if isinstance(rule, Mapping) and str(rule.get("id") or "") == rule_id:
                title = title or str(rule.get("rule") or rule.get("element") or rule.get("principle") or "").strip()
                notes = notes or str(rule.get("evidence") or "").strip()
                break
    except Exception:  # noqa: BLE001 - registry metadata is best-effort fallback only
        pass
    return title, notes


def _plain_rule_guidance(rule_id: str) -> tuple[str, str, str]:
    hit = _PLAIN_GUIDANCE.get(str(rule_id or ""))
    if hit is not None:
        return hit
    title, notes = _rule_registry_meta(str(rule_id or ""))
    text = title or notes
    text = _RULE_CODE_RE.sub("", text)
    text = re.sub(r"\b[A-Z](?:/[A-Z])+\b", "相关列", text)
    text = _INTERNAL_FIELD_RE.sub("", text)
    text = re.sub(r"7\s*[.．]\s*2(?:制度支撑(?:文件)?)?|制度支撑(?:文件)?", "", text)
    text = re.sub(r"\s+", "", text).strip("；;，,。. ")
    problem = f"存在不符合规范的情况：{text}" if text else "存在不符合对应质量规范要求的情况"
    return problem, "影响流程文件的规范性、可执行性与可追溯性", "按对应质量规范要求逐项核对并修正该部分内容"


def _as_violation_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    to_dict = getattr(item, "to_dict", None)
    if callable(to_dict):
        try:
            raw = to_dict()
            if isinstance(raw, Mapping):
                return dict(raw)
        except Exception:  # noqa: BLE001
            pass
    return {"message": str(item)}


def _chapter_for_violation(v: Mapping[str, Any]) -> str:
    object_type = str(v.get("object_type") or "").strip().lower()
    chapter = _OBJECT_TYPE_CHAPTER.get(object_type)
    if chapter:
        return chapter
    rule_id = str(v.get("rule_id") or "")
    hint = _RULE_CHAPTER_HINT.get(rule_id)
    if hint:
        return hint
    for prefix, name in (("R-SCENE-", "流程场景清单"), ("R-SHEET-", "支撑文件"),
                         ("R-FLOW-", "流程图"), ("R-CONTENT-", "其他规范要求")):
        if rule_id.startswith(prefix):
            return name
    return "其他规范要求"


def _chapter_for_object(key: str) -> str:
    return _REQUIRED_OBJECT_CHAPTER.get(str(key or ""), _OBJECT_TYPE_CHAPTER.get(str(key or "").lower(), "其他规范要求"))


def _append_unique(items: list[str], value: str) -> None:
    value = str(value or "").strip()
    if value and value not in items:
        items.append(value)


def _stage_number(stage: Any) -> int:
    try:
        return int(str(stage).strip().lower().replace("stage", ""))
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------------------
# Content-based deterministic review facts (pure tool; no model call)
# ---------------------------------------------------------------------------
# The static evaluation used to be a single generic "all rules passed" line.
# The product now derives a concrete, fact-bound review from the real
# FlowModel and the delivery checks that already ran.  Nothing here invents
# facts: missing values are omitted and an evaluation without a meaningful
# context degrades explicitly (never pretends to be a content review).

_MACHINE_CODE_RE = re.compile(
    r"评价校验码|校验码\s*[:：]|[0-9a-fA-F]{12,}|\b(?:sha256|md5|hash)\b", re.I)
_PENDING_TARGET_RE = re.compile(r"待采集|待确认|待定|拟制|待补|历史基线")
_ACTIONABLE_RULE_RE = re.compile(r"若|则|须|应|不得|禁止|必须|按|一律|时")
_TOPIC_PRIORITY = (
    "时限", "授权", "预算", "标准", "口径", "权限", "金额", "比例",
    "阈值", "期限", "生效", "职责", "角色", "边界",
)
_REVIEW_SECTION_LABELS = ("总体判断", "主要发现", "风险与影响", "改进建议")
_UNCONFIRMED_CLAIMED_CONFIRMED_RE = re.compile(
    r"(?:所有|全部|各项|上述)?(?:待确认|待定|待核实|假设|口径)(?:事项|内容|问题|项)?"
    r"[^。；]{0,12}(?:均已|已全部|全部|已经)(?:确认|核实|闭环|落实|明确)"
    r"|(?:均已|已全部|全部)(?:确认无误|核实无误|确认|核实|闭环)"
    r"|(?:不存在|没有|无)(?:任何)?待确认(?:事项|内容|问题|项)?"
)


def _obj_value(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _clean_label(value: Any, limit: int = 28) -> str:
    text = re.sub(r"\s+", "", str(value or ""))
    text = _RULE_CODE_RE.sub("", text)
    text = _INTERNAL_FIELD_RE.sub("", text)
    text = re.sub(r"7\s*[.．]\s*2(?:制度支撑(?:文件)?)?|制度支撑(?:文件)?", "", text)
    text = text.strip("；;，,。.、:：")
    return text[:limit]


def _unique_labels(values: Iterable[Any], limit: int = 28) -> list[str]:
    out: list[str] = []
    for value in values or ():
        label = _clean_label(value, limit=limit)
        if label and label not in out:
            out.append(label)
    return out


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except Exception:  # noqa: BLE001
        return None


def _topics_from_assumptions(assumptions: Sequence[Any]) -> list[str]:
    texts = [str(a or "") for a in assumptions if str(a or "").strip()]
    topics: list[str] = []
    for keyword in _TOPIC_PRIORITY:
        if any(keyword in text for text in texts):
            topics.append(keyword)
        if len(topics) >= 3:
            break
    return topics


def build_review_context(model: Any, *, checks: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Extract deterministic review facts from a real FlowModel (or mapping).

    Only values that actually exist are included; every derived count comes
    from the model objects themselves.  ``checks`` carries delivery check
    outcomes (diagram / template / readback / ownership) already verified by
    the caller; unknown checks are omitted, not assumed to pass.
    """
    def items(key: str) -> list[Any]:
        value = _obj_value(model, key, None)
        return list(value) if isinstance(value, (list, tuple)) else []

    process = _obj_value(model, "process", None)
    process_name = _clean_label(_obj_value(process, "name", ""))
    activities = items("activities")
    activity_names = _unique_labels(_obj_value(a, "name", "") for a in activities)
    activity_lookup: dict[str, str] = {}
    for a in activities:
        label = _clean_label(_obj_value(a, "name", ""))
        if not label:
            continue
        for ref_key in ("id", "code", "name"):
            ref = str(_obj_value(a, ref_key, "") or "").strip()
            if ref:
                activity_lookup[ref] = label
    covered_activity_names: list[str] = []
    scenes = items("scenes")
    for scene in scenes:
        for ref in _obj_value(scene, "activity_refs", []) or []:
            label = activity_lookup.get(str(ref).strip())
            if label and label not in covered_activity_names:
                covered_activity_names.append(label)
    scene_names = _unique_labels(_obj_value(s, "name", "") or _obj_value(s, "title", "") for s in scenes)

    kcps = items("kcps")
    kcp_names: list[str] = []
    kcp_with_indicator = 0
    for kcp in kcps:
        label = _clean_label(_obj_value(kcp, "name", "") or _obj_value(kcp, "activity_name", ""))
        if not label:
            label = _clean_label(
                _obj_value(kcp, "control_objective", "")
                or _obj_value(kcp, "control_requirement", "")
                or _obj_value(kcp, "risk", ""), limit=12)
        if label and label not in kcp_names:
            kcp_names.append(label)
        if _obj_value(kcp, "ppi_refs", []) or []:
            kcp_with_indicator += 1

    ppis = items("ppis")
    ppi_names = _unique_labels(_obj_value(p, "name", "") for p in ppis)
    metrics = items("metrics")
    metric_names = _unique_labels(_obj_value(m, "name", "") for m in metrics)
    metric_pending = sum(
        1 for m in metrics
        if _PENDING_TARGET_RE.search(str(_obj_value(m, "target", "") or ""))
    )

    rules = items("business_rules")
    rule_names = _unique_labels(_obj_value(r, "name", "") for r in rules)
    rule_executable = 0
    rule_linked = 0
    rule_it = 0
    for rule in rules:
        description = str(_obj_value(rule, "description", "") or "").strip()
        if description and _ACTIONABLE_RULE_RE.search(description):
            rule_executable += 1
        if str(_obj_value(rule, "owning_l6_ref", "") or "").strip():
            rule_linked += 1
        if str(_obj_value(rule, "is_it", "") or "").strip().lower() in ("是", "true", "y", "yes", "1"):
            rule_it += 1

    l6_tasks = items("l6_tasks")
    l6_covered = {
        str(_obj_value(t, "l5_ref", "") or _obj_value(t, "l5_name", "") or "").strip()
        for t in l6_tasks
    }
    l6_covered.discard("")
    bi_items = items("bi_items")
    bi_pages = _unique_labels(_obj_value(b, "page", "") for b in bi_items)
    bi_covered = {
        str(_obj_value(b, "l5_ref", "") or _obj_value(b, "l5_name", "") or "").strip()
        for b in bi_items
    }
    bi_covered.discard("")

    raw_assumptions = _obj_value(model, "assumptions_pending_confirmation", []) or []
    pending_list: list[str] = []
    for raw in raw_assumptions:
        if isinstance(raw, Mapping):
            text = str(raw.get("text") or raw.get("content") or raw.get("assumption") or "").strip()
        else:
            text = str(raw or "").strip()
        if text:
            pending_list.append(text[:300])

    clean_checks: dict[str, bool] = {}
    if isinstance(checks, Mapping):
        for key in ("diagram", "template", "readback", "ownership"):
            if isinstance(checks.get(key), bool):
                clean_checks[key] = bool(checks[key])

    roles = items("roles")
    flow_nodes = items("flow_nodes")
    flow_edges = items("flow_edges")
    return {
        "schema": "flow.expert.review-context/1.0",
        "process_name": process_name,
        "activity_count": len(activities),
        "activity_names": activity_names,
        "scene_count": len(scenes),
        "scene_names": scene_names,
        "scene_covered_activity_count": len(covered_activity_names),
        "kcp_count": len(kcps),
        "kcp_names": kcp_names,
        "kcp_with_indicator_count": kcp_with_indicator,
        "ppi_count": len(ppis),
        "ppi_names": ppi_names,
        "metric_count": len(metrics),
        "metric_names": metric_names,
        "metric_targets_pending_count": metric_pending,
        "business_rule_count": len(rules),
        "business_rule_names": rule_names,
        "business_rules_executable_count": rule_executable,
        "business_rules_linked_task_count": rule_linked,
        "business_rules_it_count": rule_it,
        "l6_task_count": len(l6_tasks),
        "l6_covered_activity_count": len(l6_covered),
        "bi_item_count": len(bi_items),
        "bi_page_count": len(bi_pages),
        "bi_pages": bi_pages,
        "bi_covered_activity_count": len(bi_covered),
        "role_count": len(roles),
        "flow_node_count": len(flow_nodes),
        "flow_edge_count": len(flow_edges),
        "pending_assumptions": pending_list,
        "pending_assumption_count": len(pending_list),
        "pending_topics": _topics_from_assumptions(pending_list),
        "checks": clean_checks,
    }


def _normalize_review_context(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    def names(key: str) -> list[str]:
        value = raw.get(key)
        if isinstance(value, (list, tuple)):
            return _unique_labels(value)
        return []

    def count(key: str, list_key: str | None = None) -> int:
        value = _int_or_none(raw.get(key))
        if value is not None and value >= 0:
            return value
        if list_key and isinstance(raw.get(list_key), (list, tuple)):
            return len(raw.get(list_key) or [])
        return 0

    activity_names = names("activity_names")
    scene_names = names("scene_names")
    kcp_names = names("kcp_names")
    ppi_names = names("ppi_names")
    metric_names = names("metric_names")
    rule_names = names("business_rule_names")
    bi_pages = names("bi_pages")
    raw_assumptions = raw.get("pending_assumptions")
    pending_list = [str(x).strip() for x in raw_assumptions if str(x or "").strip()] \
        if isinstance(raw_assumptions, (list, tuple)) else []
    pending_count = count("pending_assumption_count")
    if pending_list and not pending_count:
        pending_count = len(pending_list)
    process_name = _clean_label(raw.get("process_name") or raw.get("flow_name") or "")
    ctx: dict[str, Any] = {
        "process_name": process_name,
        "activity_count": count("activity_count", "activity_names") or len(activity_names),
        "activity_names": activity_names,
        "scene_count": count("scene_count", "scene_names") or len(scene_names),
        "scene_names": scene_names,
        "scene_covered_activity_count": _int_or_none(raw.get("scene_covered_activity_count")),
        "kcp_count": count("kcp_count", "kcp_names") or len(kcp_names),
        "kcp_names": kcp_names,
        "kcp_with_indicator_count": _int_or_none(raw.get("kcp_with_indicator_count")),
        "ppi_count": count("ppi_count", "ppi_names") or len(ppi_names),
        "ppi_names": ppi_names,
        "metric_count": count("metric_count", "metric_names") or len(metric_names),
        "metric_names": metric_names,
        "metric_targets_pending_count": _int_or_none(raw.get("metric_targets_pending_count")),
        "business_rule_count": count("business_rule_count", "business_rule_names") or len(rule_names),
        "business_rule_names": rule_names,
        "business_rules_executable_count": _int_or_none(raw.get("business_rules_executable_count")),
        "business_rules_linked_task_count": _int_or_none(raw.get("business_rules_linked_task_count")),
        "business_rules_it_count": _int_or_none(raw.get("business_rules_it_count")),
        "l6_task_count": count("l6_task_count"),
        "l6_covered_activity_count": _int_or_none(raw.get("l6_covered_activity_count")),
        "bi_item_count": count("bi_item_count"),
        "bi_page_count": count("bi_page_count", "bi_pages") or len(bi_pages),
        "bi_pages": bi_pages,
        "bi_covered_activity_count": _int_or_none(raw.get("bi_covered_activity_count")),
        "role_count": count("role_count"),
        "flow_node_count": count("flow_node_count"),
        "flow_edge_count": count("flow_edge_count"),
        "pending_assumptions": pending_list,
        "pending_assumption_count": pending_count,
        "pending_topics": _unique_labels(raw.get("pending_topics") or [], limit=8)
        or _topics_from_assumptions(pending_list),
        "checks": {},
    }
    checks = raw.get("checks")
    if isinstance(checks, Mapping):
        for key in ("diagram", "template", "readback", "ownership"):
            if isinstance(checks.get(key), bool):
                ctx["checks"][key] = bool(checks[key])
    meaningful = bool(
        process_name or ctx["activity_count"] or ctx["activity_names"]
        or ctx["scene_count"] or ctx["kcp_count"] or ctx["ppi_count"]
        or ctx["business_rule_count"] or ctx["l6_task_count"] or ctx["bi_item_count"]
    )
    return ctx if meaningful else None


def _quoted_labels(names: Sequence[str], limit: int = 1) -> str:
    picked = [str(n) for n in names if str(n).strip()][:limit]
    return "".join(f"「{n}」" for n in picked)


def _checks_phrase(checks: Mapping[str, Any], detail: int = 2) -> str:
    if not isinstance(checks, Mapping) or not checks:
        return ""
    labels = {"diagram": "流程图", "template": "模板", "readback": "回读"}
    if any(checks.get(k) is False for k in ("diagram", "template", "readback", "ownership")):
        return ""
    ok_keys = [k for k in ("diagram", "template", "readback") if checks.get(k) is True]
    if not ok_keys:
        return ""
    if len(ok_keys) == 3:
        return "流程图、模板与回读均通过"
    if detail >= 1:
        return "、".join(labels[k] for k in ok_keys) + "校验通过"
    return ""


def _render_content_sections(ctx: Mapping[str, Any], detail: int = 2) -> dict[str, str]:
    name = str(ctx.get("process_name") or "本流程")
    acts = int(ctx.get("activity_count") or 0)
    anames = list(ctx.get("activity_names") or [])
    first = anames[0] if anames else ""
    last = anames[-1] if len(anames) > 1 else ""
    scenes = int(ctx.get("scene_count") or 0)
    covered = ctx.get("scene_covered_activity_count")
    kcp = int(ctx.get("kcp_count") or 0)
    kcp_names = list(ctx.get("kcp_names") or [])
    kcp_linked = ctx.get("kcp_with_indicator_count")
    ppi = int(ctx.get("ppi_count") or 0)
    ppi_names = list(ctx.get("ppi_names") or [])
    rules = int(ctx.get("business_rule_count") or 0)
    exec_rules = ctx.get("business_rules_executable_count")
    linked_rules = ctx.get("business_rules_linked_task_count")
    l6 = int(ctx.get("l6_task_count") or 0)
    bi = int(ctx.get("bi_item_count") or 0)
    pages = int(ctx.get("bi_page_count") or 0)
    roles = int(ctx.get("role_count") or 0)
    pending = int(ctx.get("pending_assumption_count") or 0)
    topics = list(ctx.get("pending_topics") or [])
    topic_text = "、".join(topics[:2]) if topics else "业务口径"
    metric_pending = ctx.get("metric_targets_pending_count")
    metric_pending_int = int(metric_pending) if isinstance(metric_pending, int) else 0
    checks = ctx.get("checks") or {}
    checks_part = _checks_phrase(checks, detail)
    large = acts >= 12
    route = ""
    if first and last:
        route = f"「{first}」至「{last}」"
    elif first:
        route = f"「{first}」"
    if large:
        coverage = f"{int(covered)}项活动" if isinstance(covered, int) and covered else "主要活动"
        if route and scenes:
            overall = (
                f"总体判断：本次全量质检中，{name}以{acts}项活动贯通{route}，"
                f"{scenes}类场景覆盖{coverage}，主线完整，"
                f"对照流程质量管理规范可提交确认。"
            )
        elif acts:
            overall = (
                f"总体判断：本次全量质检中，{name}共{acts}项活动，"
                f"主线与分工完整，对照流程质量管理规范可提交确认。"
            )
        else:
            overall = (
                f"总体判断：本次全量质检中，{name}结构完整，"
                f"对照流程质量管理规范可提交确认。"
            )
    else:
        if route and scenes:
            overall = (
                f"总体判断：本次全量质检中，{name}围绕{route}设置{acts}项活动、"
                f"{scenes}类场景，主线清楚，职责清晰，"
                f"对照流程质量管理规范可提交业务确认。"
            )
        elif acts:
            overall = (
                f"总体判断：本次全量质检中，{name}共{acts}项活动，"
                f"主线清晰，对照流程质量管理规范可提交业务确认。"
            )
        else:
            overall = (
                f"总体判断：本次全量质检中，{name}结构完整，"
                f"对照流程质量管理规范可提交业务确认。"
            )

    # ---- main findings: real objects, names and counts only ----
    findings_bits: list[str] = []
    if checks_part:
        findings_bits.append(checks_part)
    if kcp:
        kcp_name = _quoted_labels(kcp_names, 1)
        kcp_part = f"{kcp}项关键控制点"
        if kcp_name and detail >= 1:
            kcp_part += f"（{kcp_name}等）" if kcp > 1 else f"（{kcp_name}）"
        if isinstance(kcp_linked, int) and kcp > 1:
            if kcp_linked >= kcp:
                kcp_part += "均关联指标"
            elif kcp_linked > 0:
                kcp_part += f"中{kcp_linked}项关联指标"
        elif isinstance(kcp_linked, int) and kcp == 1 and kcp_linked >= 1:
            kcp_part += "已关联指标"
        if ppi:
            ppi_name = _quoted_labels(ppi_names, 1 if detail < 2 else 2)
            ppi_part = f"{ppi}项绩效指标"
            if ppi_name and detail >= 1:
                ppi_part += f"（{ppi_name}等）" if ppi > 1 else f"（{ppi_name}）"
            kcp_part += f"，配套{ppi_part}"
        findings_bits.append(kcp_part)
    elif ppi:
        ppi_name = _quoted_labels(ppi_names, 1 if detail < 2 else 2)
        ppi_part = f"{ppi}项绩效指标"
        if ppi_name and detail >= 1:
            ppi_part += f"（{ppi_name}等）" if ppi > 1 else f"（{ppi_name}）"
        findings_bits.append(ppi_part)

    if rules:
        rule_part = f"{rules}条业务规则"
        has_exec_phrase = False
        if isinstance(exec_rules, int):
            if exec_rules >= rules:
                if detail >= 1:
                    rule_part += ("已写明" if rules == 1 else "均写明") + "判断与动作"
                    has_exec_phrase = True
            elif exec_rules > 0:
                rule_part += f"中{exec_rules}条写明判断与动作"
                has_exec_phrase = True
        if isinstance(linked_rules, int) and linked_rules > 0:
            if linked_rules >= rules:
                if detail >= 1:
                    rule_part += ("已挂接任务" if (rules == 1 or not has_exec_phrase) else "并挂接任务")
            else:
                rule_part += f"，{linked_rules}条挂接任务"
        findings_bits.append(rule_part)

    if l6 or bi:
        scale_parts: list[str] = []
        if l6:
            scale_parts.append(f"{l6}项作业任务")
        if bi:
            scale_parts.append(f"{bi}个信息字段")
        scale = "、".join(scale_parts)
        if pages and detail >= 2:
            scale += f"分列{pages}类单据"
        if acts and (ctx.get("l6_covered_activity_count") == acts
                     and ctx.get("bi_covered_activity_count") == acts):
            scale += f"覆盖全部{acts}项活动" if detail >= 1 else ""
        findings_bits.append(scale)

    if roles and detail >= 2:
        findings_bits.append(f"{roles}个角色纳入职责清单")
    findings = "主要发现：" + "；".join(findings_bits) + "。" if findings_bits \
        else "主要发现：活动、场景与角色等核心对象已建立对应关系。"
    # Lists-heavy models read differently from activity-heavy ones: lead with
    # rule/information coverage instead of repeating the activity-first order.
    if (rules >= 11 and kcp and ppi and l6 and bi and detail >= 1
            and isinstance(exec_rules, int) and exec_rules >= rules
            and isinstance(linked_rules, int) and linked_rules >= rules):
        alt_bits: list[str] = []
        if checks_part:
            alt_bits.append(checks_part)
        alt_bits.append(f"{rules}条业务规则均写明判断与动作")
        bi_part = f"{bi}个信息字段"
        if pages:
            bi_part += f"分列{pages}类单据"
        if acts and ctx.get("l6_covered_activity_count") == acts:
            scale = f"{l6}项作业任务覆盖全部{acts}项活动"
        else:
            scale = f"{l6}项作业任务"
        alt_bits.append(f"{bi_part}、{scale}")
        kcp_name = _quoted_labels(kcp_names, 1)
        ppi_name = _quoted_labels(ppi_names, 1)
        kcp_part = f"{kcp}项关键控制点" + (
            f"（{kcp_name}等）" if kcp_name and kcp > 1 else (f"（{kcp_name}）" if kcp_name else ""))
        ppi_part = f"{ppi}项绩效指标" + (
            f"（{ppi_name}等）" if ppi_name and ppi > 1 else (f"（{ppi_name}）" if ppi_name else ""))
        alt_bits.append(f"{kcp_part}与{ppi_part}对应")
        alt_findings = "主要发现：" + "；".join(alt_bits) + "。"
        if 100 <= len(alt_findings) <= 160:
            findings = alt_findings

    # ---- risks: never turn pending items into confirmed facts ----
    if pending > 0:
        indicator_risk = ""
        if metric_pending_int > 0:
            indicator_risk = (
                f"，{metric_pending_int}项指标目标待采集基线" if large
                else f"，{metric_pending_int}项指标目标待补基线"
            )
        if large:
            impact = "未确认即定稿易产生口径偏差与执行争议"
            risk = (
                f"风险与影响：{pending}项口径待确认（{topic_text}等）"
                f"{indicator_risk}；{impact}。"
            )
        else:
            risk = (
                f"风险与影响：{pending}项口径待业务确认（{topic_text}等）"
                f"{indicator_risk}；按拟制口径执行易影响考核准确性与追溯。"
            )
    else:
        if metric_pending_int > 0:
            risk = (
                f"风险与影响：{metric_pending_int}项指标目标尚待采集基线，"
                f"若按拟制口径执行，可能影响考核准确性。"
            )
        else:
            risk = (
                "风险与影响：当前未见待业务确认事项，但流程定稿后如遇制度或授权调整，"
                "需同步维护规则、指标与场景的一致性。"
            )

    # ---- advice: concrete next actions bound to the findings above ----
    if pending > 0:
        indicator_advice = ""
        if metric_pending_int > 0:
            if large:
                indicator_advice = f"，为{metric_pending_int}项指标补齐可采集基线"
            else:
                indicator_advice = f"，为{metric_pending_int}项指标安排基线采集"
        if large:
            advice = (
                f"改进建议：定稿前由业务负责人确认{topic_text}等{pending}项口径并留痕"
                f"{indicator_advice}，封板前复核规则、任务与指标对应。"
            )
        else:
            advice = (
                f"改进建议：先书面确认{topic_text}等{pending}项口径及责任人"
                f"{indicator_advice}，封板前复核规则、任务与指标引用。"
            )
    elif metric_pending_int > 0:
        advice = (
            f"改进建议：为{metric_pending_int}项待补指标设定可采集的基线或目标，"
            f"并在定稿前复核规则、任务与场景引用的一致性。"
        )
    else:
        advice = (
            "改进建议：定稿前复核规则、任务、场景与指标的引用一致性，"
            "制度或授权变化时同步更新并保留变更记录。"
        )
    return {
        "总体判断": overall,
        "主要发现": findings,
        "风险与影响": risk,
        "改进建议": advice,
    }


def _compose_content_evaluation(ctx: Mapping[str, Any]) -> tuple[str, dict[str, str]] | None:
    for detail in (2, 1, 0):
        sections = _render_content_sections(ctx, detail=detail)
        text = "".join(sections[label] for label in _REVIEW_SECTION_LABELS)
        if 100 <= len(text) <= 300:
            return text, sections
    return None


def build_static_evaluation(stage: int | str = 3,
                            active_violations: Iterable[Any] = (),
                            deferred_count: int = 0,
                            structural_problems: Iterable[str] = (),
                            missing_required_objects: Iterable[str] = (),
                            final_quality_pass: bool = False,
                            error: str | None = None,
                            review_context: Mapping[str, Any] | None = None,
                            flow_facts: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build one deterministic, user-facing static evaluation from rule facts.

    Pure function: no model call, no comment write, no document content. The
    single ``evaluation`` string covers every active issue chapter (never
    truncated); ``evaluation_sections`` carries the structured view.

    For a final full pass (stage 3, no active/deferred/error), a meaningful
    ``review_context``/``flow_facts`` mapping (see ``build_review_context``)
    produces a factual four-section Chinese evaluation of 100-300 characters
    (length measured by ``len`` including punctuation).  Without a meaningful
    context the result is explicitly marked as a degraded generic evaluation
    (``content_based=False``), never disguised as content-based.
    """
    stage_num = _stage_number(stage)
    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def bucket(chapter: str) -> dict[str, Any]:
        if chapter not in grouped:
            grouped[chapter] = {"chapter": chapter, "issue_count": 0, "problems": [],
                                "risks": [], "suggestions": [], "severity_rank": 9}
            order.append(chapter)
        return grouped[chapter]

    for raw in active_violations or ():
        v = _as_violation_dict(raw)
        rule_id = str(v.get("rule_id") or "")
        chapter = _chapter_for_violation(v)
        b = bucket(chapter)
        b["issue_count"] += 1
        severity = str(v.get("severity") or "error").lower()
        b["severity_rank"] = min(b["severity_rank"], 0 if severity == "error" else 1)
        problem, risk, suggestion = _plain_rule_guidance(rule_id)
        _append_unique(b["problems"], problem)
        _append_unique(b["risks"], risk)
        _append_unique(b["suggestions"], suggestion)

    for key in missing_required_objects or ():
        chapter = _chapter_for_object(str(key))
        b = bucket(chapter)
        b["issue_count"] += 1
        b["severity_rank"] = min(b["severity_rank"], 0)
        _append_unique(b["problems"], "本阶段必需内容缺失或未填写完整")
        _append_unique(b["risks"], "导致流程文件内容不完整，影响后续校验与使用")
        _append_unique(b["suggestions"], "按规范补齐该部分内容后再提交确认")

    for raw_problem in structural_problems or ():
        text = str(raw_problem or "").strip()
        if not text:
            continue
        if "业务定义" in text:
            chapter, problem = "业务定义与适用范围", "业务定义缺少名称、目的或定义等必要信息"
        elif "场景" in text:
            chapter, problem = "流程场景清单", "场景清单为空或存在缺少名称等必填信息的项"
        elif "活动" in text:
            chapter, problem = "L5活动说明", "活动说明为空、存在缺少名称或必需段的项，或活动编号重复"
        elif "流程图" in text:
            chapter, problem = "流程图", "流程图缺少节点或边，或节点连线未能对应活动清单"
        elif "支撑" in text or "文件" in text:
            chapter, problem = "支撑文件", "支撑文件内容缺失或结构不完整"
        else:
            chapter, problem = "其他规范要求", "初稿内容存在缺失或结构不完整的情况"
        b = bucket(chapter)
        b["issue_count"] += 1
        b["severity_rank"] = min(b["severity_rank"], 0)
        _append_unique(b["problems"], problem)
        _append_unique(b["risks"], "影响流程文件内容完整性与后续校验")
        _append_unique(b["suggestions"], "按规范补齐该部分内容后再提交确认")

    try:
        deferred_total = max(0, int(deferred_count or 0))
    except Exception:  # noqa: BLE001
        deferred_total = 0

    chapters = sorted(
        grouped.values(),
        key=lambda g: (int(g.get("severity_rank", 9)),
                       _CHAPTER_ORDER.index(g["chapter"]) if g["chapter"] in _CHAPTER_ORDER else len(_CHAPTER_ORDER)),
    )
    sections: list[dict[str, Any]] = []
    for g in chapters:
        sections.append({
            "chapter": g["chapter"],
            "issue_count": int(g["issue_count"]),
            "problem": "；".join(g["problems"]),
            "risk": "；".join(g["risks"]),
            "suggestion": "；".join(g["suggestions"]),
        })
    effective_active = sum(s["issue_count"] for s in sections)
    scope = "本次全量质检" if stage_num == 3 else ("本阶段已提交的四部分内容" if stage_num == 1 else "本阶段范围")

    if effective_active > 0:
        overall = f"{scope}发现{effective_active}处需改进问题，涉及{len(sections)}个章节，尚不能视为合格。"
        parts = [overall]
        for s in sections:
            parts.append(f"{s['chapter']}：{s['problem']}，{s['risk']}；建议{s['suggestion']}。")
        compliant_summary = "其余章节符合要求。"
        parts.append(compliant_summary)
        if deferred_total > 0:
            deferred_note = "后续对象尚未校验，待后续阶段校验，尚不能视为合格。"
            parts.append(deferred_note)
        elif not (final_quality_pass and stage_num == 3):
            deferred_note = "最终全量校验尚未完成，尚不能视为合格。"
            parts.append(deferred_note)
        else:
            deferred_note = ""
        evaluation = "".join(parts)
        passed = False
    elif error:
        overall = "当前阶段质量检查未能完成，尚不能视为合格；建议按规范补全对象结构后重新校验。"
        evaluation = overall
        compliant_summary = ""
        deferred_note = ""
        passed = False
    elif deferred_total > 0:
        if stage_num == 1:
            overall = "本阶段范围内符合要求，已提交的四部分内容未发现需改进的问题；后续对象尚未校验，待后续阶段校验，尚不能视为合格。"
        else:
            overall = "本阶段范围内符合要求，未发现需改进的问题；后续对象尚未校验，待后续阶段校验，尚不能视为合格。"
        evaluation = overall
        compliant_summary = ""
        deferred_note = "后续对象尚未校验，待后续阶段校验，尚不能视为合格。"
        passed = False
    elif final_quality_pass and stage_num == 3:
        ctx = _normalize_review_context(
            review_context if review_context is not None else flow_facts)
        content_based = False
        degraded_reason = ""
        review_sections: dict[str, str] = {}
        if ctx is None:
            overall = "本次全量质检覆盖全部章节，整体符合流程质量规范要求，全部规则校验通过，未发现需改进的问题，可提交最终用户确认并封板。"
            evaluation = overall
            compliant_summary = ""
            deferred_note = ""
            passed = True
            degraded_reason = "REVIEW_CONTEXT_MISSING"
        else:
            composed = _compose_content_evaluation(ctx)
            candidate_text = composed[0] if composed else ""
            candidate_sections = composed[1] if composed else {}
            candidate_issues = validate_static_evaluation(
                candidate_text, active_count=0, deferred_count=0,
                final_quality_pass=True, review_context=ctx,
                require_content_based=True) if composed else [{"code": "CONTENT_EVALUATION_UNAVAILABLE"}]
            if candidate_issues:
                overall = "当前阶段质量检查未能完成，尚不能视为合格；建议按规范补全对象结构后重新校验。"
                evaluation = overall
                compliant_summary = ""
                deferred_note = ""
                passed = False
                degraded_reason = "CONTENT_EVALUATION_INVALID"
            else:
                overall = candidate_sections.get("总体判断", candidate_text)
                evaluation = candidate_text
                compliant_summary = ""
                deferred_note = ""
                passed = True
                content_based = True
                review_sections = candidate_sections
    else:
        overall = "本阶段范围内符合要求，未发现需改进的问题；最终全量校验尚未完成，尚不能视为合格。"
        evaluation = overall
        compliant_summary = ""
        deferred_note = "最终全量校验尚未完成，尚不能视为合格。"
        passed = False

    sections_view = {
        "mode": "static_single",
        "overall": overall,
        "chapters": sections,
        "compliant_summary": compliant_summary,
        "deferred_note": deferred_note,
        "active_count": effective_active,
        "deferred_count": deferred_total,
        "final_quality_pass": bool(passed),
        "deferred_as_pass": False,
    }
    if stage_num == 3 and final_quality_pass and not error and effective_active == 0 and deferred_total == 0:
        sections_view["content_based"] = bool(content_based)
        if content_based:
            sections_view["review_sections"] = review_sections
        elif degraded_reason:
            sections_view["degraded"] = True
            sections_view["degraded_reason"] = degraded_reason
    return {
        "evaluation": evaluation,
        "evaluation_sections": sections_view,
        "static_evaluation": {
            "schema": "flow.expert.static-evaluation/1.0",
            "mode": "static_single",
            "stage": stage_num,
            "evaluation": evaluation,
            "evaluation_sections": sections_view,
            "active_count": effective_active,
            "deferred_count": deferred_total,
            "final_quality_pass": bool(passed),
            "deferred_as_pass": False,
        },
    }


def validate_static_evaluation(text: Any, active_count: int = 0,
                               deferred_count: int = 0,
                               required_chapters: Sequence[str] | Iterable[str] = (),
                               final_quality_pass: bool | None = None,
                               max_chars: int | None = None,
                               min_chars: int | None = None,
                               review_context: Mapping[str, Any] | None = None,
                               flow_facts: Mapping[str, Any] | None = None,
                               require_content_based: bool = False,
                               required_sections: Sequence[str] | Iterable[str] | None = None
                               ) -> list[dict[str, str]]:
    """Deterministic red-team validator for the single static evaluation text.

    Returns structured issues (empty list == acceptable). It never rewrites or
    truncates the evaluation; callers must fail closed with the structured error.

    Content-based final evaluations (four sections: 总体判断/主要发现/风险与影响/
    改进建议) are checked for len 100-300 (including punctuation) when
    ``require_content_based`` is set, a context is supplied, section markers
    are present, or ``required_sections`` is given.  Generic boilerplate,
    machine codes/hashes, fabricated "all confirmed" claims and mismatched
    facts are rejected.  Legacy failure/deferred texts keep their original
    semantics and are not subjected to the content-mode length window.
    """
    issues: list[dict[str, str]] = []

    def add(code: str, message: str) -> None:
        issues.append({"code": code, "message": message})

    if not isinstance(text, str) or not text.strip():
        add("EMPTY_EVALUATION", "缺少单条静态质检总评")
        return issues
    s = text.strip()
    ctx = _normalize_review_context(
        review_context if review_context is not None else flow_facts)
    section_labels = tuple(str(x) for x in (required_sections or _REVIEW_SECTION_LABELS)
                           if str(x).strip())
    has_section_marker = any(f"{label}：" in s or f"{label}:" in s for label in _REVIEW_SECTION_LABELS)
    content_mode = bool(require_content_based or ctx is not None or required_sections is not None
                        or has_section_marker)
    content_final = bool(content_mode and final_quality_pass is True)
    length_checked = False
    if content_final:
        if require_content_based and ctx is None:
            add("REVIEW_CONTEXT_MISSING", "内容型评价缺少真实流程事实上下文，不能视为基于具体内容的评价")
        missing_sections = [
            label for label in section_labels
            if f"{label}：" not in s and f"{label}:" not in s
        ]
        if missing_sections:
            add("MISSING_SECTION", f"内容型评价缺少分节：{'、'.join(missing_sections)}")
        lo = int(min_chars) if min_chars is not None else 100
        hi = int(max_chars) if max_chars is not None else 300
        if len(s) < lo:
            add("EVALUATION_TOO_SHORT",
                f"内容型评价 {len(s)} 字，少于下限 {lo} 字（按 len 计，含标点）")
        if len(s) > hi:
            add("EVALUATION_TOO_LONG",
                f"内容型评价 {len(s)} 字，超过上限 {hi} 字（按 len 计，含标点）；不截断，请压缩措辞")
        length_checked = True
        if ctx is not None:
            names: list[str] = []
            for key in ("activity_names", "scene_names", "kcp_names", "ppi_names",
                        "metric_names", "business_rule_names", "bi_pages"):
                names.extend(str(n) for n in ctx.get(key) or [] if len(str(n).strip()) >= 2)
            name_hits = {n for n in names if n in s}
            counts: list[str] = []
            for key in ("activity_count", "scene_count", "kcp_count", "ppi_count",
                        "metric_count", "business_rule_count", "l6_task_count",
                        "bi_item_count", "bi_page_count", "role_count",
                        "pending_assumption_count", "metric_targets_pending_count"):
                value = ctx.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                    counts.append(str(value))
            number_hits = {n for n in counts if re.search(rf"(?<!\d){re.escape(n)}(?!\d)", s)}
            if names:
                enough_anchors = bool(name_hits) and len(name_hits) + len(number_hits) >= 2
            else:
                enough_anchors = len(number_hits) >= 2
            if not enough_anchors:
                add("GENERIC_EVALUATION",
                    "内容型评价未引用足够的真实流程对象名称或数量，疑似泛话/模板")
            if int(ctx.get("pending_assumption_count") or 0) > 0 and _UNCONFIRMED_CLAIMED_CONFIRMED_RE.search(s):
                add("UNCONFIRMED_CLAIMED_CONFIRMED",
                    "存在待业务确认事项时不得声称已全部确认/核实/闭环")
        else:
            # No context supplied: still reject context-free boilerplate that
            # names no concrete object or count.
            has_quote = bool(re.search(r"「[^」]{2,}」", s))
            has_count = bool(re.search(r"\d+\s*(?:项|个|条|类|张|页|份)", s))
            if not (has_quote or has_count):
                add("GENERIC_EVALUATION",
                    "内容型评价需引用具体对象名称或数量，不得只写空泛结论")
    elif max_chars is not None and len(s) > int(max_chars):
        add("EVALUATION_TOO_LONG", f"静态总评 {len(s)} 字，超过上限 {int(max_chars)} 字；不截断，请压缩措辞或显式调整上限")
    if not length_checked and min_chars is not None and len(s) < int(min_chars):
        add("EVALUATION_TOO_SHORT", f"静态总评 {len(s)} 字，少于下限 {int(min_chars)} 字")
    if "\n" in s and len([ln for ln in s.splitlines() if ln.strip()]) > 1:
        add("MULTIPLE_EVALUATIONS", "仅允许一条总评（单段呈现，不分多条评价/多段）")
    if len(re.findall(r"质检评价\s*[:：]|总评\s*[:：]", s)) > 1 or len(re.findall(r"【[^】]+】\s*质检评价", s)) > 1:
        add("MULTIPLE_EVALUATIONS", "仅允许一条总评，不得出现多个评价块")
    if _RULE_CODE_RE.search(s):
        add("RULE_CODE_LEAK", "面向用户的评价正文不得出现内部规则编码")
    if _INTERNAL_FIELD_RE.search(s) or _PLACEHOLDER_LEAK_RE.search(s) or re.search(r"\bjson\b", s, re.I):
        add("INTERNAL_FIELD_LEAK", "面向用户的评价正文不得出现内部字段名、异常堆栈或结构化数据样式")
    if _MACHINE_CODE_RE.search(s):
        add("MACHINE_CODE_LEAK", "面向用户的评价正文不得出现校验码、机器哈希或摘要值")
    if _EXCLUDED_TOPIC_RE.search(s):
        add("EXCLUDED_TOPIC", "不评价也不提固定留空的制度支撑章节")
    try:
        active_n = max(0, int(active_count or 0))
        deferred_n = max(0, int(deferred_count or 0))
    except Exception:  # noqa: BLE001
        active_n, deferred_n = 0, 0
    # Ignore explicit negations ("尚不能视为通过/全部通过/全部符合") when
    # checking for fabricated positive pass claims.
    positive_claims = re.sub(
        r"(?:尚不能|不能|不可|无法|尚未|未能|未|并非|不)(?:视为|算作|认定为|判定为|记为)?"
        r"(?:全部通过|整体通过|全部规则校验通过|全量通过|完全通过|通过|全部符合|整体符合|均符合|符合要求|合规|满足)",
        " ", s)
    if active_n > 0:
        if re.search(r"全部通过|整体通过|均已通过|已通过|完全通过|全量通过|通过验收|验收通过|全部符合|整体符合|均符合|完全符合|全部合规|整体合规|均合规|全部满足|均满足|未发现(?:任何)?(?:需改进|问题)", positive_claims):
            add("PASS_CLAIM_WITH_ACTIVE", "存在需改进问题时不得写成通过或未发现问题")
        for chapter in required_chapters or ():
            if str(chapter) and str(chapter) not in s:
                add("MISSING_CHAPTER", f"总评遗漏需改进章节：{chapter}")
        if "建议" not in s:
            add("MISSING_SUGGESTION", "需改进章节必须给出可执行的改进建议")
        if not re.search(r"影响|导致|难以|不利|易|无法|造成", s):
            add("MISSING_REASON", "需改进章节必须说明原因或风险")
    elif deferred_n > 0:
        if re.search(r"全部通过|整体通过|全部规则校验通过|全量通过|完全通过|均已校验|全部校验通过|全部符合|全部合规|完全符合|均符合", positive_claims):
            add("ALL_PASS_CLAIM_WITH_DEFERRED", "存在未校验的后续对象时不得写成全部通过/全部符合")
        if not re.search(r"尚未校验|未校验|待后续阶段|待校验|尚未完成|待最终", s):
            add("MISSING_DEFERRED_NOTE", "必须如实说明后续对象尚未校验/待后续阶段校验")
        if len(re.findall(r"[\u4e00-\u9fff]", s)) < 10:
            add("COUNT_ONLY", "不得只给计数或空结论，必须给出评价内容")
    else:
        if len(re.findall(r"[\u4e00-\u9fff]", s)) < 12 or re.fullmatch(r"[\s\d\W]*(?:0\s*(?:项|处|个)?\s*(?:违规|问题|异常)?)?[\s\d\W]*", s):
            add("COUNT_ONLY", "不得只给计数或空结论，必须给出评价内容")
    if final_quality_pass is False and active_n == 0 and deferred_n == 0:
        if re.search(r"全部通过|全部规则校验通过|全量通过|完全通过|可提交最终用户确认并封板|可提交最终确认并封板", positive_claims):
            add("PASS_CLAIM_WITHOUT_FINAL_PASS", "最终全量质检尚未通过，不得写成全部通过或可封板")
    return issues


__all__ = ["STAGE1_ACTIVE_RULES", "STAGE2_RULES", "STAGE3_RULES", "STAGE2_DEFERRED_RULES",
           "REQUIRED_NON_SUPPORT_OBJECTS", "evaluate_four_part_quality",
           "evaluate_non_support_quality", "build_static_evaluation",
           "validate_static_evaluation", "build_review_context"]
