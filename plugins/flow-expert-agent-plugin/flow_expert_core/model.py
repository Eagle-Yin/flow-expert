"""FlowModel v1 canonical domain model (Python 3.13 standard library only).

The model is deliberately data-agnostic: no process names, activity codes,
role names or counts live in this module.  Process differences come from
loaders (adapters) and GuardPolicy configuration.

Stable identifiers are deterministic UUIDv5 values derived from the process
namespace plus entity kind and a business key.  ``EntityRegistry`` resolves
id / code / name / alias tokens to those UUIDs; aliases and old codes can be
kept on every entity for later renames.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field, fields
from typing import Any


MODEL_SCHEMA = "flow-expert.flow-model/1.0"
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "flow-expert-core/flow-model/1")

# Canonical L5 description labels used when a source provides structured
# sections (data, not process-specific).
L5_SEGMENT_LABELS = {
    "trigger": "触发",
    "actions": "动作",
    "completion_criteria": "完成标准",
    "decision_conditions": "判定条件",
    "time_limit": "时限",
}


def stable_id(namespace_key: str, kind: str, key: str) -> str:
    """Deterministic UUID for an entity inside a process namespace."""
    return str(uuid.uuid5(_NAMESPACE, f"{namespace_key}|{kind}|{key}"))


def new_uuid() -> str:
    return str(uuid.uuid4())


def canonical_json(obj: Any) -> str:
    """Stable JSON used for hashing and deterministic comparisons."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class FlowGraphDerivationError(ValueError):
    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


