"""Stage-scoped view of the authoritative FlowModel QualityGuard.

No replacement rules. It runs the existing parser and QualityGuard on the
draft, then separates violations for objects that belong to the current scope
from rules whose dependencies are not generated yet. Deferred rules are never
reported as passed.
"""
from __future__ import annotations

import copy
from typing import Any, Mapping

from .model import MODEL_SCHEMA, FlowModel
from .policy import GuardPolicy
from .quality_guard import QualityGuard
from .source_model_builder import REQUIRED_MODEL_FIELDS

# Stage 1 = four parts only. Mixed rules are evaluated by the same QualityGuard;
# any violation emitted for present four-part objects is active, never ignored.
STAGE1_ACTIVE_RULES = frozenset({
    "R-COLLAB-004", "R-COLLAB-005", "R-COLLAB-007", "R-CONTENT-006",
    "R-CONTENT-007", "R-SCENE-002", "R-SCENE-003", "R-FLOW-009",
})
STAGE2_RULES = frozenset({
    "R-CONTENT-004", "R-CONTENT-008", "R-CONTENT-009", "R-SCENE-004",
    "R-SCENE-006", "R-SHEET-004", "R-SHEET-005", "R-SHEET-006",
})
STAGE3_RULES = frozenset({"R-TPL-005"})
REQUIRED_NON_SUPPORT_OBJECTS = ("roles", "kcps", "ppis", "metrics", "l6_tasks", "business_rules", "bi_items")


def _candidate_from_draft(draft: Mapping[str, Any]) -> dict[str, Any]:
    import uuid
    definition = draft.get("business_definition") if isinstance(draft.get("business_definition"), Mapping) else {}
    definition_text = next((str(definition.get(k)).strip() for k in
                            ("definition", "purpose", "essence", "management_purpose", "value_proposition")
                            if str(definition.get(k) or "").strip()), "")
    process = {
        "code": "DRAFT", "name": str(definition.get("name") or "草稿流程"),
        "l4_code": "", "l4_name": "", "definition": definition_text,
        "scope": str(definition.get("scope") or ""), "status": "draft",
    }
    activities_out = copy.deepcopy(draft.get("activity_descriptions") or [])
    chart = draft.get("flowchart") if isinstance(draft.get("flowchart"), Mapping) else {}
    nodes = []
    for a in activities_out:
        if not isinstance(a, Mapping):
            continue
        role_text = str(a.get("role_text") or "").split("；")[0].strip()
        nodes.append({"id": str(a.get("code") or ""), "node_id": str(a.get("code") or ""), "kind": "activity",
                      "name": str(a.get("name") or ""), "role_text": role_text,
                      "activity_ref": str(a.get("id") or ""), "kcp_ref": "", "kcp_flag": False,
                      "extras": {}})
    node_by_code = {n["node_id"]: n for n in nodes}
    edges = []
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert:draft-graph:" + str(definition.get("name") or "draft"))
    raw_edges = [e for e in (chart.get("edges") or []) if isinstance(e, Mapping)]
    adj: dict[str, list[tuple[str, int]]] = {}
    for ei, e in enumerate(raw_edges):
        s, t = str(e.get("from") or ""), str(e.get("to") or "")
        if s and t and s != t:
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
    for i, e in enumerate(raw_edges, start=1):
        if not isinstance(e, Mapping):
            continue
        s, t = node_by_code.get(str(e.get("from") or "")), node_by_code.get(str(e.get("to") or ""))
        if not s or not t:
            continue
        is_cycle_edge = (i - 1) in back_edges
        edges.append({"id": str(uuid.uuid5(ns, str(i))), "code": f"E{i:03d}",
                      "source_node_id": s["node_id"], "target_node_id": t["node_id"],
                      "kind": "return" if is_cycle_edge else "sequence",
                      "condition": str(e.get("condition") or ""), "label": str(e.get("condition") or ""),
                      "extras": {}})
    candidate: dict[str, Any] = {
        "schema_version": MODEL_SCHEMA, "process": process, "roles": [],
        "activities": activities_out,
        "scenes": copy.deepcopy(draft.get("scenario_list") or []),
        "scene_columns": copy.deepcopy(draft.get("scene_columns") or []), "kcps": [], "ppis": [], "metrics": [], "l6_tasks": [],
        "bi_items": [], "business_rules": [], "flow_nodes": nodes, "flow_edges": edges,
        "assumptions_pending_confirmation": copy.deepcopy(draft.get("assumptions_pending_confirmation") or []),
        "scenario_elements": [], "extras": copy.deepcopy(draft.get("extras") or {}),
        "meta": {"captured_sections": ["activities", "roles", "kcps", "ppis", "metrics", "l6", "l6_tasks", "bi_items", "business_rules"]},
    }
    # FlowModel.from_dict validates only present fields; unknown draft keys stay
    # in extras, which is exactly why missing final-standard fields are exposed.
    return {k: candidate[k] for k in REQUIRED_MODEL_FIELDS}


