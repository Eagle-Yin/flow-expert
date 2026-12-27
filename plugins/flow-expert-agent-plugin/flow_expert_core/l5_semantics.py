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

from .activity_codes import InvalidActivityCode, normalize_activity_code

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
    """Every end activity carries 【结束规则】 in description; ends may share text."""
    acts = sorted(model.activities, key=lambda x: x.seq)
    start_targets, end_codes = _activity_topology(model)
    if not end_codes:
        end_codes = [acts[-1].code] if acts else []
    end_set = set(end_codes)
    owners = []
    for a in acts:
        text = "\n".join([a.description or ""] + [str(x) for x in (a.inputs or [])] + [str(x) for x in (a.outputs or [])])
        if "【结束规则】" in text:
            owners.append({"code": a.code, "in_description": "【结束规则】" in (a.description or "")})
    owner_codes = {o["code"] for o in owners}
    desc_owners = {o["code"] for o in owners if o["in_description"]}
    ok = (
        bool(end_set)
        and owner_codes <= end_set
        and end_set <= desc_owners
    )
    return {"ok": ok, "owners": owners, "expected_codes": sorted(end_set),
            "expected_code": sorted(end_set)[0] if len(end_set) == 1 else None}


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

_LEGACY_NODE_KINDS = frozenset({"act", "term", "hex", "ext", "evt", "and"})
_EXTERNAL_NODE_KINDS = frozenset({"ext", "external_process", "external", "upstream", "downstream"})
_STOP_TRAVERSE_KINDS = frozenset({
    "act", "activity", "ext", "external_process", "external", "upstream", "downstream",
    "start", "end", "terminate", "pause", "term",
})
_GENERIC_END_KEYWORDS = frozenset({"结束", "流程", "流程结束", "结束节点", "流程结束节点", "终止", "完成", "办结"})


def _obj_field(obj: Any, name: str, default: Any = None) -> Any:
    """Read a field from a mapping/dataclass, checking ``extras`` as fallback."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        val = obj.get(name)
        if val not in (None, ""):
            return val
        extras = obj.get("extras")
        if isinstance(extras, Mapping) and extras.get(name) not in (None, ""):
            return extras.get(name)
        return default
    val = getattr(obj, name, None)
    if val not in (None, ""):
        return val
    extras = getattr(obj, "extras", None)
    if isinstance(extras, Mapping) and extras.get(name) not in (None, ""):
        return extras.get(name)
    return default


def _node_id(n: Any) -> str:
    return str(_obj_field(n, "node_id") or _obj_field(n, "id") or "").strip()


def _node_kind(n: Any) -> str:
    return str(_obj_field(n, "kind") or _obj_field(n, "type") or "").strip()


def _node_name(n: Any) -> str:
    return str(_obj_field(n, "name") or _obj_field(n, "label") or "").strip()


def _edge_source(e: Any) -> str:
    return str(_obj_field(e, "source_node_id") or _obj_field(e, "from") or _obj_field(e, "source") or "").strip()


def _edge_target(e: Any) -> str:
    return str(_obj_field(e, "target_node_id") or _obj_field(e, "to") or _obj_field(e, "target") or "").strip()


def _edge_kind(e: Any) -> str:
    return str(_obj_field(e, "kind") or _obj_field(e, "type") or "").strip()


def _edge_trigger(e: Any) -> str:
    return str(_obj_field(e, "condition") or _obj_field(e, "label") or "").strip()


def _end_keywords_from_name(end_name: str) -> list[str]:
    text = str(end_name or "").strip()
    text = re.sub(r"^(流程)?结束(节点)?", "", text)
    text = re.sub(r"^[：:、\s]+", "", text)
    text = re.sub(r"[（）()]", "", text)
    keywords: list[str] = []
    for raw in re.split(r"[、，,；;和及并\s]+", text):
        k = raw.strip()
        if not k:
            continue
        k2 = re.sub(r"(完成|后)$", "", k)
        k2 = re.sub(r"^完成", "", k2)
        if len(k2) >= 2 and k2 not in _GENERIC_END_KEYWORDS:
            keywords.append(k2)
    return keywords


def _activity_alias_map(model: Any) -> dict[str, str]:
    """Map activity codes / ids / unique names to canonical activity codes."""
    aliases: dict[str, str] = {}
    name_counts: dict[str, int] = {}
    for a in getattr(model, "activities", []) or []:
        code = str(getattr(a, "code", "") or "")
        if not code:
            continue
        aliases[code] = code
        aid = str(getattr(a, "id", "") or "")
        if aid:
            aliases[aid] = code
        nm = str(getattr(a, "name", "") or "").strip()
        if nm:
            name_counts[nm] = name_counts.get(nm, 0) + 1
    for a in getattr(model, "activities", []) or []:
        code = str(getattr(a, "code", "") or "")
        nm = str(getattr(a, "name", "") or "").strip()
        if code and nm and name_counts.get(nm) == 1:
            aliases.setdefault(nm, code)
    return aliases


def _activity_node_mapping(model: Any, nodes: Iterable[Any] | None = None) -> dict[str, str]:
    aliases = _activity_alias_map(model)
    acts = {str(getattr(a, "code", "") or "") for a in (getattr(model, "activities", []) or [])}
    ids_to_code = {str(a.id): str(a.code) for a in (getattr(model, "activities", []) or []) if getattr(a, "id", "")}
    mapping: dict[str, str] = dict(aliases)
    if nodes is None:
        nodes = getattr(model, "flow_nodes", []) or []
    for n in nodes:
        nid = _node_id(n)
        if not nid:
            continue
        kind = _node_kind(n).lower()
        ref = str(_obj_field(n, "activity_ref") or "").strip()
        if kind not in ("activity", "act", ""):
            continue
        code = ""
        if nid in acts:
            code = nid
        elif ref in acts:
            code = ref
        elif ref in ids_to_code:
            code = ids_to_code[ref]
        elif nid in ids_to_code:
            code = ids_to_code[nid]
        if code:
            mapping[nid] = code
    return mapping


def _activity_topology(model: Any) -> tuple[list[str], list[str]]:
    """Derive graph entry/exit activities from activity reachability.

    Traverses intermediate non-activity nodes (hex/evt/and/gateways) but never
    walks through external processes or start/end anchors.  An activity is a
    start when no *other* activity can reach it, and an end when it cannot
    reach any *other* activity.  Multiple roots/leaves are supported; no
    process/activity name is invented from order or numbering.
    """
    activities = list(getattr(model, "activities", []) or [])
    acts = {str(getattr(a, "code", "") or "") for a in activities}
    if not acts:
        return [], []
    nodes = list(getattr(model, "flow_nodes", []) or [])
    node_by_id = {_node_id(n): n for n in nodes if _node_id(n)}
    mapping = _activity_node_mapping(model, nodes)
    edges = list(getattr(model, "flow_edges", []) or [])
    out_adj: dict[str, set[str]] = {}
    in_adj: dict[str, set[str]] = {}
    for e in edges:
        s, t = _edge_source(e), _edge_target(e)
        if not s or not t:
            continue
        out_adj.setdefault(s, set()).add(t)
        in_adj.setdefault(t, set()).add(s)
    node_sets: dict[str, set[str]] = {c: set() for c in acts}
    for nid, code in mapping.items():
        if code in acts:
            node_sets[code].add(nid)

    def can_reach_other(origin: str, start_nodes: set[str], adj: Mapping[str, set[str]]) -> bool:
        stack = list(start_nodes)
        seen: set[str] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            for nxt in adj.get(cur, ()):
                if nxt == cur:
                    continue
                if nxt in mapping and mapping[nxt] in acts:
                    if mapping[nxt] != origin:
                        return True
                    continue
                node = node_by_id.get(nxt)
                if node is None:
                    continue
                if _node_kind(node).lower() in _STOP_TRAVERSE_KINDS:
                    continue
                stack.append(nxt)
        return False

    start_targets: list[str] = []
    end_codes: list[str] = []
    for code in sorted(acts):
        origin_nodes = node_sets.get(code, set())
        if not can_reach_other(code, origin_nodes, in_adj):
            start_targets.append(code)
        if not can_reach_other(code, origin_nodes, out_adj):
            end_codes.append(code)
    return start_targets, end_codes


def _as_ref_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in re.split(r"[,，、；;\s]+", str(value).strip()) if p.strip()]


def _resolve_activity_code(model: Any, raw: Any) -> str:
    """Resolve an explicit interface activity reference to the model's code.

    Accepts canonical two-digit codes, the legacy three-digit / ``A01``
    spellings and the activity ``id`` values.  Never guesses from order.
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    aliases = _activity_alias_map(model)
    if text in aliases:
        return aliases[text]
    low = text.lower()
    for key, code in aliases.items():
        if str(key).lower() == low:
            return code
    try:
        canonical = normalize_activity_code(text)
    except InvalidActivityCode:
        return ""
    for act in getattr(model, "activities", []) or []:
        code = str(getattr(act, "code", "") or "")
        if not code:
            continue
        try:
            if normalize_activity_code(code) == canonical:
                return code
        except InvalidActivityCode:
            continue
    return ""