def derive_activity_flow_graph(process_code: str, activities: list[dict[str, Any]], *,
                               roles: list[dict[str, Any]] | None = None,
                               kcps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Derive the flowchart from activity numbering + activity inputs/outputs.

    Nodes follow the confirmed activity order.  Edges link an upstream activity
    to a later activity when an output artifact is consumed as an input; only
    activities without such an input binding fall back to the previous activity
    by numbering order.  KCPs are attached to their activity node; scenes are
    not used as an edge chain.
    """
    acts = sorted([a for a in (activities or []) if isinstance(a, dict) and a.get("code")],
                  key=lambda a: int(a.get("seq") or 0))
    if not acts:
        raise FlowGraphDerivationError("流程图需要非空activities", code="G4_FLOW_ACTIVITIES_REQUIRED")
    role_by_id = {r.get("id"): r.get("name") for r in (roles or []) if isinstance(r, dict)}
    kcp_by_act: dict[str, list[dict[str, Any]]] = {}
    for k in (kcps or []):
        if isinstance(k, dict):
            kcp_by_act.setdefault(str(k.get("activity_ref") or ""), []).append(k)
    nodes = []
    for a in acts:
        role_name = next((role_by_id.get(rid, "") for rid in (a.get("role_refs") or [])
                          if role_by_id.get(rid)), "")
        ks = kcp_by_act.get(str(a.get("id") or ""), [])
        kref = str(ks[0].get("id") or ks[0].get("code") or "") if ks else ""
        nodes.append({"id": str(a["code"]), "node_id": str(a["code"]), "kind": "activity",
                      "name": str(a.get("name") or ""), "role_text": role_name,
                      "activity_ref": a.get("id", ""), "kcp_ref": kref, "kcp_flag": bool(kref)})
    edge_map: dict[tuple[str, str], list[str]] = {}
    has_incoming: set[str] = set()
    for i, a in enumerate(acts):
        outs = {str(x).strip() for x in (a.get("outputs") or []) if str(x).strip()}
        if not outs:
            continue
        for b in acts[i + 1:]:
            ins = {str(x).strip() for x in (b.get("inputs") or []) if str(x).strip()}
            matched = sorted(outs & ins)
            if not matched:
                continue
            pair = (str(a["code"]), str(b["code"]))
            cond = (f"『{a.get('name')}』输出『{matched[0]}』→『{b.get('name')}』输入承接")
            edge_map.setdefault(pair, []).append(cond)
            has_incoming.add(pair[1])
    # Number-order default only for activities whose inputs have no upstream
    # output binding at all; this keeps explicit I/O parallelism intact.
    for prev, cur in zip(acts, acts[1:]):
        if str(cur["code"]) not in has_incoming:
            pair = (str(prev["code"]), str(cur["code"]))
            if pair not in edge_map:
                edge_map[pair] = [f"按活动编号顺序：完成『{prev.get('name')}』后进入『{cur.get('name')}』"]
    edges = []
    for i, ((src, tgt), conds) in enumerate(sorted(edge_map.items(),
                                                  key=lambda kv: (kv[0][1], kv[0][0])), 1):
        code = f"E{i:03d}"
        label = "；".join(dict.fromkeys(conds))
        edges.append({"id": stable_id(process_code, "flow_edge", code), "code": code,
                      "source_node_id": src, "target_node_id": tgt, "kind": "sequence",
                      "condition": label, "label": label})
    return {"schema": "flow.expert.staged-flow-graph/1.0", "nodes": nodes, "edges": edges,
            "derivation": "deterministic_activity_order_io_binding"}


def activity_flow_graph_from_flowchart(process_code: str, activities: list[dict[str, Any]],
                                      flowchart: Any, *,
                                      roles: list[dict[str, Any]] | None = None,
                                      kcps: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Project an explicit caller-authored activity flowchart into FlowModel form.

    A stage-1 draft may supply ``flowchart.nodes`` / ``flowchart.edges`` (or the
    equivalent ``flow_nodes`` / ``flow_edges``).  Those edges are part of the
    caller's confirmed process semantics: never replace them by numbering-order
    or I/O-name heuristics.  Missing/empty explicit nodes return ``None`` so the
    legacy derivation can remain the documented fallback; a present graph that
    cannot be resolved fails closed instead of silently losing topology.
    """
    if not isinstance(flowchart, dict):
        return None
    raw_nodes = flowchart.get("flow_nodes")
    if raw_nodes is None:
        raw_nodes = flowchart.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return None
    raw_edges = flowchart.get("flow_edges")
    if raw_edges is None:
        raw_edges = flowchart.get("edges")
    if raw_edges is None:
        raw_edges = []
    if not isinstance(raw_edges, list):
        raise FlowGraphDerivationError("显式流程图 edges 必须是数组", code="G4_FLOW_EXPLICIT_EDGES_INVALID")
    acts = {str(a.get("code")): a for a in (activities or [])
            if isinstance(a, dict) and a.get("code")}
    by_id = {str(a.get("id")): a for a in acts.values() if a.get("id")}
    role_by_id = {r.get("id"): r.get("name") for r in (roles or []) if isinstance(r, dict)}
    kcp_by_act: dict[str, list[dict[str, Any]]] = {}
    for k in (kcps or []):
        if isinstance(k, dict):
            kcp_by_act.setdefault(str(k.get("activity_ref") or ""), []).append(k)
    alias_to_code: dict[str, str] = {}
    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            raise FlowGraphDerivationError("显式流程图节点必须是对象", code="G4_FLOW_EXPLICIT_NODE_INVALID")
        raw_id = str(raw.get("id") or "").strip()
        raw_nid = str(raw.get("node_id") or "").strip()
        raw_code = str(raw.get("code") or "").strip()
        aref = str(raw.get("activity_ref") or "").strip()
        act = (by_id.get(aref) or acts.get(raw_code) or acts.get(raw_nid) or acts.get(raw_id)
               or by_id.get(raw_nid) or by_id.get(raw_id))
        if act is None:
            raise FlowGraphDerivationError(
                "显式流程图节点未匹配到活动：%s" % (raw_code or raw_nid or raw_id or "<empty>"),
                code="G4_FLOW_EXPLICIT_NODE_UNKNOWN")
        code = str(act["code"])
        if code in seen:
            raise FlowGraphDerivationError("显式流程图节点重复：%s" % code,
                                           code="G4_FLOW_EXPLICIT_NODE_DUPLICATE")
        seen.add(code)
        role_name = next((role_by_id.get(rid, "") for rid in (act.get("role_refs") or [])
                          if role_by_id.get(rid)), "") or str(act.get("role_text") or "")
        ks = kcp_by_act.get(str(act.get("id") or ""), [])
        kref = str(ks[0].get("id") or ks[0].get("code") or "") if ks else ""
        nodes.append({"id": code, "node_id": code, "kind": "activity",
                      "name": str(act.get("name") or raw.get("name") or ""),
                      "role_text": role_name, "activity_ref": act.get("id", ""),
                      "kcp_ref": kref, "kcp_flag": bool(kref)})
        for alias in (raw_id, raw_nid, raw_code, aref, code, str(act.get("id") or "")):
            if alias:
                alias_to_code[alias] = code
    edges: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_edges, start=1):
        if not isinstance(raw, dict):
            raise FlowGraphDerivationError("显式流程图边必须是对象", code="G4_FLOW_EXPLICIT_EDGE_INVALID")
        src = str(raw.get("source_node_id") or raw.get("from") or raw.get("source") or "").strip()
        tgt = str(raw.get("target_node_id") or raw.get("to") or raw.get("target") or "").strip()
        if not src or not tgt or src not in alias_to_code or tgt not in alias_to_code:
            raise FlowGraphDerivationError("显式流程图边端点未匹配到节点：%s->%s" % (src, tgt),
                                           code="G4_FLOW_EXPLICIT_EDGE_UNKNOWN")
        condition = str(raw.get("condition") or raw.get("label") or "").strip()
        label = str(raw.get("label") or condition).strip()
        code = str(raw.get("code") or "E%03d" % idx)
        edge = {"id": str(raw.get("id") or stable_id(process_code, "flow_edge", code)),
                "code": code, "source_node_id": alias_to_code[src],
                "target_node_id": alias_to_code[tgt],
                "kind": str(raw.get("kind") or "sequence").strip() or "sequence",
                "condition": condition, "label": label}
        edges.append(edge)
    return {"schema": "flow.expert.staged-flow-graph/1.0", "nodes": nodes, "edges": edges,
            "derivation": "caller_explicit_flowchart"}


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


