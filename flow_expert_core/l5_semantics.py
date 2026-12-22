"""L5 activity-description semantics (PRD v4.3 D08).

Single source of truth for machine-checkable L5 rules:

* Required semantic segments: exactly five (触发/动作/完成标准/判定条件/时限).
  Each segment must be present, non-empty and non-placeholder.  Historical sample
  character-count thresholds are intentionally NOT used as failure criteria.
* Marker vocabulary: exactly five controlled markers (【开始事件】【上游流程】
  【下游流程】【触发/调用场景】【结束规则】).  Markers are standalone list
  items / own line, always paired with a non-empty value, never invented, never
  self-referential.
* Diagram expectations are derived from the FlowModel / FlowSpec, never from
  hardcoded activity codes: start targets, upstream process + trigger scene,
  downstream process + trigger scene, and the unique end node.

Nothing here performs I/O or depends on poc runners; everything is pure and can
be unit-tested with in-memory mutations (negative controls must go red).
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

# ---------------------------------------------------------------------------
# Policy constants (documented in the project quality-policy notes)
# ---------------------------------------------------------------------------

REQUIRED_SEGMENTS: list[str] = ["触发", "动作", "完成标准", "判定条件", "时限"]
# Retained for API compatibility only: no default minimum-length failure.
MIN_SEGMENT_CHARS: dict[str, int] = {}
PLACEHOLDER_VALUES: set[str] = {
    "", "待补充", "待补", "略", "无", "无内容", "待定", "待确认", "N/A", "NA", "/", "—", "-", "……", "...",
}
MARKER_VOCAB: list[str] = ["开始事件", "上游流程", "下游流程", "触发/调用场景", "结束规则"]

_SEG_RE = re.compile(r"(触发|动作|完成标准|判定条件|时限)\s*[:：]")
_BRACKET_RE = re.compile(r"【([^】]*)】")
_CODE_REF_RE = re.compile(r"(?<![\d,.\-])(\d{3})(?![\d,.\-])")
_LINE_SPLIT_RE = re.compile(r"\r?\n")


def normalize_space(text: Any) -> str:
    """Whitespace-normalized comparison form (used for online text vs model)."""
    return re.sub(r"\s+", "", str(text or ""))


def split_segments(description: str) -> list[dict[str, Any]]:
    """Split an L5 description into ordered segments.

    Returns ``[{"label", "value", "tail", "body"}]`` where ``value`` is the
    segment body without marker lines (for length/placeholder checks), ``tail``
    holds trailing marker lines (preserved for marker validation) and ``body``
    is the raw text between this label and the next label.
    """
    desc = str(description or "")
    matches = list(_SEG_RE.finditer(desc))
    out: list[dict[str, Any]] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(desc)
        body = desc[m.end():end].strip()
        lines = _LINE_SPLIT_RE.split(body) if body else []
        val_lines: list[str] = []
        tail_lines: list[str] = []
        for ln in lines:
            s = ln.strip()
            if _BRACKET_RE.match(s):
                tail_lines.append(s)
            elif not tail_lines:
                val_lines.append(ln.strip())
            else:
                # text after a marker line still belongs to the body tail
                tail_lines.append(s)
        value = "\n".join(x for x in val_lines if x).strip()
        out.append({
            "label": m.group(1),
            "value": value,
            "tail": "\n".join(tail_lines),
            "body": body,
        })
    return out


def segment_map(description: str) -> dict[str, str]:
    return {s["label"]: s["value"] for s in split_segments(description)}


def check_segments(description: str, code: str = "", *, min_chars: Mapping[str, int] | None = None,
                   placeholders: Iterable[str] | None = None) -> dict[str, Any]:
    """Validate the canonical five required segments.

    Rules: all five segments present, non-empty/non-placeholder, not duplicated,
    and in canonical order.  Length thresholds are opt-in only (empty by default)
    and never treated as a default failure criterion.
    """
    mins = {} if min_chars is None else dict(min_chars)
    ph = set(PLACEHOLDER_VALUES) | {str(x).strip() for x in (placeholders or []) if str(x).strip()}
    segs = split_segments(description)
    labels = [s["label"] for s in segs]
    issues: list[dict[str, Any]] = []
    values: dict[str, str] = {}
    for s in segs:
        label, val = s["label"], s["value"]
        if label in values:
            issues.append({"code": code, "kind": "duplicate_segment", "segment": label})
        values[label] = val
    for label in REQUIRED_SEGMENTS:
        if label not in values:
            issues.append({"code": code, "kind": "missing_segment", "segment": label})
            continue
        val = values[label].strip()
        if val in ph or not val:
            issues.append({"code": code, "kind": "placeholder_or_empty", "segment": label, "value": val})
            continue
        need = int(mins.get(label, 0))
        if need > 0:
            core_len = len(re.sub(r"\s+", "", val))
            if core_len < need:
                issues.append({"code": code, "kind": "segment_too_short", "segment": label,
                               "length": core_len, "min": need, "value": val[:40]})
    if labels != [x for x in labels if x in REQUIRED_SEGMENTS]:
        issues.append({"code": code, "kind": "unexpected_segment", "labels": labels})
    if set(labels) == set(REQUIRED_SEGMENTS) or all(x in labels for x in REQUIRED_SEGMENTS):
        order = [x for x in labels if x in REQUIRED_SEGMENTS]
        if order != REQUIRED_SEGMENTS:
            issues.append({"code": code, "kind": "segment_order", "labels": order,
                           "expected": REQUIRED_SEGMENTS})
    return {"ok": not issues, "issues": issues, "labels": labels, "values": values,
            "min_chars": mins}


def validate_model_segments(model: Any, *, min_chars: Mapping[str, int] | None = None,
                            placeholders: Iterable[str] | None = None) -> dict[str, Any]:
    per_activity: dict[str, dict[str, Any]] = {}
    all_issues: list[dict[str, Any]] = []
    for a in sorted(model.activities, key=lambda x: x.seq):
        res = check_segments(a.description or "", a.code, min_chars=min_chars, placeholders=placeholders)
        per_activity[a.code] = res
        all_issues.extend(res["issues"])
    return {"ok": not all_issues, "issues": all_issues[:60], "issue_count": len(all_issues),
            "activities": len(per_activity), "per_activity": per_activity,
            "min_chars": {} if min_chars is None else dict(min_chars)}


def check_end_rule_marker(model: Any) -> dict[str, Any]:
    """The unique end activity carries 【结束规则】; no other activity does."""
    acts = sorted(model.activities, key=lambda x: x.seq)
    owners = []
    for a in acts:
        text = "\n".join([a.description or ""] + [str(x) for x in (a.inputs or [])] + [str(x) for x in (a.outputs or [])])
        if "【结束规则】" in text:
            owners.append({"code": a.code, "in_description": "【结束规则】" in (a.description or "")})
    last_code = acts[-1].code if acts else None
    ok = len(owners) == 1 and owners[0]["code"] == last_code and owners[0]["in_description"]
    return {"ok": ok, "owners": owners, "expected_code": last_code}


# ---------------------------------------------------------------------------
# Marker vocabulary / placement / pairing / self-reference
# ---------------------------------------------------------------------------

def _line_of(text: str, pos: int) -> tuple[int, int]:
    line = text.count("\n", 0, pos) + 1
    last_nl = text.rfind("\n", 0, pos)
    col = pos - last_nl if last_nl >= 0 else pos + 1
    return line, col


def extract_markers(text: str, *, column: str = "", code: str = "") -> list[dict[str, Any]]:
    """Extract every 【...】 occurrence with context used by marker checks.

    A marker is a separate list item / own line when the text before it on its
    line is empty.  Its value is the remaining text on the same line; an empty
    value or a value starting with another marker breaks pairing.
    """
    out: list[dict[str, Any]] = []
    s = str(text or "")
    for m in _BRACKET_RE.finditer(s):
        token = m.group(1).strip()
        line, col = _line_of(s, m.start())
        line_start = s.rfind("\n", 0, m.start()) + 1
        prefix = s[line_start:m.start()].strip()
        line_end = s.find("\n", m.end())
        if line_end < 0:
            line_end = len(s)
        rest = s[m.end():line_end].strip()
        value = rest
        # a list item may be "【token】value"; if another marker follows in the
        # same string, it only pairs when it is its own line.
        if not value or _BRACKET_RE.match(rest):
            value = ""
        out.append({
            "token": token,
            "in_vocab": token in MARKER_VOCAB,
            "standalone": prefix == "",
            "value": value,
            "value_present": bool(value),
            "column": column,
            "code": code,
            "line": line,
            "col": col,
        })
    return out


def collect_markers(model: Any) -> dict[str, Any]:
    """Collect markers across description / inputs / outputs for all activities."""
    rows: list[dict[str, Any]] = []
    for a in sorted(model.activities, key=lambda x: x.seq):
        for col, items in (("description", [a.description or ""]),
                           ("inputs", [str(x) for x in (a.inputs or [])]),
                           ("outputs", [str(x) for x in (a.outputs or [])])):
            for idx, text in enumerate(items):
                for mk in extract_markers(text, column=col, code=a.code):
                    mk["item_index"] = idx
                    rows.append(mk)
    return {"markers": rows, "count": len(rows)}


# ---------------------------------------------------------------------------
# Diagram expectations (derived from FlowModel / FlowSpec)
# ---------------------------------------------------------------------------

def _flow2_diagram(model: Any) -> dict[str, Any]:
    nodes = list(getattr(model, "flow_nodes", []) or [])
    edges = list(getattr(model, "flow_edges", []) or [])
    by_id = {}
    for n in nodes:
        nid = (getattr(n, "node_id", None) or getattr(n, "id", None)) if not isinstance(n, Mapping) else (n.get("node_id") or n.get("id"))
        if nid:
            by_id[nid] = n

    def _fld(obj: Any, name: str, default: Any = None) -> Any:
        if isinstance(obj, Mapping):
            return obj.get(name, default)
        return getattr(obj, name, default)

    def _kind(nid: str) -> str:
        n = by_id.get(nid)
        return str(_fld(n, "kind", "") or _fld(n, "type", "") or "")

    def _name(nid: str) -> str:
        n = by_id.get(nid)
        return str(_fld(n, "name", "") or _fld(n, "label", "") or "")

    # Legacy/baseline FlowModels store the graph in the flowspec vocabulary
    # (act/term/hex/ext/evt/and).  Normalize that representation into the same
    # shape as ``_flowspec_diagram`` so marker expectations derive from the
    # actual graph instead of silently producing empty expectations.
    all_kinds = {_kind(str(_fld(n, "node_id", "") or _fld(n, "id", ""))) for n in nodes}
    legacy_kinds = {"act", "term", "hex", "ext", "evt", "and"}
    # Legacy flow2 graphs freely mix canonical "activity" nodes with legacy
    # term/hex/evt/ext/gateway nodes. Normalize the whole graph whenever any
    # legacy kind is present, instead of only when every node is legacy.
    if nodes and (all_kinds & legacy_kinds):
        node_kind_by_id: dict[str, str] = {}
        for n in nodes:
            nid = str(_fld(n, "node_id", "") or _fld(n, "id", ""))
            raw_kind = _kind(nid)
            node_kind_by_id[nid] = "act" if raw_kind in ("act", "activity") else raw_kind
        incoming_ids: dict[str, list[str]] = {}
        outgoing_ids: dict[str, list[str]] = {}
        norm_edges: list[tuple[str, str]] = []
        for e in edges:
            ef = str(_fld(e, "source_node_id", "") or _fld(e, "from", ""))
            et = str(_fld(e, "target_node_id", "") or _fld(e, "to", ""))
            norm_edges.append((ef, et))
            outgoing_ids.setdefault(ef, []).append(et)
            incoming_ids.setdefault(et, []).append(ef)
        fs_nodes: list[dict[str, Any]] = []
        for n in nodes:
            nid = str(_fld(n, "node_id", "") or _fld(n, "id", ""))
            raw_kind = _kind(nid)
            kind = node_kind_by_id[nid]
            nd: dict[str, Any] = {"id": nid, "type": kind, "label": _name(nid)}
            extras = _fld(n, "extras", {}) or {}
            if isinstance(extras, Mapping):
                nd.update(extras)
            if raw_kind == "ext" and not nd.get("band"):
                # Old flow2 exports had no band/iface attributes; derive the
                # interface side from the actual graph incidence.
                nd["band"] = "up" if not incoming_ids.get(nid) else "down"
            if raw_kind == "hex" and not nd.get("iface"):
                ins = [node_kind_by_id.get(x, "") for x in incoming_ids.get(nid, [])]
                outs = [node_kind_by_id.get(x, "") for x in outgoing_ids.get(nid, [])]
                if "ext" in ins and "act" in outs:
                    nd["iface"] = "up"
                elif "act" in ins and ("ext" in outs or "hex" in outs):
                    nd["iface"] = "down"
            fs_nodes.append(nd)
        fs_edges: list[dict[str, Any]] = []
        for e in edges:
            f = str(_fld(e, "source_node_id", "") or _fld(e, "from", ""))
            t = str(_fld(e, "target_node_id", "") or _fld(e, "to", ""))
            ed: dict[str, Any] = {
                "f": f, "t": t,
                "label": str(_fld(e, "label", "") or _fld(e, "condition", "") or ""),
            }
            extras = _fld(e, "extras", {}) or {}
            if isinstance(extras, Mapping):
                ed.update(extras)
            fs_edges.append(ed)
        return _flowspec_diagram(model, {"nodes": fs_nodes, "edges": fs_edges})

    acts = {a.code for a in model.activities}
    start_targets: list[str] = []
    upstream: dict[str, dict[str, str]] = {}
    downstream: dict[str, dict[str, str]] = {}
    end_codes: list[str] = []
    process = getattr(model, "process", None)
    ud = getattr(process, "upstream_downstream", None) if process is not None else None
    if not isinstance(ud, Mapping):
        ud = {}
    for e in edges:
        f = str(_fld(e, "source_node_id", "") or _fld(e, "from", ""))
        t = str(_fld(e, "target_node_id", "") or _fld(e, "to", ""))
        kind = str(_fld(e, "kind", "") or "")
        if kind == "start" and t in acts:
            start_targets.append(t)
        if kind == "external_in":
            name = _name(f)
            trig = str(_fld(e, "condition", "") or "")
            if not trig:
                for u in ud.get("upstream") or []:
                    if isinstance(u, Mapping) and u.get("process_name") == name:
                        trig = str(u.get("trigger_scene") or "")
            upstream[t] = {"上游流程": name, "触发/调用场景": trig}
        if kind == "external_out":
            name = _name(t)
            trig = str(_fld(e, "condition", "") or "")
            if not trig:
                for d in ud.get("downstream") or []:
                    if isinstance(d, Mapping) and d.get("process_name") == name:
                        trig = str(d.get("trigger_scene") or "")
            downstream[f] = {"下游流程": name, "触发/调用场景": trig}
        if kind == "end" and f in acts:
            end_codes.append(f)
    end_name = ""
    for n in nodes:
        nid = str(_fld(n, "node_id", "") or _fld(n, "id", ""))
        if _kind(nid) == "end":
            end_name = _name(nid)
    kw_text = re.sub(r"^流程结束", "", end_name)
    kw_text = re.sub(r"[（）()]", "", kw_text)
    raw_kw = re.split(r"[、，,；;和及并\s]+", kw_text)
    keywords = []
    for k in raw_kw:
        k = k.strip()
        if not k:
            continue
        k2 = re.sub(r"(完成|后)$", "", k)
        k2 = re.sub(r"^完成", "", k2)
        if len(k2) >= 2:
            keywords.append(k2)
    return {
        "start_targets": sorted(set(start_targets)),
        "upstream": upstream,
        "downstream": downstream,
        "end_codes": sorted(set(end_codes)),
        "end_node_name": end_name,
        "end_keywords": keywords,
    }


def _flowspec_diagram(model: Any, flowspec: Mapping[str, Any]) -> dict[str, Any]:
    acts = {a.code for a in model.activities}
    nodes = {str(n.get("id")): n for n in (flowspec.get("nodes") or []) if isinstance(n, Mapping)}
    edges = [e for e in (flowspec.get("edges") or []) if isinstance(e, Mapping)]

    def is_act(node_id: str) -> bool:
        n = nodes.get(node_id) or {}
        return n.get("type") == "act"

    start_targets = []
    upstream: dict[str, dict[str, str]] = {}
    downstream: dict[str, dict[str, str]] = {}
    end_codes = []
    end_names: list[str] = []
    for e in edges:
        f, t = str(e.get("f")), str(e.get("t"))
        fn, tn = nodes.get(f) or {}, nodes.get(t) or {}
        # start: term node labelled 开始 -> act
        if is_act(t) and str(fn.get("type")) == "term" and str(fn.get("label", "")).startswith("开始"):
            start_targets.append(t)
        # upstream: ext node with band=up -> (hex with iface=up) -> act
        if str(fn.get("type")) == "ext" and str(fn.get("band", "")) == "up":
            label = str(fn.get("label", ""))
            parts = [p.strip(" ·") for p in label.split("\n") if p.strip()]
            proc = parts[0] if parts else label
            trig_from_ext = parts[1] if len(parts) > 1 else ""
            # follow one hop (optionally through a hex with iface up)
            trig = trig_from_ext
            target = None
            for e2 in edges:
                if str(e2.get("f")) == f:
                    tn2 = nodes.get(str(e2.get("t"))) or {}
                    if is_act(str(e2.get("t"))):
                        target = str(e2.get("t"))
                        break
                    if tn2.get("type") == "hex":
                        if str(e2.get("label", "")).startswith("触发："):
                            trig = str(e2.get("label", ""))[len("触发："):].strip()
                        if tn2.get("label"):
                            trig = str(tn2.get("label"))
                        for e3 in edges:
                            if str(e3.get("f")) == str(e2.get("t")) and is_act(str(e3.get("t"))):
                                target = str(e3.get("t"))
                                break
            if target:
                upstream[target] = {"上游流程": proc, "触发/调用场景": trig}
        # downstream: act -> hex(iface=down / band=down) -> ext
        if is_act(f):
            for e2 in edges:
                if str(e2.get("f")) != f:
                    continue
                mid = str(e2.get("t"))
                mn = nodes.get(mid) or {}
                if mn.get("type") == "hex":
                    for e3 in edges:
                        if str(e3.get("f")) != mid:
                            continue
                        dnode = nodes.get(str(e3.get("t"))) or {}
                        if dnode.get("type") == "ext":
                            downstream[f] = {
                                "下游流程": str(dnode.get("label", "")),
                                "触发/调用场景": str(mn.get("label", "")),
                            }
                            if str(mn.get("iface", "")) == "down" or str(mn.get("band", "")) == "down":
                                end_names.append(str(mn.get("label", "")))
        if is_act(f) and str(tn.get("type")) == "term" and not str(tn.get("label", "")).startswith("结束"):
            end_codes.append(f)
    # unique normal-end: act -> term with label not starting 结束 (or last activity)
    if not end_codes and model.activities:
        end_codes = [sorted(model.activities, key=lambda a: a.seq)[-1].code]
    end_label = end_names[0] if end_names else ""
    return {
        "start_targets": sorted(set(start_targets)),
        "upstream": upstream,
        "downstream": downstream,
        "end_codes": sorted(set(end_codes)),
        "end_node_name": end_label,
        "end_keywords": [end_label] if end_label else [],
    }


def diagram_expectations(model: Any, flowspec: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Diagram-derived expected marker values for a FlowModel.

    ``flowspec`` is the legacy FlowSpec (``baseline['flowspec']``) used by the
    employee baseline; flow2 carries ``flow_nodes``/``flow_edges`` in-model.
    """
    if flowspec:
        return _flowspec_diagram(model, flowspec)
    if getattr(model, "flow_nodes", None):
        return _flow2_diagram(model)
    return {"start_targets": [], "upstream": {}, "downstream": {}, "end_codes": [],
            "end_node_name": "", "end_keywords": []}


