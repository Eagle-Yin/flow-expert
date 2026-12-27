"""Stage-1 human-in-the-loop initial draft: four parts + deterministic QC summary.

This is intentionally NOT a final FlowModel: roles responsibilities, KCP/PPI,
metrics and L6 are completed later after the user confirms/adjusts scenarios and
activities. No I/O, no writes, no process-specific literals.
"""
from __future__ import annotations

import copy
import json
import uuid
from typing import Any, Callable, Mapping

from .source_model_builder import SourceModelBuilderError, _parse_response_text

INITIAL_PARTS = ("business_definition", "scenario_list", "activity_descriptions", "flowchart")
ACTIVITY_SEGMENT_ALIASES = {
    "触发": ("trigger", "触发", "触发条件"),
    "动作": ("action", "动作"),
    "判定条件": ("criteria", "judgment_condition", "判定条件"),
    "完成标准": ("completion", "completion_standard", "完成标准"),
}
INITIAL_SCHEMA = {
    "type": "object",
    "required": [*INITIAL_PARTS, "assumptions_pending_confirmation"],
    "properties": {
        "business_definition": {"type": "object"},
        "scenario_list": {"type": "array", "items": {
            "type": "object", "required": ["code", "name", "trigger", "criteria"],
            "properties": {"code": {"type": "string"}, "name": {"type": "string"},
                           "trigger": {"type": "string"}, "criteria": {"type": "string"}}}},
        "activity_descriptions": {"type": "array", "items": {
            "type": "object",
            "required": ["code", "name", "trigger", "action", "judgment_condition",
                         "completion_standard", "inputs", "outputs", "scenario_codes"],
            "properties": {
                "code": {"type": "string"}, "name": {"type": "string"},
                "trigger": {"type": "string"}, "action": {"type": "string"},
                "judgment_condition": {"type": "string"}, "completion_standard": {"type": "string"},
                "inputs": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "outputs": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "scenario_codes": {"type": "array", "items": {"type": "string"}, "minItems": 1}}}},
        "flowchart": {"type": "object"},
        "assumptions_pending_confirmation": {"type": "array", "items": {"type": "string"}},
    },
}
SYSTEM_PROMPT = (
    "你是流程建模助手，只生成基于来源材料的协同初稿，不声明终稿。只输出一个JSON对象，必须含"
    "business_definition（业务定义：名称/目的/范围/边界）、scenario_list（场景清单：code/name/适用条件）、"
    "activity_descriptions（活动描述：code/name/触发/动作/判定条件/完成标准，至少写清可识别的活动）、"
    "flowchart（nodes与edges，节点用活动code，边表达先后/分支）、assumptions_pending_confirmation（缺失/冲突/待定项）。"
    "每个活动还必须显式给出：trigger（触发）、action（动作）、judgment_condition（判定条件）、completion_standard（完成标准）、"
    "inputs与outputs（各自非空、不重复、互不重叠的字符串数组）、scenario_codes（该活动适用场景code数组，不得为空，所有活动都必须至少被一个场景覆盖）。"
    "每个场景需给出trigger（触发）与criteria（适用条件）。输入输出与场景归属须依据来源；无依据处写入待确认并在草案中标明缺口，但不能用占位词冒充。"
    "只依据来源抽取，不得编造；来源不确定处明确写待确认。此阶段不要求生成KCP/PPI/指标/L6/角色职责终稿。"
)