class EntityRegistryError(LookupError):
    pass


class EntityResolutionError(EntityRegistryError):
    pass


class AmbiguousEntityError(EntityResolutionError):
    pass


def _from_dict(cls, data: dict[str, Any] | None):
    """Build an entity dataclass ignoring unknown keys (forward compatible)."""
    data = data or {}
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})


# ---------------------------------------------------------------------------
# Entities
# ---------------------------------------------------------------------------


@dataclass
class ProcessInfo:
    code: str = ""
    name: str = ""
    l4_code: str = ""
    l4_name: str = ""
    definition: str = ""
    scope: str = ""
    status: str = ""
    objectives_value: Any = field(default_factory=list)
    upstream_downstream: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class Role:
    id: str = ""
    code: str = ""
    name: str = ""
    duties: list[str] = field(default_factory=list)
    positions: list[str] = field(default_factory=list)
    authorization_rules: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class Activity:
    id: str = ""
    code: str = ""
    name: str = ""
    seq: int = 0
    role_refs: list[str] = field(default_factory=list)
    role_text: str = ""
    description: str = ""
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    scenario_refs: list[str] = field(default_factory=list)
    # Structured L5 semantics (populated when the source provides them).
    trigger: str = ""
    actions: list[str] = field(default_factory=list)
    completion_criteria: str = ""
    decision_conditions: list[str] = field(default_factory=list)
    time_limit: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class Scene:
    id: str = ""
    code: str = ""
    seq: int = 0
    name: str = ""
    trigger: str = ""
    cross_level: str = ""
    approval_route: str = ""
    criteria: str = ""
    example: str = ""
    # Tick marks from the scene matrix (authoritative observation).
    activity_refs: list[str] = field(default_factory=list)
    # Declared applicable activities (flow2: scenarios[].applicable_activities).
    declared_activity_refs: list[str] = field(default_factory=list)
    # Scene-sheet responsibility row: activity id -> raw role text.
    role_assignments: dict[str, str] = field(default_factory=dict)
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class SceneColumn:
    code: str = ""
    activity_ref: str = ""
    title: str = ""
    name: str = ""
    role_text: str = ""
    provenance: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class Kcp:
    id: str = ""
    code: str = ""
    seq: int = 0
    activity_ref: str = ""
    activity_name: str = ""
    owner_role_ref: str = ""
    owner_role_text: str = ""
    risk: str = ""
    control_objective: str = ""
    control_requirement: str = ""
    control_requirements: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    ppi_refs: list[str] = field(default_factory=list)
    ppi_support_text: str = ""
    scenario_refs: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class Ppi:
    id: str = ""
    code: str = ""
    seq: int = 0
    name: str = ""
    definition: str = ""
    purpose: str = ""
    formula: str = ""
    target: str = ""
    responsible_role_ref: str = ""
    responsible_role_text: str = ""
    activity_ref: str = ""
    activity_name: str = ""
    kcp_refs: list[str] = field(default_factory=list)
    metric_ref: str = ""
    metric_type: str = ""
    unit: str = ""
    frequency: str = ""
    dimension: str = ""
    data_source: str = ""
    notes: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class Metric:
    id: str = ""
    code: str = ""
    seq: int = 0
    kind: str = ""
    source_ppi_ref: str = ""
    name: str = ""
    definition: str = ""
    purpose: str = ""
    target: str = ""
    responsible_role_ref: str = ""
    responsible_role_text: str = ""
    metric_type: str = ""
    formula: str = ""
    scope: str = ""
    frequency: str = ""
    dimension: str = ""
    unit: str = ""
    maturity: str = ""
    data_source: str = ""
    notes: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class L6Task:
    id: str = ""
    code: str = ""
    seq: int = 0
    l5_ref: str = ""
    l5_name: str = ""
    business_scenario: str = ""
    scenario_refs: list[str] = field(default_factory=list)
    task_name: str = ""
    task_description: str = ""
    responsible_role_ref: str = ""
    responsible_role_text: str = ""
    notify_rule: str = ""
    notify_role_refs: list[str] = field(default_factory=list)
    notify_role_text: str = ""
    online: str = ""
    ai: str = ""
    current_issue: str = ""
    design_suggestion: str = ""
    remark: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class BiItem:
    id: str = ""
    seq: int = 0
    l5_ref: str = ""
    l5_name: str = ""
    page: str = ""
    category: str = ""
    field_name: str = ""
    field_desc: str = ""
    field_format: str = ""
    editable: str = ""
    edit_method: str = ""
    required: str = ""
    source_type: str = ""
    source: str = ""
    remark: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class BusinessRule:
    id: str = ""
    code: str = ""
    name: str = ""
    owning_l5_ref: str = ""
    owning_l6_ref: str = ""
    applies_to_activity_refs: list[str] = field(default_factory=list)
    description: str = ""
    is_it: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        return _from_dict(cls, data)


