# -*- coding: utf-8 -*-
"""FlowModel -> pelint-flow FlowSpec compiler (v0 spike).

The compiler is deliberately *model driven*: lanes, activity nodes, KCP flags,
external interface blocks, branch conditions, return edges and terminal nodes
all come from ``roles`` / ``activities`` / ``kcps`` / ``flow_nodes`` /
``flow_edges``.  Nothing in this module knows the number or names of the
activities of a particular process.

It targets the inherited ``pelint-flow`` engine (53 audit checks) *without
modifying that engine*.  Where the engine cannot represent a semantic
directly, the compiler either:

* uses the documented nearest representation and records the transform in
  the returned manifest (e.g. terminate/pause -> term pill; conditions ->
  hex nodes); or
* fails closed (unknown node types, unknown roles, invalid return edges).

``jump_mode="bijection_capped"`` and ``hex_target_policy="one_per_target"``
exist ONLY to produce a *diagnostic* projection for root-cause analysis:
pelint-flow requires a 1:1 activity-level jump bijection (SPEC §4) and
forbids two scenario hexes sharing a target (A31).  Such a projection drops
or simplifies real semantics and must never be presented as a faithful or
accepted compile.  The default ``faithful`` options keep every edge.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping


class FlowCompileError(Exception):
    """Base error for fail-closed compilation."""


class UnsupportedNodeTypeError(FlowCompileError):
    """A flow_nodes type has no explicit mapping to a pelint-flow shape."""


class ModelValidationError(FlowCompileError):
    """The model is internally inconsistent for compilation."""


# Explicit mapping: FlowModel node type -> (pelint-flow node type, semantic family).
# pelint-flow shapes are limited to {act, term, hex, evt, and, to, from, ext, doc}.
NODE_TYPE_MAP: dict[str, tuple[str, str]] = {
    "start": ("term", "start"),
    "end": ("term", "end"),
    "terminate": ("term", "end"),      # engine has no separate terminate glyph
    "pause": ("term", "end"),          # nor a pause glyph; label keeps semantics
    "suspend": ("term", "end"),
    "term": ("term", "term"),
    "activity": ("act", "activity"),
    "act": ("act", "activity"),
    "external_process": ("ext", "external"),
    "ext": ("ext", "external"),
    "and": ("and", "gate"),
    "or": ("and", "gate"),
    "gate": ("and", "gate"),
    "gateway": ("and", "gate"),
    "merge": ("and", "gate"),
}

# pelint-flow A13 / SPEC §4: colloquial backtracking words are banned in labels.
# The compiler rewrites only these known phrases (recorded in the manifest);
# any remaining forbidden word fails closed instead of being silently changed.
CHART_TERM_REWRITES: tuple[tuple[str, str], ...] = (
    ("返回节点", "重提节点"),
    ("退回至", "补正后重新提交至"),
    ("退回核实更正", "核实更正后重新提交"),
    ("退回补正", "补正后重新提交"),
    ("退回", "补正后重新提交"),
)
ENGINE_FORBIDDEN_TERMS = ("退回", "返回", "退回至", "回到")

# Term pill capacity in pelint-flow (A10): w=124, pad=18, font 20 bold, h=56.
# Rough upper bound used only for a warning, never to silently shorten a label.
_TERM_SOFT_LIMIT = 12


def _is_mapping(obj: Any) -> bool:
    return isinstance(obj, Mapping)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _norm_model(model: Any) -> dict[str, Any]:
    """Return a raw-dict view of either a raw flow2 dict or a normalized FlowModel.

    A raw flow2 model mapping is used as-is (no historical research asset path is required).  Normalized
    ``flow_expert_core.FlowModel`` objects are converted from ``to_dict()``:
    role/activity refs are resolved back to names/codes for spec generation.
    """
    if isinstance(model, Mapping):
        return dict(model)
    to_dict = getattr(model, "to_dict", None)
    if callable(to_dict):
        d = to_dict()
        # Normalized FlowModel: flow_nodes use node_id/kind, flow_edges use
        # source_node_id/target_node_id.
        if d.get("flow_nodes") and "node_id" in (d["flow_nodes"][0] or {}):
            return _from_normalized_dict(d)
        return dict(d)
    # Attribute-style object.
    d = {}
    for k in ("roles", "activities", "scenes", "kcps", "flow_nodes", "flow_edges",
              "process", "process_name", "name", "l4"):
        if hasattr(model, k):
            d[k] = getattr(model, k)
    if d.get("flow_nodes") and hasattr(d["flow_nodes"][0], "node_id"):
        return _from_normalized_dict(d)
    return d


def _from_normalized_dict(d: dict[str, Any]) -> dict[str, Any]:
    roles_by_id = {r.get("id"): r for r in d.get("roles") or []}
    acts_by_id = {a.get("id"): a for a in d.get("activities") or []}
    roles = [dict(r) for r in d.get("roles") or []]
    activities = []
    for a in d.get("activities") or []:
        aa = dict(a)
        rrefs = aa.get("role_refs") or []
        aa["responsible_role"] = aa.get("role_text") or (
            (roles_by_id.get(rrefs[0]) or {}).get("name") if rrefs else "")
        activities.append(aa)
    kcps = []
    kcp_by_activity: dict[str, list[str]] = {}
    for k in d.get("kcps") or []:
        kk = dict(k)
        aref = kk.get("activity_ref")
        act = acts_by_id.get(aref) or {}
        kk["activity_code"] = act.get("code", kk.get("activity_code", ""))
        kk["activity_name"] = kk.get("activity_name") or act.get("name", "")
        owner = kk.get("owner_role_text") or (
            (roles_by_id.get(kk.get("owner_role_ref")) or {}).get("name", ""))
        kk["owner_role"] = owner
        kcp_by_activity.setdefault(kk["activity_code"], []).append(kk.get("code") or kk.get("id"))
        kcps.append(kk)
    for a in activities:
        a["kcp_ids"] = kcp_by_activity.get(a.get("code"), [])
    flow_nodes = []
    node_ids: dict[str, str] = {}
    for n in d.get("flow_nodes") or []:
        raw_id = n.get("node_id") or n.get("id")
        node_ids[n.get("id", raw_id)] = raw_id
        nn = {
            "id": raw_id,
            "type": n.get("kind") or n.get("type"),
            "name": n.get("name", ""),
            "role": n.get("role_text") or "",
            "direction": n.get("direction") or n.get("extras", {}).get("direction"),
        }
        if n.get("kcp_flag") or n.get("kcp_ref"):
            nn["kcp"] = n.get("kcp_ref") or True
        if n.get("direction"):
            nn["direction"] = n["direction"]
        flow_nodes.append(nn)
    flow_edges = []
    for e in d.get("flow_edges") or []:
        flow_edges.append({
            "id": e.get("code") or e.get("id"),
            "from": e.get("source_node_id") or e.get("from"),
            "to": e.get("target_node_id") or e.get("to"),
            "kind": e.get("kind"),
            "condition": e.get("condition", ""),
            "label": e.get("label", ""),
        })
    proc = d.get("process") or {}
    name = proc.get("name") or proc.get("l4_name") or d.get("process_name") or d.get("name") or ""
    return {
        "process_name": name,
        "roles": roles,
        "activities": activities,
        "scenarios": d.get("scenes") or d.get("scenarios") or [],
        "kcps": kcps,
        "flow_nodes": flow_nodes,
        "flow_edges": flow_edges,
    }


def _safe_id(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "_", str(text))


def _ordered(items: list[Any], key: str = "seq") -> list[Any]:
    indexed = list(enumerate(items))
    if items and all(_get(it, key) is not None for _, it in indexed):
        indexed.sort(key=lambda p: (_get(p[1], key), p[0]))
    return [it for _, it in indexed]


@dataclass
class FlowSemantics:
    """Resolved semantic view of a FlowModel used by the spec compiler."""
    name: str = ""
    lanes: list[str] = field(default_factory=list)
    activities: list[dict[str, Any]] = field(default_factory=list)
    kcp_codes: dict[str, list[str]] = field(default_factory=dict)
    nodes: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    scenarios: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_model(cls, model: Any) -> "FlowSemantics":
        m = _norm_model(model)
        roles = _ordered([dict(r) for r in (m.get("roles") or [])], "seq")
        lanes: list[str] = []
        for r in roles:
            nm = str(r.get("name") or "").strip()
            if nm and nm not in lanes:
                lanes.append(nm)
        def _activity_role(a: Mapping[str, Any]) -> str:
            raw = str(a.get("responsible_role") or a.get("role_text") or "").strip()
            if raw in lanes:
                return raw
            for part in re.split(r"[；;、,，]", raw):
                if part.strip() in lanes:
                    return part.strip()
            return raw
        activities = _ordered([dict(a) for a in (m.get("activities") or [])], "seq")
        act_code_by_id = {str(a.get("id")): str(a.get("code") or "").strip()
                          for a in activities if a.get("id") and a.get("code")}
        kcp_codes: dict[str, list[str]] = {}
        for k in m.get("kcps") or []:
            code = str(_get(k, "activity_code") or "").strip()
            if not code:
                ref = str(_get(k, "activity_ref") or "").strip()
                code = act_code_by_id.get(ref, ref)
            kid = str(_get(k, "code") or _get(k, "id") or "").strip()
            if code:
                kcp_codes.setdefault(code, [])
                if kid and kid not in kcp_codes[code]:
                    kcp_codes[code].append(kid)
        for a in activities:
            code = str(a.get("code") or "").strip()
            for kid in a.get("kcp_ids") or []:
                if kid and kid not in kcp_codes.setdefault(code, []):
                    kcp_codes[code].append(str(kid))
        nodes = [dict(n) for n in (m.get("flow_nodes") or [])]
        # Activities are canonical: make sure each has a flow node.
        known_ids = {str(n.get("id")) for n in nodes}
        for a in activities:
            code = str(a.get("code") or "")
            if code and code not in known_ids:
                nodes.append({
                    "id": code, "type": "activity", "name": a.get("name", ""),
                    "role": _activity_role(a),
                    "kcp": kcp_codes.get(code, []) or None,
                })
                known_ids.add(code)
        # Enrich activity nodes from the canonical activities / kcps.
        act_by_code = {str(a.get("code")): a for a in activities}
        for n in nodes:
            nid = str(n.get("id"))
            if nid in act_by_code:
                a = act_by_code[nid]
                n["type"] = n.get("type") or "activity"
                n["name"] = a.get("name") or n.get("name") or ""
                n["role"] = n.get("role") or n.get("role_text") or _activity_role(a)
                if kcp_codes.get(nid):
                    n["kcp"] = kcp_codes[nid]
            nm = str(n.get("role") or "").strip()
            if nm and nm not in lanes:
                # A role used by a flow node but absent from roles[] is a model error.
                raise ModelValidationError(
                    "role %r used by flow node %s is not in roles[]" % (nm, n.get("id")))
        edges = []
        for raw_e in (m.get("flow_edges") or []):
            e = dict(raw_e)
            if not e.get("from"):
                e["from"] = e.get("source_node_id") or e.get("source")
            if not e.get("to"):
                e["to"] = e.get("target_node_id") or e.get("target")
            edges.append(e)
        # A self-loop whose text declares termination is a terminal branch,
        # not a jump-back (pelint-flow rejects self jumps).
        normalized_edges = []
        for idx, e in enumerate(edges):
            if str(e.get("from")) == str(e.get("to")):
                cond = str(e.get("condition") or e.get("label") or "")
                mm = re.search(r"时(.{1,10}?)(?:并)?终止", cond)
                phrase = mm.group(1) if mm else "规则不通过"
                tid = f"TERM_{e.get('from')}_{idx}"
                nodes.append({"id": tid, "type": "terminate", "name": f"终止（{phrase[:8]}）", "role": ""})
                ne = dict(e)
                ne["to"] = tid
                ne["kind"] = "terminate"
                normalized_edges.append(ne)
            else:
                normalized_edges.append(e)
        edges = normalized_edges
        # A user-confirmed activity graph may omit explicit start/end nodes.
        # Add standard boundary events without changing any activity/edge.
        has_start = any(str(n.get("type") or "") in ("start",) for n in nodes)
        has_end = any(str(n.get("type") or "") in ("end", "term") for n in nodes)
        if nodes and not has_start:
            act_ids = {str(n.get("id")) for n in nodes if str(n.get("type") or "") in ("activity", "act")}
            incoming = {str(e.get("to")) for e in edges}
            sources = [nid for nid in sorted(act_ids) if nid not in incoming]
            if sources:
                nodes.insert(0, {"id": "__START__", "type": "start", "name": "开始"})
                for i, target in enumerate(sources, start=1):
                    edges.insert(i - 1, {"id": f"__START_EDGE_{i}__", "from": "__START__", "to": target,
                                         "kind": "start", "condition": "", "label": ""})
        if nodes and not has_end:
            act_ids = {str(n.get("id")) for n in nodes if str(n.get("type") or "") in ("activity", "act")}
            outgoing = {str(e.get("from")) for e in edges}
            sinks = [nid for nid in sorted(act_ids) if nid not in outgoing]
            if sinks:
                nodes.append({"id": "END", "type": "end", "name": "结束（流程）"})
                for sink in sinks:
                    edges.append({"id": f"__END_EDGE_{sink}__", "from": sink, "to": "END",
                                  "kind": "end", "condition": "", "label": ""})
        has_external = any(str(n.get("type") or "") in ("external_process", "ext") for n in nodes)
        if nodes and not has_external:
            end_sinks = sorted({str(e.get("from")) for e in edges
                                if str(e.get("to")) in {str(n.get("id")) for n in nodes if str(n.get("type")) == "end"}})
            if len(end_sinks) == 1:
                sink = end_sinks[0]
                a = next((x for x in activities if str(x.get("code")) == sink), {})
                outs = a.get("outputs") or []
                name = str(outs[0]).strip() if isinstance(outs, (list, tuple)) and outs else ""
                if not name:
                    name = str(a.get("name") or sink) + "输出"
                completion = str(a.get("completion_criteria") or a.get("completion_standard") or a.get("description") or "")
                cond = re.split(r"[，,。；;\n]", completion)[0].strip() or (str(a.get("name") or sink) + "完成后")
                ext_id = f"DOWN_{sink}"
                nodes.append({"id": ext_id, "type": "external_process", "direction": "downstream",
                              "name": name[:24], "role": ""})
                edges.append({"id": f"__DOWN_EDGE_{sink}__", "from": sink, "to": ext_id,
                              "kind": "external_out", "condition": cond, "label": cond})
        name = str(m.get("process_name") or "").strip()
        if not name:
            l4 = m.get("l4")
            if isinstance(l4, Mapping):
                name = str(l4.get("name") or "").strip()
        if not name:
            name = str(m.get("name") or "流程").strip()
        return cls(
            name=name,
            lanes=lanes,
            activities=activities,
            kcp_codes=kcp_codes,
            nodes=nodes,
            edges=edges,
            scenarios=[dict(s) for s in (m.get("scenarios") or m.get("scenes") or [])],
        )


@dataclass
class CompileResult:
    spec: dict[str, Any]
    manifest: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"spec": self.spec, "manifest": self.manifest}


class FlowSpecCompiler:
    """Compile a FlowModel into a pelint-flow spec plus a provenance manifest."""

    def __init__(
        self,
        *,
        wording_mode: str = "chart_terms",
        condition_mode: str = "hex_all",
        hex_label_mode: str = "condition",
        jump_mode: str = "faithful",
        hex_target_policy: str = "allow_shared",
        activity_label_policy: str = "with_code",
        min_layer_hints: dict[str, int] | None = None,
    ) -> None:
        if wording_mode not in ("chart_terms", "preserve"):
            raise ValueError("wording_mode must be chart_terms|preserve")
        if condition_mode not in ("hex_all", "branch_only", "direct_all"):
            raise ValueError("condition_mode must be hex_all|branch_only|direct_all")
        if hex_label_mode not in ("condition", "label", "auto"):
            raise ValueError("hex_label_mode must be condition|label|auto")
        if jump_mode not in ("faithful", "bijection_capped"):
            raise ValueError("jump_mode must be faithful|bijection_capped")
        if hex_target_policy not in ("allow_shared", "one_per_target"):
            raise ValueError("hex_target_policy must be allow_shared|one_per_target")
        if activity_label_policy not in ("with_code", "name_only"):
            raise ValueError("activity_label_policy must be with_code|name_only")
        hints: dict[str, int] = {}
        for nid, layer in dict(min_layer_hints or {}).items():
            if isinstance(layer, bool) or not isinstance(layer, int) or layer < 0:
                raise ValueError("min_layer hint for %r must be a non-negative integer" % (nid,))
            hints[str(nid)] = layer
        self.wording_mode = wording_mode
        self.condition_mode = condition_mode
        self.hex_label_mode = hex_label_mode
        self.jump_mode = jump_mode
        self.hex_target_policy = hex_target_policy
        self.activity_label_policy = activity_label_policy
        self.min_layer_hints = hints

    # ---------------------------------------------------------------- wording
    def _render_wording(self, text: str, rewrites: list[dict[str, str]]) -> str:
        t = str(text or "").strip()
        if self.wording_mode == "preserve":
            return t
        out = t
        for bad, good in CHART_TERM_REWRITES:
            if bad in out:
                before = out
                out = out.replace(bad, good)
                rewrites.append({"original": before, "rendered": out, "rule": "%s->%s" % (bad, good)})
        # Guard against rewrite cycles (e.g. 返回<->回到) producing a forbidden word.
        bad_left = [w for w in ENGINE_FORBIDDEN_TERMS if w in out]
        if bad_left:
            raise FlowCompileError(
                "label %r still contains chart-forbidden wording %s after chart-term rewrites; "
                "provide an explicit chart label instead" % (t, bad_left))
        return out

    @staticmethod
    def _fits_hex(text: str) -> bool:
        """Conservative estimate of pelint-flow hex text capacity (4 lines x ~9 CJK)."""
        width, lines, cur = 0.0, 1, 0.0
        for ch in text:
            if ch == "\n":
                lines += 1
                cur = 0.0
                continue
            w = 13.0 if ord(ch) > 127 else 7.2
            if cur + w > 120.0 and cur > 0:
                lines += 1
                cur = w
            else:
                cur += w
        return lines * 17 <= 75

    def _shorten_hex(self, text: str) -> str:
        candidates = [str(text or "").strip()]
        no_note = re.sub(r"[（(][^）)]*[）)]", "", candidates[0]).strip()
        candidates.append(no_note)
        if "：" in no_note:
            candidates.append(no_note.split("：", 1)[1].strip())
        if ":" in no_note:
            candidates.append(no_note.split(":", 1)[1].strip())
        for cand in list(candidates):
            if cand and self._fits_hex(cand):
                return cand
        for cand in candidates:
            parts = re.split(r"([，,；;。])", cand)
            acc = ""
            for part in parts:
                if not part:
                    continue
                trial = (acc + part).strip()
                if self._fits_hex(trial):
                    acc = trial
                elif acc:
                    break
            if acc:
                return acc
        return (candidates[-1] or candidates[0])[:18]

    def _hex_text(self, edge: dict[str, Any], rewrites: list[dict[str, str]], warnings: list[str]) -> str:
        rw_cond: list[dict[str, str]] = []
        rw_lab: list[dict[str, str]] = []
        cond = self._render_wording(edge.get("condition") or edge.get("label") or "", rw_cond)
        lab = self._render_wording(edge.get("label") or edge.get("condition") or "", rw_lab)
        if self.hex_label_mode == "label":
            if lab:
                rewrites.extend(rw_lab)
                return lab
            rewrites.extend(rw_cond)
            return cond
        if self.hex_label_mode == "auto":
            if cond and self._fits_hex(cond):
                rewrites.extend(rw_cond)
                return cond
            if lab and self._fits_hex(lab):
                rewrites.extend(rw_lab)
                warnings.append(
                    "edge %s: condition too long for hex; rendered short label %r (condition kept in manifest)"
                    % (edge.get("id"), lab))
                return lab
            warnings.append(
                "edge %s: neither condition nor label fits hex capacity; rendered shortened hex label"
                % edge.get("id"))
            rewrites.extend(rw_cond or rw_lab)
            return self._shorten_hex(cond or lab)
        if not cond:
            cond = lab
            rewrites.extend(rw_lab)
        else:
            rewrites.extend(rw_cond)
        if cond and not self._fits_hex(cond):
            short = self._shorten_hex(cond)
            warnings.append(
                "edge %s: condition exceeds hex capacity; rendered shortened hex label %r"
                % (edge.get("id"), short))
            return short
        return cond

    # ---------------------------------------------------------------- compile
    def compile(self, model: Any) -> CompileResult:
        sem = FlowSemantics.from_model(model)
        warnings: list[str] = []
        rewrites: list[dict[str, str]] = []
        lanes = list(sem.lanes)
        if not lanes:
            raise ModelValidationError("no roles/lanes in model")
        node_by_id = {str(n.get("id")): n for n in sem.nodes}
        if len(node_by_id) != len(sem.nodes):
            raise ModelValidationError("duplicate flow_nodes id")
        for e in sem.edges:
            for end in ("from", "to"):
                if str(e.get(end)) not in node_by_id:
                    raise ModelValidationError("flow_edge %s references unknown node %r" % (e.get("id"), e.get(end)))

        # --- lane resolution for non-activity nodes (start/end/gates) ---
        lane_of: dict[str, str] = {}
        for nid, n in node_by_id.items():
            mapped = NODE_TYPE_MAP.get(str(n.get("type")))
            if mapped is None:
                raise UnsupportedNodeTypeError("unsupported flow node type %r (node %s)" % (n.get("type"), nid))
            if mapped[0] == "act" or mapped[0] == "ext":
                lane_of[nid] = str(n.get("role") or "")
        _resolve = lambda nid: lane_of.get(nid) or (lanes[0] if lanes else "")
        changed = True
        while changed:
            changed = False
            for nid, n in node_by_id.items():
                if lane_of.get(nid):
                    continue
                family = NODE_TYPE_MAP[str(n.get("type"))][1]
                if family == "start":
                    cand = [_resolve(str(e["to"])) for e in sem.edges if str(e.get("from")) == nid]
                else:
                    cand = [_resolve(str(e["from"])) for e in sem.edges if str(e.get("to")) == nid]
                if cand and cand[0]:
                    lane_of[nid] = cand[0]
                    changed = True
        for nid in node_by_id:
            if node_by_id[nid].get("type") != "external_process" and not lane_of.get(nid):
                lane_of[nid] = lanes[0]

        # --- spec nodes ---
        spec_nodes: list[dict[str, Any]] = []
        spec_node_ids: set[str] = set()
        raw_to_spec: dict[str, str] = {}
        node_manifest: list[dict[str, Any]] = []
        has_start = False
        for n in sem.nodes:
            raw_id = str(n.get("id"))
            ntype = str(n.get("type"))
            eng_type, family = NODE_TYPE_MAP[ntype]
            rewrites_local: list[dict[str, str]] = []
            if eng_type == "act":
                code = raw_id
                rendered_name = self._render_wording(n.get("name", ""), rewrites)
                label = (rendered_name if self.activity_label_policy == "name_only"
                         else "%s %s" % (code, rendered_name))
                spec_id = raw_id
                node = {"id": spec_id, "type": "act", "lane": lane_of[raw_id], "label": label}
                kcp_refs = n.get("kcp")
                if kcp_refs:
                    node["kcp"] = True
            elif eng_type == "ext":
                direction = str(n.get("direction") or "").lower()
                if direction not in ("upstream", "downstream"):
                    raise ModelValidationError(
                        "external_process node %s needs direction upstream|downstream" % raw_id)
                spec_id = raw_id
                label = self._render_wording(n.get("name", ""), rewrites_local)
                node = {"id": spec_id, "type": "ext", "label": label,
                        "band": "up" if direction == "upstream" else "down"}
            elif family == "start":
                if has_start:
                    raise FlowCompileError("multiple start nodes are not supported by pelint-flow (fixed id 'S')")
                has_start = True
                spec_id = "S"
                node = {"id": "S", "type": "term", "lane": lane_of[raw_id], "label": "开始"}
            else:  # end / terminate / pause / term
                spec_id = raw_id
                if spec_id in ("S",):
                    raise FlowCompileError("end/terminate node id collides with start id S")
                original = str(n.get("name", "")).strip()
                label = self._render_wording(original, rewrites_local)
                if family == "end" and ntype == "end":
                    # pelint-flow A51 links a downstream hex to a term label
                    # "结束（scene）"; normalize the common "流程结束（scene）" form.
                    m = re.match(r"^(?:流程)?结束[（(](.+)[）)]$", label)
                    inner = (m.group(1).strip() if m else label.strip())
                    if inner in ("结束", "流程", "流程结束", "结束节点", "流程结束节点"):
                        # A generic terminal has no scene qualifier.  Wrapping it
                        # as 结束（结束） is redundant and hurts diagram readability.
                        label = "结束"
                    elif m:
                        label = "结束（%s）" % inner
                    elif not label.startswith("开始"):
                        label = "结束（%s）" % (label or spec_id)
                node = {"id": spec_id, "type": "term", "lane": lane_of[raw_id], "label": label}
            if spec_id in spec_node_ids:
                raise FlowCompileError("spec node id collision: %s" % spec_id)
            spec_node_ids.add(spec_id)
            raw_to_spec[raw_id] = spec_id
            spec_nodes.append(node)
            entry = {
                "source_id": raw_id, "spec_id": spec_id, "source_type": ntype,
                "engine_type": eng_type, "semantic_family": family,
                "lane": node.get("lane", ""), "kcp": bool(node.get("kcp")),
                "label": node.get("label", ""), "transform": "1:1 identity" if eng_type in ("act", "ext") else
                ("start id/label normalized to engine contract" if family == "start" else
                 ("terminate/pause collapsed to term pill (no distinct engine glyph)" if family == "end" and ntype not in ("end", "term")
                 else ("end label normalized to 结束（scene）" if ntype == "end" else "1:1"))),
            }
            if eng_type == "act" and node.get("kcp"):
                entry["kcp_refs"] = list(n.get("kcp") or []) if isinstance(n.get("kcp"), (list, tuple)) else []
            if ntype in ("terminate", "pause", "suspend"):
                entry["semantic_subtype"] = (
                    "pause" if (ntype == "pause" or str(n.get("name", "")).startswith("暂停")) else "terminate")
            if rewrites_local:
                entry["wording_rewrites"] = list(rewrites_local)
                rewrites.extend(rewrites_local)
            if eng_type == "term" and len(str(node.get("label", ""))) > _TERM_SOFT_LIMIT:
                warnings.append(
                    "node %s: term label length %d exceeds approximate pill capacity; A10 may flag overflow"
                    % (raw_id, len(str(node.get("label", "")))))
            node_manifest.append(entry)

        # --- edge compilation ---
        outdeg: dict[str, int] = {}
        for e in sem.edges:
            outdeg[str(e.get("from"))] = outdeg.get(str(e.get("from")), 0) + 1
        spec_edges: list[dict[str, Any]] = []
        edge_manifest: list[dict[str, Any]] = []
        generated_nodes: list[dict[str, Any]] = []
        hex_target_used: dict[str, str] = {}
        used_jump_out: dict[str, str] = {}
        used_jump_in: dict[str, str] = {}
        def add_evt(edge_id: str, lane: str, label: str) -> str:
            eid = "EVT_%s" % _safe_id(edge_id)
            base, i = eid, 1
            while eid in spec_node_ids:
                i += 1
                eid = "%s_%d" % (base, i)
            spec_node_ids.add(eid)
            spec_nodes.append({"id": eid, "type": "evt", "lane": lane, "label": label})
            generated_nodes.append({"spec_id": eid, "engine_type": "evt", "role": "condition-event",
                                    "source_edge": edge_id, "label": label})
            return eid

        def add_hex(edge_id: str, prefix: str, lane: str, label: str, iface: str) -> str:
            hid = "%s_%s" % (prefix, _safe_id(edge_id))
            base, i = hid, 1
            while hid in spec_node_ids:
                i += 1
                hid = "%s_%d" % (base, i)
            spec_node_ids.add(hid)
            spec_nodes.append({"id": hid, "type": "hex", "lane": lane, "label": label, "iface": iface})
            generated_nodes.append({"spec_id": hid, "engine_type": "hex", "role": "interface-scene-hex",
                                    "source_edge": edge_id, "label": label, "iface": iface})
            return hid

        # The engine's downstream contract (A51/stage_down_bands) keys the
        # downstream trigger hex to the text inside a normal end term's
        # parentheses "结束（scene）".  Use that scene as the hex label and
        # carry the edge's own trigger condition on the ext block's 2nd line.
        end_scenes = []
        for sn in spec_nodes:
            if sn.get("type") == "term":
                term_label = str(sn.get("label", ""))
                mm = re.match(r"^结束[（(](.+)[）)]$", term_label)
                if mm:
                    end_scenes.append(mm.group(1))
                elif term_label == "结束":
                    # A generic terminal is rendered as a bare "结束"; its
                    # implicit scene shares that name. Keep it eligible as the
                    # A51 left-alignment anchor for a downstream interface.
                    end_scenes.append("结束")
        downstream_scene = end_scenes[0] if len(end_scenes) == 1 else (end_scenes[0] if end_scenes else None)

        for e in sem.edges:
            raw_id = str(e.get("id") or "E%02d" % (len(edge_manifest) + 1))
            f_raw, t_raw = str(e.get("from")), str(e.get("to"))
            f_id, t_id = raw_to_spec[f_raw], raw_to_spec[t_raw]
            kind = str(e.get("kind") or "").lower()
            condition = str(e.get("condition") or "").strip()
            label_src = str(e.get("label") or "").strip()
            f_node = node_by_id[f_raw]
            t_node = node_by_id[t_raw]
            f_family = NODE_TYPE_MAP[str(f_node.get("type"))][1]
            t_family = NODE_TYPE_MAP[str(t_node.get("type"))][1]
            rec: dict[str, Any] = {
                "source_edge_id": raw_id, "from": f_raw, "to": t_raw, "kind": kind,
                "condition": condition, "label": label_src,
                "status": "mapped", "engine_edges": [], "path": [f_id],
            }

            # ---- return edges ------------------------------------------------
            if kind == "return":
                if f_family != "activity" or t_family != "activity":
                    rec["status"] = "unsupported"
                    rec["unsupported_reason"] = (
                        "pelint-flow jump-out/jump-in requires activity->activity; got %s->%s"
                        % (f_node.get("type"), t_node.get("type")))
                    edge_manifest.append(rec)
                    continue
                if self.jump_mode == "bijection_capped":
                    if f_raw in used_jump_out or t_raw in used_jump_in:
                        rec["status"] = "unsupported"
                        rec["unsupported_reason"] = (
                            "DIAGNOSTIC ONLY: omitted by bijection_capped; pelint-flow SPEC §4 allows "
                            "at most one jump-out per source activity and one jump-in per target activity "
                            "(conflict: source %s used by %s, target %s used by %s)"
                            % (f_raw, used_jump_out.get(f_raw), t_raw, used_jump_in.get(t_raw)))
                        edge_manifest.append(rec)
                        continue
                    used_jump_out[f_raw] = raw_id
                    used_jump_in[t_raw] = raw_id
                txt = self._hex_text(e, rewrites, warnings)
                if not txt:
                    txt = "回退至%s" % t_id
                evt_id = add_evt(raw_id, lane_of[f_raw], txt)
                spec_edges.append({"f": f_id, "t": evt_id})
                spec_edges.append({"f": evt_id, "t": t_id, "loop": True, "from_act": f_id, "label": txt})
                hex_id = "HX_%s_%s" % (evt_id, t_id)
                rec.update({
                    "engine_edges": [
                        {"f": f_id, "t": evt_id, "kind": "evt-branch"},
                        {"f": evt_id, "t": t_id, "loop": True, "from_act": f_id, "label": txt},
                    ],
                    "path": [f_id, hex_id, "TO_%s" % t_id],
                    "mapping": "condition hex -> jump-out TO circle -> target FROM marker",
                    "rendered_hex_text": txt,
                })
                edge_manifest.append(rec)
                continue

            # ---- external interfaces ---------------------------------------
            if kind in ("external_in", "external_out"):
                if kind == "external_in":
                    if t_family != "activity" and t_family != "gate":
                        rec["status"] = "unsupported"
                        rec["unsupported_reason"] = "external_in target must be activity/gate"
                        edge_manifest.append(rec)
                        continue
                    txt = self._hex_text(e, rewrites, warnings) or label_src or str(t_node.get("name", ""))
                    hex_id = add_hex(raw_id, "HXUP", lane_of[t_raw], txt, "up")
                    if self.hex_target_policy == "one_per_target":
                        hex_target_used.setdefault(t_raw, raw_id)
                    spec_edges.append({"f": f_id, "t": hex_id, "kind": "ext", "label": label_src or condition})
                    spec_edges.append({"f": hex_id, "t": t_id})
                    rec.update({
                        "engine_edges": [
                            {"f": f_id, "t": hex_id, "kind": "ext", "label": label_src or condition},
                            {"f": hex_id, "t": t_id},
                        ],
                        "path": [f_id, hex_id, t_id],
                        "mapping": "ext(up) -> hex(iface=up) -> target",
                        "rendered_hex_text": txt,
                    })
                    edge_manifest.append(rec)
                    continue
                # external_out
                txt = self._hex_text(e, rewrites, warnings) or label_src or condition
                hex_label = downstream_scene or txt
                hex_id = add_hex(raw_id, "HXDN", lane_of[f_raw], hex_label, "down")
                spec_edges.append({"f": f_id, "t": hex_id})
                spec_edges.append({"f": hex_id, "t": t_id, "kind": "ext", "label": condition or label_src or txt})
                rec.update({
                    "engine_edges": [
                        {"f": f_id, "t": hex_id},
                        {"f": hex_id, "t": t_id, "kind": "ext", "label": condition or label_src or txt},
                    ],
                    "path": [f_id, hex_id, t_id],
                    "mapping": "source -> hex(iface=down) -> ext(down)",
                    "rendered_hex_text": hex_label,
                    "ext_block_condition": condition or label_src or txt,
                })
                if downstream_scene and hex_label != txt:
                    rec["mapping_note"] = (
                        "pelint-flow A51/stage_down_bands keys the downstream hex to the single normal end "
                        "term's parentheses scene; hex label uses that scene and the trigger condition is "
                        "carried on the ext block's second line")
                edge_manifest.append(rec)
                continue

            # ---- normal edges (start / sequence / terminate / end) ---------
            if f_family == "external":
                rec["status"] = "unsupported"
                rec["unsupported_reason"] = "edge out of external_process must be kind external_in"
                edge_manifest.append(rec)
                continue
            if t_family == "external":
                rec["status"] = "unsupported"
                rec["unsupported_reason"] = "edge into external_process must be kind external_out"
                edge_manifest.append(rec)
                continue
            has_text = bool(condition or label_src)
            wants_hex = False
            target_is_terminal = t_family == "end" or str(t_node.get("type")) in ("terminate", "pause", "end", "term")
            if f_family == "start" or target_is_terminal:
                # pelint-flow's canonical shape: start -> first activity and
                # activity -> end/terminate/term are direct edges; edge text is
                # forbidden (A15).  The condition is retained in the manifest
                # (and, for terminal nodes, in the terminal's own label).
                wants_hex = False
            elif has_text and self.condition_mode == "hex_all":
                wants_hex = True
            elif has_text and self.condition_mode == "branch_only":
                wants_hex = outdeg.get(f_raw, 0) > 1 or kind in ("start", "terminate") or f_family == "start"
            if wants_hex and self.hex_target_policy == "one_per_target":
                if t_raw in hex_target_used:
                    wants_hex = False
                    warnings.append(
                        "edge %s: hex downgraded to direct because target %s already has a scenario hex from %s "
                        "(engine A31 forbids shared hex targets); condition kept in manifest only"
                        % (raw_id, t_raw, hex_target_used[t_raw]))
                else:
                    hex_target_used[t_raw] = raw_id
            if wants_hex:
                txt = self._hex_text(e, rewrites, warnings)
                evt_id = add_evt(raw_id, lane_of[f_raw], txt)
                spec_edges.append({"f": f_id, "t": evt_id})
                spec_edges.append({"f": evt_id, "t": t_id, "label": txt})
                hex_id = "HX_%s_%s" % (evt_id, t_id)
                rec.update({
                    "engine_edges": [
                        {"f": f_id, "t": evt_id, "kind": "evt-branch"},
                        {"f": evt_id, "t": t_id, "label": txt},
                    ],
                    "path": [f_id, hex_id, t_id],
                    "mapping": "condition -> hex node -> target",
                    "rendered_hex_text": txt,
                })
            else:
                spec_edges.append({"f": f_id, "t": t_id})
                rec.update({
                    "engine_edges": [{"f": f_id, "t": t_id}],
                    "path": [f_id, t_id],
                    "mapping": "direct edge",
                    "rendered_condition": None,
                })
                if has_text:
                    rec["condition_render_note"] = (
                        "not a branching condition shown on the chart; pelint-flow A15 forbids text on edges. "
                        "Original condition retained in this manifest.")
                else:
                    rec["condition_render_note"] = "edge has no condition/label"
            edge_manifest.append(rec)

        # --- shift slots for ext nodes (need final ext count) -------------------
        for idx, n in enumerate(spec_nodes):
            if n.get("type") == "ext":
                n["slot"] = len([x for x in spec_nodes[:idx]
                                 if x.get("type") == "ext" and x.get("band") == n.get("band")])

        # --- opt-in layout hints (only raise a node's layer; never shrink) -----
        applied_hints: list[dict[str, Any]] = []
        if self.min_layer_hints:
            by_id = {n.get("id"): n for n in spec_nodes}
            for nid, layer in self.min_layer_hints.items():
                node = by_id.get(nid)
                if node is None:
                    raise ValueError("min_layer hint references unknown spec node %r" % (nid,))
                node["min_layer"] = max(int(node.get("min_layer", 0) or 0), layer)
                applied_hints.append({"node": nid, "min_layer": node["min_layer"]})

        spec = {
            "l4": sem.name,
            "meta": {
                "l4": sem.name,
                "name": sem.name,
                "title": sem.name,
                "note": "Generated by FlowSpecCompiler v0 from FlowModel; %d activities, %d roles/scenes; "
                        "semantic transforms are recorded in the compile manifest." % (len(sem.activities), len(lanes)),
                "compiler": "flow_expert_core.flow_engine.FlowSpecCompiler/v0",
                "options": {
                    "wording_mode": self.wording_mode,
                    "condition_mode": self.condition_mode,
                    "hex_label_mode": self.hex_label_mode,
                    "jump_mode": self.jump_mode,
                    "hex_target_policy": self.hex_target_policy,
                    **({"activity_label_policy": self.activity_label_policy}
                       if self.activity_label_policy != "with_code" else {}),
                    **({"min_layer_hints": dict(self.min_layer_hints)}
                       if self.min_layer_hints else {}),
                },
            },
            "lanes": lanes,
            "nodes": spec_nodes,
            "edges": spec_edges,
            "groups": [],
        }
        mapped_edges = [x for x in edge_manifest if x["status"] == "mapped"]
        manifest = {
            "compiler": "flow_expert_core.flow_engine.FlowSpecCompiler/v0",
            "options": dict(spec["meta"]["options"]),
            "flow_name": sem.name,
            "source_counts": {
                "roles": len(sem.lanes), "scenarios": len(sem.scenarios),
                "activities": len(sem.activities), "kcps": sum(len(v) for v in sem.kcp_codes.values()),
                "flow_nodes": len(sem.nodes), "flow_edges": len(sem.edges),
            },
            "spec_counts": {
                "lanes": len(lanes), "nodes": len(spec_nodes), "edges": len(spec_edges),
                "evt_nodes": sum(1 for n in spec_nodes if n.get("type") == "evt"),
                "act_nodes": sum(1 for n in spec_nodes if n.get("type") == "act"),
                "kcp_acts": [n["id"] for n in spec_nodes if n.get("type") == "act" and n.get("kcp")],
            },
            "node_type_map": {k: {"engine_type": v[0], "semantic_family": v[1]} for k, v in NODE_TYPE_MAP.items()},
            "nodes": node_manifest,
            "generated_nodes": generated_nodes,
            "edges": edge_manifest,
            "mapped_edges": len(mapped_edges),
            "unsupported_edges": [x["source_edge_id"] for x in edge_manifest if x["status"] != "mapped"],
            "wording_rewrites": _uniq(rewrites),
            "warnings": warnings,
            "faithful": self.jump_mode == "faithful" and self.hex_target_policy == "allow_shared",
        }
        if applied_hints:
            manifest["layout_hints"] = applied_hints
        return CompileResult(spec=spec, manifest=manifest)


def _uniq(rewrites: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, str]] = []
    for r in rewrites:
        key = (r.get("original", ""), r.get("rendered", ""), r.get("rule", ""))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def compile_flow(model: Any, **options: Any) -> CompileResult:
    """Convenience: FlowSpecCompiler(**options).compile(model)."""
    return FlowSpecCompiler(**options).compile(model)