class InitialDraftError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def evaluate_initial_draft(draft: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically summarize the draft; never declares final quality pass."""
    problems: list[str] = []
    definition = draft.get("business_definition")
    if not isinstance(definition, Mapping) or not any(str(definition.get(k) or "").strip() for k in ("name", "definition", "purpose")):
        problems.append("业务定义缺少名称/目的/定义")
    for key, label in (("scenario_list", "场景清单"), ("activity_descriptions", "活动描述")):
        items = draft.get(key)
        if not isinstance(items, list) or not items:
            problems.append(f"{label}为空")
        elif any(not isinstance(x, Mapping) or not str(x.get("name") or "").strip() for x in items):
            problems.append(f"{label}存在缺名称项")
    activity_codes: set[str] = set()
    for idx, activity in enumerate(draft.get("activity_descriptions") or [], start=1):
        if not isinstance(activity, Mapping):
            continue
        code = str(activity.get("code") or "").strip()
        if not code:
            problems.append(f"活动{idx}缺少code")
        elif code in activity_codes:
            problems.append(f"活动code重复:{code}")
        else:
            activity_codes.add(code)
        for label, aliases in ACTIVITY_SEGMENT_ALIASES.items():
            if not any(str(activity.get(alias) or "").strip() for alias in aliases):
                problems.append(f"活动{code or idx}缺少{label}")
    scenario_codes: set[str] = set()
    for idx, scenario in enumerate(draft.get("scenario_list") or [], start=1):
        if not isinstance(scenario, Mapping):
            continue
        code = str(scenario.get("code") or "").strip()
        if code and code in scenario_codes:
            problems.append(f"场景code重复:{code}")
        if code:
            scenario_codes.add(code)
    chart = draft.get("flowchart")
    nodes = chart.get("nodes") if isinstance(chart, Mapping) else None
    edges = chart.get("edges") if isinstance(chart, Mapping) else None
    if not isinstance(nodes, list) or not nodes or not isinstance(edges, list):
        problems.append("流程图缺少节点或边结构")
    node_codes: set[str] = set()
    for node in nodes or []:
        raw = node.get("code") if isinstance(node, Mapping) else node
        code = str(raw or "").strip()
        if not code:
            problems.append("流程图存在无code节点")
        elif code not in activity_codes:
            problems.append(f"流程图节点不在活动清单:{code}")
        node_codes.add(code)
    for edge in edges or []:
        if not isinstance(edge, Mapping):
            problems.append("流程图边必须是对象")
            continue
        src = str(edge.get("from") or edge.get("source") or edge.get("source_ref") or "").strip()
        dst = str(edge.get("to") or edge.get("target") or edge.get("target_ref") or "").strip()
        if not src or not dst or src not in activity_codes or dst not in activity_codes:
            problems.append(f"流程图边引用无效:{src or '?'}->{dst or '?'}")
    return {
        "schema": "flow.expert.initial-draft-qc/1.0", "status": "draft_for_user_review",
        "final_quality_pass": False, "problems": problems,
        "scenario_count": len(draft.get("scenario_list") or []),
        "activity_count": len(draft.get("activity_descriptions") or []),
        "flowchart_node_count": len(nodes or []), "flowchart_edge_count": len(edges or []),
        "pending_confirmation_count": len(draft.get("assumptions_pending_confirmation") or []),
        "activity_segment_presence": {
            label: sum(1 for a in draft.get("activity_descriptions") or [] if isinstance(a, Mapping)
                       and any(str(a.get(alias) or "").strip() for alias in aliases))
            for label, aliases in ACTIVITY_SEGMENT_ALIASES.items()
        },
    }


def build_initial_draft(completion_fn: Callable[[str, str, Mapping[str, Any]], Any], *, sources_text: str,
                        pending: list[str] | None = None) -> dict[str, Any]:
    if not isinstance(sources_text, str) or not sources_text.strip():
        raise InitialDraftError("INITIAL_DRAFT_SOURCES_EMPTY", "来源文本不能为空")
    prompt = "来源材料（只读，不得改写）：\n" + sources_text.strip()
    if pending:
        prompt += "\n调用方待确认问题（必须保留）：\n" + json.dumps(pending, ensure_ascii=False)
    try:
        raw = completion_fn(prompt, SYSTEM_PROMPT, INITIAL_SCHEMA)
        candidate = raw if isinstance(raw, dict) else _parse_response_text(raw)
    except Exception as exc:  # noqa: BLE001
        raise InitialDraftError("INITIAL_DRAFT_GENERATION_FAILED", f"初稿模型调用失败:{type(exc).__name__}") from None
    if not isinstance(candidate, dict):
        raise InitialDraftError("INITIAL_DRAFT_INVALID", "初稿必须是JSON对象")
    missing = [key for key in INITIAL_PARTS if key not in candidate]
    if missing:
        raise InitialDraftError("INITIAL_DRAFT_INCOMPLETE", "初稿缺少必需部分:" + ",".join(missing))
    qc = evaluate_initial_draft(candidate)
    if qc["problems"]:
        raise InitialDraftError("INITIAL_DRAFT_INCOMPLETE", ";".join(qc["problems"]))
    draft = {key: candidate[key] for key in INITIAL_PARTS}
    merged_pending = [str(x) for x in candidate.get("assumptions_pending_confirmation") or []]
    for item in pending or []:
        if item not in merged_pending:
            merged_pending.append(item)
    draft["assumptions_pending_confirmation"] = merged_pending
    draft = canonicalize_initial_draft(draft)
    draft["qc_evaluation"] = evaluate_initial_draft(draft)
    qc = draft["qc_evaluation"]
    from .collaboration_quality import evaluate_four_part_quality
    auth = evaluate_four_part_quality(draft)
    draft["authoritative_stage_quality"] = auth
    qc["stage_quality_pass"] = auth["passed"]
    qc["authoritative_active_count"] = auth["active_count"]
    return draft


def canonicalize_initial_draft(draft: Mapping[str, Any]) -> dict[str, Any]:
    """Product-side stable ids/refs/columns for final FlowModel compatibility."""
    out = {k: copy.deepcopy(v) for k, v in draft.items()}
    name = str((out.get("business_definition") or {}).get("name") or "draft")
    ns = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert:collaboration-draft:" + name)
    scenes = [dict(s) for s in out.get("scenario_list") or [] if isinstance(s, Mapping)]
    activities = [dict(a) for a in out.get("activity_descriptions") or [] if isinstance(a, Mapping)]
    scene_id = {str(s.get("code")): str(uuid.uuid5(ns, "scene:" + str(s.get("code")))) for s in scenes}
    act_id = {str(a.get("code")): str(uuid.uuid5(ns, "activity:" + str(a.get("code")))) for a in activities}
    covered: dict[str, set[str]] = {str(s.get("code")): set() for s in scenes}
    for a in activities:
        aid = act_id[str(a.get("code"))]
        codes = [str(c) for c in (a.get("scenario_codes") or [])]
        a["id"] = aid
        a["seq"] = activities.index(a) + 1
        _desc = ("触发：" + str(a.get("trigger") or "") + "\n动作：" + str(a.get("action") or "")
                 + "\n完成标准：" + str(a.get("completion_standard") or "")
                 + "\n判定条件：" + str(a.get("judgment_condition") or ""))
        _time_limit = str(a.get("time_limit") or "").strip()
        if _time_limit:
            _desc += "\n时限：" + _time_limit
        a["description"] = _desc
        a["inputs"] = [str(x) for x in (a.get("inputs") or [])]
        a["outputs"] = [str(x) for x in (a.get("outputs") or [])]
        a["scenario_refs"] = [scene_id[c] for c in codes if c in scene_id]
        for c in codes:
            if c in covered:
                covered[c].add(aid)
    for idx, s in enumerate(scenes, start=1):
        refs = sorted(covered.get(str(s.get("code")), set()))
        s["id"] = scene_id[str(s.get("code"))]
        s["seq"] = idx
        s["trigger"] = str(s.get("trigger") or "")
        s["criteria"] = str(s.get("criteria") or s.get("condition") or "")
        s["activity_refs"] = refs
        s["declared_activity_refs"] = list(refs)
        s["role_assignments"] = {}
    out["scenario_list"] = scenes
    out["activity_descriptions"] = activities
    out["scene_columns"] = [{"code": str(a.get("code")), "activity_ref": act_id[str(a.get("code"))],
                             "title": f"{a.get('code')} {a.get('name')}"} for a in activities]
    return out


__all__ = ["INITIAL_PARTS", "INITIAL_SCHEMA", "SYSTEM_PROMPT", "InitialDraftError",
           "evaluate_initial_draft", "build_initial_draft"]