@dataclass
class FlowNode:
    id: str = ""
    node_id: str = ""
    kind: str = ""
    name: str = ""
    role_text: str = ""
    activity_ref: str = ""
    kcp_ref: str = ""
    kcp_flag: bool = False
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        built = _from_dict(cls, data)
        raw = data or {}
        # Engine-native topology attributes (gateway type, interface band,
        # collaboration auto copies, ...) may be supplied directly on the
        # node.  They are kept in extras so a normalized FlowModel round-trip
        # does not silently drop explicit topology semantics.
        extras = dict(built.extras or {})
        for key in ("gate", "band", "iface", "auto", "slot", "branch", "lane"):
            val = raw.get(key)
            if key in raw and key not in extras and val is not None and val != "" and val is not False:
                extras[key] = val
        built.extras = extras
        return built


@dataclass
class FlowEdge:
    id: str = ""
    code: str = ""
    source_node_id: str = ""
    target_node_id: str = ""
    kind: str = ""
    condition: str = ""
    label: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data):
        built = _from_dict(cls, data)
        raw = data or {}
        # Preserve loop/ghost/interface topology flags across normalization.
        extras = dict(built.extras or {})
        for key in ("ghost", "loop", "from_act", "up_evt", "fanout_group"):
            val = raw.get(key)
            if key in raw and key not in extras and val is not None and val != "" and val is not False:
                extras[key] = val
        built.extras = extras
        return built


