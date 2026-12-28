# -*- coding: utf-8 -*-
"""Alternative equivalent-modelling compilers for FlowModel -> pelint-flow FlowSpec.

Research module.  It never modifies the inherited ``pelint-flow`` engine or
the original ``flow_expert_core.flow_engine`` compiler.  Instead it tries
several *explicit* semantic re-modellings of the same FlowModel and records a
complete node/edge provenance ledger so that nothing is silently deleted.

No process name, role name or activity code is hardcoded here: every
process-specific policy is derived from the input FlowModel or supplied via
compiler options (``short_term_labels``, ``rework_lanes``,
``correction_terminal_lanes``, ``gateway_ids``).

``rework_loop`` (scheme A)
    * START branching is routed through one explicit routing activity ``R0``
      (engine ``and`` gate cannot split: A45 requires in-degree >= 2, a hex
      has out-degree exactly 1);
    * every return *target* gets one explicit rework activity ``R_<n>``:
      all original return sources flow forward into it, and it carries the
      single engine ``loop`` jump back to the original target activity
      (``from_act=R_<n>``).  This turns a non-bijective return relation into
      the engine's activity-level bijection (DUP_JUMPIN/OUT) without dropping
      any return: all original return edges are listed in the manifest with
      their condition text and mapped path;
    * multi-target branch conditions use engine ``evt`` -> ``hex`` exactly
      once per target (A31); later branches to an already-targeted node are
      rendered direct and their condition stays in the manifest;
    * long terminal labels are shortened by a generic chart-wording policy;
      full names stay in the manifest / L5.  Unknown labels are not invented.

``exception_terminal`` (scheme B, semantic change - needs product sign-off)
    * same start routing and branch handling, but returns are NOT re-entering
      the flow: each return target gets an explicit terminal correction node
      and the original return source points to it.  Manifest marks every such
      edge ``semantic_change=True``.

``gateway_merge`` (scheme C)
    * scheme A plus explicit OR merge gateways (engine ``and`` nodes, gate
      forced to OR by engine when a hex feeds them) in front of targets that
      receive multiple forward entries or a merged upstream+start entry.  The
      gateway targets and names are derived from the FlowModel graph.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from flow_expert_core.flow_engine import FlowSemantics, FlowCompileError

SCHEMES = ("rework_loop", "exception_terminal", "gateway_merge")

# Explicit chart wording rewrites (A13 bans "退回/返回/退回至/回到" in labels).
CHART_TERM_REWRITES: tuple[tuple[str, str], ...] = (
    ("退回至", "补正后重新提交至"),
    ("退回核实更正", "核实更正后重新提交"),
    ("退回补正", "补正后重新提交"),
    ("退回", "补正后重新提交"),
)
# Concise chart-only wording for activity boxes (avoid text overflow A10).
ACTIVITY_CHART_REWRITES: tuple[tuple[str, str], ...] = (
    ("退回至", "更正至"),
    ("退回核实更正", "核实更正"),
    ("退回补正", "更正补正"),
    ("退回", "更正"),
)
FORBIDDEN = ("退回", "返回", "退回至", "回到")
# Generic naming vocabulary for shared-target OR merge gateways (no flow data).
GATEWAY_LABEL_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("支付", "PAY"), ("付款", "PAY"), ("报销", "CLAIM"), ("审批", "APPROVE"),
    ("审核", "REVIEW"), ("确认", "CONFIRM"), ("归档", "ARCHIVE"),
)


@dataclass
class AltCompileResult:
    spec: dict[str, Any]
    manifest: dict[str, Any]
    scheme: str = "rework_loop"

    def to_dict(self) -> dict[str, Any]:
        return {"scheme": self.scheme, "spec": self.spec, "manifest": self.manifest}


def _chart_text(text: str, rewrites: list[dict[str, str]]) -> str:
    out = str(text or "").strip()
    for bad, good in CHART_TERM_REWRITES:
        if bad in out:
            before = out
            out = out.replace(bad, good)
            rewrites.append({"original": before, "rendered": out, "rule": "%s->%s" % (bad, good)})
    left = [w for w in FORBIDDEN if w in out]
    if left:
        raise FlowCompileError("chart text %r still contains forbidden wording %s" % (text, left))
    return out


def _safe(text: str) -> str:
    return re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]", "_", str(text))


def _chart_activity_text(text: str, rewrites: list[dict[str, str]]) -> str:
    out = str(text or "").strip()
    for bad, good in ACTIVITY_CHART_REWRITES:
        if bad in out:
            before = out
            out = out.replace(bad, good)
            rewrites.append({"original": before, "rendered": out, "rule": "activity:%s->%s" % (bad, good)})
    left = [w for w in FORBIDDEN if w in out]
    if left:
        raise FlowCompileError("activity chart text %r still contains forbidden wording %s" % (text, left))
    return out


def _shorten_end_label(raw: str) -> str:
    """Generic chart shortening for end labels like ``流程结束（a、b并c完成）``."""
    m = re.match(r"^(?:流程)?结束[（(](.+)[）)]$", raw)
    if not m:
        return raw
    inner = m.group(1).strip()
    parts = [p.strip() for p in re.split(r"[、，,；;]|并", inner) if p.strip()]
    if len(parts) >= 2:
        first = re.sub(r"完成$", "", parts[0]).strip()
        last = re.sub(r"完成$", "", parts[-1]).strip()
        short_inner = (first + last).strip()
    elif parts:
        short_inner = re.sub(r"完成$", "", parts[0]).strip()
    else:
        short_inner = inner
    return "结束（%s）" % (short_inner or inner)


def _shorten_term_label(raw: str, node_type: str) -> str:
    """Generic wording compaction for terminal/pause chart labels."""
    text = str(raw or "").strip()
    if node_type == "end":
        return _shorten_end_label(text)
    out = re.sub(r"[（(][^（）()]*[）)]\s*$", "", text).strip()
    if out.startswith("暂停") and "并移交" in out:
        cut = out.index("并移交") + len("并移交")
        if cut < len(out):
            out = out[:cut]
    out = re.sub(r"申请(?=(?:不同意|不通过|不批准|驳回|拒绝))", "", out)
    return out or text


def _derive_gateway_id(target_id: str, target_name: str, used: set[str]) -> str:
    """Derive a stable gateway id from the target node id/name."""
    tokens = [t for t in re.split(r"[^0-9A-Za-z]+", str(target_id)) if t and not t.isdigit()]
    prefixes = {"END", "START", "EXT", "NODE", "ACT", "TERM", "STEP"}
    while tokens and tokens[0].upper() in prefixes:
        tokens.pop(0)
    base = tokens[0].upper() if tokens else ""
    if not base:
        for keyword, token in GATEWAY_LABEL_KEYWORDS:
            if keyword in str(target_name):
                base = token
                break
    if not base:
        base = re.sub(r"[^0-9A-Za-z]+", "_", str(target_id)).strip("_").upper() or "MERGE"
    gid = "G_" + base
    n = 2
    while gid in used:
        gid = "G_%s_%d" % (base, n)
        n += 1
    return gid


class AltCompiler:
    """Model-driven equivalent-modelling compiler (see module docstring)."""

    def __init__(self, *, scheme: str = "rework_loop", start_splitter_lane: str | None = None,
                 hex_policy: str = "branch_only",
                 correction_terminal_lanes: Mapping[str, str] | None = None,
                 rework_lanes: Mapping[str, str] | None = None,
                 short_term_labels: Mapping[str, str] | None = None,
                 gateway_ids: Mapping[str, str] | None = None,
                 activity_label_policy: str = "with_code",
                 direct_start: bool = False) -> None:
        if scheme not in SCHEMES:
            raise ValueError("scheme must be one of %s" % (SCHEMES,))
        if hex_policy not in ("branch_only", "all"):
            raise ValueError("hex_policy must be branch_only|all")
        if activity_label_policy not in ("with_code", "name_only"):
            raise ValueError("activity_label_policy must be with_code|name_only")
        self.scheme = scheme
        self.start_splitter_lane = start_splitter_lane
        self.hex_policy = hex_policy
        # None means "derive a generic placement policy from the FlowModel".
        self.correction_terminal_lanes = (dict(correction_terminal_lanes)
                                          if correction_terminal_lanes is not None else None)
        self.rework_lanes = dict(rework_lanes) if rework_lanes is not None else None
        self.short_term_labels = dict(short_term_labels) if short_term_labels is not None else None
        self.gateway_ids = dict(gateway_ids) if gateway_ids is not None else None
        self.activity_label_policy = activity_label_policy
        if direct_start and scheme == "gateway_merge":
            raise ValueError("direct_start is not supported with gateway_merge")
        self.direct_start = bool(direct_start)

    def _chart_label(self, raw: str, node_type: str) -> tuple[str, bool]:
        """Return (chart label, policy_applied) for a terminal/end source name."""
        if self.short_term_labels is not None and raw in self.short_term_labels:
            return str(self.short_term_labels[raw]), True
        short = _shorten_term_label(raw, node_type)
        applied = bool(short != raw or raw.startswith(("终止", "暂停")) or node_type == "end")
        return short, applied

    # ------------------------------------------------------------------ compile
    def compile(self, model: Any) -> AltCompileResult:
        sem = FlowSemantics.from_model(model)
        lanes = list(sem.lanes)
        if not lanes:
            raise FlowCompileError("no roles/lanes in model")
        node_by_id = {str(n.get("id")): n for n in sem.nodes}
        if len(node_by_id) != len(sem.nodes):
            raise FlowCompileError("duplicate flow_nodes id")
        for e in sem.edges:
            for end in ("from", "to"):
                if str(e.get(end)) not in node_by_id:
                    raise FlowCompileError("flow_edge %s references unknown node %r" % (e.get("id"), e.get(end)))
        act_by_code = {str(a.get("code")): a for a in sem.activities}
        warnings: list[str] = []
        rewrites: list[dict[str, str]] = []

        # ---------------------------------------------------------- classify nodes
        start_nodes = [n for n in sem.nodes if str(n.get("type")) == "start"]
        if len(start_nodes) != 1:
            raise FlowCompileError("alternative compiler expects exactly one start node")
        start_raw = str(start_nodes[0]["id"])
        # lane resolution for non-act nodes (first outgoing/incoming neighbour's lane)
        lane_of: dict[str, str] = {}
        for nid, n in node_by_id.items():
            if str(n.get("type")) in ("activity", "act"):
                nm = str(n.get("role") or (act_by_code.get(nid) or {}).get("responsible_role") or "").strip()
                if nm not in lanes:
                    raise FlowCompileError("activity %s uses role %r not in roles[]" % (nid, nm))
                lane_of[nid] = nm
        def _lane(nid: str, seen: set[str] | None = None) -> str:
            if nid in lane_of and lane_of[nid]:
                return lane_of[nid]
            seen = seen or set()
            if nid in seen:
                return lanes[0]
            seen.add(nid)
            outs = [str(e["to"]) for e in sem.edges if str(e.get("from")) == nid]
            ins = [str(e["from"]) for e in sem.edges if str(e.get("to")) == nid]
            for cand in outs + ins:
                if cand in lane_of and lane_of[cand]:
                    return lane_of[cand]
            for cand in outs + ins:
                if cand in node_by_id:
                    r = _lane(cand, seen)
                    if r:
                        return r
            return lanes[0]
        for nid, n in node_by_id.items():
            if str(n.get("type")) not in ("activity", "act", "external_process", "ext"):
                lane_of.setdefault(nid, _lane(nid))

        # ---------------------------------------------------------- classify edges
        out_edges: dict[str, list[dict]] = {}
        for e in sem.edges:
            out_edges.setdefault(str(e.get("from")), []).append(e)
        return_edges = [e for e in sem.edges if str(e.get("kind") or "").lower() == "return"]
        # returns grouped by original target activity (bijection targets)
        ret_by_target: dict[str, list[dict]] = {}
        for e in return_edges:
            t = str(e.get("to"))
            if str(node_by_id[t].get("type")) not in ("activity", "act"):
                raise FlowCompileError("return edge %s target %s is not an activity" % (e.get("id"), t))
            ret_by_target.setdefault(t, []).append(e)

        def _is_external_in(e: Mapping[str, Any]) -> bool:
            if str(e.get("kind") or "").lower() == "external_in":
                return True
            src = node_by_id.get(str(e.get("from"))) or {}
            return (str(src.get("type")) == "external_process"
                    and str(src.get("direction")) == "upstream")

        def _derive_default_return_lanes() -> dict[str, str]:
            """First-lane return targets get rework/correction lanes from structure.

            A target sitting in the first lane would otherwise share its lane
            with the start/routing corridor.  Place its explicit return node in
            the first return source's lane, shifted one lane further when the
            target also receives an external upstream entry.
            """
            overrides: dict[str, str] = {}
            if not lanes:
                return overrides
            first_lane = lanes[0]
            for t, edges in ret_by_target.items():
                if lane_of.get(t) != first_lane or not edges:
                    continue
                src = str(edges[0].get("from"))
                src_lane = lane_of.get(src)
                if not src_lane or src_lane not in lanes:
                    continue
                idx = lanes.index(src_lane)
                if any(_is_external_in(e) and str(e.get("to")) == t for e in sem.edges):
                    idx += 1
                if idx >= len(lanes):
                    idx = lanes.index(src_lane)
                candidate = lanes[idx]
                if candidate == first_lane:
                    for off in range(1, len(lanes)):
                        cand = lanes[(idx + off) % len(lanes)]
                        if cand != first_lane:
                            candidate = cand
                            break
                if candidate != first_lane:
                    overrides[t] = candidate
            return overrides

        auto_return_lanes = _derive_default_return_lanes()
        correction_lanes = (self.correction_terminal_lanes
                            if self.correction_terminal_lanes is not None else auto_return_lanes)
        rework_lanes = (self.rework_lanes
                        if self.rework_lanes is not None else auto_return_lanes)

        # ---------------------------------------------------------- gateway plan (model-derived)
        entry_target: str | None = None
        entry_gateway: str | None = None
        shared_targets: list[str] = []
        shared_gateways: dict[str, str] = {}
        forward_in_by_target: dict[str, list[dict]] = {}
        if self.scheme == "gateway_merge":
            start_target_raw = {str(e.get("to")) for e in sem.edges
                                if str(e.get("kind") or "").lower() == "start"
                                or str(e.get("from")) == start_raw}
            ext_in_target_raw = {str(e.get("to")) for e in sem.edges if _is_external_in(e)}
            entry_candidates = [str(n["id"]) for n in sem.nodes
                                if str(n["id"]) in start_target_raw
                                and str(n["id"]) in ext_in_target_raw]
            if entry_candidates:
                entry_target = entry_candidates[0]
            for e in sem.edges:
                kind = str(e.get("kind") or "").lower()
                if kind in ("return", "start", "external_in", "external_out"):
                    continue
                f_raw, t_raw = str(e.get("from")), str(e.get("to"))
                if f_raw == start_raw:
                    continue
                f_node = node_by_id.get(f_raw) or {}
                if str(f_node.get("type")) not in ("activity", "act"):
                    continue
                forward_in_by_target.setdefault(t_raw, []).append(e)
            shared_targets = [str(n["id"]) for n in sem.nodes
                              if len(forward_in_by_target.get(str(n["id"]), [])) >= 2
                              and str(n["id"]) != entry_target
                              and str(n.get("type")) in ("activity", "act", "terminate", "pause", "suspend", "term")]
            used_gateway_ids: set[str] = set()
            cfg_ids = self.gateway_ids or {}
            if entry_target is not None:
                entry_gateway = cfg_ids.get(entry_target, "G_ENTRY")
                used_gateway_ids.add(entry_gateway)
            for t in shared_targets:
                t_name = str(node_by_id[t].get("name", ""))
                if t in cfg_ids:
                    gid = cfg_ids[t]
                else:
                    gid = _derive_gateway_id(t, t_name, used_gateway_ids)
                used_gateway_ids.add(gid)
                shared_gateways[t] = gid

        spec_nodes: list[dict[str, Any]] = []
        spec_node_ids: set[str] = set()
        generated_nodes: list[dict[str, Any]] = []
        node_manifest: list[dict[str, Any]] = []

        def add_node(node: dict[str, Any], manifest_entry: dict[str, Any] | None = None) -> str:
            sid = str(node["id"])
            if sid in spec_node_ids:
                raise FlowCompileError("spec node id collision: %s" % sid)
            spec_node_ids.add(sid)
            spec_nodes.append(node)
            if manifest_entry is not None:
                node_manifest.append(manifest_entry)
            return sid

        # ---------------------------------------------------------- original nodes
        raw_to_spec: dict[str, str] = {}
        kcp_refs: dict[str, list[str]] = {}
        for code, kids in sem.kcp_codes.items():
            kcp_refs[code] = list(kids)
        # end term scene for downstream interface
        end_scene = None
        for n in sem.nodes:
            if str(n.get("type")) == "end":
                raw = str(n.get("name") or "").strip()
                lab, _ = self._chart_label(raw, "end")
                m = re.match(r"^(?:流程)?结束[（(](.+)[）)]$", lab)
                end_scene = m.group(1) if m else (lab or str(n["id"]))

        for n in sem.nodes:
            raw_id = str(n["id"])
            ntype = str(n.get("type"))
            entry: dict[str, Any] = {"source_id": raw_id, "source_type": ntype, "source_name": n.get("name", ""),
                                     "kcp_refs": kcp_refs.get(raw_id, [])}
            if ntype in ("activity", "act"):
                code = raw_id
                chart_name = _chart_activity_text(n.get("name", ""), rewrites)
                label = ("%s %s" % (code, chart_name) if self.activity_label_policy == "with_code"
                         else chart_name)
                node = {"id": code, "type": "act", "lane": lane_of[code], "label": label}
                if kcp_refs.get(code):
                    node["kcp"] = True
                add_node(node, dict(entry, spec_id=code, engine_type="act", transform="1:1",
                                    kcp=bool(node.get("kcp"))))
                raw_to_spec[raw_id] = code
            elif ntype in ("external_process", "ext"):
                direction = str(n.get("direction") or "").lower()
                if direction not in ("upstream", "downstream"):
                    raise FlowCompileError("external_process %s needs direction upstream|downstream" % raw_id)
                label = _chart_text(n.get("name", ""), rewrites)
                node = {"id": raw_id, "type": "ext", "label": label,
                        "band": "up" if direction == "upstream" else "down", "slot": 0}
                add_node(node, dict(entry, spec_id=raw_id, engine_type="ext", transform="1:1"))
                raw_to_spec[raw_id] = raw_id
            elif ntype == "start":
                node = {"id": "S", "type": "term", "lane": lane_of.get(raw_id) or lanes[0], "label": "开始"}
                add_node(node, dict(entry, spec_id="S", engine_type="term", transform="start id/label normalized to engine contract"))
                raw_to_spec[raw_id] = "S"
            elif ntype in ("end", "terminate", "pause", "suspend", "term"):
                if raw_id == "S":
                    raise FlowCompileError("end/terminate node id collides with start id S")
                original = str(n.get("name", "")).strip()
                short, policy_applied = self._chart_label(original, ntype)
                if policy_applied:
                    chart = _chart_text(short, rewrites)
                    transform = "short chart label (full name kept in manifest/L5)"
                else:
                    chart = _chart_text(original, rewrites)
                    transform = "1:1"
                    if len(chart) > 8:
                        warnings.append("term %s: no short label policy; label length %d may overflow A10" % (raw_id, len(chart)))
                if ntype == "end":
                    m = re.match(r"^(?:流程)?结束[（(](.+)[）)]$", chart)
                    inner = (m.group(1).strip() if m else chart.strip())
                    if inner in ("结束", "流程", "流程结束", "结束节点", "流程结束节点"):
                        chart = "结束"
                    elif m:
                        chart = "结束（%s）" % inner
                    elif not chart.startswith("结束"):
                        chart = "结束（%s）" % (chart or raw_id)
                    elif not re.match(r"^结束[（(].+[）)]$", chart):
                        # A bare generic end label is the implicit "结束"
                        # scene; both the downstream hex and A51 use that key.
                        chart = "结束"
                node = {"id": raw_id, "type": "term", "lane": lane_of.get(raw_id) or lanes[0], "label": chart}
                sub = "pause" if (ntype == "pause" or original.startswith("暂停")) else ("terminate" if ntype in ("terminate", "pause", "suspend") else ntype)
                add_node(node, dict(entry, spec_id=raw_id, engine_type="term", transform=transform,
                                    chart_label=chart, full_name=original, semantic_subtype=sub))
                raw_to_spec[raw_id] = raw_id
            elif ntype in ("and", "or", "gate", "gateway", "merge"):
                # explicit gate/gateway nodes in the source model -> engine and
                gid = raw_id
                node = {"id": gid, "type": "and", "lane": lane_of.get(raw_id) or lanes[0], "gate": "OR"}
                add_node(node, dict(entry, spec_id=gid, engine_type="and", transform="1:1 explicit gateway"))
                raw_to_spec[raw_id] = gid
            else:
                raise FlowCompileError("unsupported flow node type %r (node %s)" % (ntype, raw_id))

        # ---------------------------------------------------------- generated nodes
        def gen_act(gid: str, lane: str, label: str, role: str, source_ref: str, extra: dict | None = None) -> str:
            node = {"id": gid, "type": "act", "lane": lane, "label": label}
            e = {"spec_id": gid, "engine_type": "act", "role": role, "source_ref": source_ref,
                 "label": label, "generated": True}
            if extra:
                e.update(extra)
            generated_nodes.append(e)
            return add_node(node, None)

        def gen_term(tid: str, lane: str, label: str, role: str, source_ref: str, extra: dict | None = None) -> str:
            node = {"id": tid, "type": "term", "lane": lane, "label": label}
            e = {"spec_id": tid, "engine_type": "term", "role": role, "source_ref": source_ref,
                 "label": label, "generated": True}
            if extra:
                e.update(extra)
            generated_nodes.append(e)
            return add_node(node, None)

        def gen_hex(hid: str, lane: str, label: str, role: str, source_ref: str,
                    iface: str | None = None, band: str | None = None, extra: dict | None = None,
                    node_extra: dict | None = None) -> str:
            node = {"id": hid, "type": "hex", "lane": lane, "label": label}
            if iface:
                node["iface"] = iface
            if band:
                node["band"] = band
            if node_extra:
                node.update(node_extra)
            e = {"spec_id": hid, "engine_type": "hex", "role": role, "source_ref": source_ref,
                 "label": label, "generated": True}
            if extra:
                e.update(extra)
            generated_nodes.append(e)
            return add_node(node, None)

        def gen_evt(eid: str, lane: str, label: str, source_ref: str) -> str:
            node = {"id": eid, "type": "evt", "lane": lane, "label": label}
            generated_nodes.append({"spec_id": eid, "engine_type": "evt", "role": "condition-event",
                                    "source_ref": source_ref, "label": label, "generated": True})
            return add_node(node, None)

        # start splitter activity R0
        start_lane = self.start_splitter_lane
        if start_lane is None:
            # place routing activity in the second lane when available (avoids upstream hex vertical grazing)
            start_lane = lanes[1] if len(lanes) > 1 else lanes[0]
        R0 = "R0"
        if not self.direct_start:
            gen_act(R0, start_lane, "R0 判断进入路径", "routing-gateway-activity", "start-edges",
                    {"equivalence": "explicit start split activity; engine and-gate cannot split (A45) and hex has outdegree 1 (A30)"})

        # rework activities / exception terminals for return targets
        rework_of_target: dict[str, str] = {}
        rework_loop: dict[str, dict] = {}
        targets_sorted = sorted(ret_by_target, key=lambda t: (list(node_by_id).index(t) if t in node_by_id else 0))
        for i, t in enumerate(targets_sorted, 1):
            t_lane = lane_of.get(t, lanes[0])
            t_name = str(node_by_id[t].get("name", t))
            conds = [str(e.get("condition") or e.get("label") or "").strip() for e in ret_by_target[t]]
            if self.scheme == "exception_terminal":
                tid = "END_CORR_%s" % _safe(t)
                short_name = t_name.strip()
                short_label = "补正：%s" % (short_name[-4:] if len(short_name) > 4 else short_name)
                lane_override = correction_lanes.get(t)
                use_lane = lane_override if lane_override in lanes else t_lane
                gen_term(tid, use_lane, short_label, "return-correction-terminal", t,
                         {"original_return_target": t, "semantic_change": True,
                          "lane_policy": ("explicit lane override %r" % lane_override) if use_lane != t_lane else "target activity lane"})
                rework_of_target[t] = tid
            elif self.scheme in ("rework_loop", "gateway_merge"):
                rid = "R%d" % i
                label = "%s %s（补正与重提）" % (rid, t_name[:10])
                lane_override = rework_lanes.get(t)
                use_lane = lane_override if lane_override in lanes else t_lane
                gen_act(rid, use_lane, label, "rework-activity", t,
                        {"original_return_target": t,
                         "lane_policy": ("explicit lane override %r" % lane_override) if use_lane != t_lane else "target activity lane",
                         "equivalence": "explicit rework activity for returns to %s; carries the single engine loop jump back to %s" % (t, t)})
                rework_of_target[t] = rid
                evt_id = "EVT_RET_%s" % _safe(t)
                hex_label = "补正后重新提交"
                gen_evt(evt_id, t_lane, hex_label, "return:" + t)
                rework_loop[t] = {"rid": rid, "evt": evt_id, "hex_label": hex_label,
                                  "conditions": conds, "evt_label": hex_label}

        # HXUP / HXDN fixed interface hexes derived from ext edges
        ext_in_edges = [e for e in sem.edges if str(e.get("kind") or "").lower() == "external_in"]
        ext_out_edges = [e for e in sem.edges if str(e.get("kind") or "").lower() == "external_out"]
        # Generic shared-event fanout groups: every external_out edge carrying the same
        # non-empty fanout_group is modelled as ONE shared event hex with N parallel
        # outgoing downstream ext edges (instead of one hex per edge).  Edges without a
        # group keep the legacy one-hex-per-edge transform byte-for-byte.
        fanout_edges_by_group: dict[str, list[dict]] = {}
        for e in sem.edges:
            gid = str(e.get("fanout_group") or e.get("shared_event_group") or "").strip()
            if gid:
                fanout_edges_by_group.setdefault(gid, []).append(e)
        shared_hex_for_group: dict[str, str] = {}
        shared_fanout_summary: dict[str, dict[str, Any]] = {}
        for gid, grp_edges in fanout_edges_by_group.items():
            if len(grp_edges) < 2:
                raise FlowCompileError("fanout_group %r requires at least 2 external_out edges" % gid)
            srcs = {str(e.get("from")) for e in grp_edges}
            conds = {str(e.get("condition") or e.get("label") or "").strip() for e in grp_edges}
            tgts = [str(e.get("to")) for e in grp_edges]
            if len(srcs) != 1:
                raise FlowCompileError("fanout_group %r edges must share one source node" % gid)
            if len(conds) != 1 or not next(iter(conds)):
                raise FlowCompileError("fanout_group %r edges must share one non-empty shared event" % gid)
            if len(set(tgts)) != len(tgts):
                raise FlowCompileError("fanout_group %r has duplicate downstream targets" % gid)
            for t in tgts:
                tn = node_by_id.get(t) or {}
                if (str(tn.get("type")) not in ("external_process", "ext")
                        or str(tn.get("direction") or "").lower() != "downstream"):
                    raise FlowCompileError("fanout_group %r target %r must be a downstream external_process" % (gid, t))
            src = next(iter(srcs))
            event_text = _chart_text(next(iter(conds)), rewrites)
            hid = "HXDN_SHARED_%s" % _safe(gid)
            suffix = 2
            while hid in spec_node_ids:
                hid = "HXDN_SHARED_%s_%d" % (_safe(gid), suffix)
                suffix += 1
            gen_hex(hid, lane_of.get(src, lanes[0]), event_text, "shared-event-fanout-hex",
                    "fanout:" + gid, iface="down",
                    extra={"iface": "down", "shared_fanout": True, "fanout_group": gid,
                           "fanout_targets": tgts,
                           "source_edge_ids": [str(e.get("id")) for e in grp_edges],
                           "mapping_note": "A30/A36/A51 shared event fanout: one shared event hex (label = shared event) synchronously fans out to multiple parallel downstream blocks"},
                    node_extra={"shared_fanout": True, "fanout_group": gid, "fanout_targets": tgts})
            shared_hex_for_group[gid] = hid
            shared_fanout_summary[gid] = {"hex_id": hid, "source": src, "targets": tgts,
                                          "event": event_text,
                                          "source_edge_ids": [str(e.get("id")) for e in grp_edges]}
        hxup_for: dict[str, str] = {}
        for e in ext_in_edges:
            eid = str(e.get("id"))
            target = str(e.get("to"))
            cond = _chart_text(str(e.get("condition") or e.get("label") or target), rewrites)
            hid = "HXUP_%s" % _safe(eid)
            gen_hex(hid, lane_of.get(target, lanes[0]), cond, "interface-scene-hex", eid, iface="up", band="up",
                    extra={"source_edge_id": eid, "iface": "up"})
            hxup_for[eid] = hid
        hxdn_for: dict[str, str] = {}
        for e in ext_out_edges:
            if str(e.get("fanout_group") or e.get("shared_event_group") or "").strip():
                continue
            eid = str(e.get("id"))
            src = str(e.get("from"))
            hid = "HXDN_%s" % _safe(eid)
            gen_hex(hid, lane_of.get(src, lanes[0]), end_scene or "结束", "interface-scene-hex", eid, iface="down",
                    extra={"source_edge_id": eid, "iface": "down",
                           "mapping_note": "A51/A32 require a downstream interface hex; label equals the single normal end scene inside parentheses"})
            hxdn_for[eid] = hid

        # gateway nodes (scheme C)
        gateways: dict[str, str] = {}
        if self.scheme == "gateway_merge":
            gateway_plan: list[tuple[str, str]] = []
            if entry_target is not None and entry_gateway is not None:
                gateway_plan.append((entry_gateway, entry_target))
            for t in shared_targets:
                gateway_plan.append((shared_gateways[t], t))
            for gid, target in gateway_plan:
                glane = lane_of.get(target, lanes[0])
                node = {"id": gid, "type": "and", "lane": glane, "gate": "OR"}
                generated_nodes.append({"spec_id": gid, "engine_type": "and", "role": "or-merge-gateway",
                                        "source_ref": "multi-entry-merge", "generated": True})
                add_node(node, None)
                gateways[gid] = gid

        # ---------------------------------------------------------- edges
        spec_edges: list[dict[str, Any]] = []
        edge_manifest: list[dict[str, Any]] = []
        target_hex_used: dict[str, str] = {}
        start_targets: list[tuple[str, str, dict]] = []  # (edge_id, target, edge)
        outdeg = {str(k): len(v) for k, v in out_edges.items()}

        def add_engine_edge(f: str, t: str, **kw) -> dict:
            ee = {"f": f, "t": t}
            ee.update(kw)
            spec_edges.append(ee)
            return ee

        gateway_seen_in: dict[str, int] = {}

        # deterministic order: original model order
        for e in sem.edges:
            raw_id = str(e.get("id") or "E%02d" % (len(edge_manifest) + 1))
            f_raw, t_raw = str(e.get("from")), str(e.get("to"))
            kind = str(e.get("kind") or "").lower()
            condition = str(e.get("condition") or "").strip()
            label_src = str(e.get("label") or "").strip()
            rec: dict[str, Any] = {"source_edge_id": raw_id, "from": f_raw, "to": t_raw, "kind": kind,
                                   "condition": condition, "label": label_src, "status": "mapped",
                                   "engine_edges": [], "path": []}

            # ---- start edges: routed through explicit R0 splitter ----
            if kind == "start" or f_raw == start_raw:
                s_id = raw_to_spec[f_raw]
                t_id = raw_to_spec[t_raw]
                start_targets.append((raw_id, t_id, e))
                if self.direct_start:
                    rec.update({"engine_edges": [{"f": s_id, "t": t_id}], "path": [s_id, t_id],
                                "mapping": "start -> first activity direct (no synthetic routing activity)",
                                "condition_render_note": "edge text forbidden (A15); full condition kept in manifest/L5"})
                    edge_manifest.append(rec)
                    continue
                # actual engine edges added after loop (S->R0 once)
                rec.update({"engine_edges": [], "path": [s_id, R0, t_id],
                            "mapping": "start -> explicit routing activity R0 -> target (direct)",
                            "condition_render_note": "edge text forbidden (A15); full condition kept in manifest/L5",
                            "rendered_via": R0})
                edge_manifest.append(rec)
                continue

            # ---- external_in ----
            if kind == "external_in" or (str(node_by_id[f_raw].get("type")) == "external_process"
                                         and str(node_by_id[f_raw].get("direction")) == "upstream"):
                hid = hxup_for.get(raw_id) or ("HXUP_%s" % _safe(raw_id))
                if hid not in hxup_for.values():
                    cond = _chart_text(condition or label_src or t_raw, rewrites)
                    gen_hex(hid, lane_of.get(t_raw, lanes[0]), cond, "interface-scene-hex", raw_id, iface="up", band="up")
                f_id, t_id = raw_to_spec[f_raw], raw_to_spec[t_raw]
                add_engine_edge(f_id, hid, kind="ext", label=condition or label_src or raw_id)
                add_engine_edge(hid, t_id)
                rec.update({"engine_edges": [{"f": f_id, "t": hid, "kind": "ext"}, {"f": hid, "t": t_id}],
                            "path": [f_id, hid, t_id], "mapping": "ext(up) -> hex(iface=up) -> target",
                            "rendered_hex_text": next((n["label"] for n in spec_nodes if n["id"] == hid), "")})
                target_hex_used.setdefault(t_id, raw_id)
                edge_manifest.append(rec)
                continue

            # ---- external_out ----
            if kind == "external_out" or (str(node_by_id[t_raw].get("type")) == "external_process"
                                          and str(node_by_id[t_raw].get("direction")) == "downstream"):
                gid = str(e.get("fanout_group") or e.get("shared_event_group") or "").strip()
                if gid:
                    hid = shared_hex_for_group.get(gid)
                    if hid is None:
                        raise FlowCompileError("external_out edge %s references unknown fanout_group %r" % (raw_id, gid))
                    f_id, t_id = raw_to_spec[f_raw], raw_to_spec[t_raw]
                    if not any(ee.get("f") == f_id and ee.get("t") == hid for ee in spec_edges):
                        add_engine_edge(f_id, hid)
                    add_engine_edge(hid, t_id, kind="ext", label=condition or label_src or raw_id)
                    rec.update({"engine_edges": [{"f": f_id, "t": hid}, {"f": hid, "t": t_id, "kind": "ext"}],
                                "path": [f_id, hid, t_id],
                                "mapping": "source -> shared event hex(fanout) -> ext(down)",
                                "rendered_hex_text": next((n["label"] for n in spec_nodes if n["id"] == hid), event_text),
                                "ext_block_condition": condition or label_src or "",
                                "shared_fanout": True, "fanout_group": gid})
                    edge_manifest.append(rec)
                    continue
                hid = hxdn_for.get(raw_id) or ("HXDN_%s" % _safe(raw_id))
                if hid not in hxdn_for.values():
                    gen_hex(hid, lane_of.get(f_raw, lanes[0]), end_scene or "结束", "interface-scene-hex", raw_id, iface="down")
                f_id, t_id = raw_to_spec[f_raw], raw_to_spec[t_raw]
                add_engine_edge(f_id, hid)
                add_engine_edge(hid, t_id, kind="ext", label=condition or label_src or raw_id)
                rec.update({"engine_edges": [{"f": f_id, "t": hid}, {"f": hid, "t": t_id, "kind": "ext"}],
                            "path": [f_id, hid, t_id], "mapping": "source -> hex(iface=down) -> ext(down)",
                            "rendered_hex_text": end_scene,
                            "ext_block_condition": condition or label_src or ""})
                edge_manifest.append(rec)
                continue

            # ---- return edges ----
            if kind == "return":
                f_id = raw_to_spec[f_raw]
                t_id = raw_to_spec[t_raw]
                rid = rework_of_target[t_raw]
                if self.scheme == "exception_terminal":
                    add_engine_edge(f_id, rid)
                    rec.update({"engine_edges": [{"f": f_id, "t": rid}], "path": [f_id, rid],
                                "mapping": "return source -> explicit correction terminal (semantic change: return loop replaced by exception terminal)",
                                "semantic_change": True, "requires_product_confirmation": True,
                                "lost_semantics": "return re-entry/loop to %s is no longer represented (becomes terminal)" % t_raw})
                    edge_manifest.append(rec)
                    continue
                # rework_loop / gateway_merge: source -> rework activity (forward); loop handled once per target
                add_engine_edge(f_id, rid)
                loop_info = rework_loop[t_raw]
                evt_id = loop_info["evt"]
                rec.update({"engine_edges": [{"f": f_id, "t": rid}, {"f": rid, "t": evt_id},
                                             {"f": evt_id, "t": t_id, "loop": True, "from_act": rid}],
                            "path": [f_id, rid, "HX_%s_%s" % (evt_id, t_id), "TO_%s" % t_id, "FROM_%s" % t_id],
                            "mapping": "return source -> explicit rework activity %s -> single loop jump -> %s (FROM marker)" % (rid, t_id),
                            "equivalence": "backward (return) direction preserved by engine TO/FROM jump; rework activity makes the return action explicit",
                            "condition_render_note": "multiple return conditions converge in %s; all original conditions kept here; chart hex shows consolidated '补正后重新提交'" % rid})
                edge_manifest.append(rec)
                continue

            # ---- normal sequence / terminate / end ----
            f_id, t_id = raw_to_spec[f_raw], raw_to_spec[t_raw]
            t_type = str(node_by_id[t_raw].get("type"))
            is_terminal = t_type in ("terminate", "pause", "suspend", "end", "term")
            f_type = str(node_by_id[f_raw].get("type"))
            # gateway_merge rewiring for shared targets
            if self.scheme == "gateway_merge" and t_raw in shared_gateways:
                gw = shared_gateways[t_raw]
                seen = gateway_seen_in.get(t_raw, 0)
                gateway_seen_in[t_raw] = seen + 1
                has_text = bool(condition or label_src)
                if seen == 0 and has_text:
                    # First incoming branch carries the scenario hex (A31: one
                    # scenario hex per merged target); later branches stay direct.
                    txt = _chart_text(condition or label_src or t_raw, rewrites)
                    evt_id = "EVT_%s" % _safe(raw_id)
                    gen_evt(evt_id, lane_of.get(f_raw, lanes[0]), txt, raw_id)
                    add_engine_edge(f_id, evt_id)
                    add_engine_edge(evt_id, gw, label=txt)
                    rec.update({"engine_edges": [{"f": f_id, "t": evt_id}, {"f": evt_id, "t": gw}],
                                "path": [f_id, "HX_%s_%s" % (evt_id, gw), gw, t_raw],
                                "mapping": "condition hex -> OR merge %s -> %s" % (gw, t_raw)})
                    target_hex_used.setdefault(gw, raw_id)
                else:
                    add_engine_edge(f_id, gw)
                    rec.update({"engine_edges": [{"f": f_id, "t": gw}], "path": [f_id, gw, t_raw],
                                "mapping": "forward branch -> OR merge %s -> %s" % (gw, t_raw),
                                "condition_render_note": "merged branch condition kept in manifest; %s shows OR" % gw})
                edge_manifest.append(rec)
                continue

            if is_terminal:
                add_engine_edge(f_id, t_id)
                rec.update({"engine_edges": [{"f": f_id, "t": t_id}], "path": [f_id, t_id],
                            "mapping": "direct edge to terminal",
                            "condition_render_note": "A15 forbids edge text; terminal node name carries the outcome; full condition kept in manifest" if condition or label_src else ""})
                edge_manifest.append(rec)
                continue

            has_text = bool(condition or label_src)
            needs_hex = False
            if has_text:
                if self.hex_policy == "all":
                    needs_hex = True
                else:
                    needs_hex = outdeg.get(f_raw, 0) > 1
            if needs_hex and (t_raw in target_hex_used or t_id in target_hex_used):
                needs_hex = False
                warnings.append("edge %s: target %s already has a scenario hex from %s; rendered direct, condition kept in manifest (A31)"
                                % (raw_id, t_raw, target_hex_used.get(t_raw) or target_hex_used.get(t_id)))
            if needs_hex:
                txt = _chart_text(condition or label_src or t_raw, rewrites)
                evt_id = "EVT_%s" % _safe(raw_id)
                gen_evt(evt_id, lane_of.get(f_raw, lanes[0]), txt, raw_id)
                add_engine_edge(f_id, evt_id)
                add_engine_edge(evt_id, t_id, label=txt)
                target_hex_used[t_raw] = raw_id
                rec.update({"engine_edges": [{"f": f_id, "t": evt_id}, {"f": evt_id, "t": t_id, "label": txt}],
                            "path": [f_id, "HX_%s_%s" % (evt_id, t_id), t_id],
                            "mapping": "condition -> evt/hex -> target", "rendered_hex_text": txt})
            else:
                add_engine_edge(f_id, t_id)
                rec.update({"engine_edges": [{"f": f_id, "t": t_id}], "path": [f_id, t_id],
                            "mapping": "direct edge",
                            "condition_render_note": ("not shown as hex (single-out edge or target already has one scenario hex); A15 forbids edge text; full condition kept in manifest" if has_text else "edge has no condition/label")})
            edge_manifest.append(rec)

        # ---- gateway_merge: rewire the entry target through its OR merge gateway ----
        entry_spec_id: str | None = None
        if self.scheme == "gateway_merge" and entry_target is not None and entry_gateway is not None:
            entry_spec_id = raw_to_spec.get(entry_target, entry_target)
            entry_hids: list[str] = []
            for rec in edge_manifest:
                if rec.get("to") != entry_target:
                    continue
                if rec.get("kind") == "external_in" or str(rec.get("mapping", "")).startswith("ext(up)"):
                    if len(rec.get("path", [])) >= 2:
                        entry_hids.append(str(rec["path"][1]))
            spec_edges[:] = [ee for ee in spec_edges
                             if not (ee.get("f") in entry_hids and ee.get("t") == entry_spec_id
                                     and not ee.get("kind"))]
            for hid in entry_hids:
                add_engine_edge(hid, entry_gateway)
            add_engine_edge(R0, entry_gateway)
            add_engine_edge(entry_gateway, entry_spec_id)
            for rec in edge_manifest:
                if rec.get("to") == entry_target and rec.get("kind") == "external_in":
                    hid = str(rec["path"][1])
                    rec["engine_edges"] = [
                        {"f": rec["from"], "t": hid, "kind": "ext"},
                        {"f": hid, "t": entry_gateway},
                        {"f": entry_gateway, "t": entry_spec_id},
                    ]
                    rec["path"] = [rec["from"], hid, entry_gateway, entry_spec_id]
                    rec["mapping"] = "ext(up) -> hex -> OR merge %s -> %s" % (entry_gateway, entry_spec_id)

        # ---- start edges: add S->R0 once and R0->targets ----
        if not self.direct_start:
            add_engine_edge("S", R0)
        for raw_id, t_id, e in start_targets:
            if self.direct_start:
                add_engine_edge("S", t_id)
                continue
            if self.scheme == "gateway_merge" and entry_gateway is not None and t_id == entry_spec_id:
                continue  # handled via the entry merge gateway
            add_engine_edge(R0, t_id)
        # backfill the start edge manifest records with the concrete engine edges/paths
        for rec in edge_manifest:
            if rec.get("rendered_via") == R0 and not rec.get("engine_edges"):
                raw_target = str(rec.get("to"))
                t_id = raw_to_spec.get(raw_target, raw_target)
                if (self.scheme == "gateway_merge" and entry_gateway is not None
                        and entry_target is not None and raw_target == entry_target):
                    rec["engine_edges"] = [{"f": "S", "t": R0}, {"f": R0, "t": entry_gateway},
                                           {"f": entry_gateway, "t": t_id}]
                    rec["path"] = ["S", R0, entry_gateway, t_id]
                    rec["mapping"] = "start -> R0 -> OR merge %s -> %s" % (entry_gateway, t_id)
                else:
                    rec["engine_edges"] = [{"f": "S", "t": R0}, {"f": R0, "t": t_id}]
                    rec["path"] = ["S", R0, t_id]

        # ---- rework loops: R_t -> evt and evt -> target loop ----
        for t, info in rework_loop.items():
            rid, evt_id, hlab = info["rid"], info["evt"], info["hex_label"]
            add_engine_edge(rid, evt_id)
            add_engine_edge(evt_id, t, loop=True, from_act=rid, label=hlab)

        # ---- gateway extra outputs ----
        if self.scheme == "gateway_merge":
            for t in shared_targets:
                add_engine_edge(shared_gateways[t], raw_to_spec.get(t, t))

        # ---- ext slot numbers ----
        for band in ("up", "down"):
            k = 0
            for n in spec_nodes:
                if n.get("type") == "ext" and n.get("band") == band:
                    n["slot"] = k
                    k += 1

        spec = {
            "l4": sem.name,
            "meta": {
                "l4": sem.name, "name": sem.name, "title": sem.name,
                "note": "Generated by FlowEngineAlt (%s) from FlowModel; %d original activities, %d roles/scenes; "
                        "semantic transforms recorded in compile manifest." % (self.scheme, len(sem.activities), len(lanes)),
                "compiler": "flow_expert_core.flow_engine_alt.AltCompiler/%s" % self.scheme,
                "scheme": self.scheme,
            },
            "lanes": lanes,
            "nodes": spec_nodes,
            "edges": spec_edges,
            "groups": [],
        }
        mapped_edges = [x for x in edge_manifest if x["status"] == "mapped"]
        manifest = {
            "compiler": "flow_expert_core.flow_engine_alt.AltCompiler",
            "scheme": self.scheme,
            "hex_policy": self.hex_policy,
            "flow_name": sem.name,
            "source_counts": {"roles": len(lanes), "scenarios": len(sem.scenarios),
                              "activities": len(sem.activities), "kcps": sum(len(v) for v in sem.kcp_codes.values()),
                              "flow_nodes": len(sem.nodes), "flow_edges": len(sem.edges),
                              "return_edges": len(return_edges),
                              "terminate_pause_nodes": sum(1 for n in sem.nodes if str(n.get("type")) in ("terminate", "pause", "suspend"))},
            "spec_counts": {"lanes": len(lanes), "nodes": len(spec_nodes), "edges": len(spec_edges),
                            "act_nodes": sum(1 for n in spec_nodes if n.get("type") == "act"),
                            "term_nodes": sum(1 for n in spec_nodes if n.get("type") == "term"),
                            "hex_nodes": sum(1 for n in spec_nodes if n.get("type") == "hex"),
                            "evt_nodes": sum(1 for n in spec_nodes if n.get("type") == "evt"),
                            "and_nodes": sum(1 for n in spec_nodes if n.get("type") == "and"),
                            "loop_edges": sum(1 for e in spec_edges if e.get("loop")),
                            "kcp_acts": [n["id"] for n in spec_nodes if n.get("type") == "act" and n.get("kcp")]},
            "nodes": node_manifest,
            "generated_nodes": generated_nodes,
            "rework_activities": {t: {"activity_id": rework_of_target.get(t), "loop": rework_loop.get(t)} for t in targets_sorted},
            "edges": edge_manifest,
            "mapped_edges": len(mapped_edges),
            "unsupported_edges": [x["source_edge_id"] for x in edge_manifest if x["status"] != "mapped"],
            "wording_rewrites": _uniq(rewrites),
            "warnings": warnings,
            "semantic_change_edges": [x["source_edge_id"] for x in edge_manifest if x.get("semantic_change")],
            "requires_product_confirmation": self.scheme == "exception_terminal",
            "faithful_to_flow2": self.scheme in ("rework_loop", "gateway_merge"),
        }
        if shared_fanout_summary:
            manifest["shared_fanout_events"] = shared_fanout_summary
        return AltCompileResult(spec=spec, manifest=manifest, scheme=self.scheme)


def _uniq(items: list[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple] = set()
    out: list[dict[str, str]] = []
    for r in items:
        key = tuple(sorted(r.items()))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def compile_alt(model: Any, scheme: str = "rework_loop", **options: Any) -> AltCompileResult:
    return AltCompiler(scheme=scheme, **options).compile(model)


def validate_manifest(model: Any, result: AltCompileResult) -> dict[str, Any]:
    """Offline invariant check: every source node/edge is accounted for and no
    return edge is silently dropped or turned into a plain forward-only pass."""
    sem = FlowSemantics.from_model(model)
    m = result.manifest
    issues: list[str] = []
    src_node_ids = {str(n["id"]) for n in sem.nodes}
    mapped_nodes = {str(n["source_id"]) for n in m["nodes"]}
    missing_nodes = sorted(src_node_ids - mapped_nodes)
    if missing_nodes:
        issues.append("missing source nodes in manifest: %s" % missing_nodes)
    gen_ids = {g["spec_id"] for g in m["generated_nodes"]}
    manifest_spec_ids = mapped_nodes | gen_ids
    spec_ids = {str(n["id"]) for n in result.spec["nodes"]}
    # start raw id maps to S
    expected_spec_ids = set(manifest_spec_ids)
    for n in m["nodes"]:
        if n["source_type"] == "start":
            expected_spec_ids.discard(n["source_id"])
            expected_spec_ids.add(n["spec_id"])
    # generated evt nodes are split into hex by engine; evt ids are in spec, hex ids are engine-side
    if spec_ids != expected_spec_ids:
        issues.append("spec node ids differ from manifest: missing=%s extra=%s"
                      % (sorted(expected_spec_ids - spec_ids), sorted(spec_ids - expected_spec_ids)))
    src_edge_ids = {str(e.get("id")) for e in sem.edges}
    mapped_edges = {str(e["source_edge_id"]) for e in m["edges"]}
    missing_edges = sorted(src_edge_ids - mapped_edges)
    if missing_edges:
        issues.append("missing source edges in manifest: %s" % missing_edges)
    if m["unsupported_edges"]:
        issues.append("unsupported edges: %s" % m["unsupported_edges"])
    # every manifest engine edge must exist in spec
    spec_edge_pairs = {(e["f"], e["t"], bool(e.get("loop"))) for e in result.spec["edges"]}
    for e in m["edges"]:
        for ee in e.get("engine_edges", []):
            key = (ee["f"], ee["t"], bool(ee.get("loop")))
            if key not in spec_edge_pairs:
                issues.append("manifest edge %s references engine edge %s not in spec" % (e["source_edge_id"], key))
    # return semantics check
    rets = [e for e in sem.edges if str(e.get("kind") or "").lower() == "return"]
    loop_edges = [e for e in result.spec["edges"] if e.get("loop")]
    if result.scheme == "exception_terminal":
        bad = [e["source_edge_id"] for e in m["edges"] if e["kind"] == "return" and not e.get("semantic_change")]
        if bad:
            issues.append("exception_terminal return edges lacking semantic_change flag: %s" % bad)
    else:
        # returns must reach original target via a loop jump owned by a rework activity
        loop_targets = {e["t"]: e for e in loop_edges}
        for r in rets:
            rid = str(r["id"])
            mr = next((x for x in m["edges"] if x["source_edge_id"] == rid), None)
            if not mr or mr.get("kind") != "return":
                issues.append("return %s not mapped as return" % rid)
                continue
            tgt = str(r["to"])
            if tgt not in loop_targets:
                issues.append("return %s target %s has no engine loop jump" % (rid, tgt))
                continue
            le = loop_targets[tgt]
            if le.get("from_act") != mr["path"][1]:
                issues.append("return %s loop owner %s != manifest rework activity %s" % (rid, le.get("from_act"), mr["path"][1]))
            if mr["path"][0] != str(r["from"]):
                issues.append("return %s path does not start at original source %s" % (rid, r["from"]))
        # loop bijection (what the engine enforces)
        outs = [e.get("from_act") or e["f"] for e in loop_edges]
        ins = [e["t"] for e in loop_edges]
        if len(set(outs)) != len(outs) or len(set(ins)) != len(ins):
            issues.append("loop edges are not a bijection")
    # KCP preservation
    src_kcp_nodes = [n["source_id"] for n in m["nodes"] if n.get("kcp")]
    spec_kcp = [n["id"] for n in result.spec["nodes"] if n.get("type") == "act" and n.get("kcp")]
    if sorted(src_kcp_nodes) != sorted(spec_kcp):
        issues.append("KCP nodes mismatch: manifest=%s spec=%s" % (sorted(src_kcp_nodes), sorted(spec_kcp)))
    return {"ok": not issues, "issues": issues,
            "source_nodes": len(src_node_ids), "manifest_nodes": len(mapped_nodes),
            "source_edges": len(src_edge_ids), "manifest_edges": len(mapped_edges),
            "loop_edges": len(loop_edges), "return_edges": len(rets)}