def validate_markers(model: Any, *, flowspec: Mapping[str, Any] | None = None,
                     diagram: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Full marker check: vocabulary, standalone line/item, pairing, placement, self-ref."""
    collected = collect_markers(model)
    markers = collected["markers"]
    issues: list[dict[str, Any]] = _basic_marker_issues(model, markers)
    acts = {a.code: a for a in model.activities}

    dg = dict(diagram or diagram_expectations(model, flowspec))
    has_diagram = any(dg.get(k) for k in ("start_targets", "upstream", "downstream", "end_codes"))
    if not has_diagram:
        # No confirmed graph topology (or no diagram edges yet): only syntax /
        # pairing / self-reference checks are meaningful. Do not flag a start
        # marker as unexpected or demand a unique end-rule owner from a graph
        # that does not exit; topology remains a separate NeedsReview item.
        return {
            "ok": not issues, "issues": issues, "markers": markers,
            "marker_count": len(markers), "diagram": dg,
            "syntax_only": True, "value_mismatches": [],
        }
    by_act: dict[str, list[dict[str, Any]]] = {}
    for mk in markers:
        by_act.setdefault(mk["code"], []).append(mk)

    def have(code: str, token: str, column: str | None = None) -> list[dict[str, Any]]:
        return [m for m in by_act.get(code, []) if m["token"] == token and (column is None or m["column"] == column)]

    # start markers: only start targets; every start target has 【开始事件】 in inputs
    for code in dg.get("start_targets") or []:
        if not have(code, "开始事件", "inputs"):
            issues.append({"code": code, "kind": "missing_start_marker", "token": "开始事件",
                           "message": f"活动 {code} 为图起点但输入缺少【开始事件】"})
    for code, mks in by_act.items():
        if any(m["token"] == "开始事件" for m in mks) and code not in set(dg.get("start_targets") or []):
            issues.append({"code": code, "kind": "unexpected_start_marker", "token": "开始事件",
                           "message": f"活动 {code} 不是图起点却含【开始事件】"})

    # upstream / downstream / call-scene placement
    upstream = dict(dg.get("upstream") or {})
    downstream = dict(dg.get("downstream") or {})
    for code in upstream:
        if not have(code, "上游流程", "inputs"):
            issues.append({"code": code, "kind": "missing_upstream_marker", "token": "上游流程"})
        if not have(code, "触发/调用场景", "inputs"):
            issues.append({"code": code, "kind": "missing_call_scene_marker", "token": "触发/调用场景",
                           "column": "inputs"})
    for code in downstream:
        if not have(code, "下游流程", "outputs"):
            issues.append({"code": code, "kind": "missing_downstream_marker", "token": "下游流程"})
        if not have(code, "触发/调用场景", "outputs"):
            issues.append({"code": code, "kind": "missing_call_scene_marker", "token": "触发/调用场景",
                           "column": "outputs"})
    for mk in markers:
        if mk["token"] == "上游流程" and mk["code"] not in upstream:
            issues.append({"code": mk["code"], "kind": "unexpected_upstream_marker", "token": "上游流程",
                           "message": f"活动 {mk['code']} 非上游接入活动却含【上游流程】"})
        if mk["token"] == "下游流程" and mk["code"] not in downstream:
            issues.append({"code": mk["code"], "kind": "unexpected_downstream_marker", "token": "下游流程",
                           "message": f"活动 {mk['code']} 非下游出口活动却含【下游流程】"})
        if mk["token"] == "触发/调用场景":
            # the canonical description may repeat the column marker lines
            # (loader appends them); the activity/column pairing still has to match.
            allowed = (mk["code"] in upstream and mk["column"] in ("inputs", "description")) or \
                      (mk["code"] in downstream and mk["column"] in ("outputs", "description"))
            if not allowed:
                issues.append({"code": mk["code"], "kind": "unexpected_call_scene_marker", "token": "触发/调用场景",
                               "column": mk["column"]})

    # end rule: single owner == diagram end activity, in description
    end_owners = [m for m in markers if m["token"] == "结束规则"]
    end_codes = set(dg.get("end_codes") or [])
    if len(end_owners) != 1:
        issues.append({"kind": "end_rule_not_unique", "count": len(end_owners),
                       "owners": [m["code"] for m in end_owners]})
    for m in end_owners:
        if m["code"] not in end_codes:
            issues.append({"code": m["code"], "kind": "end_rule_wrong_owner", "token": "结束规则",
                           "expected_codes": sorted(end_codes)})
        if m["column"] != "description":
            issues.append({"code": m["code"], "kind": "end_rule_wrong_column", "token": "结束规则",
                           "column": m["column"]})
        if not m["value_present"] and not _end_rule_text(m, acts):
            issues.append({"code": m["code"], "kind": "end_rule_unpaired", "token": "结束规则"})
    for code in end_codes:
        if not have(code, "结束规则", "description"):
            issues.append({"code": code, "kind": "missing_end_rule", "token": "结束规则"})

    # compare marker values with diagram labels
    value_mismatches: list[dict[str, Any]] = []
    for code, exp in upstream.items():
        for token in ("上游流程", "触发/调用场景"):
            got = [m["value"] for m in have(code, token, "inputs")]
            if got and exp.get(token) and any(v != exp[token] for v in got):
                value_mismatches.append({"code": code, "token": token, "expected": exp[token], "actual": got})
    for code, exp in downstream.items():
        for token in ("下游流程", "触发/调用场景"):
            got = [m["value"] for m in have(code, token, "outputs")]
            if got and exp.get(token) and any(v != exp[token] for v in got):
                value_mismatches.append({"code": code, "token": token, "expected": exp[token], "actual": got})
    # end rule value vs end node
    end_value = ""
    for m in end_owners:
        if not m["value"]:
            # value may continue on the same line; recover raw line
            pass
    for code in end_codes:
        a = acts.get(code)
        if a is not None:
            seg_text = a.description or ""
            for ln in _LINE_SPLIT_RE.split(seg_text):
                s = ln.strip()
                if s.startswith("【结束规则】"):
                    end_value = s[len("【结束规则】"):].strip()
    end_keywords = [k for k in (dg.get("end_keywords") or []) if k]
    if end_value and end_keywords:
        missing = [k for k in end_keywords if k not in end_value]
        if missing:
            value_mismatches.append({"code": sorted(end_codes)[0] if end_codes else "", "token": "结束规则",
                                     "expected_keywords": end_keywords, "missing": missing, "actual": end_value})
    issues.extend({**vm, "kind": "marker_value_mismatch",
                   "message": f"活动 {vm['code']} 的【{vm['token']}】值与图节点不一致"} for vm in value_mismatches)
    return {
        "ok": not issues,
        "issues": issues,
        "markers": markers,
        "marker_count": len(markers),
        "diagram": dg,
        "end_rule_value": end_value,
        "value_mismatches": value_mismatches,
    }


def _basic_marker_issues(model: Any, markers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Diagram-independent marker checks: vocabulary, standalone, pairing, code refs."""
    issues: list[dict[str, Any]] = []
    acts = {a.code: a for a in model.activities}
    for mk in markers:
        tag = {"code": mk["code"], "column": mk["column"], "line": mk["line"], "token": mk["token"]}
        if not mk["in_vocab"]:
            issues.append({**tag, "kind": "undefined_marker",
                           "message": f"活动 {mk['code']} {mk['column']} 出现非词表标记【{mk['token']}】"})
            continue
        if not mk["standalone"]:
            issues.append({**tag, "kind": "marker_not_standalone",
                           "message": f"活动 {mk['code']} {mk['column']} 的【{mk['token']}】未独占行/独立条目"})
        if not mk["value_present"]:
            issues.append({**tag, "kind": "marker_unpaired",
                           "message": f"活动 {mk['code']} {mk['column']} 的【{mk['token']}】缺少成对值"})
    # self reference / dangling code references (ignore marker tokens/values)
    for a in model.activities:
        text = "\n".join([_strip_marker_lines(a.description or "")] + [str(x) for x in (a.inputs or [])]
                         + [str(x) for x in (a.outputs or [])])
        refs = {c for c in _CODE_REF_RE.findall(text) if c != a.code}
        for m in _CODE_REF_RE.finditer(text):
            if m.group(1) != a.code:
                continue
            prefix = text[max(0, m.start() - 8):m.start()]
            if re.search(r"不|无需|非|不得|避免|取消|未|免于", prefix):
                continue  # negated mention like "不发起001" describes skipping this activity
            issues.append({"code": a.code, "kind": "self_reference", "ref": a.code,
                           "message": f"活动 {a.code} 描述自指自身编号 {a.code}",
                           "context": text[max(0, m.start() - 12):m.end() + 12]})
        for c in sorted(refs):
            if c not in acts:
                issues.append({"code": a.code, "kind": "dangling_code_reference", "ref": c,
                               "message": f"活动 {a.code} 引用了不存在的活动编号 {c}"})
    return issues


def validate_marker_syntax(model: Any) -> dict[str, Any]:
    """Diagram-independent marker check (used when no flow graph is captured)."""
    collected = collect_markers(model)
    markers = collected["markers"]
    issues = _basic_marker_issues(model, markers)
    return {"ok": not issues, "issues": issues, "markers": markers,
            "marker_count": len(markers)}


def _strip_marker_lines(text: str) -> str:
    return "\n".join(ln for ln in _LINE_SPLIT_RE.split(str(text or "")) if not _BRACKET_RE.match(ln.strip()))


def _end_rule_text(mk: Mapping[str, Any], acts: Mapping[str, Any]) -> str:
    a = acts.get(mk.get("code", ""))
    if a is None:
        return ""
    for ln in _LINE_SPLIT_RE.split(a.description or ""):
        s = ln.strip()
        if s.startswith("【结束规则】"):
            return s[len("【结束规则】"):].strip()
    return ""


def validate_end_and_downstream(model: Any, *, flowspec: Mapping[str, Any] | None = None,
                                diagram: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Assertion-focused view: unique end owner/downstream/upstream/start markers."""
    full = validate_markers(model, flowspec=flowspec, diagram=diagram)
    issues = full["issues"]
    kinds = {i.get("kind") for i in issues}
    end_kinds = {"end_rule_not_unique", "end_rule_wrong_owner", "end_rule_wrong_column", "missing_end_rule", "end_rule_unpaired"}
    down_kinds = {"unexpected_downstream_marker", "missing_downstream_marker", "unexpected_call_scene_marker", "missing_call_scene_marker"}
    start_kinds = {"missing_start_marker", "unexpected_start_marker"}
    return {
        "ok": not issues,
        "issues": issues,
        "end_rule_ok": not (kinds & end_kinds),
        "downstream_ok": not (kinds & down_kinds),
        "start_ok": not (kinds & start_kinds),
        "diagram": full["diagram"],
        "markers": full["markers"],
        "end_rule_value": full["end_rule_value"],
    }


# ---------------------------------------------------------------------------
# In-memory mutation helpers (negative controls; never touch source files)
# ---------------------------------------------------------------------------

def set_activity_description(model: Any, code: str, description: str) -> Any:
    import copy
    mm = copy.deepcopy(model)
    for a in mm.activities:
        if a.code == code:
            a.description = description
            break
    return mm


def inject_marker(model: Any, code: str, column: str, item: str, *, replace: bool = False) -> Any:
    """Return a deep copy with a marker item injected in description/inputs/outputs."""
    import copy
    mm = copy.deepcopy(model)
    for a in mm.activities:
        if a.code != code:
            continue
        if column == "description":
            a.description = (item if replace else ((a.description or "") + "\n" + item))
        else:
            cur = list(getattr(a, column) or [])
            if replace:
                setattr(a, column, [item])
            else:
                cur.append(item)
                setattr(a, column, cur)
        break
    return mm