# ---------------------------------------------------------------------------
# FlowModel
# ---------------------------------------------------------------------------

_ENTITY_LISTS = (
    ("roles", Role),
    ("activities", Activity),
    ("scenes", Scene),
    ("scene_columns", SceneColumn),
    ("kcps", Kcp),
    ("ppis", Ppi),
    ("metrics", Metric),
    ("l6_tasks", L6Task),
    ("bi_items", BiItem),
    ("business_rules", BusinessRule),
    ("flow_nodes", FlowNode),
    ("flow_edges", FlowEdge),
)


@dataclass
class FlowModel:
    schema_version: str = MODEL_SCHEMA
    process: ProcessInfo = field(default_factory=ProcessInfo)
    roles: list[Role] = field(default_factory=list)
    activities: list[Activity] = field(default_factory=list)
    scenes: list[Scene] = field(default_factory=list)
    scene_columns: list[SceneColumn] = field(default_factory=list)
    kcps: list[Kcp] = field(default_factory=list)
    ppis: list[Ppi] = field(default_factory=list)
    metrics: list[Metric] = field(default_factory=list)
    l6_tasks: list[L6Task] = field(default_factory=list)
    bi_items: list[BiItem] = field(default_factory=list)
    business_rules: list[BusinessRule] = field(default_factory=list)
    flow_nodes: list[FlowNode] = field(default_factory=list)
    flow_edges: list[FlowEdge] = field(default_factory=list)
    assumptions_pending_confirmation: list[str] = field(default_factory=list)
    scenario_elements: list[dict[str, Any]] = field(default_factory=list)
    extras: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    # -- serialization -----------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, indent=indent)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FlowModel":
        data = data or {}
        extras = dict(data.get("extras", {}) or {})
        if data.get("groups") and "diagram_groups" not in extras:
            # Top-level collaboration groups (engine-native topology) survive
            # normalization under the documented extras key.
            extras["diagram_groups"] = data["groups"]
        kwargs: dict[str, Any] = {
            "schema_version": data.get("schema_version", MODEL_SCHEMA),
            "process": ProcessInfo.from_dict(data.get("process")),
            "assumptions_pending_confirmation": list(data.get("assumptions_pending_confirmation", []) or []),
            "scenario_elements": list(data.get("scenario_elements", []) or []),
            "extras": extras,
            "meta": dict(data.get("meta", {}) or {}),
        }
        for name, entity_cls in _ENTITY_LISTS:
            kwargs[name] = [entity_cls.from_dict(x) for x in (data.get(name) or [])]
        return cls(**kwargs)

    @classmethod
    def from_json(cls, text: str) -> "FlowModel":
        return cls.from_dict(json.loads(text))

    def copy(self) -> "FlowModel":
        return FlowModel.from_dict(self.to_dict())

    def content_hash(self) -> str:
        return sha256_hex(canonical_json(self.to_dict()))

    def captured(self, section: str) -> bool:
        return section in set(self.meta.get("captured_sections", []) or [])

    def registry(self) -> "EntityRegistry":
        return EntityRegistry.from_model(self)

    def summary(self) -> dict[str, Any]:
        counts = {name: len(getattr(self, name)) for name, _ in _ENTITY_LISTS}
        return {
            "process_code": self.process.code,
            "process_name": self.process.name,
            "schema_version": self.schema_version,
            "revision": self.meta.get("revision", 0),
            "model_id": self.meta.get("model_id", ""),
            "id_namespace": self.meta.get("id_namespace", ""),
            "counts": counts,
            "captured_sections": sorted(self.meta.get("captured_sections", []) or []),
            "source": self.meta.get("source", {}),
        }


