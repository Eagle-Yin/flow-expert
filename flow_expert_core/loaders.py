"""Adapters: normalize external flow drafts / baseline snapshots into FlowModel.

Only this module knows source field names (flow2 draft schema, baseline
snapshot tables).  The canonical model and the guard never contain process
names, activity codes, role names or counts.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

from .model import (
    MODEL_SCHEMA,
    L5_SEGMENT_LABELS,
    Activity,
    BiItem,
    BusinessRule,
    FlowEdge,
    FlowModel,
    FlowNode,
    Kcp,
    L6Task,
    Metric,
    Ppi,
    ProcessInfo,
    Role,
    Scene,
    SceneColumn,
    canonical_json,
    sha256_hex,
    stable_id,
)

_ROLE_LIST_SPLIT = re.compile(r"[/、,，]")


def _read_source(src: str | Path | dict[str, Any], default_label: str) -> tuple[dict[str, Any], str, str]:
    if isinstance(src, dict):
        return src, default_label, sha256_hex(canonical_json(src))
    p = Path(src)
    if not p.is_file():
        raise FileNotFoundError(f"source not found: {p}")
    raw = p.read_bytes()
    return json.loads(raw.decode("utf-8")), str(src), sha256_hex(raw)


def _unmapped(src: dict[str, Any], used: set[str]) -> dict[str, Any]:
    return {k: v for k, v in src.items() if k not in used}


def _split_lines(text: Any) -> list[str]:
    if text is None:
        return []
    if isinstance(text, list):
        return [str(x).strip() for x in text if str(x).strip()]
    return [ln.strip() for ln in str(text).splitlines() if ln.strip()]


def _unique_keys(values: list[str]) -> list[str]:
    """Business key per item; duplicates are separated so ids stay distinct."""
    seen: dict[str, int] = {}
    out: list[str] = []
    for v in values:
        n = seen.get(v, 0)
        seen[v] = n + 1
        out.append(v if n == 0 else f"{v}#dup{n}")
    return out


def _role_tokens(text: str) -> list[str]:
    return [t.strip() for t in _ROLE_LIST_SPLIT.split(text or "") if t.strip()]


def _resolve_names(tokens: list[str], name_to_id: dict[str, str]) -> list[str]:
    """Resolve names to ids; unresolved names are kept verbatim so the guard
    can report them as dangling references instead of silently dropping them."""
    out: list[str] = []
    for t in tokens:
        ref = name_to_id.get(t, t)
        if ref not in out:
            out.append(ref)
    return out


def _prov(source: str, sha: str, pointer: str) -> dict[str, str]:
    return {"source": source, "sha256": sha, "pointer": pointer}


# R-CONTENT-007 structured L5 marker tags (canonical tags, not process data).
_STRUCTURED_MARKER_TAGS = (
    "开始事件", "上游流程", "触发/调用场景", "下游流程", "结束规则",
)
_STRUCTURED_MARKER_RE = re.compile(
    "【(" + "|".join(re.escape(t) for t in _STRUCTURED_MARKER_TAGS) + ")】"
)
_MARKER_TAG_ORDER = {tag: i for i, tag in enumerate(_STRUCTURED_MARKER_TAGS)}


def _marker_tag(line: str) -> str:
    m = _STRUCTURED_MARKER_RE.match(str(line or "").strip())
    return m.group(1) if m else ""


def _extract_structured_markers(text: Any) -> list[str]:
    """Return structured marker segments already present in source text.

    Only text from a recognized marker tag onward is kept, so free-text
    prefixes such as "5、" never leak into the canonical description.
    """
    if text is None:
        return []
    out: list[str] = []
    if isinstance(text, list):
        lines: list[str] = []
        for item in text:
            lines.extend(str(item).splitlines())
    else:
        lines = str(text).splitlines()
    for raw in lines:
        s = str(raw).strip()
        if not s:
            continue
        matches = list(_STRUCTURED_MARKER_RE.finditer(s))
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(s)
            seg = s[m.start():end].strip()
            if seg:
                out.append(seg)
    return out


def _marker_self_reference(code: str, line: str) -> bool:
    """True when a marker value references the current activity code itself."""
    if not code:
        return False
    value = _STRUCTURED_MARKER_RE.sub("", str(line or ""), count=1).strip()
    if not value:
        return False
    if re.fullmatch(r"\d{3}", code):
        rx = re.compile(r"(?<![\d,.\-])" + re.escape(code) + r"(?![\d,.\-])")
    else:
        rx = re.compile(r"(?<![\w])" + re.escape(code) + r"(?![\w])")
    return bool(rx.search(value))


def _plain_l5_items(value: Any) -> list[str]:
    """Non-marker list items; structured marker lines are routed to columns."""
    lines: list[str] = []
    if value is None:
        return lines
    raw_lines = []
    if isinstance(value, list):
        for item in value:
            raw_lines.extend(str(item).splitlines())
    else:
        raw_lines = str(value).splitlines()
    for raw in raw_lines:
        s = str(raw).strip()
        if not s or _STRUCTURED_MARKER_RE.search(s):
            continue
        lines.append(s)
    return lines


def _as_codes(value: Any) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, (list, tuple, set)):
        return {str(v).strip() for v in value if str(v).strip()}
    return {p for p in re.split(r"[,，、/\s]+", str(value).strip()) if p}


def _code_matches(code: Any, value: Any) -> bool:
    """Match an activity code against raw references, allowing legacy aliases."""
    code_s = str(code or "").strip()
    if not code_s:
        return False
    values = _as_codes(value)
    if code_s in values:
        return True
    from .activity_codes import InvalidActivityCode, normalize_activity_code
    try:
        canonical = normalize_activity_code(code_s)
    except InvalidActivityCode:
        return False
    for raw in values:
        try:
            if normalize_activity_code(raw) == canonical:
                return True
        except InvalidActivityCode:
            continue
    return False


def _downstream_names(down: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for key in ("process_name", "name", "downstream_process", "process"):
        value = down.get(key)
        if value is not None and str(value).strip():
            names.append(str(value).strip())
            break
    for key in ("processes", "names", "下游流程列表", "downstream_processes"):
        value = down.get(key)
        if isinstance(value, (list, tuple, set)):
            names.extend(str(v).strip() for v in value if str(v).strip())
        elif isinstance(value, str) and value.strip():
            names.append(value.strip())
    return list(dict.fromkeys(names))


def _confirmation_to_ud(confirmed: Any) -> dict[str, Any]:
    """Translate explicit confirmed interfaces into upstream_downstream form."""
    if not isinstance(confirmed, Mapping):
        return {"upstream": [], "downstream": [], "end_rules": []}
    upstream: list[dict[str, Any]] = []
    downstream: list[dict[str, Any]] = []
    for up in confirmed.get("upstream") or []:
        if not isinstance(up, Mapping):
            continue
        item = dict(up)
        item["process_name"] = str(up.get("name") or up.get("process_name") or "").strip()
        item["trigger_scene"] = str(
            up.get("event") or up.get("trigger_scene") or up.get("trigger_event") or ""
        ).strip()
        item["flows_to"] = up.get("activity") if up.get("activity") is not None else up.get("flows_to")
        upstream.append(item)
    for down in confirmed.get("downstream") or []:
        if not isinstance(down, Mapping):
            continue
        event = str(
            down.get("event") or down.get("trigger_scene") or down.get("trigger_event") or ""
        ).strip()
        activity = down.get("activity") if down.get("activity") is not None else down.get("triggered_by")
        for name in _downstream_names(down):
            downstream.append({
                "process_name": name, "trigger_scene": event, "triggered_by": activity,
            })
    return {"upstream": upstream, "downstream": downstream, "end_rules": []}


def _structured_l5_marker_columns(
    a: dict[str, Any],
    *,
    is_last: bool,
    upstream_downstream: dict[str, Any],
) -> dict[str, list[str]]:
    """Build R-CONTENT-007 markers and place them into canonical columns.

    Markers already present in the source description/inputs/outputs are kept;
    structured source fields (start_event, upstream/downstream, end_rules)
    contribute missing tags. Nothing is invented when a field is absent.
    Canonical placement: start/upstream(trigger) -> inputs; downstream(trigger)/
    downstream process -> outputs; end rule -> description.
    """
    code = str(a.get("code", ""))
    columns: dict[str, list[str]] = {"inputs": [], "outputs": [], "description": []}
    seen_by_col: dict[str, set[str]] = {k: set() for k in columns}

    def add(col: str, line: str) -> None:
        norm = " ".join(str(line or "").split()).strip()
        if not norm or _marker_self_reference(code, norm):
            return
        if norm not in seen_by_col[col]:
            seen_by_col[col].add(norm)
            columns[col].append(norm)

    # Extract existing controlled markers with their source column context.
    extracted: list[tuple[str, str]] = []
    for col in ("description", "inputs", "outputs"):
        for seg in _extract_structured_markers(a.get(col)):
            if _marker_self_reference(code, seg):
                continue
            extracted.append((col, seg))
    extracted_tags = {_marker_tag(seg) for _, seg in extracted}

    # Structured source fields only (never invent values).
    structured_inputs: list[str] = []
    structured_outputs: list[str] = []
    structured_desc: list[str] = []
    start_event = str(a.get("start_event") or "").strip()
    if start_event:
        structured_inputs.append(f"【开始事件】{start_event}")
    for up in upstream_downstream.get("upstream") or []:
        if not isinstance(up, dict) or not _code_matches(code, up.get("flows_to")):
            continue
        name = str(up.get("process_name") or "").strip()
        scene = str(up.get("trigger_scene") or up.get("trigger_event") or "").strip()
        if name:
            structured_inputs.append(f"【上游流程】{name}")
        if scene:
            structured_inputs.append(f"【触发/调用场景】{scene}")
    for down in upstream_downstream.get("downstream") or []:
        if not isinstance(down, dict) or not _code_matches(code, down.get("triggered_by")):
            continue
        scene = str(down.get("trigger_scene") or down.get("trigger_event") or "").strip()
        if scene:
            structured_outputs.append(f"【触发/调用场景】{scene}")
        for name in _downstream_names(down):
            structured_outputs.append(f"【下游流程】{name}")
    end_rules = [str(r).strip() for r in (upstream_downstream.get("end_rules") or []) if str(r).strip()]
    if is_last and end_rules:
        structured_desc.append("【结束规则】" + " ".join(end_rules))

    if is_last and end_rules:
        # Process-level end_rules supersede the free-text copy; the original
        # description stays intact in extras["source_description"].
        extracted = [(col, seg) for col, seg in extracted if _marker_tag(seg) != "结束规则"]

    up_scenes: set[str] = set()
    down_scenes: set[str] = set()
    for up in upstream_downstream.get("upstream") or []:
        if isinstance(up, dict) and _code_matches(code, up.get("flows_to")):
            snap = " ".join(str(up.get("trigger_scene") or up.get("trigger_event") or "").split()).strip()
            if snap:
                up_scenes.add(snap)
    for down in upstream_downstream.get("downstream") or []:
        if isinstance(down, dict) and _code_matches(code, down.get("triggered_by")):
            sdown = " ".join(str(down.get("trigger_scene") or down.get("trigger_event") or "").split()).strip()
            if sdown:
                down_scenes.add(sdown)
    has_up_meta = any(
        isinstance(up, dict) and _code_matches(code, up.get("flows_to"))
        and (str(up.get("process_name") or "").strip() or str(up.get("trigger_scene") or up.get("trigger_event") or "").strip())
        for up in (upstream_downstream.get("upstream") or [])
    )
    has_down_meta = any(
        isinstance(down, dict) and _code_matches(code, down.get("triggered_by"))
        and (_downstream_names(down) or str(down.get("trigger_scene") or down.get("trigger_event") or "").strip())
        for down in (upstream_downstream.get("downstream") or [])
    )
    has_up = has_up_meta or "上游流程" in extracted_tags
    has_down = has_down_meta or "下游流程" in extracted_tags
    desc_triggers = [seg for col, seg in extracted
                     if col == "description" and _marker_tag(seg) == "触发/调用场景"]
    desc_trigger_count = 0
    for col, seg in extracted:
        tag = _marker_tag(seg)
        target = ""
        if tag in ("开始事件", "上游流程"):
            target = "inputs"
        elif tag == "下游流程":
            target = "outputs"
        elif tag == "结束规则":
            target = "description"
        elif tag == "触发/调用场景":
            value = " ".join(_STRUCTURED_MARKER_RE.sub("", seg, count=1).split()).strip()
            if value in down_scenes and value not in up_scenes:
                target = "outputs"
            elif value in up_scenes and value not in down_scenes:
                target = "inputs"
            elif has_down and not has_up:
                target = "outputs"
            elif has_up and not has_down:
                target = "inputs"
            elif col == "inputs":
                target = "inputs"
            elif col == "outputs":
                target = "outputs"
            else:
                if has_up and has_down:
                    target = "inputs" if desc_trigger_count == 0 and len(desc_triggers) > 1 else "outputs"
                elif has_down:
                    target = "outputs"
                elif has_up:
                    target = "inputs"
                else:
                    target = "inputs"
                desc_trigger_count += 1
        if target:
            add(target, seg)
    for line in structured_inputs:
        add("inputs", line)
    for line in structured_outputs:
        add("outputs", line)
    for line in structured_desc:
        add("description", line)
    for col in columns:
        columns[col].sort(key=lambda ln: _MARKER_TAG_ORDER.get(_marker_tag(ln), len(_STRUCTURED_MARKER_TAGS)))
    return columns


def _structured_l5_markers(
    a: dict[str, Any],
    *,
    is_last: bool,
    upstream_downstream: dict[str, Any],
) -> list[str]:
    """Compatibility view: flat marker list across canonical columns."""
    columns = _structured_l5_marker_columns(
        a, is_last=is_last, upstream_downstream=upstream_downstream,
    )
    merged = columns["inputs"] + columns["outputs"] + columns["description"]
    merged.sort(key=lambda ln: _MARKER_TAG_ORDER.get(_marker_tag(ln), len(_STRUCTURED_MARKER_TAGS)))
    return merged


# ---------------------------------------------------------------------------
# flow2 draft adapter
# ---------------------------------------------------------------------------


def from_flow2(src: str | Path | dict[str, Any], *, source_label: str | None = None) -> FlowModel:
    data, label, sha = _read_source(src, source_label or "<flow2-memory>")
    process_key = str(data.get("process_code") or data.get("process_name") or "process")
    p_prov = _prov(label, sha, "")

    # ---- roles -----------------------------------------------------------
    roles: list[Role] = []
    role_by_name: dict[str, str] = {}
    role_used = {"seq", "id", "name", "positions", "duties", "authorization_rules"}
    for idx, r in enumerate(data.get("roles", []) or []):
        code = str(r.get("id", ""))
        name = str(r.get("name", ""))
        rid = stable_id(process_key, "role", code or name or f"row{idx}")
        roles.append(Role(
            id=rid, code=code, name=name,
            duties=_split_lines(r.get("duties")),
            positions=_split_lines(r.get("positions")),
            authorization_rules=_split_lines(r.get("authorization_rules")),
            provenance=_prov(label, sha, f"/roles/{idx}"),
            extras=_unmapped(r, role_used),
        ))
        if name and name not in role_by_name:
            role_by_name[name] = rid

    act_id_by_code: dict[str, str] = {}
    for idx, a in enumerate(data.get("activities", []) or []):
        code = str(a.get("code", ""))
        act_id_by_code.setdefault(code, stable_id(process_key, "activity", code or f"row{idx}"))

    # ---- scenes (ids first so activities can reference them) -------------
    scenes: list[Scene] = []
    scene_id_by_code: dict[str, str] = {}
    matrix = data.get("scenario_activity_matrix") or {}
    scene_used = {
        "code", "seq", "name", "upstream_trigger", "cross_level", "approval_route",
        "applicability_conditions", "example", "applicable_activities",
    }
    for idx, s in enumerate(data.get("scenarios", []) or []):
        code = str(s.get("code", ""))
        sid = stable_id(process_key, "scene", code or str(s.get("name", "")) or f"row{idx}")
        scene_id_by_code.setdefault(code, sid)
        row = matrix.get(code) or {}
        ticks = [str(ac) for ac, flag in row.items() if flag]
        act_refs = [act_id_by_code.get(ac, ac) for ac in ticks]
        unresolved_matrix = sorted(ac for ac in ticks if ac not in act_id_by_code)
        declared_codes = [str(x) for x in (s.get("applicable_activities") or [])]
        declared_refs = [act_id_by_code.get(ac, ac) for ac in declared_codes]
        unresolved_declared = sorted(ac for ac in declared_codes if ac not in act_id_by_code)
        extras = _unmapped(s, scene_used)
        extras["matrix_row"] = row
        extras["unresolved_matrix_codes"] = unresolved_matrix
        extras["unresolved_declared_codes"] = unresolved_declared
        scenes.append(Scene(
            id=sid,
            code=code,
            seq=int(s.get("seq") or idx + 1),
            name=str(s.get("name", "")),
            trigger=str(s.get("upstream_trigger", "")),
            cross_level=str(s.get("cross_level", "")),
            approval_route=str(s.get("approval_route", "")),
            criteria=str(s.get("applicability_conditions", "")),
            example=str(s.get("example", "")),
            activity_refs=act_refs,
            declared_activity_refs=declared_refs,
            role_assignments={},
            provenance=_prov(label, sha, f"/scenarios/{idx}"),
            extras=extras,
        ))
    matrix_by_code = {s.code: (matrix.get(s.code) or {}) for s in scenes}

    # ---- activities ------------------------------------------------------
    activities: list[Activity] = []
    raw_activities = data.get("activities", []) or []
    ud = data.get("upstream_downstream", {}) or {}
    if not isinstance(ud, Mapping):
        ud = {}
    raw_confirmed = data.get("diagram_confirmed_interfaces")
    if raw_confirmed is None and isinstance(data.get("extras"), Mapping):
        raw_confirmed = data["extras"].get("diagram_confirmed_interfaces")
    flowchart = data.get("flowchart")
    if raw_confirmed is None and isinstance(flowchart, Mapping):
        raw_confirmed = flowchart.get("diagram_confirmed_interfaces")
        if raw_confirmed is None and isinstance(flowchart.get("extras"), Mapping):
            raw_confirmed = flowchart["extras"].get("diagram_confirmed_interfaces")
    confirmed_ud = _confirmation_to_ud(raw_confirmed) if raw_confirmed is not None else {}
    if confirmed_ud.get("upstream") or confirmed_ud.get("downstream"):
        ud_markers = {
            "upstream": list(ud.get("upstream") or []) + list(confirmed_ud.get("upstream") or []),
            "downstream": list(ud.get("downstream") or []) + list(confirmed_ud.get("downstream") or []),
            "end_rules": list(ud.get("end_rules") or []),
        }
    else:
        ud_markers = ud
    last_activity_idx = max(
        range(len(raw_activities)),
        key=lambda i: (int(raw_activities[i].get("seq") or i + 1), i),
    ) if raw_activities else -1
    act_used = {
        "code", "seq", "name", "responsible_role", "applicable_scenarios",
        "trigger", "actions", "completion_criteria", "decision_conditions", "time_limit",
        "inputs", "outputs", "description",
    }
    for idx, a in enumerate(raw_activities):
        code = str(a.get("code", ""))
        name = str(a.get("name", ""))
        aid = act_id_by_code[code]
        role_text = str(a.get("responsible_role", ""))
        role_refs = _resolve_names(_role_tokens(role_text), role_by_name)
        scen_codes = [str(x) for x in (a.get("applicable_scenarios") or [])]
        scen_refs = [scene_id_by_code.get(c, c) for c in scen_codes]
        unresolved_scen = sorted(c for c in scen_codes if c not in scene_id_by_code)
        trigger = str(a.get("trigger", ""))
        actions = _split_lines(a.get("actions"))
        completion = str(a.get("completion_criteria", ""))
        decisions = _split_lines(a.get("decision_conditions"))
        time_limit = str(a.get("time_limit", ""))
        canonical_desc = _canonical_l5_description(trigger, actions, completion, decisions, time_limit)
        marker_columns = _structured_l5_marker_columns(
            a, is_last=(idx == last_activity_idx), upstream_downstream=ud_markers
        )
        source_desc = str(a.get("description", ""))
        desc_markers = marker_columns["description"]
        if canonical_desc:
            description_text = canonical_desc + (("\n" + "\n".join(desc_markers)) if desc_markers else "")
        else:
            plain_desc_lines = [
                ln.rstrip() for ln in source_desc.splitlines()
                if ln.strip() and not _STRUCTURED_MARKER_RE.search(ln)
            ]
            base_desc = "\n".join(plain_desc_lines).strip()
            description_text = base_desc
            if desc_markers:
                description_text = (base_desc + "\n" if base_desc else "") + "\n".join(desc_markers)
            if not description_text:
                description_text = source_desc
        markers = _structured_l5_markers(
            a, is_last=(idx == last_activity_idx), upstream_downstream=ud_markers
        )
        inputs = list(dict.fromkeys(_plain_l5_items(a.get("inputs")) + marker_columns["inputs"]))
        outputs = list(dict.fromkeys(_plain_l5_items(a.get("outputs")) + marker_columns["outputs"]))
        extras = _unmapped(a, act_used)
        extras["source_description"] = source_desc
        extras["structured_markers"] = markers
        extras["structured_marker_columns"] = marker_columns
        if unresolved_scen:
            extras["unresolved_scenarios"] = unresolved_scen
        activities.append(Activity(
            id=aid,
            code=code,
            name=name,
            seq=int(a.get("seq") or idx + 1),
            role_refs=role_refs,
            role_text=role_text,
            description=description_text,
            inputs=inputs,
            outputs=outputs,
            scenario_refs=scen_refs,
            trigger=trigger,
            actions=actions,
            completion_criteria=completion,
            decision_conditions=decisions,
            time_limit=time_limit,
            provenance=_prov(label, sha, f"/activities/{idx}"),
            extras=extras,
        ))

    # ---- kcps, ppis, metrics (ids first) ---------------------------------
    kcp_id_by_code: dict[str, str] = {}
    for idx, k in enumerate(data.get("kcps", []) or []):
        code = str(k.get("id", ""))
        kcp_id_by_code.setdefault(code, stable_id(process_key, "kcp", code or f"row{idx}"))
    ppi_id_by_code: dict[str, str] = {}
    for idx, p in enumerate(data.get("ppis", []) or []):
        code = str(p.get("id", ""))
        ppi_id_by_code.setdefault(code, stable_id(process_key, "ppi", code or f"row{idx}"))
    metric_id_by_code: dict[str, str] = {}
    for idx, m in enumerate(data.get("metrics", []) or []):
        code = str(m.get("metric_id", ""))
        metric_id_by_code.setdefault(code, stable_id(process_key, "metric", code or f"row{idx}"))

    # ---- metrics ---------------------------------------------------------
    metrics: list[Metric] = []
    metric_used = {
        "seq", "metric_id", "kind", "source_ppi", "name", "definition", "purpose", "target",
        "responsible_role", "metric_type", "formula", "scope", "frequency", "dimension", "unit",
        "maturity", "data_source", "notes",
    }
    for idx, m in enumerate(data.get("metrics", []) or []):
        code = str(m.get("metric_id", ""))
        role_text = str(m.get("responsible_role", ""))
        source_ppi = m.get("source_ppi") or ""
        metrics.append(Metric(
            id=metric_id_by_code[code],
            code=code,
            seq=int(m.get("seq") or idx + 1),
            kind=str(m.get("kind", "")),
            source_ppi_ref=ppi_id_by_code.get(str(source_ppi), str(source_ppi)) if source_ppi else "",
            name=str(m.get("name", "")),
            definition=str(m.get("definition", "")),
            purpose=str(m.get("purpose", "")),
            target=str(m.get("target", "")),
            responsible_role_ref=role_by_name.get(role_text.strip(), role_text.strip()),
            responsible_role_text=role_text,
            metric_type=str(m.get("metric_type", "")),
            formula=str(m.get("formula", "")),
            scope=str(m.get("scope", "")),
            frequency=str(m.get("frequency", "")),
            dimension=str(m.get("dimension", "")),
            unit=str(m.get("unit", "")),
            maturity=str(m.get("maturity", "")),
            data_source=str(m.get("data_source", "")),
            notes=str(m.get("notes", "")),
            provenance=_prov(label, sha, f"/metrics/{idx}"),
            extras=_unmapped(m, metric_used),
        ))

    # ---- ppis ------------------------------------------------------------
    ppis: list[Ppi] = []
    ppi_used = {
        "id", "metric_id", "seq", "name", "definition", "purpose", "formula", "target",
        "responsible_role", "activity_code", "activity_name", "kcp_ids", "metric_type", "unit",
        "frequency", "dimension", "data_source", "notes",
    }
    for idx, p in enumerate(data.get("ppis", []) or []):
        code = str(p.get("id", ""))
        role_text = str(p.get("responsible_role", ""))
        act_code = str(p.get("activity_code", ""))
        metric_code = str(p.get("metric_id") or "")
        ppis.append(Ppi(
            id=ppi_id_by_code[code],
            code=code,
            seq=idx + 1,
            name=str(p.get("name", "")),
            definition=str(p.get("definition", "")),
            purpose=str(p.get("purpose", "")),
            formula=str(p.get("formula", "")),
            target=str(p.get("target", "")),
            responsible_role_ref=role_by_name.get(role_text.strip(), role_text.strip()),
            responsible_role_text=role_text,
            activity_ref=act_id_by_code.get(act_code, act_code) if act_code else "",
            activity_name=str(p.get("activity_name", "")),
            kcp_refs=[kcp_id_by_code.get(c, c) for c in (p.get("kcp_ids") or [])],
            metric_ref=metric_id_by_code.get(metric_code, metric_code) if metric_code else "",
            metric_type=str(p.get("metric_type", "")),
            unit=str(p.get("unit", "")),
            frequency=str(p.get("frequency", "")),
            dimension=str(p.get("dimension", "")),
            data_source=str(p.get("data_source", "")),
            notes=str(p.get("notes", "")),
            provenance=_prov(label, sha, f"/ppis/{idx}"),
            extras=_unmapped(p, ppi_used),
        ))

    # ---- kcps ------------------------------------------------------------
    kcps: list[Kcp] = []
    kcp_used = {
        "id", "seq", "activity_code", "activity_name", "owner_role", "risk", "control_objective",
        "control_requirements", "control_requirement_text", "evidence", "ppi_ids",
        "applicable_scenarios", "ppi_support_text",
    }
    for idx, k in enumerate(data.get("kcps", []) or []):
        code = str(k.get("id", ""))
        act_code = str(k.get("activity_code", ""))
        owner_text = str(k.get("owner_role", ""))
        requirements = _split_lines(k.get("control_requirements"))
        control_text = str(k.get("control_requirement_text") or "")
        if not control_text:
            control_text = "\n".join(requirements)
        kcps.append(Kcp(
            id=kcp_id_by_code[code],
            code=code,
            seq=int(k.get("seq") or idx + 1),
            activity_ref=act_id_by_code.get(act_code, act_code) if act_code else "",
            activity_name=str(k.get("activity_name", "")),
            owner_role_ref=role_by_name.get(owner_text.strip(), owner_text.strip()),
            owner_role_text=owner_text,
            risk=str(k.get("risk", "")),
            control_objective=str(k.get("control_objective", "")),
            control_requirement=control_text,
            control_requirements=requirements,
            evidence=_split_lines(k.get("evidence")),
            ppi_refs=[ppi_id_by_code.get(c, c) for c in (k.get("ppi_ids") or [])],
            ppi_support_text=str(k.get("ppi_support_text", "")),
            scenario_refs=[scene_id_by_code.get(c, c) for c in (k.get("applicable_scenarios") or [])],
            provenance=_prov(label, sha, f"/kcps/{idx}"),
            extras=_unmapped(k, kcp_used),
        ))

    # ---- L6 --------------------------------------------------------------
    l6_tasks: list[L6Task] = []
    l6_used = {
        "l6_no", "l5_no", "l5_name", "applicable_scenarios", "business_scenario", "task_name",
        "task_description", "responsible_role", "notify_rule", "notify_roles", "online", "ai",
        "current_issue", "design_suggestion", "remark",
    }
    for idx, t in enumerate(data.get("l6_tasks", []) or []):
        code = str(t.get("l6_no", ""))
        l5_code = str(t.get("l5_no", ""))
        role_text = str(t.get("responsible_role", ""))
        notify_roles = [str(x).strip() for x in (t.get("notify_roles") or []) if str(x).strip()]
        l6_tasks.append(L6Task(
            id=stable_id(process_key, "l6", code or f"row{idx}"),
            code=code,
            seq=idx + 1,
            l5_ref=act_id_by_code.get(l5_code, l5_code) if l5_code else "",
            l5_name=str(t.get("l5_name", "")),
            business_scenario=str(t.get("business_scenario", "")),
            scenario_refs=[scene_id_by_code.get(c, c) for c in (t.get("applicable_scenarios") or [])],
            task_name=str(t.get("task_name", "")),
            task_description=str(t.get("task_description", "")),
            responsible_role_ref=role_by_name.get(role_text.strip(), role_text.strip()),
            responsible_role_text=role_text,
            notify_rule=str(t.get("notify_rule", "")),
            notify_role_refs=_resolve_names(notify_roles, role_by_name),
            notify_role_text="、".join(notify_roles),
            online=str(t.get("online", "")),
            ai=str(t.get("ai", "")),
            current_issue=str(t.get("current_issue", "")),
            design_suggestion=str(t.get("design_suggestion", "")),
            remark=str(t.get("remark", "")),
            provenance=_prov(label, sha, f"/l6_tasks/{idx}"),
            extras=_unmapped(t, l6_used),
        ))

    # ---- BI --------------------------------------------------------------
    bi_items: list[BiItem] = []
    bi_used = {
        "seq", "l5_code", "l5_name", "bi_page", "field_category", "field_name", "field_desc",
        "field_format", "editable", "edit_method", "required", "source_type", "source", "remark",
    }
    for idx, b in enumerate(data.get("bi_items", []) or []):
        seq = int(b.get("seq") or idx + 1)
        bi_items.append(BiItem(
            id=stable_id(process_key, "bi", str(seq)),
            seq=seq,
            l5_ref=act_id_by_code.get(str(b.get("l5_code", "")), str(b.get("l5_code", ""))) if str(b.get("l5_code", "")) else "",
            l5_name=str(b.get("l5_name", "")),
            page=str(b.get("bi_page", "")),
            category=str(b.get("field_category", "")),
            field_name=str(b.get("field_name", "")),
            field_desc=str(b.get("field_desc", "")),
            field_format=str(b.get("field_format", "")),
            editable=str(b.get("editable", "")),
            edit_method=str(b.get("edit_method", "")),
            required=str(b.get("required", "")),
            source_type=str(b.get("source_type", "")),
            source=str(b.get("source", "")),
            remark=str(b.get("remark", "")),
            provenance=_prov(label, sha, f"/bi_items/{idx}"),
            extras=_unmapped(b, bi_used),
        ))

    # ---- business rules --------------------------------------------------
    br_used = {"rule_no", "name", "owning_l5", "owning_l6", "applies_to_activities", "description", "is_it"}
    l6_id_by_code = {t.code: t.id for t in l6_tasks}
    business_rules: list[BusinessRule] = []
    for idx, b in enumerate(data.get("business_rules", []) or []):
        code = str(b.get("rule_no", ""))
        business_rules.append(BusinessRule(
            id=stable_id(process_key, "business_rule", code or f"row{idx}"),
            code=code,
            name=str(b.get("name", "")),
            owning_l5_ref=act_id_by_code.get(str(b.get("owning_l5", "")), str(b.get("owning_l5", ""))) if str(b.get("owning_l5", "")) else "",
            owning_l6_ref=l6_id_by_code.get(str(b.get("owning_l6", "")), str(b.get("owning_l6", ""))) if str(b.get("owning_l6", "")) else "",
            applies_to_activity_refs=[act_id_by_code.get(c, c) for c in (b.get("applies_to_activities") or [])],
            description=str(b.get("description", "")),
            is_it=str(b.get("is_it", "")),
            extras=_unmapped(b, br_used),
            provenance=_prov(label, sha, f"/business_rules/{idx}"),
        ))

    # ---- flow nodes / edges ---------------------------------------------
    flow_nodes: list[FlowNode] = []
    flow_edges: list[FlowEdge] = []
    node_used = {"id", "type", "name", "role", "kcp"}
    edge_used = {"id", "from", "to", "kind", "condition", "label"}
    for idx, n in enumerate(data.get("flow_nodes", []) or []):
        node_id = str(n.get("id", ""))
        kcp_code = n.get("kcp")
        flow_nodes.append(FlowNode(
            id=stable_id(process_key, "flow_node", node_id or f"row{idx}"),
            node_id=node_id,
            kind=str(n.get("type", "")),
            name=str(n.get("name", "")),
            role_text=str(n.get("role", "")),
            activity_ref=(act_id_by_code.get(node_id, node_id) if node_id else "") if str(n.get("type", "")) == "activity" else "",
            kcp_ref=kcp_id_by_code.get(str(kcp_code), str(kcp_code)) if kcp_code else "",
            kcp_flag=bool(kcp_code),
            provenance=_prov(label, sha, f"/flow_nodes/{idx}"),
            extras=_unmapped(n, node_used),
        ))
    for idx, e in enumerate(data.get("flow_edges", []) or []):
        code = str(e.get("id", "")) or f"E{idx + 1:02d}"
        flow_edges.append(FlowEdge(
            id=stable_id(process_key, "flow_edge", code),
            code=code,
            source_node_id=str(e.get("from", "")),
            target_node_id=str(e.get("to", "")),
            kind=str(e.get("kind", "")),
            condition=str(e.get("condition", "")),
            label=str(e.get("label", "")),
            provenance=_prov(label, sha, f"/flow_edges/{idx}"),
            extras=_unmapped(e, edge_used),
        ))

    # ---- process / top-level --------------------------------------------
    l4 = data.get("l4") or {}
    top_used = {
        "schema_version", "status", "process_code", "process_name", "l4", "definition", "scope",
        "objectives_value", "upstream_downstream", "assumptions_pending_confirmation",
        "scenario_elements", "roles", "scenarios", "scenario_activity_matrix", "activities",
        "kcps", "ppis", "metrics", "business_rules", "l6_tasks", "bi_items", "flow_nodes",
        "flow_edges",
    }
    process = ProcessInfo(
        code=str(data.get("process_code", "")),
        name=str(data.get("process_name", "")),
        l4_code=str(l4.get("code", "")),
        l4_name=str(l4.get("name", "")),
        definition=str(data.get("definition", "")),
        scope=str(data.get("scope", "")),
        status=str(data.get("status", "")),
        objectives_value=data.get("objectives_value", []),
        upstream_downstream=ud,
        extras={
            "l4_level": l4.get("level", ""),
            "start_rules": list(ud.get("start_rules") or []),
            "end_rules": list(ud.get("end_rules") or []),
        },
    )
    meta = {
        "schema_version": MODEL_SCHEMA,
        "model_id": stable_id(process_key, "model", process_key),
        "revision": 0,
        "id_namespace": process_key,
        "source": {
            "kind": "flow2-draft",
            "path": label,
            "sha256": sha,
            "source_schema_version": str(data.get("schema_version", "")),
            "status": str(data.get("status", "")),
        },
        "captured_sections": sorted(
            ["roles", "activities", "scenes", "kcps", "ppis", "metrics", "l6", "bi_items", "business_rules", "flow"]
        ),
    }
    return FlowModel(
        schema_version=MODEL_SCHEMA,
        process=process,
        roles=roles,
        activities=activities,
        scenes=scenes,
        scene_columns=[],
        kcps=kcps,
        ppis=ppis,
        metrics=metrics,
        l6_tasks=l6_tasks,
        bi_items=bi_items,
        business_rules=business_rules,
        flow_nodes=flow_nodes,
        flow_edges=flow_edges,
        assumptions_pending_confirmation=list(data.get("assumptions_pending_confirmation", []) or []),
        scenario_elements=list(data.get("scenario_elements", []) or []),
        extras=_unmapped(data, top_used),
        meta=meta,
    )


def _canonical_l5_description(
    trigger: str, actions: list[str], completion: str, decisions: list[str], time_limit: str
) -> str:
    """Build the normalized L5 description (only when structured data exists)."""
    if not (trigger or actions or completion or decisions):
        return ""
    parts: list[str] = []
    if trigger:
        parts.append(f"{L5_SEGMENT_LABELS['trigger']}：{trigger}")
    if actions:
        parts.append(f"{L5_SEGMENT_LABELS['actions']}：" + "；".join(actions))
    if completion:
        parts.append(f"{L5_SEGMENT_LABELS['completion_criteria']}：{completion}")
    if decisions:
        parts.append(f"{L5_SEGMENT_LABELS['decision_conditions']}：" + "；".join(decisions))
    if time_limit:
        parts.append(f"{L5_SEGMENT_LABELS['time_limit']}：{time_limit}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# baseline snapshot adapter
# ---------------------------------------------------------------------------


def _table_dicts(rows: list[list[Any]], header_index: int = 0) -> list[dict[str, str]]:
    """Convert a header+rows table into dict rows keyed by header text."""
    if not rows:
        return []
    header = [str(h).strip() for h in rows[header_index]]
    out: list[dict[str, str]] = []
    for raw in rows[header_index + 1:]:
        if not isinstance(raw, list):
            continue
        row = {}
        for i, title in enumerate(header):
            val = raw[i] if i < len(raw) else ""
            row[title] = "" if val is None else str(val)
        out.append(row)
    return out


def _norm_header(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _find_header_index(header: list[str], *candidates: str) -> int | None:
    """Locate a column by header name (never by a hardcoded column number)."""
    normalized = [_norm_header(h) for h in header]
    for candidate in candidates:
        wanted = _norm_header(candidate)
        if wanted and wanted in normalized:
            return normalized.index(wanted)
    for candidate in candidates:
        wanted = _norm_header(candidate)
        if not wanted:
            continue
        for i, title in enumerate(normalized):
            if wanted in title:
                return i
    return None


def _fill_merged_cells(rows: list[list[Any]], merges: list[dict[str, Any]], col_index: int) -> list[list[Any]]:
    """Copy rows and propagate the merged cell's top-left value down one column.

    Baseline merges use zero-based row/column indexes into the recorded sheet
    snapshot (header row included), with inclusive end indexes.
    """
    out = [list(r) if isinstance(r, list) else r for r in rows]
    for m in merges or []:
        if not isinstance(m, dict):
            continue
        try:
            sc = int(m.get("start_column_index"))
            ec = int(m.get("end_column_index"))
            sr = int(m.get("start_row_index"))
            er = int(m.get("end_row_index"))
        except (TypeError, ValueError):
            continue
        if not (sc <= col_index <= ec) or sr < 0 or er < sr or sr >= len(out):
            continue
        top_row = out[sr]
        if not isinstance(top_row, list) or sc >= len(top_row):
            continue
        top = top_row[sc]
        if top is None or not str(top).strip():
            continue
        for r in range(sr, min(er, len(out) - 1) + 1):
            row = out[r]
            if not isinstance(row, list) or col_index >= len(row):
                continue
            if not str(row[col_index] or "").strip():
                row[col_index] = top
    return out


def from_baseline(
    baseline: str | Path | dict[str, Any],
    spec: str | Path | dict[str, Any] | None = None,
    *,
    source_label: str | None = None,
) -> FlowModel:
    """Normalize an employee-transfer style baseline snapshot (+ optional FlowSpec)."""
    b, label, sha = _read_source(baseline, source_label or "<baseline-memory>")
    fs: dict[str, Any] = {}
    spec_meta: dict[str, Any] | None = None
    if spec is not None:
        if isinstance(spec, dict):
            fs = spec
            spec_meta = {"path": "<memory>", "sha256": sha256_hex(canonical_json(spec))}
        else:
            sp = Path(spec)
            if not sp.is_file():
                raise FileNotFoundError(f"spec not found: {sp}")
            raw = sp.read_bytes()
            fs = json.loads(raw.decode("utf-8"))
            spec_meta = {"path": str(sp), "sha256": sha256_hex(raw)}
    else:
        fs = b.get("flowspec") or {}
    fs_meta = fs.get("meta") or {}
    process_name = str(fs_meta.get("name") or fs_meta.get("l4") or fs_meta.get("title") or "baseline-process")
    process_code = str(fs.get("l4") or process_name)
    process_key = process_code

    # ---- roles -----------------------------------------------------------
    role_rows = _table_dicts(b.get("roles_table") or [])
    role_names = [r.get("角色名称", "").strip() for r in role_rows]
    role_keys = _unique_keys(role_names)
    roles: list[Role] = []
    role_by_name: dict[str, str] = {}
    for idx, (row, key) in enumerate(zip(role_rows, role_keys)):
        name = row.get("角色名称", "").strip()
        rid = stable_id(process_key, "role", key or f"row{idx}")
        roles.append(Role(
            id=rid,
            code=row.get("序号", "").strip(),
            name=name,
            duties=_split_lines(row.get("角色职责", "")),
            positions=_split_lines(row.get("对应岗位/职位", "")),
            authorization_rules=_split_lines(row.get("授权规则", "")),
            provenance=_prov(label, sha, f"/roles_table/{idx + 1}"),
            extras={k: v for k, v in row.items() if k not in {"序号", "角色名称", "角色职责", "对应岗位/职位", "授权规则"}},
        ))
        if name and name not in role_by_name:
            role_by_name[name] = rid

    # ---- activities ------------------------------------------------------
    act_rows = _table_dicts(b.get("activity_table") or [])
    act_codes = [r.get("编号", "").strip() for r in act_rows]
    act_keys = _unique_keys(act_codes)
    activities: list[Activity] = []
    act_by_code: dict[str, str] = {}
    for idx, (row, key) in enumerate(zip(act_rows, act_keys)):
        code = row.get("编号", "").strip()
        aid = stable_id(process_key, "activity", key or f"row{idx}")
        role_text = row.get("责任角色", "").strip()
        activities.append(Activity(
            id=aid,
            code=code,
            name=row.get("活动名称", "").strip(),
            seq=idx + 1,
            role_refs=_resolve_names(_role_tokens(role_text), role_by_name),
            role_text=role_text,
            description=row.get("活动描述", "").strip(),
            inputs=_split_lines(row.get("输入", "")),
            outputs=_split_lines(row.get("输出", "")),
            provenance=_prov(label, sha, f"/activity_table/{idx + 1}"),
            extras={k: v for k, v in row.items() if k not in {"编号", "活动名称", "活动描述", "责任角色", "输入", "输出"}},
        ))
        if code:
            act_by_code.setdefault(code, aid)

    # ---- metrics (before KCP so KCP can resolve metric names) ------------
    metric_rows = _table_dicts(b.get("kpi_table") or [])
    metric_names = [r.get("指标名称", "").strip() for r in metric_rows]
    metric_keys = _unique_keys(metric_names)
    metrics: list[Metric] = []
    metric_by_name: dict[str, str] = {}
    for idx, (row, key) in enumerate(zip(metric_rows, metric_keys)):
        seq_raw = row.get("序号", "").strip()
        seq = int(seq_raw) if seq_raw.isdigit() else idx + 1
        name = row.get("指标名称", "").strip()
        mid = stable_id(process_key, "metric", key or f"row{idx}")
        role_text = row.get("责任角色", "").strip()
        metrics.append(Metric(
            id=mid,
            code=f"KPI-{seq:02d}",
            seq=seq,
            kind="KPI",
            source_ppi_ref="",
            name=name,
            definition=row.get("指标定义", ""),
            purpose=row.get("设置目的", ""),
            target=row.get("目标值", ""),
            responsible_role_ref=role_by_name.get(role_text, role_text),
            responsible_role_text=role_text,
            metric_type=row.get("指标类型", ""),
            formula=row.get("计算公式", ""),
            scope=row.get("适用范围", ""),
            frequency=row.get("统计频率", ""),
            dimension=row.get("统计维度", ""),
            unit=row.get("度量单位", ""),
            maturity=row.get("指标成熟度", ""),
            data_source=row.get("数据来源", ""),
            provenance=_prov(label, sha, f"/kpi_table/{idx + 1}"),
            extras={},
        ))
        if name and name not in metric_by_name:
            metric_by_name[name] = mid

    # ---- kcps ------------------------------------------------------------
    kcp_rows = _table_dicts(b.get("kcp_table") or [])
    kcp_codes = [r.get("活动编号", "").strip() for r in kcp_rows]
    kcp_keys = _unique_keys(kcp_codes)
    kcps: list[Kcp] = []
    for idx, (row, key) in enumerate(zip(kcp_rows, kcp_keys)):
        act_code = row.get("活动编号", "").strip()
        aid = act_by_code.get(act_code, act_code) if act_code else ""
        control_text = row.get("质量与风险控制要求", "").strip()
        ppi_text = row.get("配套PPI", "").strip()
        ppi_refs = [mid for name, mid in metric_by_name.items() if name and name in ppi_text]
        kcps.append(Kcp(
            id=stable_id(process_key, "kcp", key or f"row{idx}"),
            code=f"KCP-{idx + 1:02d}",
            seq=idx + 1,
            activity_ref=aid,
            activity_name=row.get("活动名称", "").strip(),
            owner_role_ref="",
            owner_role_text="",
            control_requirement=control_text,
            control_requirements=_split_lines(control_text),
            ppi_refs=ppi_refs,
            ppi_support_text=ppi_text,
            provenance=_prov(label, sha, f"/kcp_table/{idx + 1}"),
            extras={"source_activity_code": act_code},
        ))

    # ---- scenes + columns ------------------------------------------------
    scene_data = b.get("scene") or {}
    scenario_rows = scene_data.get("scenarios") or []
    scene_names = [str(s.get("name", "")) for s in scenario_rows]
    scene_keys = _unique_keys(scene_names)
    scenes: list[Scene] = []
    for idx, (s, key) in enumerate(zip(scenario_rows, scene_keys)):
        marks = s.get("marks") or {}
        ticks = [str(code) for code, flag in marks.items() if flag]
        act_refs = [act_by_code.get(c, c) for c in ticks]
        unresolved = sorted(c for c in ticks if c not in act_by_code)
        scenes.append(Scene(
            id=stable_id(process_key, "scene", key or f"S{idx + 1}"),
            code=f"S{idx + 1}",
            seq=idx + 1,
            name=str(s.get("name", "")),
            trigger=str(s.get("trigger", "")),
            cross_level=str(s.get("cross", "")),
            activity_refs=act_refs,
            declared_activity_refs=list(act_refs),
            provenance=_prov(label, sha, f"/scene/scenarios/{idx}"),
            extras={"row": s.get("row"), "unresolved_marks": unresolved},
        ))
    scene_columns: list[SceneColumn] = []
    col_rows = scene_data.get("cols") or []
    col_role_by_activity: dict[str, str] = {}
    for idx, col in enumerate(col_rows):
        code = str(col.get("code", ""))
        aid = act_by_code.get(code, code) if code else ""
        role_text = str(col.get("role", ""))
        scene_columns.append(SceneColumn(
            code=code,
            activity_ref=aid,
            title=str(col.get("title", "")),
            name=str(col.get("name", "")),
            role_text=role_text,
            provenance=_prov(label, sha, f"/scene/cols/{idx}"),
        ))
        if aid:
            col_role_by_activity[aid] = role_text
    for scene in scenes:
        scene.role_assignments = dict(col_role_by_activity)
    # derive activity.scenario_refs from the scene matrix (authoritative ticks)
    for activity in activities:
        activity.scenario_refs = [scene.id for scene in scenes if activity.id in scene.activity_refs]

    # ---- L6 --------------------------------------------------------------
    l6_data = b.get("l6") or {}
    l6_rows_raw = l6_data.get("rows") or []
    l6_header = [str(h).strip() for h in (l6_rows_raw[0] if l6_rows_raw else [])]
    # Map the business-scenario column by its real header name; never assume
    # column C or a fixed position.
    scenario_idx = _find_header_index(l6_header, "业务场景", "适用场景")
    scenario_header = l6_header[scenario_idx] if scenario_idx is not None else "业务场景"
    l6_rows_filled = (
        _fill_merged_cells(l6_rows_raw, l6_data.get("merges") or [], scenario_idx)
        if scenario_idx is not None else l6_rows_raw
    )
    l6_rows = _table_dicts(l6_rows_filled)
    l6_tasks: list[L6Task] = []
    prev_l5, prev_l5name = "", ""
    prev_scenario = ""
    l6_used = {
        "L5编号", "L5活动", "业务场景", "L6编号", "L6任务", "L6作业顺序/操作步骤描述", "L6责任角色",
        "知会规则", "知会角色", "是否线上化", "是否AI", "现状问题描述", "流程设计建议", "备注",
    }
    for idx, row in enumerate(l6_rows):
        l5_no = row.get("L5编号", "").strip() or prev_l5
        l5_name = row.get("L5活动", "").strip() or prev_l5name
        prev_l5, prev_l5name = l5_no, l5_name
        scenario = row.get(scenario_header, "").strip()
        if not scenario:
            # Same downward fill as the online L6 readback for merged cells
            # (and a safe fallback when a snapshot carries no merge metadata).
            scenario = prev_scenario
        prev_scenario = scenario
        code = row.get("L6编号", "").strip()
        role_text = row.get("L6责任角色", "").strip()
        notify_text = row.get("知会角色", "").strip()
        l6_tasks.append(L6Task(
            id=stable_id(process_key, "l6", code or f"row{idx}"),
            code=code,
            seq=idx + 1,
            l5_ref=act_by_code.get(l5_no, l5_no) if l5_no else "",
            l5_name=l5_name,
            business_scenario=scenario,
            scenario_refs=[],
            task_name=row.get("L6任务", "").strip(),
            task_description=row.get("L6作业顺序/操作步骤描述", "").strip(),
            responsible_role_ref=role_by_name.get(role_text, role_text),
            responsible_role_text=role_text,
            notify_rule=row.get("知会规则", "").strip(),
            notify_role_refs=_resolve_names(_role_tokens(notify_text), role_by_name),
            notify_role_text=notify_text,
            online=row.get("是否线上化", "").strip(),
            ai=row.get("是否AI", "").strip(),
            current_issue=row.get("现状问题描述", "").strip(),
            design_suggestion=row.get("流程设计建议", "").strip(),
            remark=row.get("备注", "").strip(),
            provenance=_prov(label, sha, f"/l6/rows/{idx + 1}"),
            extras={k: v for k, v in row.items() if k not in l6_used},
        ))

    # ---- flow ------------------------------------------------------------
    flow_nodes: list[FlowNode] = []
    flow_edges: list[FlowEdge] = []
    kcp_by_activity: dict[str, list[str]] = {}
    for k in kcps:
        if k.activity_ref:
            kcp_by_activity.setdefault(k.activity_ref, []).append(k.id)
    node_used = {"id", "type", "lane", "label", "name", "kcp"}
    for idx, n in enumerate(fs.get("nodes") or []):
        node_id = str(n.get("id", ""))
        kind = str(n.get("type", ""))
        name = str(n.get("label", n.get("name", "")))
        ref = ""
        if kind in ("act", "activity") or node_id.split("#", 1)[0] in act_by_code:
            candidate = node_id.split("#", 1)[0]
            if candidate in act_by_code:
                ref = act_by_code[candidate]
            elif name:
                token = name.split(" ", 1)[0].split("\n", 1)[0]
                if token in act_by_code:
                    ref = act_by_code[token]
            if not ref and kind in ("act", "activity") and candidate:
                ref = candidate
        kcp_code = n.get("kcp")
        kcp_ref = kcp_by_activity.get(ref, [""])[0] if ref else ""
        flow_nodes.append(FlowNode(
            id=stable_id(process_key, "flow_node", node_id or f"row{idx}"),
            node_id=node_id,
            kind=kind,
            name=name,
            role_text=str(n.get("lane", "")),
            activity_ref=ref,
            kcp_ref=kcp_ref,
            kcp_flag=bool(kcp_code),
            provenance=_prov(label, sha, f"/flowspec/nodes/{idx}"),
            extras=_unmapped(n, node_used),
        ))
    edge_used = {"id", "from", "to", "kind", "condition", "label", "f", "t"}
    for idx, e in enumerate(fs.get("edges") or []):
        code = str(e.get("id", "")) or f"E{idx + 1:02d}"
        flow_edges.append(FlowEdge(
            id=stable_id(process_key, "flow_edge", code),
            code=code,
            source_node_id=str(e.get("from", e.get("f", ""))),
            target_node_id=str(e.get("to", e.get("t", ""))),
            kind=str(e.get("kind", "")),
            condition=str(e.get("condition", "")),
            label=str(e.get("label", "")),
            provenance=_prov(label, sha, f"/flowspec/edges/{idx}"),
            extras=_unmapped(e, edge_used),
        ))

    captured = ["roles", "activities", "scenes", "kcps", "metrics", "l6"]
    if fs:
        captured.append("flow")
    source_meta: dict[str, Any] = {
        "kind": "baseline-seed",
        "path": label,
        "sha256": sha,
        "baseline_schema": str(b.get("schema", "")),
        "baseline_revision": b.get("revision"),
    }
    if spec_meta is not None:
        source_meta["spec"] = spec_meta
    process = ProcessInfo(
        code=process_code,
        name=process_name,
        l4_code=process_code,
        l4_name=process_name,
        status=str(b.get("schema", "")),
        upstream_downstream={},
        extras={
            "baseline_revision": b.get("revision"),
            "baseline_updated_at": b.get("updated_at"),
            "flowspec_meta": fs_meta,
        },
    )
    meta = {
        "schema_version": MODEL_SCHEMA,
        "model_id": stable_id(process_key, "model", process_key),
        "revision": 0,
        "id_namespace": process_key,
        "source": source_meta,
        "captured_sections": sorted(captured),
    }
    return FlowModel(
        schema_version=MODEL_SCHEMA,
        process=process,
        roles=roles,
        activities=activities,
        scenes=scenes,
        scene_columns=scene_columns,
        kcps=kcps,
        ppis=[],
        metrics=metrics,
        l6_tasks=l6_tasks,
        bi_items=[],
        business_rules=[],
        flow_nodes=flow_nodes,
        flow_edges=flow_edges,
        assumptions_pending_confirmation=[],
        scenario_elements=[],
        extras={},
        meta=meta,
    )


def load_model(path: str | Path) -> FlowModel:
    """Load a canonical FlowModel JSON file (no implicit migration)."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"model not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    schema = str(data.get("schema_version", ""))
    if not schema.startswith("flow-expert.flow-model/"):
        raise ValueError(f"not a canonical FlowModel document: schema_version={schema!r}")
    return sanitize_legacy_visible_markers(FlowModel.from_dict(data))


def sanitize_legacy_visible_markers(model: FlowModel) -> FlowModel:
    """Migrate legacy generated models that leaked internal flags into BI.remark.

    Only the human-visible remark is cleared; extras/provenance stay intact for
    auditability. New generators never write those machine flags to visible cells.
    """
    markers = ("closure_generated", "pending_confirmation", "closure_kind",
               "generated_values", "source_l5_ref", "source_l5_code", "source_row")
    for bi in getattr(model, "bi_items", []) or []:
        remark = getattr(bi, "remark", "")
        if isinstance(remark, str) and any(m.lower() in remark.lower() for m in markers):
            bi.remark = ""
    return model