def _extras_of(obj: Any) -> Mapping[str, Any]:
    if isinstance(obj, Mapping):
        value = obj.get("extras")
    else:
        value = getattr(obj, "extras", None)
    return value if isinstance(value, Mapping) else {}


def _pick_str(mapping: Mapping[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        value = mapping.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _pick_raw(mapping: Mapping[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if mapping.get(key) is not None:
            return mapping.get(key)
    return None


def _names_list(mapping: Mapping[str, Any], single_keys: Iterable[str],
                list_keys: Iterable[str]) -> list[str]:
    names: list[str] = []
    single = _pick_str(mapping, single_keys)
    if single:
        names.append(single)
    for key in list_keys:
        value = mapping.get(key)
        if isinstance(value, (list, tuple, set)):
            names.extend(str(v).strip() for v in value if str(v).strip())
        elif isinstance(value, str) and value.strip():
            names.append(value.strip())
    return list(dict.fromkeys(names))


def _upstream_pairs(entry: Any) -> list[tuple[str, str]]:
    if not isinstance(entry, Mapping):
        return []
    pairs: list[tuple[str, str]] = []
    raw_pairs = entry.get("pairs")
    if isinstance(raw_pairs, (list, tuple)):
        for item in raw_pairs:
            if not isinstance(item, Mapping):
                continue
            name = _pick_str(item, ("上游流程", "name", "process_name"))
            trig = _pick_str(item, ("触发/调用场景", "event", "trigger_scene", "trigger_event"))
            if name or trig:
                pairs.append((name, trig))
    if not pairs:
        name = _pick_str(entry, ("上游流程", "name", "process_name"))
        trig = _pick_str(entry, ("触发/调用场景", "event", "trigger_scene", "trigger_event"))
        if name or trig:
            pairs.append((name, trig))
    return list(dict.fromkeys(pairs))


def _downstream_pairs(entry: Any) -> list[tuple[str, str]]:
    if not isinstance(entry, Mapping):
        return []
    names: list[str] = []
    for key in ("processes", "names", "下游流程列表"):
        value = entry.get(key)
        if isinstance(value, (list, tuple, set)):
            names = [str(v).strip() for v in value if str(v).strip()]
            if names:
                break
    if not names:
        single = _pick_str(entry, ("下游流程", "name", "process_name"))
        if single:
            names = [single]
    events = entry.get("events")
    if isinstance(events, (list, tuple, set)):
        event_list = [str(v).strip() for v in events if str(v).strip()]
    else:
        event_list = []
    if not event_list:
        event = _pick_str(entry, ("event", "触发/调用场景", "trigger_scene", "trigger_event"))
        event_list = [event] if event else [""]
    pairs: list[tuple[str, str]] = []
    for name in names:
        for event in event_list:
            if name or event:
                pairs.append((name, event))
    return list(dict.fromkeys(pairs))


def _finalize_upstream(acc: Mapping[str, list[tuple[str, str]]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for code, raw_pairs in acc.items():
        pairs = list(dict.fromkeys(raw_pairs))
        if not pairs:
            continue
        first_name, first_trig = pairs[0]
        if len(pairs) == 1:
            out[code] = {"上游流程": first_name, "触发/调用场景": first_trig}
        else:
            out[code] = {
                "上游流程": first_name,
                "触发/调用场景": first_trig,
                "pairs": [{"上游流程": n, "触发/调用场景": t} for n, t in pairs],
            }
    return out


def _finalize_downstream(acc: Mapping[str, list[tuple[str, str]]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for code, raw_pairs in acc.items():
        pairs = list(dict.fromkeys(raw_pairs))
        names = list(dict.fromkeys(n for n, _ in pairs if n))
        events = list(dict.fromkeys(e for _, e in pairs if e))
        if not names and not events:
            continue
        event = events[0] if events else ""
        if len(names) <= 1:
            entry: dict[str, Any] = {
                "下游流程": names[0] if names else "",
                "触发/调用场景": event,
            }
        else:
            entry = {
                "下游流程": names[0],
                "触发/调用场景": event,
                "event": event,
                "processes": names,
                "names": list(names),
                "下游流程列表": list(names),
            }
        if len(events) > 1:
            entry["events"] = events
        out[code] = entry
    return out


def _upstream_fanout(upstream: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], set[str]] = {}
    for code, exp in upstream.items():
        for name, trig in _upstream_pairs(exp):
            if not name and not trig:
                continue
            groups.setdefault((name, trig), set()).add(str(code))
    return [
        {"上游流程": name, "触发/调用场景": trig, "targets": sorted(codes)}
        for (name, trig), codes in groups.items() if len(codes) > 1
    ]


def _merge_metadata_expectations(dg: dict[str, Any], model: Any) -> dict[str, Any]:
    """Fill expectations from explicit upstream/downstream metadata only.

    Sources are ``upstream_downstream`` and the confirmed interface structure
    ``diagram_confirmed_interfaces`` found on the model, process or flowchart
    extras.  Values come from the caller/model; nothing is guessed.  A shared
    downstream event fans out to every listed downstream process (never
    overwritten by a single dict slot).
    """
    aliases = _activity_alias_map(model)
    ud_sources: list[Mapping[str, Any]] = []
    confirmed_sources: list[Mapping[str, Any]] = []
    upstream_issues: list[dict[str, Any]] = []

    def add_ud(value: Any) -> None:
        if isinstance(value, Mapping) and all(value is not x for x in ud_sources):
            ud_sources.append(value)

    def add_confirmed(value: Any) -> None:
        if isinstance(value, Mapping) and all(value is not x for x in confirmed_sources):
            confirmed_sources.append(value)

    process = getattr(model, "process", None)
    if process is not None:
        add_ud(_obj_field(process, "upstream_downstream"))
        add_ud(_extras_of(process).get("upstream_downstream"))
        add_confirmed(_obj_field(process, "diagram_confirmed_interfaces"))
        add_confirmed(_extras_of(process).get("diagram_confirmed_interfaces"))
    mex = _extras_of(model)
    add_ud(mex.get("upstream_downstream"))
    add_confirmed(mex.get("diagram_confirmed_interfaces"))
    nested = mex.get("extras")
    if isinstance(nested, Mapping):
        add_ud(nested.get("upstream_downstream"))
        add_confirmed(nested.get("diagram_confirmed_interfaces"))
    flowchart_candidates = [mex.get("flowchart"), getattr(model, "flowchart", None)]
    if isinstance(mex.get("extras"), Mapping):
        flowchart_candidates.append(mex["extras"].get("flowchart"))
    for chart in flowchart_candidates:
        if chart is None:
            continue
        add_ud(_obj_field(chart, "upstream_downstream"))
        add_ud(_extras_of(chart).get("upstream_downstream"))
        if isinstance(chart, Mapping):
            add_confirmed(chart.get("diagram_confirmed_interfaces"))
        add_confirmed(_obj_field(chart, "diagram_confirmed_interfaces"))
        add_confirmed(_extras_of(chart).get("diagram_confirmed_interfaces"))

    up_acc: dict[str, list[tuple[str, str]]] = {}
    down_acc: dict[str, list[tuple[str, str]]] = {}

    def add_up(code: str, name: str, trig: str) -> None:
        pair = (name, trig)
        lst = up_acc.setdefault(code, [])
        if pair not in lst:
            lst.append(pair)

    def add_down(code: str, name: str, trig: str) -> None:
        pair = (name, trig)
        lst = down_acc.setdefault(code, [])
        if pair not in lst:
            lst.append(pair)

    for code, entry in (dg.get("upstream") or {}).items():
        for name, trig in _upstream_pairs(entry):
            if code:
                add_up(str(code), name, trig)
    for code, entry in (dg.get("downstream") or {}).items():
        for name, trig in _downstream_pairs(entry):
            if code:
                add_down(str(code), name, trig)

    for ud in ud_sources:
        for up in ud.get("upstream") or []:
            if not isinstance(up, Mapping):
                continue
            name = _pick_str(up, ("process_name", "name", "upstream_process", "process"))
            trig = _pick_str(up, ("trigger_scene", "trigger_event", "trigger",
                                  "scene", "event"))
            raw = _pick_raw(up, ("flows_to", "flow_to", "activities", "activity_codes",
                                 "target_activity", "target_codes", "target", "activity"))
            targets = [aliases[r] for r in _as_ref_list(raw) if r in aliases]
            if not targets:
                targets = [c for c in (_resolve_activity_code(model, r)
                                       for r in _as_ref_list(raw)) if c]
            if not name or not targets:
                continue
            for code in dict.fromkeys(targets):
                add_up(code, name, trig)
        for down in ud.get("downstream") or []:
            if not isinstance(down, Mapping):
                continue
            names = _names_list(
                down,
                ("process_name", "name", "downstream_process", "process"),
                ("processes", "names", "下游流程列表", "downstream_processes"),
            )
            trig = _pick_str(down, ("trigger_scene", "trigger_event", "trigger",
                                    "scene", "event"))
            raw = _pick_raw(down, ("triggered_by", "from_activity", "activities",
                                   "activity_codes", "source_activity", "source_codes",
                                   "source", "activity"))
            sources = [aliases[r] for r in _as_ref_list(raw) if r in aliases]
            if not sources:
                sources = [c for c in (_resolve_activity_code(model, r)
                                       for r in _as_ref_list(raw)) if c]
            if not names or not sources:
                continue
            for code in dict.fromkeys(sources):
                for name in names:
                    add_down(code, name, trig)

    for ci in confirmed_sources:
        for side in ("upstream", "downstream"):
            entries = ci.get(side)
            if entries is None:
                continue
            if not isinstance(entries, (list, tuple)):
                upstream_issues.append({
                    "kind": "invalid_interface_expectation", "side": side,
                    "message": f"diagram_confirmed_interfaces.{side} 必须为列表",
                })
                continue
            for idx, item in enumerate(entries, 1):
                if not isinstance(item, Mapping):
                    upstream_issues.append({
                        "kind": "invalid_interface_expectation", "side": side, "index": idx,
                        "message": f"diagram_confirmed_interfaces.{side}[{idx}] 必须为对象",
                    })
                    continue
                event = _pick_str(item, ("event", "trigger_scene", "trigger_event",
                                         "trigger", "condition", "scene"))
                raw_act = _pick_raw(
                    item,
                    ("activity", "flows_to", "flow_to", "activities", "activity_codes",
                     "target_activity", "target_codes", "target", "triggered_by",
                     "from_activity", "source_activity", "source_codes", "source"),
                )
                raw_refs = _as_ref_list(raw_act)
                codes = list(dict.fromkeys(c for c in (_resolve_activity_code(model, r)
                                                       for r in raw_refs) if c))
                unknown = [r for r in raw_refs if not _resolve_activity_code(model, r)]
                if side == "upstream":
                    name = _pick_str(item, ("name", "process_name", "upstream_process", "process"))
                    if not name or not event or not codes:
                        upstream_issues.append({
                            "kind": "invalid_interface_expectation", "side": side, "index": idx,
                            "message": ("diagram_confirmed_interfaces.upstream 条目必须包含非空 "
                                        "name、event 与可解析的 activity"),
                            "unknown_activity": unknown,
                        })
                        continue
                    for code in codes:
                        add_up(code, name, event)
                else:
                    names = _names_list(
                        item,
                        ("name", "process_name", "downstream_process", "process"),
                        ("processes", "names", "下游流程列表", "downstream_processes"),
                    )
                    if not names or not event or not codes:
                        upstream_issues.append({
                            "kind": "invalid_interface_expectation", "side": side, "index": idx,
                            "message": ("diagram_confirmed_interfaces.downstream 条目必须包含非空 "
                                        "下游流程名、event 与可解析的 activity"),
                            "unknown_activity": unknown,
                        })
                        continue
                    for code in codes:
                        for name in names:
                            add_down(code, name, event)
                if unknown:
                    upstream_issues.append({
                        "kind": "invalid_interface_expectation", "side": side, "index": idx,
                        "message": (f"diagram_confirmed_interfaces.{side}[{idx}] 的 activity "
                                    f"无法解析到现有活动: {unknown}"),
                        "unknown_activity": unknown,
                    })

    upstream = _finalize_upstream(up_acc)
    downstream = _finalize_downstream(down_acc)
    dg["upstream"] = upstream
    dg["downstream"] = downstream
    existing_issues = dg.get("interface_issues")
    dg["interface_issues"] = (list(existing_issues) if isinstance(existing_issues, list) else []) + upstream_issues
    dg["upstream_fanout"] = _upstream_fanout(upstream)
    return dg


def _empty_diagram() -> dict[str, Any]:
    return {
        "start_targets": [], "upstream": {}, "downstream": {}, "end_codes": [],
        "end_node_name": "", "end_keywords": [], "upstream_fanout": [],
    }


def _flow2_diagram(model: Any) -> dict[str, Any]:
    nodes = list(getattr(model, "flow_nodes", []) or [])
    edges = list(getattr(model, "flow_edges", []) or [])
    by_id = {}
    for n in nodes:
        nid = _node_id(n)
        if nid:
            by_id[nid] = n

    def _kind(nid: str) -> str:
        return _node_kind(by_id.get(nid))

    def _name(nid: str) -> str:
        return _node_name(by_id.get(nid))

    # Legacy/baseline FlowModels store the graph in the flowspec vocabulary
    # (act/term/hex/ext/evt/and).  Normalize that representation into the same
    # shape as ``_flowspec_diagram`` so marker expectations derive from the
    # actual graph instead of silently producing empty expectations.
    all_kinds = {_node_kind(n) for n in nodes}
    # Legacy flow2 graphs freely mix canonical "activity" nodes with legacy
    # term/hex/evt/ext/gateway nodes. Normalize the whole graph whenever any
    # legacy kind is present, instead of only when every node is legacy.
    if nodes and (all_kinds & _LEGACY_NODE_KINDS):
        node_kind_by_id: dict[str, str] = {}
        for n in nodes:
            nid = _node_id(n)
            raw_kind = _kind(nid)
            node_kind_by_id[nid] = "act" if raw_kind in ("act", "activity") else raw_kind
        incoming_ids: dict[str, list[str]] = {}
        outgoing_ids: dict[str, list[str]] = {}
        for e in edges:
            ef = _edge_source(e)
            et = _edge_target(e)
            outgoing_ids.setdefault(ef, []).append(et)
            incoming_ids.setdefault(et, []).append(ef)
        fs_nodes: list[dict[str, Any]] = []
        for n in nodes:
            nid = _node_id(n)
            raw_kind = _kind(nid)
            kind = node_kind_by_id[nid]
            nd: dict[str, Any] = {"id": nid, "type": kind, "label": _name(nid)}
            extras = _obj_field(n, "extras", {}) or {}
            if isinstance(extras, Mapping):
                nd.update(extras)
            direction = str(nd.get("direction") or "").lower()
            if raw_kind == "ext" and not nd.get("band"):
                # Old flow2 exports had no band/iface attributes; derive the
                # interface side from the actual graph incidence.
                if direction in ("upstream", "up"):
                    nd["band"] = "up"
                elif direction in ("downstream", "down"):
                    nd["band"] = "down"
                else:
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
            f = _edge_source(e)
            t = _edge_target(e)
            ed: dict[str, Any] = {
                "f": f, "t": t, "kind": _edge_kind(e),
                "label": str(_obj_field(e, "label") or _obj_field(e, "condition") or ""),
            }
            extras = _obj_field(e, "extras", {}) or {}
            if isinstance(extras, Mapping):
                ed.update(extras)
            fs_edges.append(ed)
        dg = _flowspec_diagram(model, {"nodes": fs_nodes, "edges": fs_edges})
        if getattr(model, "activities", None):
            start_targets, end_codes = _activity_topology(model)
            dg["start_targets"] = start_targets
            dg["end_codes"] = end_codes
        else:
            dg.setdefault("upstream_fanout", [])
        return _merge_metadata_expectations(dg, model)

    acts = {str(getattr(a, "code", "") or "") for a in (getattr(model, "activities", []) or [])}
    mapping = _activity_node_mapping(model, nodes)
    dg = _empty_diagram()
    start_targets, end_codes = _activity_topology(model)
    dg["start_targets"] = start_targets
    dg["end_codes"] = end_codes
    end_name = ""

    def node_dir(n: Any) -> str:
        d = str(_obj_field(n, "direction") or _obj_field(n, "band") or "").strip().lower()
        if d in ("upstream", "up"):
            return "up"
        if d in ("downstream", "down"):
            return "down"
        return ""

    for n in nodes:
        kind = _node_kind(n).lower()
        if kind in ("end", "terminate"):
            end_name = _node_name(n) or end_name
    dg["end_node_name"] = end_name
    dg["end_keywords"] = _end_keywords_from_name(end_name)
    up_acc: dict[str, list[tuple[str, str]]] = {}
    down_acc: dict[str, list[tuple[str, str]]] = {}
    for e in edges:
        f_raw, t_raw = _edge_source(e), _edge_target(e)
        f_node, t_node = by_id.get(f_raw), by_id.get(t_raw)
        f_kind = _node_kind(f_node).lower() if f_node is not None else ""
        t_kind = _node_kind(t_node).lower() if t_node is not None else ""
        f_dir, t_dir = node_dir(f_node), node_dir(t_node)
        ek = _edge_kind(e).lower()
        f_code = mapping.get(f_raw) or (f_raw if f_raw in acts else "")
        t_code = mapping.get(t_raw) or (t_raw if t_raw in acts else "")
        is_up_edge = ek == "external_in"
        is_down_edge = ek == "external_out"
        if f_kind in _EXTERNAL_NODE_KINDS and f_kind != "downstream" and f_dir != "down":
            if t_code and ek not in ("external_out",):
                is_up_edge = True
        if t_kind in _EXTERNAL_NODE_KINDS and t_kind != "upstream" and t_dir != "up":
            if f_code and ek not in ("external_in",):
                is_down_edge = True
        if is_up_edge and t_code:
            name = _node_name(f_node)
            trig = _edge_trigger(e)
            if name:
                pair = (name, trig)
                lst = up_acc.setdefault(t_code, [])
                if pair not in lst:
                    lst.append(pair)
        if is_down_edge and f_code:
            name = _node_name(t_node)
            trig = _edge_trigger(e)
            if name:
                pair = (name, trig)
                lst = down_acc.setdefault(f_code, [])
                if pair not in lst:
                    lst.append(pair)
    dg["upstream"] = _finalize_upstream(up_acc)
    dg["downstream"] = _finalize_downstream(down_acc)
    return _merge_metadata_expectations(dg, model)


def _flowspec_diagram(model: Any, flowspec: Mapping[str, Any]) -> dict[str, Any]:
    acts = {a.code for a in model.activities}
    nodes = {str(n.get("id")): n for n in (flowspec.get("nodes") or []) if isinstance(n, Mapping)}
    edges = [e for e in (flowspec.get("edges") or []) if isinstance(e, Mapping)]
    out_adj: dict[str, list[Mapping[str, Any]]] = {}
    for e in edges:
        out_adj.setdefault(str(e.get("f")), []).append(e)

    def is_act(node_id: str) -> bool:
        n = nodes.get(node_id) or {}
        return str(n.get("type")) in ("act", "activity")

    start_targets = []
    up_acc: dict[str, list[tuple[str, str]]] = {}
    down_acc: dict[str, list[tuple[str, str]]] = {}

    def add_up(target: str, name: str, trig: str) -> None:
        pair = (name, trig)
        lst = up_acc.setdefault(target, [])
        if pair not in lst:
            lst.append(pair)

    def add_down(source: str, name: str, trig: str) -> None:
        pair = (name, trig)
        lst = down_acc.setdefault(source, [])
        if pair not in lst:
            lst.append(pair)

    end_codes = []
    end_names: list[str] = []
    for e in edges:
        f, t = str(e.get("f")), str(e.get("t"))
        fn, tn = nodes.get(f) or {}, nodes.get(t) or {}
        # start: term node labelled 开始 -> act
        if is_act(t) and (
            str(fn.get("type")) == "start"
            or (str(fn.get("type")) == "term" and str(fn.get("label", "")).startswith("开始"))
            or str(e.get("kind") or "") == "start"
        ):
            start_targets.append(t)
        # downstream: act -> hex(iface=down / band=down) -> ext, or direct act -> ext
        if is_act(f):
            for e2 in out_adj.get(f, []):
                mid = str(e2.get("t"))
                mn = nodes.get(mid) or {}
                if str(mn.get("type")) == "hex":
                    for e3 in out_adj.get(mid, []):
                        dnode = nodes.get(str(e3.get("t"))) or {}
                        if str(dnode.get("type")) in ("ext", "external_process", "external", "downstream"):
                            trig = str(mn.get("label", "")).strip()
                            if not trig:
                                trig = str(e3.get("label") or e3.get("condition")
                                           or e2.get("label") or e2.get("condition") or "").strip()
                            dname = str(dnode.get("label") or dnode.get("name") or "").strip()
                            if dname:
                                add_down(f, dname, trig)
                            if str(mn.get("iface", "")) == "down" or str(mn.get("band", "")) == "down":
                                end_names.append(str(mn.get("label", "")))
                elif str(mn.get("type")) in ("ext", "external_process", "external", "downstream"):
                    dname = str(mn.get("label") or mn.get("name") or "").strip()
                    if dname:
                        add_down(f, dname, str(e2.get("label") or e2.get("condition") or "").strip())
        if is_act(f) and str(tn.get("type")) in ("term", "end") and not str(tn.get("label", "")).startswith("开始"):
            end_codes.append(f)
    # upstream: ext node with band=up -> (hex with iface=up) -> act, or direct -> act
    for nid, n in nodes.items():
        ntype = str(n.get("type"))
        if ntype not in ("ext", "external_process", "external", "upstream"):
            continue
        band = str(n.get("band") or n.get("direction") or "").lower()
        if ntype in ("ext", "external_process", "external") and band in ("down", "downstream"):
            continue
        label = str(n.get("label") or n.get("name") or "")
        parts = [p.strip(" ·") for p in label.split("\n") if p.strip()]
        proc = parts[0] if parts else label
        trig_from_ext = parts[1] if len(parts) > 1 else ""
        trig = trig_from_ext
        targets: list[str] = []
        for e2 in out_adj.get(nid, []):
            t2 = str(e2.get("t"))
            if is_act(t2):
                targets.append(t2)
                edge_trig = str(e2.get("label") or e2.get("condition") or "").strip()
                if edge_trig:
                    trig = edge_trig
                elif trig_from_ext:
                    trig = trig_from_ext
            elif str((nodes.get(t2) or {}).get("type")) == "hex":
                tn2 = nodes.get(t2) or {}
                e2_label = str(e2.get("label") or e2.get("condition") or "").strip()
                if e2_label.startswith("触发："):
                    trig = e2_label[len("触发："):].strip()
                elif tn2.get("label"):
                    trig = str(tn2.get("label"))
                for e3 in out_adj.get(t2, []):
                    t3 = str(e3.get("t"))
                    if is_act(t3):
                        targets.append(t3)
                        if not trig:
                            trig = str(e3.get("label") or e3.get("condition") or "").strip()
        if not proc:
            continue
        for target in dict.fromkeys(targets):
            add_up(target, proc, trig)
    upstream = _finalize_upstream(up_acc)
    downstream = _finalize_downstream(down_acc)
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
        "end_keywords": _end_keywords_from_name(end_label),
        "upstream_fanout": _upstream_fanout(upstream),
    }


def diagram_expectations(model: Any, flowspec: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Diagram-derived expected marker values for a FlowModel.

    ``flowspec`` is the legacy FlowSpec (``baseline['flowspec']``) used by the
    employee baseline; flow2 carries ``flow_nodes``/``flow_edges`` in-model.
    """
    if flowspec:
        return _merge_metadata_expectations(_flowspec_diagram(model, flowspec), model)
    if getattr(model, "flow_nodes", None) or getattr(model, "flow_edges", None):
        return _flow2_diagram(model)
    dg = _empty_diagram()
    if getattr(model, "activities", None):
        start_targets, end_codes = _activity_topology(model)
        dg["start_targets"] = start_targets
        dg["end_codes"] = end_codes
    return _merge_metadata_expectations(dg, model)


def validate_markers(model: Any, *, flowspec: Mapping[str, Any] | None = None,
                     diagram: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Full marker check: vocabulary, standalone line/item, pairing, placement, self-ref."""
    collected = collect_markers(model)
    markers = collected["markers"]
    issues: list[dict[str, Any]] = _basic_marker_issues(model, markers)
    acts = {a.code: a for a in model.activities}

    dg = dict(diagram or diagram_expectations(model, flowspec))
    start_targets = sorted({str(x) for x in (dg.get("start_targets") or []) if str(x)})
    upstream = dict(dg.get("upstream") or {})
    downstream = dict(dg.get("downstream") or {})
    end_codes = {str(x) for x in (dg.get("end_codes") or []) if str(x)}
    has_expectations = bool(start_targets or upstream or downstream or end_codes)
    if not has_expectations:
        issues.append({
            "kind": "missing_marker_expectations",
            "message": "无法从活动图/真实上下游元数据推导标记期望（期望为空不得按通过处理）",
        })
        return {
            "ok": not issues, "issues": issues, "markers": markers,
            "marker_count": len(markers), "diagram": dg,
            "syntax_only": False, "value_mismatches": [],
        }
    for iface_issue in dg.get("interface_issues") or []:
        if isinstance(iface_issue, Mapping):
            issues.append(dict(iface_issue))
    by_act: dict[str, list[dict[str, Any]]] = {}
    for mk in markers:
        by_act.setdefault(mk["code"], []).append(mk)

    def have(code: str, token: str, column: str | None = None) -> list[dict[str, Any]]:
        return [m for m in by_act.get(code, []) if m["token"] == token and (column is None or m["column"] == column)]

    start_set = set(start_targets)
    up_codes, down_codes = set(upstream), set(downstream)
    up_specs: dict[str, dict[str, Any]] = {}
    for code, exp in upstream.items():
        pairs = _upstream_pairs(exp)
        up_specs[code] = {
            "pairs": pairs,
            "names": list(dict.fromkeys(n for n, _ in pairs if n)),
            "trigs": list(dict.fromkeys(t for _, t in pairs if t)),
        }
    down_specs: dict[str, dict[str, Any]] = {}
    for code, exp in downstream.items():
        pairs = _downstream_pairs(exp)
        names = list(dict.fromkeys(n for n, _ in pairs if n))
        events = list(dict.fromkeys(e for _, e in pairs if e))
        down_specs[code] = {
            "pairs": pairs, "names": names, "events": events,
            "event": events[0] if events else "",
        }
        if len(events) > 1:
            issues.append({
                "code": code, "kind": "downstream_event_conflict", "token": "触发/调用场景",
                "column": "outputs", "events": events,
                "message": f"活动 {code} 的下游期望同时声明了多个共享触发事件: " + "、".join(events),
            })
    # start markers: only start targets; every start target has 【开始事件】 in inputs
    for code in start_targets:
        if not have(code, "开始事件", "inputs"):
            issues.append({"code": code, "kind": "missing_start_marker", "token": "开始事件",
                           "column": "inputs",
                           "message": f"活动 {code} 为图起点但输入缺少【开始事件】"})
    # upstream / downstream / call-scene presence in their canonical columns
    for code, spec in up_specs.items():
        if not have(code, "上游流程", "inputs"):
            issues.append({"code": code, "kind": "missing_upstream_marker", "token": "上游流程",
                           "column": "inputs",
                           "message": f"活动 {code} 有上游流程期望但输入缺少【上游流程】"})
        if not have(code, "触发/调用场景", "inputs"):
            issues.append({"code": code, "kind": "missing_call_scene_marker", "token": "触发/调用场景",
                           "column": "inputs",
                           "message": f"活动 {code} 有上游流程期望但输入缺少【触发/调用场景】"})
    for code, spec in down_specs.items():
        expected_names = spec["names"]
        actual_names = list(dict.fromkeys(
            m["value"] for m in have(code, "下游流程", "outputs") if m.get("value")
        ))
        if expected_names:
            for expected_name in expected_names:
                if expected_name not in actual_names:
                    issues.append({
                        "code": code, "kind": "missing_downstream_marker", "token": "下游流程",
                        "column": "outputs", "missing": expected_name, "expected": expected_names,
                        "message": f"活动 {code} 有下游流程期望但输出缺少【下游流程】{expected_name}",
                    })
        elif not have(code, "下游流程", "outputs"):
            issues.append({"code": code, "kind": "missing_downstream_marker", "token": "下游流程",
                           "column": "outputs",
                           "message": f"活动 {code} 有下游流程期望但输出缺少【下游流程】"})
        if not have(code, "触发/调用场景", "outputs"):
            issues.append({"code": code, "kind": "missing_call_scene_marker", "token": "触发/调用场景",
                           "column": "outputs",
                           "message": f"活动 {code} 有下游流程期望但输出缺少【触发/调用场景】"})

    # marker placement and unexpected owners
    for mk in markers:
        token, code, col = mk["token"], mk["code"], mk["column"]
        if token == "开始事件":
            if code not in start_set:
                issues.append({"code": code, "kind": "unexpected_start_marker", "token": token,
                               "column": col,
                               "message": f"活动 {code} 不是图起点却含【开始事件】"})
            elif col != "inputs":
                issues.append({"code": code, "kind": "marker_wrong_column", "token": token,
                               "column": col, "expected_column": "inputs",
                               "message": f"活动 {code} 的【开始事件】必须在输入列 inputs，当前在 {col}"})
        elif token == "上游流程":
            if code not in up_codes:
                issues.append({"code": code, "kind": "unexpected_upstream_marker", "token": token,
                               "column": col,
                               "message": f"活动 {code} 非上游接入活动却含【上游流程】"})
            elif col != "inputs":
                issues.append({"code": code, "kind": "marker_wrong_column", "token": token,
                               "column": col, "expected_column": "inputs",
                               "message": f"活动 {code} 的【上游流程】必须在输入列 inputs，当前在 {col}"})
        elif token == "下游流程":
            if code not in down_codes:
                issues.append({"code": code, "kind": "unexpected_downstream_marker", "token": token,
                               "column": col,
                               "message": f"活动 {code} 非下游出口活动却含【下游流程】"})
            elif col != "outputs":
                issues.append({"code": code, "kind": "marker_wrong_column", "token": token,
                               "column": col, "expected_column": "outputs",
                               "message": f"活动 {code} 的【下游流程】必须在输出列 outputs，当前在 {col}"})
            if code in down_codes and code not in end_codes:
                issues.append({"code": code, "kind": "downstream_on_non_end_activity", "token": token,
                               "column": col,
                               "message": f"活动 {code} 不是结束节点却写入了【下游流程】"})
        elif token == "触发/调用场景":
            allowed_input = code in up_codes and col == "inputs"
            allowed_output = code in down_codes and col == "outputs"
            if not (allowed_input or allowed_output):
                if code not in up_codes and code not in down_codes:
                    issues.append({"code": code, "kind": "unexpected_call_scene_marker", "token": token,
                                   "column": col,
                                   "message": f"活动 {code} 无上下游期望却含【触发/调用场景】"})
                else:
                    issues.append({"code": code, "kind": "marker_wrong_column", "token": token,
                                   "column": col, "expected_column": "inputs" if code in up_codes else "outputs",
                                   "message": f"活动 {code} 的【触发/调用场景】位置错误：当前在 {col}"})

    # end rule: every end activity carries it in description (multiple ends may
    # share the same rule text), never outputs/inputs instead of description.
    end_owners = [m for m in markers if m["token"] == "结束规则"]
    for code in sorted(end_codes):
        if not have(code, "结束规则", "description"):
            issues.append({"code": code, "kind": "missing_end_rule", "token": "结束规则",
                           "column": "description",
                           "message": f"活动 {code} 为结束活动但描述缺少【结束规则】"})
    desc_end_counts: dict[str, int] = {}
    for m in end_owners:
        if m["column"] == "description":
            code = m["code"]
            desc_end_counts[code] = desc_end_counts.get(code, 0) + 1
    for code, count in desc_end_counts.items():
        if count > 1:
            issues.append({"code": code, "kind": "duplicate_end_rule", "token": "结束规则",
                           "column": "description", "count": count,
                           "message": f"活动 {code} 的 description 中【结束规则】重复（{count} 次）"})
    for m in end_owners:
        code, col = m["code"], m["column"]
        if code not in end_codes:
            issues.append({"code": code, "kind": "end_rule_wrong_owner", "token": "结束规则",
                           "column": col, "expected_codes": sorted(end_codes),
                           "message": f"活动 {code} 不是结束活动却含【结束规则】"})
        if col != "description":
            issues.append({"code": code, "kind": "end_rule_wrong_column", "token": "结束规则",
                           "column": col,
                           "message": f"活动 {code} 的【结束规则】必须在 description，不得写入 {col}"})
        else:
            a = acts.get(code)
            lines = [ln.strip() for ln in _LINE_SPLIT_RE.split((a.description if a else "") or "") if ln.strip()]
            if not lines or not lines[-1].startswith("【结束规则】"):
                issues.append({"code": code, "kind": "end_rule_not_last", "token": "结束规则",
                               "column": col,
                               "message": f"活动 {code} 的【结束规则】必须位于 description 最后一行"})
        if not m["value_present"] and not _end_rule_text(m, acts):
            issues.append({"code": code, "kind": "end_rule_unpaired", "token": "结束规则",
                           "column": col, "message": f"活动 {code} 的【结束规则】缺少成对说明"})

    # one upstream trigger/call scene may flow to only one activity
    fanout_seen: set[tuple[str, str]] = set()
    for item in list(dg.get("upstream_fanout") or []) + _upstream_fanout(upstream):
        name = str(item.get("上游流程") or "").strip()
        trig = str(item.get("触发/调用场景") or "").strip()
        key = (name, trig)
        if key in fanout_seen:
            continue
        fanout_seen.add(key)
        targets = sorted(str(x) for x in (item.get("targets") or []))
        issues.append({
            "kind": "upstream_event_fanout", "token": "上游流程",
            "message": (f"上游流程『{name}』的触发/调用场景『{trig}』流向多个活动: "
                        + "、".join(targets)),
            "上游流程": name, "触发/调用场景": trig, "targets": targets,
        })
    marker_up_events: dict[tuple[str, str], set[str]] = {}
    for code, mks in by_act.items():
        names = [m["value"] for m in mks if m["token"] == "上游流程" and m["column"] == "inputs" and m["value"]]
        trigs = [m["value"] for m in mks if m["token"] == "触发/调用场景"
                 and m["column"] == "inputs" and m["value"]]
        for name in names:
            for trig in trigs:
                marker_up_events.setdefault((name, trig), set()).add(code)
    for (name, trig), codes in marker_up_events.items():
        if len(codes) > 1 and (name, trig) not in fanout_seen:
            fanout_seen.add((name, trig))
            targets = sorted(codes)
            issues.append({
                "kind": "upstream_event_fanout", "token": "上游流程",
                "message": (f"上游流程『{name}』的触发/调用场景『{trig}』流向多个活动: "
                            + "、".join(targets)),
                "上游流程": name, "触发/调用场景": trig, "targets": targets,
            })

    # compare marker values with diagram labels
    value_mismatches: list[dict[str, Any]] = []
    for code, spec in up_specs.items():
        got_names = list(dict.fromkeys(
            m["value"] for m in have(code, "上游流程", "inputs") if m.get("value")
        ))
        got_trigs = list(dict.fromkeys(
            m["value"] for m in have(code, "触发/调用场景", "inputs") if m.get("value")
        ))
        expected_names, expected_trigs = spec["names"], spec["trigs"]
        if expected_names and got_names and set(got_names) != set(expected_names):
            value_mismatches.append({
                "code": code, "token": "上游流程",
                "expected": expected_names[0] if len(expected_names) == 1 else expected_names,
                "expected_values": expected_names, "actual": got_names, "column": "inputs",
            })
        if expected_trigs and got_trigs and set(got_trigs) != set(expected_trigs):
            value_mismatches.append({
                "code": code, "token": "触发/调用场景",
                "expected": expected_trigs[0] if len(expected_trigs) == 1 else expected_trigs,
                "expected_values": expected_trigs, "actual": got_trigs, "column": "inputs",
            })
    for code, spec in down_specs.items():
        got_names = list(dict.fromkeys(
            m["value"] for m in have(code, "下游流程", "outputs") if m.get("value")
        ))
        got_trigs = list(dict.fromkeys(
            m["value"] for m in have(code, "触发/调用场景", "outputs") if m.get("value")
        ))
        expected_names, expected_events = spec["names"], spec["events"]
        if expected_names and got_names and set(got_names) != set(expected_names):
            value_mismatches.append({
                "code": code, "token": "下游流程",
                "expected": expected_names[0] if len(expected_names) == 1 else expected_names,
                "expected_values": expected_names, "actual": got_names, "column": "outputs",
            })
        if len(expected_events) == 1 and expected_events[0] and got_trigs \
                and set(got_trigs) != set(expected_events):
            value_mismatches.append({
                "code": code, "token": "触发/调用场景", "expected": expected_events[0],
                "expected_values": expected_events, "actual": got_trigs, "column": "outputs",
            })
    # end rule value vs end node
    end_value = ""
    end_values: dict[str, str] = {}
    for code in sorted(end_codes):
        a = acts.get(code)
        if a is not None:
            seg_text = a.description or ""
            for ln in _LINE_SPLIT_RE.split(seg_text):
                s = ln.strip()
                if s.startswith("【结束规则】"):
                    val = s[len("【结束规则】"):].strip()
                    end_values[code] = val
                    end_value = val or end_value
    end_keywords = [k for k in (dg.get("end_keywords") or []) if k]
    if end_keywords:
        for code, val in end_values.items():
            if not val:
                continue
            missing = [k for k in end_keywords if k not in val]
            if missing:
                value_mismatches.append({"code": code, "token": "结束规则",
                                         "expected_keywords": end_keywords, "missing": missing,
                                         "actual": val, "column": "description"})
    issues.extend({**vm, "kind": "marker_value_mismatch",
                   "message": f"活动 {vm['code']} 的【{vm['token']}】值与图节点/真实元数据不一致"}
                  for vm in value_mismatches)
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

    def self_ref_hits(text: str, code: str) -> list[re.Match[str]]:
        if not code:
            return []
        if re.fullmatch(r"\d{3}", code):
            matches = [m for m in _CODE_REF_RE.finditer(text) if m.group(1) == code]
        else:
            matches = list(re.finditer(r"(?<![\w])" + re.escape(code) + r"(?![\w])", text))
        out = []
        for m in matches:
            prefix = text[max(0, m.start() - 8):m.start()]
            if re.search(r"不|无需|非|不得|避免|取消|未|免于", prefix):
                continue
            out.append(m)
        return out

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
        for m in self_ref_hits(str(mk.get("value") or ""), str(mk["code"])):
            issues.append({**tag, "kind": "self_reference", "ref": mk["code"],
                           "message": f"活动 {mk['code']} 的【{mk['token']}】值自指自身编号 {mk['code']}",
                           "context": str(mk.get("value") or "")[max(0, m.start() - 12):m.end() + 12]})
    # self reference / dangling code references (ignore marker tokens/values)
    for a in model.activities:
        text = "\n".join([_strip_marker_lines(a.description or "")]
                         + [_strip_marker_lines(str(x)) for x in (a.inputs or [])]
                         + [_strip_marker_lines(str(x)) for x in (a.outputs or [])])
        refs = {c for c in _CODE_REF_RE.findall(text) if c != a.code}
        for m in self_ref_hits(text, str(a.code)):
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
    end_kinds = {"end_rule_wrong_owner", "end_rule_wrong_column", "end_rule_not_last", "missing_end_rule", "end_rule_unpaired"}
    down_kinds = {
        "unexpected_downstream_marker", "missing_downstream_marker",
        "downstream_event_conflict", "downstream_on_non_end_activity",
        "unexpected_call_scene_marker", "missing_call_scene_marker", "marker_wrong_column",
        "marker_value_mismatch",
    }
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