# ---------------------------------------------------------------------------
# EntityRegistry
# ---------------------------------------------------------------------------


class EntityRegistry:
    """Kind-scoped token index: id / code / name / alias -> stable UUID.

    Ambiguity is never guessed: resolving a token that maps to more than one
    entity raises ``AmbiguousEntityError``.
    """

    KINDS = (
        "role",
        "activity",
        "scene",
        "kcp",
        "ppi",
        "metric",
        "l6",
        "bi",
        "business_rule",
        "flow_node",
        "flow_edge",
    )

    def __init__(self) -> None:
        self._index: dict[str, dict[str, set[str]]] = {k: {} for k in self.KINDS}
        self._known: dict[str, set[str]] = {k: set() for k in self.KINDS}

    def register(
        self,
        kind: str,
        entity_id: str,
        code: str | None = None,
        name: str | None = None,
        aliases: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        if kind not in self._index:
            raise EntityRegistryError(f"unknown entity kind: {kind}")
        if not entity_id:
            raise EntityRegistryError("entity_id must be non-empty")
        self._known[kind].add(entity_id)
        idx = self._index[kind]
        for token in (entity_id, code, name, *(aliases or ())):
            if token is None:
                continue
            s = str(token).strip()
            if not s:
                continue
            idx.setdefault(s, set()).add(entity_id)

    def candidates(self, kind: str, token: str) -> list[str]:
        return sorted(self._index.get(kind, {}).get(str(token).strip(), set()))

    def resolve(self, kind: str, token: str) -> str | None:
        found = self.candidates(kind, token)
        if not found:
            return None
        if len(found) > 1:
            raise AmbiguousEntityError(f"ambiguous {kind} token {token!r}: {found}")
        return found[0]

    def require(self, kind: str, token: str) -> str:
        found = self.resolve(kind, token)
        if found is None:
            raise EntityResolutionError(f"cannot resolve {kind} token {token!r}")
        return found

    def aliases(self, kind: str, entity_id: str) -> list[str]:
        out = []
        for token, ids in self._index.get(kind, {}).items():
            if entity_id in ids:
                out.append(token)
        return sorted(out)

    def ids(self, kind: str) -> list[str]:
        return sorted(self._known.get(kind, set()))

    @classmethod
    def from_model(cls, model: FlowModel) -> "EntityRegistry":
        reg = cls()
        for r in model.roles:
            reg.register("role", r.id, r.code, r.name, r.aliases)
        for a in model.activities:
            reg.register("activity", a.id, a.code, a.name, a.aliases)
        for s in model.scenes:
            reg.register("scene", s.id, s.code, s.name, s.aliases)
        for k in model.kcps:
            reg.register("kcp", k.id, k.code, k.aliases)
        for p in model.ppis:
            reg.register("ppi", p.id, p.code, p.name, p.aliases)
        for m in model.metrics:
            reg.register("metric", m.id, m.code, m.name, m.aliases)
        for t in model.l6_tasks:
            reg.register("l6", t.id, t.code, t.task_name, t.aliases)
        for b in model.bi_items:
            reg.register("bi", b.id, str(b.seq) if b.seq else "", b.field_name, b.aliases)
        for r in model.business_rules:
            reg.register("business_rule", r.id, r.code, r.name, r.aliases)
        for n in model.flow_nodes:
            reg.register("flow_node", n.id, n.node_id, n.name, n.aliases)
        for e in model.flow_edges:
            reg.register("flow_edge", e.id, e.code, e.label, e.aliases)
        return reg