def evaluate_four_part_quality(draft: Mapping[str, Any]) -> dict[str, Any]:
    candidate = _candidate_from_draft(draft)
    try:
        model = FlowModel.from_dict(copy.deepcopy(candidate))
    except Exception as exc:  # noqa: BLE001
        return {"schema": "flow.expert.stage-quality/1.0", "stage": 1, "passed": False,
                "authoritative": True, "error": type(exc).__name__, "active_count": None,
                "deferred_count": None, "active_violations": [], "deferred_by_rule": {}}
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
    }


def evaluate_non_support_quality(draft: Mapping[str, Any], enriched: Mapping[str, Any]) -> dict[str, Any]:
    """Authoritative stage-2 check: all non-support rules active; only R-TPL-005 deferred."""
    candidate = _candidate_from_draft(draft)
    if enriched.get("scene_columns"):
        candidate["scene_columns"] = copy.deepcopy(enriched.get("scene_columns"))
    for key in ("roles", "kcps", "ppis", "metrics", "l6_tasks", "bi_items", "business_rules"):
        candidate[key] = copy.deepcopy(enriched.get(key) or [])
    chart = enriched.get("flowchart") if isinstance(enriched.get("flowchart"), Mapping) else {}
    # Accept the same final model fields if supplied; raw flowchart-only is not a substitute.
    for key in ("flow_nodes", "flow_edges", "scenario_elements"):
        if key in chart:
            candidate[key] = copy.deepcopy(chart.get(key) or [])
        elif key in enriched:
            candidate[key] = copy.deepcopy(enriched.get(key) or [])
    try:
        model = FlowModel.from_dict(copy.deepcopy(candidate))
    except Exception as exc:  # noqa: BLE001
        return {"schema": "flow.expert.stage-quality/1.0", "stage": 2, "passed": False,
                "authoritative": True, "error": type(exc).__name__, "active_count": None,
                "deferred_count": None, "active_violations": [], "deferred_by_rule": {}}
    report = QualityGuard(GuardPolicy.load_default()).check(model).to_dict()
    violations = report.get("violations") or []
    deferred_rule_ids = STAGE3_RULES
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
    return {
        "schema": "flow.expert.stage-quality/1.0", "stage": 2, "authoritative": True,
        "passed": not active and not report.get("error") and not missing_required, "active_count": len(active),
        "missing_required_objects": missing_required,
        "deferred_count": len(deferred), "deferred_by_rule": deferred_by_rule,
        "active_by_rule": active_by_rule, "active_violations": active[:30],
        "deferred_note": "仅模板DV类后续规则deferred，不代表通过；其余非支撑规则全部active",
    }


__all__ = ["STAGE1_ACTIVE_RULES", "STAGE2_RULES", "STAGE3_RULES", "REQUIRED_NON_SUPPORT_OBJECTS",
           "evaluate_four_part_quality", "evaluate_non_support_quality"]
