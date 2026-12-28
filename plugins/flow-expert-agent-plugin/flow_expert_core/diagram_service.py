# -*- coding: utf-8 -*-
"""Generic product-side diagram service (D10/D15) over the vendored pelint-flow engine.

This runtime module only contains model-driven, data-agnostic pieces:

  * generic file/digest/PNG helpers and deployment configuration read from env;
  * a thin wrapper around the vendored fork engine (``vendor/pelint-flow``)
    that runs flowgen/flowaudit and parses rule-level facts;
  * :func:`adapt_source_flow_model` / :func:`render_source_flow_diagram`, the
    formal-entry adapter/renderer for canonical FlowModels.

Importing this module performs no historical-asset or home-directory I/O.
Historical research and regression helpers were moved to the archived legacy
module; old names remain reachable only through a generic lazy compatibility
``__getattr__`` so the runtime module carries no case-specific symbol table.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

from flow_expert_core import flow_engine_fork as fef
from flow_expert_core import flow_engine8 as fe8
from flow_expert_core.diagram_presentation import (
    evaluate_diagram_presentation,
    has_edge_annotations_from_labels,
    present_classes_from_layout,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VENDOR_ENGINE_DIR = REPO_ROOT / "vendor" / "pelint-flow"


def _flow_doc_tokens_from_env() -> dict[str, str]:
    """Deployment flow->doc-token mapping; empty unless explicitly configured."""
    raw = os.environ.get("FLOW_EXPERT_DIAGRAM_DOC_TOKENS", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v.strip() for k, v in data.items() if isinstance(v, str) and v.strip()}


FLOW_DOC_TOKENS = _flow_doc_tokens_from_env()


# ---------------------------------------------------------------------------
# generic helpers
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path: str | Path, payload: Any) -> str:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return str(p)


def rel(path: str | Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return str(path)


def png_info(path: str | Path) -> dict[str, Any]:
    """Read PNG bytes/sha256/dimensions (DecompressionBomb guard disabled for design PNGs)."""
    import warnings

    p = Path(path)
    info: dict[str, Any] = {"file": p.name, "bytes": p.stat().st_size if p.exists() else 0,
                            "sha256": sha256_file(p) if p.exists() else None}
    try:
        from PIL import Image

        old = getattr(Image, "MAX_IMAGE_PIXELS", None)
        try:
            Image.MAX_IMAGE_PIXELS = None
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with Image.open(p) as im:
                    info["width"], info["height"] = int(im.size[0]), int(im.size[1])
                    info["format"] = im.format
                    info["mode"] = im.mode
        finally:
            Image.MAX_IMAGE_PIXELS = old
    except Exception as exc:  # noqa: BLE001
        info["image_error"] = f"{type(exc).__name__}: {exc}"
    return info


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# audit parsing
# ---------------------------------------------------------------------------

def parse_audit_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    rules: list[dict[str, Any]] = []
    for check in payload.get("checks") or []:
        code = str(check.get("code") or "")
        rule = code.split(" ", 1)[0].strip()
        rules.append({"code": code, "rule": rule, "ok": bool(check.get("ok")), "detail": str(check.get("detail") or "")})
    failed = [r for r in rules if not r["ok"]]
    by_rule: dict[str, dict[str, Any]] = {}
    for r in rules:
        by_rule.setdefault(r["rule"], r)
    return {
        "pass": payload.get("pass"),
        "fail": payload.get("fail"),
        "total": len(rules),
        "rules": rules,
        "failed": failed,
        "by_rule": by_rule,
    }


def load_audit(outdir: str | Path) -> dict[str, Any]:
    p = Path(outdir) / "audit.json"
    if not p.is_file():
        return {"pass": None, "fail": None, "total": 0, "rules": [], "failed": [], "by_rule": {}, "missing": True}
    out = parse_audit_payload(read_json(p))
    out["missing"] = False
    out["sha256"] = sha256_file(p)
    return out


def rule_line(stdout: str, rule: str) -> str | None:
    for line in (stdout or "").splitlines():
        if line.startswith("PASS " + rule) or line.startswith("FAIL " + rule):
            return line
    return None


# ---------------------------------------------------------------------------
# engine execution
# ---------------------------------------------------------------------------

def run_engine(spec_path: str | Path, outdir: str | Path, *, engine_dir: str | Path = VENDOR_ENGINE_DIR,
               timeout: int = 300) -> dict[str, Any]:
    """Run flowgen+flowaudit on spec_path and attach full-rule/PNG audit facts."""
    rec = fef.run_engine(spec_path, outdir, engine_dir=str(engine_dir), timeout=timeout)
    audit = load_audit(outdir)
    rec["audit_parsed"] = audit
    rec["rules"] = audit["rules"]
    rec["failed_rules"] = audit["failed"]
    rec["rules_total"] = audit["total"]
    png_eval = rec.get("png_evaluation") or {}
    rec["standard_png"] = png_eval.get("standard_png") or next(
        (p for p in rec.get("pngs") or [] if str(p.get("file", "")).startswith("3.2-")), None)
    full_audit = rec.get("full_audit") or {}
    rec["full_rules_pass"] = bool(full_audit.get("ok"))
    rec["audit_complete"] = bool(full_audit.get("ok"))
    rec["expected_rule_count"] = full_audit.get("expected_rule_count")
    rec["missing_rules"] = list(full_audit.get("missing_rules") or [])
    # Historical alias: means the plugin's complete current rule set passed
    # (base + round17) and a real PNG artifact exists — never 53-only.
    rec["pass53"] = bool(rec.get("real_pass53"))
    return rec


def run_flowaudit_only(outdir: str | Path, *, engine_dir: str | Path = VENDOR_ENGINE_DIR, timeout: int = 180) -> dict[str, Any]:
    """Run flowaudit.py on an existing output dir; require the complete rule set."""
    engine = fef.resolve_engine_dir(engine_dir)
    out = Path(outdir).resolve()
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    for stale in ("audit.json",):
        if (out / stale).exists():
            (out / stale).unlink()
    proc = subprocess.run(
        [sys.executable, str(engine / "flowaudit.py"), str(out)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, env=env, cwd=str(REPO_ROOT),
    )
    _write_text(out / "flowaudit.stdout.txt", proc.stdout or "")
    _write_text(out / "flowaudit.stderr.txt", proc.stderr or "")
    audit = load_audit(out)
    payload = read_json(out / "audit.json") if (out / "audit.json").is_file() else None
    full_eval = fef.evaluate_full_audit(payload, exit_code=proc.returncode, flowgen_exit=0,
                                        skipped=payload is None)
    return {
        "exit_code": proc.returncode, "stdout": proc.stdout or "", "stderr": proc.stderr or "",
        "audit_parsed": audit, "rules": audit["rules"], "failed_rules": audit["failed"],
        "pass": audit.get("pass"), "fail": audit.get("fail"), "rules_total": audit["total"],
        "full_audit": full_eval,
        "full_rules_pass": bool(full_eval["ok"]),
        "audit_complete": bool(full_eval["ok"]),
        "real_pass53": bool(full_eval["ok"]),
        "real_full_pass": bool(full_eval["ok"]),
        "expected_rule_count": full_eval["expected_rule_count"],
        "observed_rule_count": full_eval["observed_rule_count"],
        "missing_rules": full_eval["missing_rules"],
        "unexpected_rules": full_eval["unexpected_rules"],
        "duplicate_rules": full_eval["duplicate_rules"],
        "round17_complete": bool(full_eval["round17_complete"]),
        "readiness_failures": list(full_eval["failures"]),
    }


def engine_info(engine_dir: str | Path = VENDOR_ENGINE_DIR) -> dict[str, Any]:
    fp = fef.engine_fingerprint(engine_dir)
    return {"dir": rel(fp["dir"]), "version": fp["version"], "sources_sha256": fp["sources_sha256"]}

# ---------------------------------------------------------------------------
# Generic product-side adapter for canonical source FlowModels.
# vendor/pelint-flow remains standalone and untouched; this only translates
# input and invokes the inherited compiler/layout/audit, failing closed when
# the source graph cannot be mapped without inventing business semantics.
# ---------------------------------------------------------------------------

def adapt_source_flow_model(model: Any) -> dict[str, Any]:
    """Map a pure-activity canonical FlowModel DAG to the engine input shape."""
    d = model.to_dict() if callable(getattr(model, "to_dict", None)) else dict(model)
    roles = [dict(r) for r in (d.get("roles") or [])]
    role_ids = {str(r.get("id")): r for r in roles if r.get("id") is not None}
    lanes = {str(r.get("name") or "").strip() for r in roles if str(r.get("name") or "").strip()}
    acts = [dict(a) for a in (d.get("activities") or [])]
    if not roles or not acts:
        raise ValueError("DIAGRAM_ENGINE_INPUT_EMPTY: model requires roles and activities")
    act_codes = {str(a.get("code") or "").strip() for a in acts}
    if "" in act_codes:
        raise ValueError("DIAGRAM_ACTIVITY_CODE_MISSING")
    primary_by_code: dict[str, str] = {}
    activity_view: list[dict[str, Any]] = []
    names_by_code: dict[str, str] = {}
    code_by_activity_id: dict[str, str] = {}
    display_by_raw: dict[str, str] = {}
    for a in acts:
        raw_code = str(a.get("code")).strip()
        mcode = re.search(r"(?:^|[-_])(?:[A-Za-z]+0*)?(\d{1,2})$", raw_code)
        code = f"{int(mcode.group(1)):02d}" if mcode else raw_code
        if code in display_by_raw.values():
            raise ValueError(f"DIAGRAM_ACTIVITY_DISPLAY_CODE_DUPLICATE: {code}")
        display_by_raw[raw_code] = code
        primary = ""
        for ref in [str(x) for x in (a.get("role_refs") or [])]:
            role = role_ids.get(ref)
            if role and str(role.get("name") or "").strip() in lanes:
                primary = str(role["name"]).strip()
                break
        if not primary and str(a.get("role_text") or "").strip() in lanes:
            primary = str(a.get("role_text")).strip()
        if not primary:
            raise ValueError(f"DIAGRAM_PRIMARY_ROLE_UNRESOLVED: activity {code} has no valid primary role")
        primary_by_code[code] = primary
        names_by_code[code] = str(a.get("name") or "")
        if a.get("id"):
            code_by_activity_id[str(a.get("id"))] = code
        activity_view.append({"code": code, "name": names_by_code[code], "responsible_role": primary})
    kcps_view = []
    kcp_ids_by_code: dict[str, list[str]] = {}
    for k in (d.get("kcps") or []):
        kk = dict(k)
        act_code = code_by_activity_id.get(str(kk.get("activity_ref") or ""), str(kk.get("activity_ref") or ""))
        kk["activity_code"] = act_code
        kcps_view.append(kk)
        if kk.get("id"):
            kcp_ids_by_code.setdefault(act_code, []).append(str(kk["id"]))
    for av in activity_view:
        if kcp_ids_by_code.get(av["code"]):
            av["kcp_ids"] = list(kcp_ids_by_code[av["code"]])
    raw_nodes = [dict(n) for n in (d.get("flow_nodes") or [])]
    if not raw_nodes:
        raise ValueError("DIAGRAM_FLOW_NODES_MISSING")
    kind_counts: dict[str, int] = {}
    code_by_raw: dict[str, str] = {}
    for n in raw_nodes:
        kind = str(n.get("kind") or n.get("type") or "").strip()
        kind_counts[kind] = kind_counts.get(kind, 0) + 1
        if kind != "activity":
            raise ValueError(f"DIAGRAM_UNSUPPORTED_NODE_KIND: {kind or '<empty>'} requires explicit mapping")
        raw_id = str(n.get("node_id") or n.get("id") or "").strip()
        ref = str(n.get("activity_ref") or raw_id).strip()
        ref_code = code_by_activity_id.get(ref)
        if not ref_code and ref in display_by_raw:
            ref_code = display_by_raw[ref]
        if not ref_code:
            raise ValueError(f"DIAGRAM_ACTIVITY_REF_UNKNOWN: node {raw_id} -> {ref}")
        if raw_id in code_by_raw:
            raise ValueError(f"DIAGRAM_NODE_ID_DUPLICATE: {raw_id}")
        code_by_raw[raw_id] = ref_code
    node_ids = [display_by_raw[str(a["code"]).strip()] for a in acts]
    outs: dict[str, list[str]] = {c: [] for c in node_ids}
    ins: dict[str, list[str]] = {c: [] for c in node_ids}
    edges_view: list[dict[str, Any]] = []
    if not (d.get("flow_edges") or []) and len(node_ids) > 1:
        raise ValueError(
            f"DIAGRAM_TOPOLOGY_UNCONFIRMED: {len(node_ids)} activities have no confirmed flow_edges; "
            "refusing to invent parallel/linear connections"
        )
    for e in d.get("flow_edges") or []:
        src_raw = str(e.get("source_node_id") or e.get("from") or "")
        dst_raw = str(e.get("target_node_id") or e.get("to") or "")
        for raw in (src_raw, dst_raw):
            if raw not in code_by_raw and raw in act_codes:
                code_by_raw[raw] = display_by_raw[raw]
        if src_raw not in code_by_raw or dst_raw not in code_by_raw:
            raise ValueError(f"DIAGRAM_EDGE_ENDPOINT_UNKNOWN: {e.get('code') or e.get('id')}")
        src, dst = code_by_raw[src_raw], code_by_raw[dst_raw]
        kind = str(e.get("kind") or "sequence").strip()
        if kind != "sequence":
            raise ValueError(f"DIAGRAM_UNSUPPORTED_EDGE_KIND: {kind} requires explicit mapping")
        outs[src].append(dst)
        ins[dst].append(src)
        edge_view = {"id": str(e.get("code") or e.get("id") or f"{src}->{dst}"),
                     "from": src, "to": dst, "kind": kind}
        # A caller-authored flowchart's edge conditions are process semantics,
        # not layout hints.  Preserve them for the explicit-graph compiler so
        # decision outcomes can be rendered on real branch events.  Leave
        # legacy/deterministic models on their existing adapter contract.
        if str((d.get("meta") or {}).get("flow_source") or "") in (
                "caller_explicit_flowchart", "stage2_caller_update"):
            for key in ("condition", "label"):
                value = str(e.get(key) or "").strip()
                if value:
                    edge_view[key] = value
        edges_view.append(edge_view)
    roots = [c for c in node_ids if not ins[c]]
    leaves = [c for c in node_ids if not outs[c]]
    if not roots or not leaves:
        raise ValueError("DIAGRAM_DAG_HAS_NO_ROOT_OR_LEAF")
    if "START" in act_codes or "END" in act_codes:
        raise ValueError("DIAGRAM_ANCHOR_ID_COLLISION")
    nodes_view: list[dict[str, Any]] = [{"id": "START", "type": "start", "name": "开始",
                                         "role": primary_by_code[roots[0]]}]
    nodes_view += [{"id": c, "type": "activity", "name": names_by_code[c],
                    "role": primary_by_code[c]} for c in node_ids]
    nodes_view.append({"id": "END", "type": "end", "name": "结束", "role": primary_by_code[leaves[-1]]})
    edges_view += [{"id": f"EDGE_START_{c}", "from": "START", "to": c, "kind": "sequence"} for c in roots]
    edges_view += [{"id": f"EDGE_END_{c}", "from": c, "to": "END", "kind": "sequence"} for c in leaves]
    extras = d.get("extras") or {}
    confirmed = extras.get("diagram_confirmed_interfaces") or {}
    if not isinstance(confirmed, Mapping):
        raise ValueError("DIAGRAM_CONFIRMED_INTERFACE_INVALID: diagram_confirmed_interfaces must be an object")
    # Upstream interfaces are always confirmed 1:1 block -> event hex -> activity.
    for i, item in enumerate(confirmed.get("upstream") or [], 1):
        name = str(item.get("name") or "").strip()
        act_raw = str(item.get("activity") or "").strip()
        act_code = display_by_raw.get(act_raw)
        event = str(item.get("event") or item.get("condition") or "").strip()
        if not name or not act_code:
            raise ValueError("DIAGRAM_CONFIRMED_INTERFACE_INVALID: upstream requires name and existing activity")
        ext_id = f"EXT_UPSTREAM_{i}"
        nodes_view.append({"id": ext_id, "type": "external_process", "name": name,
                           "direction": "upstream",
                           "role": primary_by_code.get(act_code, primary_by_code[roots[0]])})
        edges_view.append({"id": f"EDGE_{ext_id}", "from": ext_id, "to": act_code,
                           "kind": "external_in", "label": event, "condition": event})
    # Downstream interfaces: confirmed blocks that share one source activity AND
    # one non-empty event are one synchronous shared-event fanout group (one event
    # hex feeding N parallel downstream blocks).  Explicit group keys are allowed;
    # otherwise the grouping is derived purely from the confirmed data.
    down_items: list[dict[str, Any]] = []
    for i, item in enumerate(confirmed.get("downstream") or [], 1):
        name = str(item.get("name") or "").strip()
        act_raw = str(item.get("activity") or "").strip()
        act_code = display_by_raw.get(act_raw)
        event = str(item.get("event") or item.get("condition") or "").strip()
        if not name or not act_code:
            raise ValueError("DIAGRAM_CONFIRMED_INTERFACE_INVALID: downstream requires name and existing activity")
        explicit = str(item.get("fanout_group") or item.get("shared_event_group")
                       or item.get("shared_event_id") or "").strip()
        down_items.append({"index": i, "name": name, "act_code": act_code, "event": event, "explicit": explicit})
    grouped_down: dict[tuple, list[dict[str, Any]]] = {}
    for item in down_items:
        if item["explicit"]:
            gkey: tuple = ("explicit", item["explicit"])
        elif item["event"]:
            gkey = ("derived", item["act_code"], item["event"])
        else:
            gkey = ("single", item["index"])
        grouped_down.setdefault(gkey, []).append(item)
    fanout_group_of_index: dict[int, str] = {}
    shared_fanout_groups: list[dict[str, Any]] = []
    reserved_explicit = {gkey[1] for gkey, members in grouped_down.items()
                         if gkey[0] == "explicit" and len(members) >= 2}
    used_group_ids: set[str] = set()
    derived_counter = 1
    for gkey, members in grouped_down.items():
        if gkey[0] == "explicit":
            if (len({m["act_code"] for m in members}) != 1
                    or len({m["event"] for m in members}) != 1
                    or not members[0]["event"]):
                raise ValueError(
                    "DIAGRAM_CONFIRMED_INTERFACE_INVALID: shared_event group %r requires one existing activity and one non-empty event"
                    % gkey[1])
        if len(members) < 2:
            continue
        if gkey[0] == "explicit":
            gid = gkey[1]
        else:
            while ("FG_%d" % derived_counter) in used_group_ids or ("FG_%d" % derived_counter) in reserved_explicit:
                derived_counter += 1
            gid = "FG_%d" % derived_counter
            derived_counter += 1
        used_group_ids.add(gid)
        for m in members:
            fanout_group_of_index[m["index"]] = gid
        shared_fanout_groups.append({"group_id": gid, "activity": members[0]["act_code"],
                                     "event": members[0]["event"],
                                     "targets": [m["name"] for m in members]})
    for item in down_items:
        i = item["index"]
        ext_id = f"EXT_DOWNSTREAM_{i}"
        nodes_view.append({"id": ext_id, "type": "external_process", "name": item["name"],
                           "direction": "downstream",
                           "role": primary_by_code.get(item["act_code"], primary_by_code[roots[0]])})
        edge: dict[str, Any] = {"id": f"EDGE_{ext_id}", "from": item["act_code"], "to": ext_id,
                                "kind": "external_out", "label": item["event"], "condition": item["event"]}
        if i in fanout_group_of_index:
            edge["fanout_group"] = fanout_group_of_index[i]
        edges_view.append(edge)
    proc = d.get("process") or {}
    lane_roles = set(primary_by_code.values())
    for a in acts:
        for ref in (a.get("role_refs") or []):
            role = role_ids.get(str(ref))
            nm = str(role.get("name") or "").strip() if role else ""
            if nm and nm in lanes:
                lane_roles.add(nm)
    return {
        "schema": "flow.expert.diagram-engine-input/1.0",
        "process_name": str(proc.get("name") or d.get("process_name") or d.get("name") or "").strip(),
        # Diagram lanes are responsibilities that own at least one activity in
        # this flow; unused role definitions stay in the FlowModel but must not
        # render as blank swimlanes.
        "roles": [{"id": r.get("id"), "code": r.get("code"), "name": r.get("name")}
                  for r in roles if str(r.get("name") or "").strip() in lane_roles],
        "activities": activity_view,
        "kcps": kcps_view,
        "scenes": list(d.get("scenes") or []),
        "flow_nodes": nodes_view,
        "flow_edges": edges_view,
        "adaptation": {
            "source_kind": "canonical-activity-dag",
            "source_node_kinds": kind_counts,
            "synthetic_anchors": ["START", "END"],
            "primary_role_policy": "first existing role_refs entry resolved to roles[].name",
            "primary_roles": primary_by_code,
            "display_codes_by_source_code": dict(display_by_raw),
            "confirmed_interfaces": {"upstream": len(confirmed.get("upstream") or []),
                                     "downstream": len(confirmed.get("downstream") or [])},
            "shared_fanout_groups": shared_fanout_groups,
        },
    }


def _canonicalize_legacy_flow2(d: Mapping[str, Any]) -> dict[str, Any]:
    """Translate a legacy flow2 graph into the canonical engine graph shape.

    Legacy drafts mix ``term/activity/evt/and/hex/ext`` nodes with empty edge
    kinds.  This is a semantics-preserving input adapter only (no layout or
    drawing): a decision event after one activity becomes labelled conditional
    edges from that activity; an AND merge becomes the union of its incoming
    paths; upstream/downstream interface blocks become canonical external
    processes with their trigger/call event.  Unsupported topology raises
    instead of inventing edges.
    """
    out = dict(d)
    roles = {str(r.get("id")): str(r.get("name") or "").strip() for r in (d.get("roles") or []) if isinstance(r, Mapping)}
    acts = [dict(a) for a in (d.get("activities") or []) if isinstance(a, Mapping)]
    act_by_code = {str(a.get("code") or "").strip(): a for a in acts}
    act_by_id = {str(a.get("id")): str(a.get("code") or "").strip() for a in acts if a.get("id")}

    def primary_role(a: Mapping[str, Any]) -> str:
        for ref in [str(x) for x in (a.get("role_refs") or [])]:
            if ref in roles and roles[ref]:
                return roles[ref]
        txt = str(a.get("role_text") or "").strip()
        return txt.split("/")[0].strip() if txt else ""

    raw_nodes = [dict(n) for n in (d.get("flow_nodes") or []) if isinstance(n, Mapping)]
    raw_edges = [dict(e) for e in (d.get("flow_edges") or []) if isinstance(e, Mapping)]
    by_node_id: dict[str, dict[str, Any]] = {}
    kind_by_id: dict[str, str] = {}
    for n in raw_nodes:
        nid = str(n.get("node_id") or n.get("id") or "").strip()
        if not nid:
            continue
        by_node_id[nid] = n
        kind_by_id[nid] = str(n.get("kind") or n.get("type") or "").strip()

    def code_for_activity_node(nid: str) -> str:
        n = by_node_id.get(nid, {})
        ref = str(n.get("activity_ref") or "").strip()
        if ref and ref in act_by_id:
            return act_by_id[ref]
        if nid in act_by_code:
            return nid
        if ref in act_by_code:
            return ref
        raise ValueError(f"DIAGRAM_ACTIVITY_REF_UNKNOWN: node {nid} -> {ref or nid}")

    def ins_of(nid: str) -> list[dict[str, Any]]:
        return [e for e in raw_edges if str(e.get("target_node_id") or e.get("to") or "") == nid]

    def outs_of(nid: str) -> list[dict[str, Any]]:
        return [e for e in raw_edges if str(e.get("source_node_id") or e.get("from") or "") == nid]

    def edge_ft(e: Mapping[str, Any]) -> tuple[str, str]:
        return (str(e.get("source_node_id") or e.get("from") or ""),
                str(e.get("target_node_id") or e.get("to") or ""))

    def edge_text(e: Mapping[str, Any]) -> str:
        return str(e.get("label") or e.get("condition") or "").strip()

    # Validate that every legacy kind is one this adapter knows how to translate.
    for nid, kind in kind_by_id.items():
        if kind not in ("activity", "term", "evt", "and", "hex", "ext"):
            raise ValueError(f"DIAGRAM_UNSUPPORTED_NODE_KIND: {kind or '<empty>'}")
    if not acts or not raw_nodes:
        raise ValueError("DIAGRAM_ENGINE_INPUT_EMPTY: model requires roles and activities")

    # Resolve merge/event gateways first.  Each evt must have one activity
    # predecessor; each and-merge must have a single outgoing target activity.
    evt_nodes = [nid for nid, k in kind_by_id.items() if k == "evt"]
    and_nodes = [nid for nid, k in kind_by_id.items() if k == "and"]
    removed = set(evt_nodes) | set(and_nodes)
    canonical_edges: list[dict[str, Any]] = []

    def add_edge(src: str, dst: str, kind: str, label: str = "", condition: str = "", eid: str = "") -> None:
        canonical_edges.append({
            "id": eid or f"E-{src}-{dst}", "from": src, "to": dst, "kind": kind,
            "label": label, "condition": condition,
        })

    # Activity -> gateway / gateway -> activity / activity -> activity handled below.
    gateway_out: dict[str, list[dict[str, Any]]] = {nid: outs_of(nid) for nid in removed}
    for aid in and_nodes:
        targets = gateway_out.get(aid) or []
        if len(targets) != 1 or kind_by_id.get(edge_ft(targets[0])[1]) != "activity":
            raise ValueError(f"DIAGRAM_UNSUPPORTED_MERGE: and node {aid} requires one outgoing activity target")

    def resolve_after_gateway(nid: str) -> str:
        cur = nid
        seen = set()
        while kind_by_id.get(cur) in ("and", "hex"):
            if cur in seen:
                raise ValueError(f"DIAGRAM_GATEWAY_CYCLE: {cur}")
            seen.add(cur)
            outs = outs_of(cur)
            if len(outs) != 1:
                raise ValueError(f"DIAGRAM_UNSUPPORTED_GATEWAY: {cur} requires one outgoing edge")
            cur = edge_ft(outs[0])[1]
        return cur

    # Map evt predecessor -> outgoing branches; then route activity inputs and
    # and-merge inputs onto the canonical branch targets.
    evt_predecessor: dict[str, str] = {}
    for ev in evt_nodes:
        ins = ins_of(ev)
        if len(ins) != 1 or kind_by_id.get(edge_ft(ins[0])[0]) != "activity":
            raise ValueError(f"DIAGRAM_UNSUPPORTED_EVENT: evt node {ev} requires one activity predecessor")
        evt_predecessor[ev] = code_for_activity_node(edge_ft(ins[0])[0])

    for e in raw_edges:
        src_raw, dst_raw = edge_ft(e)
        src_kind, dst_kind = kind_by_id.get(src_raw), kind_by_id.get(dst_raw)
        label = edge_text(e)
        if dst_kind == "evt":
            continue  # expanded from the event's outgoing branches
        if src_kind == "evt":
            pred = evt_predecessor[src_raw]
            target_nid = dst_raw
            if target_nid in and_nodes:
                # Branch bypasses the other merge inputs and rejoins directly.
                for oute in gateway_out.get(target_nid) or []:
                    tgt_nid = edge_ft(oute)[1]
                    tgt_code = code_for_activity_node(tgt_nid)
                    add_edge(pred, tgt_code, "sequence", label, label, f"{e.get('code') or e.get('id') or 'E'}-{tgt_code}")
                continue
            if dst_kind == "activity":
                add_edge(pred, code_for_activity_node(dst_raw), "sequence", label, label, str(e.get("code") or e.get("id") or ""))
                continue
            raise ValueError(f"DIAGRAM_UNSUPPORTED_EVENT_TARGET: {src_raw}->{dst_raw}")
        if src_kind == "activity" and dst_kind == "and":
            for oute in gateway_out.get(dst_raw) or []:
                tgt_nid = edge_ft(oute)[1]
                add_edge(code_for_activity_node(src_raw), code_for_activity_node(tgt_nid), "sequence", label, label,
                         f"{e.get('code') or e.get('id') or 'E'}-{code_for_activity_node(tgt_nid)}")
            continue
        if src_raw in removed and dst_raw in removed:
            continue
        if src_raw in and_nodes:
            continue  # handled by incoming paths
        # Interface blocks are processed in a second pass.
        if src_kind == "ext" or dst_kind == "ext" or src_kind == "hex" or dst_kind == "hex":
            continue
        if src_kind == "term" and dst_kind == "activity":
            nm = str(by_node_id[src_raw].get("name") or "")
            if nm.startswith("开始"):
                add_edge("START", code_for_activity_node(dst_raw), "start", label, edge_text(e) or label, "")
                continue
        if src_kind == "activity" and dst_kind == "term":
            nm = str(by_node_id[dst_raw].get("name") or "")
            if nm.startswith("结束"):
                add_edge(code_for_activity_node(src_raw), "END", "sequence", label, edge_text(e) or label, "")
                continue
        if src_kind == "activity" and dst_kind == "activity":
            add_edge(code_for_activity_node(src_raw), code_for_activity_node(dst_raw), "sequence", label, edge_text(e) or label, "")
            continue
        raise ValueError(f"DIAGRAM_UNSUPPORTED_EDGE_TOPOLOGY: {src_raw}({src_kind})->{dst_raw}({dst_kind})")

    # Canonical nodes: activities first, then real start/end anchors.
    nodes: list[dict[str, Any]] = []
    nodes.append({"id": "START", "type": "start", "name": "开始", "role": primary_role(acts[0])})
    for a in acts:
        code = str(a.get("code")).strip()
        nodes.append({"id": code, "type": "activity", "name": str(by_node_id.get(code, {}).get("name") or f"{code} {a.get('name') or ''}".strip()),
                      "role": primary_role(a)})
    nodes.append({"id": "END", "type": "end", "name": "结束", "role": primary_role(acts[-1])})

    # External blocks: ext + immediately adjacent hex event/interface node.
    ext_counter = {"upstream": 0, "downstream": 0}
    for nid, kind in kind_by_id.items():
        if kind != "ext":
            continue
        ext = by_node_id[nid]
        name_raw = str(ext.get("name") or "")
        proc_name = name_raw.split("\n")[0].split("·")[0].strip()
        ins, outs = ins_of(nid), outs_of(nid)
        if not ins:
            # Upstream: ext -> hex(event) -> activity (or ext directly -> activity)
            target_nid = ""
            event = ""
            for oe in outs:
                t = edge_ft(oe)[1]
                tk = kind_by_id.get(t)
                if tk == "hex":
                    for he in outs_of(t):
                        target_nid = edge_ft(he)[1]
                    event = str(by_node_id[t].get("name") or edge_text(oe)).strip()
                elif tk == "activity":
                    target_nid = t
                    event = edge_text(oe).split("：", 1)[-1].strip()
            if kind_by_id.get(target_nid) != "activity" or not proc_name:
                raise ValueError(f"DIAGRAM_UNSUPPORTED_UPSTREAM: {nid}")
            ext_counter["upstream"] += 1
            ext_id = f"EXT_UPSTREAM_{ext_counter['upstream']}"
            tgt = code_for_activity_node(target_nid)
            nodes.append({"id": ext_id, "type": "external_process", "name": proc_name, "direction": "upstream",
                          "role": primary_role(act_by_code[tgt])})
            add_edge(ext_id, tgt, "external_in", event, event, "")
        else:
            # Downstream: activity -> hex(event) -> ext (or activity -> ext)
            src_nid = ""
            event = ""
            for ie in ins:
                f = edge_ft(ie)[0]
                fk = kind_by_id.get(f)
                if fk == "hex":
                    event = str(by_node_id[f].get("name") or edge_text(ie)).strip()
                    for he in ins_of(f):
                        src_nid = edge_ft(he)[0]
                elif fk == "activity":
                    src_nid = f
                    event = edge_text(ie).split("：", 1)[-1].strip()
            if kind_by_id.get(src_nid) != "activity" or not proc_name:
                raise ValueError(f"DIAGRAM_UNSUPPORTED_DOWNSTREAM: {nid}")
            ext_counter["downstream"] += 1
            ext_id = f"EXT_DOWNSTREAM_{ext_counter['downstream']}"
            src = code_for_activity_node(src_nid)
            nodes.append({"id": ext_id, "type": "external_process", "name": proc_name, "direction": "downstream",
                          "role": primary_role(act_by_code[src])})
            add_edge(src, ext_id, "external_out", event, event, "")

    # Rename end term label if the legacy end node carried a descriptive name.
    for nid, kind in kind_by_id.items():
        if kind == "term":
            nm = str(by_node_id[nid].get("name") or "").strip()
            if nm.startswith("结束"):
                for n in nodes:
                    if n["id"] == "END":
                        n["name"] = nm

    # Drop duplicate edge ids deterministically.
    seen_ids: set[str] = set()
    for i, e in enumerate(canonical_edges, 1):
        eid = str(e.get("id") or f"E{i:02d}")
        if eid in seen_ids:
            eid = f"{eid}-{i}"
        seen_ids.add(eid)
        e["id"] = eid
    out["flow_nodes"] = nodes
    out["flow_edges"] = canonical_edges
    out["adaptation"] = {
        "schema": "flow.expert.diagram-legacy-adapter/1.0",
        "source_kind": "legacy-flow2-mixed-graph",
        "source_node_kinds": {k: list(kind_by_id.values()).count(k) for k in sorted(set(kind_by_id.values()))},
        "canonical_engine": "flow_engine8",
    }
    return out


def _uses_full_canonical_graph(d: Mapping[str, Any]) -> bool:
    kinds = {str(n.get("kind") or n.get("type") or "") for n in (d.get("flow_nodes") or []) if isinstance(n, Mapping)}
    if kinds & {"start", "end", "term", "evt", "and", "hex", "ext"}:
        return True
    if kinds & {"terminate", "pause", "external_process"}:
        return True
    for e in d.get("flow_edges") or []:
        if isinstance(e, Mapping) and str(e.get("kind") or "") in (
                "start", "end", "return", "terminate", "external_in", "external_out", "external"):
            return True
    return False


def _inject_collaboration_groups(spec: dict[str, Any], model: Any,
                                  adapted: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Materialise multi-role activities as engine collaboration groups.

    User rule (2026-12-06/08/22): a multi-role collaborative activity is shown
    in every responsible role's swimlane with a dashed frame.  The inherited
    engine protocol is: one primary node (no suffix), auto copies ``code#2..N``
    in the other lanes, ghost edges mirroring the primary's incoming solid
    edges, and a group ``{id: codeG, members: [primary, copies...]}``.
    """
    from .activity_codes import canonicalize_activity_code_or_keep
    d = model.to_dict() if callable(getattr(model, "to_dict", None)) else dict(model)
    role_names = {str(r.get("id")): str(r.get("name") or "").strip()
                  for r in (d.get("roles") or []) if isinstance(r, Mapping) and r.get("id") is not None}
    lanes = list(spec.get("lanes") or [])
    lane_set = set(lanes)
    display = ((adapted.get("adaptation") or {}).get("display_codes_by_source_code") or {})
    nodes = spec.setdefault("nodes", [])
    edges = spec.setdefault("edges", [])
    groups = spec.setdefault("groups", [])
    mains = {str(n.get("id")): n for n in nodes
             if isinstance(n, Mapping) and n.get("type") == "act" and "#" not in str(n.get("id"))}
    existing_group_ids = {str(g.get("id")) for g in groups if isinstance(g, Mapping)}
    added: list[dict[str, Any]] = []
    for a in (d.get("activities") or []):
        if not isinstance(a, Mapping):
            continue
        raw_code = str(a.get("code") or "").strip()
        code = str(display.get(raw_code) or canonicalize_activity_code_or_keep(raw_code))
        main = mains.get(code)
        if not isinstance(main, Mapping):
            continue
        if f"{code}G" in existing_group_ids:
            continue
        role_names_for_act: list[str] = []
        for ref in (a.get("role_refs") or []):
            nm = role_names.get(str(ref), "")
            if nm and nm in lane_set and nm not in role_names_for_act:
                role_names_for_act.append(nm)
        if len(role_names_for_act) <= 1:
            continue
        primary = str(main.get("lane") or "")
        if primary not in role_names_for_act:
            primary = role_names_for_act[0]
        others = [nm for nm in role_names_for_act if nm != primary]
        incoming = [e for e in edges if isinstance(e, Mapping)
                    and str(e.get("t")) == code and not e.get("ghost") and not e.get("loop")]
        members = [code]
        for idx, lane in enumerate(others, start=2):
            copy_id = f"{code}#{idx}"
            while any(str(n.get("id")) == copy_id for n in nodes):
                idx += 1
                copy_id = f"{code}#{idx}"
            copy_node: dict[str, Any] = {
                "id": copy_id, "type": "act", "lane": lane,
                "label": str(main.get("label") or code), "auto": True,
            }
            if main.get("kcp"):
                copy_node["kcp"] = True
            nodes.append(copy_node)
            members.append(copy_id)
            for e in incoming:
                edges.append({"f": e.get("f"), "t": copy_id, "ghost": True})
        gid = f"{code}G"
        groups.append({"id": gid, "members": members})
        existing_group_ids.add(gid)
        added.append({"id": gid, "members": members})
    return added


def _assert_multi_role_groups_materialized(spec: Mapping[str, Any], model: Any,
                                           adapted: Mapping[str, Any]) -> None:
    """Fail closed if a multi-role activity is rendered without its dashed group."""
    from .activity_codes import canonicalize_activity_code_or_keep
    d = model.to_dict() if callable(getattr(model, "to_dict", None)) else dict(model)
    role_names = {str(r.get("id")): str(r.get("name") or "").strip()
                  for r in (d.get("roles") or []) if isinstance(r, Mapping) and r.get("id") is not None}
    lanes = set(spec.get("lanes") or [])
    display = ((adapted.get("adaptation") or {}).get("display_codes_by_source_code") or {})
    node_ids = {str(n.get("id")) for n in (spec.get("nodes") or []) if isinstance(n, Mapping)}
    groups = {str(g.get("id")): [str(m) for m in (g.get("members") or [])]
              for g in (spec.get("groups") or []) if isinstance(g, Mapping)}
    for a in (d.get("activities") or []):
        if not isinstance(a, Mapping):
            continue
        names = [role_names.get(str(rid), "") for rid in (a.get("role_refs") or [])]
        visible = {nm for nm in names if nm and nm in lanes}
        if len(visible) < 2:
            continue
        raw_code = str(a.get("code") or "").strip()
        code = str(display.get(raw_code) or canonicalize_activity_code_or_keep(raw_code))
        members = groups.get(f"{code}G") or []
        if code not in members or len(set(members)) < 2 or any(m not in node_ids for m in members):
            raise ValueError(f"COLLABORATION_GROUPS_MISSING: {code} roles={sorted(visible)}")


def _reorder_lanes_for_crossings(adapted: dict[str, Any]) -> list[list[str]]:
    """Swap target swimlanes only when adjacent-layer flow edges are inverted.

    Keeps the user's role order untouched when no inversion exists.  Each step
    strictly reduces the inversion count, preferring swaps between the target
    lanes already involved in an inversion; ties use sorted role names.
    """
    from collections import deque
    roles = list(adapted.get("roles") or [])
    lanes: list[str] = []
    for r in roles:
        nm = str(r.get("name") or "").strip()
        if nm and nm not in lanes:
            lanes.append(nm)
    if len(lanes) < 2:
        return []
    lane_of = {str(a.get("code") or ""): str(a.get("responsible_role") or "").strip()
               for a in (adapted.get("activities") or []) if isinstance(a, Mapping)}
    lane_of = {c: l for c, l in lane_of.items() if c and l in lanes}
    edges = sorted({(str(e.get("from") or ""), str(e.get("to") or ""))
                    for e in (adapted.get("flow_edges") or []) if isinstance(e, Mapping)
                    and str(e.get("from") or "") in lane_of and str(e.get("to") or "") in lane_of
                    and str(e.get("from") or "") != str(e.get("to") or "")})
    if not edges:
        return []
    nodes = sorted(lane_of)
    indeg = {n: 0 for n in nodes}
    outs: dict[str, list[str]] = {n: [] for n in nodes}
    for f, t in edges:
        indeg[t] += 1
        outs[f].append(t)
    q = deque([n for n in nodes if indeg[n] == 0])
    layer = {n: 0 for n in nodes}
    while q:
        n = q.popleft()
        for t in outs[n]:
            layer[t] = max(layer[t], layer[n] + 1)
            indeg[t] -= 1
            if indeg[t] == 0:
                q.append(t)

    def inversions(order: list[str]) -> list[tuple[str, str, str, str]]:
        pos = {l: i for i, l in enumerate(order)}
        out: list[tuple[str, str, str, str]] = []
        for i, (a, b) in enumerate(edges):
            for c, d in edges[i + 1:]:
                if a == c or b == d or layer[b] != layer[a] + 1 or layer[d] != layer[c] + 1:
                    continue
                la, lb, lc, ld = lane_of[a], lane_of[b], lane_of[c], lane_of[d]
                if len({la, lb, lc, ld}) < 4:
                    continue
                if layer[a] == layer[c] and layer[b] == layer[d] and \
                        (pos[la] - pos[lc]) * (pos[lb] - pos[ld]) < 0:
                    out.append((la, lc, lb, ld))
        return out

    order = list(lanes)
    swapped: list[list[str]] = []
    for _ in range(len(lanes) * len(lanes)):
        iv = inversions(order)
        if not iv:
            break
        targets = {lb for _la, _lc, lb, _ld in iv} | {ld for _la, _lc, _lb, ld in iv}
        cur = len(iv)
        best: tuple[int, int, int] | None = None
        for only_targets in (True, False):
            for i in range(len(order)):
                for j in range(i + 1, len(order)):
                    if order[i] not in targets and order[j] not in targets:
                        continue
                    if only_targets and not (order[i] in targets and order[j] in targets):
                        continue
                    cand = list(order)
                    cand[i], cand[j] = cand[j], cand[i]
                    n = len(inversions(cand))
                    if n < cur and (best is None or (n, order[i], order[j]) <
                                    (best[0], order[best[1]], order[best[2]])):
                        best = (n, i, j)
            if best is not None:
                break
        if best is None:
            break
        _, i, j = best
        order[i], order[j] = order[j], order[i]
        swapped.append([order[i], order[j]])
    if not swapped:
        return []
    rank = {l: i for i, l in enumerate(order)}
    adapted["roles"] = sorted(
        roles, key=lambda r: (rank.get(str(r.get("name") or "").strip(), len(order)),
                              str(r.get("name") or "")))
    return swapped


# ---------------------------------------------------------------------------
# Explicit engine-native full graph (gateways / conditions / interface hexes /
# multi-terminal ends / return loops / multi-role ghost groups).
#
# The mature engine already understands these first-class topology objects.
# When a FlowModel carries them explicitly (with engine-native attributes such
# as gate/band/iface/auto/ghost/loop/from_act), the adapter must translate them
# losslessly instead of collapsing them into a single-END activity DAG.  This
# compiler is data-driven and never rewrites topology; invalid or ambiguous
# declarations fail closed with a DIAGRAM_* error.
# ---------------------------------------------------------------------------

_NATIVE_NODE_KINDS = {
    "activity", "act", "term", "start", "end", "terminate", "pause", "suspend",
    "evt", "and", "or", "gate", "gateway", "merge", "hex", "ext", "external_process",
}
_NATIVE_GATE_KINDS = {"and", "or", "gate", "gateway", "merge"}
_NATIVE_SEMANTIC_NODE_KINDS = _NATIVE_NODE_KINDS - {"activity", "act"}
_NATIVE_NODE_ATTR_KEYS = ("gate", "band", "iface", "auto", "slot", "branch")
_NATIVE_EDGE_ATTR_KEYS = ("ghost", "loop", "from_act", "up_evt", "fanout_group")


def _native_attr(obj: Any, key: str, default: Any = None) -> Any:
    if not isinstance(obj, Mapping):
        return default
    val = obj.get(key)
    if val is None:
        extras = obj.get("extras")
        if isinstance(extras, Mapping):
            val = extras.get(key)
    return default if val is None else val


def _native_node_key(n: Mapping[str, Any]) -> str:
    return str(n.get("node_id") or n.get("id") or "").strip()


def _native_node_kind(n: Mapping[str, Any]) -> str:
    return str(n.get("kind") or n.get("type") or "").strip()


def _native_node_name(n: Mapping[str, Any]) -> str:
    val = n.get("name")
    if val is None:
        val = n.get("label")
    return str(val or "").strip()


def _native_edge_end(e: Mapping[str, Any], side: str) -> str:
    if side == "from":
        for key in ("source_node_id", "from", "source", "f"):
            if e.get(key) not in (None, ""):
                return str(e.get(key)).strip()
    else:
        for key in ("target_node_id", "to", "target", "t"):
            if e.get(key) not in (None, ""):
                return str(e.get(key)).strip()
    return ""


def _uses_explicit_engine_graph(d: Mapping[str, Any]) -> bool:
    """True when the model explicitly declares engine-native topology objects.

    Pure-activity DAGs and simple start/end canonical graphs keep their existing
    compilers.  Legacy mixed flow2 graphs (evt/and collapse syntax without any
    engine-native attributes, as used by the historical adapter) also keep the
    legacy path.  Explicit gateway/interface/loop/ghost/group attributes select
    the lossless native path.
    """
    raw_nodes = [n for n in (d.get("flow_nodes") or []) if isinstance(n, Mapping)]
    if not raw_nodes:
        return False
    kinds = {_native_node_kind(n) for n in raw_nodes}
    if not kinds or (kinds - _NATIVE_NODE_KINDS):
        return False
    # start/end-only canonical graphs stay on FlowSpecCompiler.
    if not (kinds & {"term", "evt", "and", "or", "gate", "gateway", "merge", "hex",
                     "ext", "external_process"}):
        return False
    end_terms = 0
    for n in raw_nodes:
        kind = _native_node_kind(n)
        if bool(_native_attr(n, "auto", False)) or bool(_native_attr(n, "branch", False)):
            return True
        if kind in ("activity", "act") and "#" in _native_node_key(n):
            return True
        if kind in _NATIVE_GATE_KINDS and str(_native_attr(n, "gate", "") or "").strip():
            return True
        if kind in ("term", "end", "terminate") and _native_node_name(n).startswith("结束"):
            end_terms += 1
    if end_terms > 1:
        return True
    raw_edges = [e for e in (d.get("flow_edges") or []) if isinstance(e, Mapping)]
    for e in raw_edges:
        if any(_native_attr(e, k) not in (None, "", False) for k in _NATIVE_EDGE_ATTR_KEYS):
            return True
    groups = d.get("groups")
    if not groups and isinstance(d.get("extras"), Mapping):
        groups = d["extras"].get("diagram_groups")
    if groups:
        return True
    if kinds & _NATIVE_GATE_KINDS:
        outdeg: dict[str, int] = {}
        for e in raw_edges:
            src = _native_edge_end(e, "from")
            outdeg[src] = outdeg.get(src, 0) + 1
        for n in raw_nodes:
            if _native_node_kind(n) in _NATIVE_GATE_KINDS and outdeg.get(_native_node_key(n), 0) > 1:
                return True
    return False


def _compile_engine_native_graph(d: Mapping[str, Any], *, engine_dir: Any = None
                                 ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Losslessly translate an explicit engine-native FlowModel graph to FlowSpec."""
    roles_raw = [r for r in (d.get("roles") or []) if isinstance(r, Mapping)]
    role_names: list[str] = []
    role_by_id: dict[str, str] = {}
    for r in roles_raw:
        nm = str(r.get("name") or "").strip()
        if r.get("id") is not None:
            role_by_id[str(r.get("id"))] = nm
        if nm and nm not in role_names:
            role_names.append(nm)
    if not role_names:
        raise ValueError("DIAGRAM_ENGINE_INPUT_EMPTY: model requires roles and activities")
    acts = [dict(a) for a in (d.get("activities") or []) if isinstance(a, Mapping)]
    if not acts:
        raise ValueError("DIAGRAM_ENGINE_INPUT_EMPTY: model requires roles and activities")
    act_by_code = {str(a.get("code") or "").strip(): a for a in acts if str(a.get("code") or "").strip()}
    act_by_id = {str(a.get("id")): a for a in acts if a.get("id") is not None}
    kcp_codes: set[str] = set()
    for km in d.get("kcps") or []:
        if not isinstance(km, Mapping):
            continue
        acode = str(km.get("activity_code") or "").strip()
        if not acode:
            aref = km.get("activity_ref")
            act = act_by_id.get(str(aref)) if aref is not None else None
            acode = str(act.get("code") or "").strip() if act else str(aref or "").strip()
        if acode:
            kcp_codes.add(acode)

    raw_nodes = [dict(n) for n in (d.get("flow_nodes") or []) if isinstance(n, Mapping)]
    raw_edges = [dict(e) for e in (d.get("flow_edges") or []) if isinstance(e, Mapping)]
    if not raw_nodes:
        raise ValueError("DIAGRAM_FLOW_NODES_MISSING")
    if not raw_edges:
        raise ValueError("DIAGRAM_TOPOLOGY_UNCONFIRMED: explicit graph requires flow_edges")

    node_by_key: dict[str, dict[str, Any]] = {}
    kind_by_key: dict[str, str] = {}
    code_by_key: dict[str, str] = {}
    raw_key_by_code: dict[str, str] = {}
    for n in raw_nodes:
        key, kind = _native_node_key(n), _native_node_kind(n)
        if not key:
            raise ValueError("DIAGRAM_FLOW_NODE_ID_MISSING")
        if key in node_by_key:
            raise ValueError(f"DIAGRAM_NODE_ID_DUPLICATE: {key}")
        if kind not in _NATIVE_NODE_KINDS:
            raise ValueError(f"DIAGRAM_UNSUPPORTED_NODE_KIND: {kind or '<empty>'} (node {key})")
        node_by_key[key] = n
        kind_by_key[key] = kind
        if kind in ("activity", "act"):
            base = key.split("#", 1)[0]
            ref = str(n.get("activity_ref") or "").strip()
            act = act_by_id.get(ref) if ref else None
            if act is None:
                act = act_by_code.get(base)
            if act is None:
                raise ValueError(f"DIAGRAM_ACTIVITY_REF_UNKNOWN: node {key} -> {ref or base}")
            code = str(act.get("code") or base).strip()
            code_by_key[key] = code
            if "#" not in key:
                prev = raw_key_by_code.get(code)
                if prev is not None and prev != key:
                    raise ValueError(f"DIAGRAM_ACTIVITY_NODE_DUPLICATE: activity {code} has multiple main nodes")
                raw_key_by_code[code] = key

    def activity_label(key: str) -> str:
        code = code_by_key.get(key) or key.split("#", 1)[0]
        main_key = raw_key_by_code.get(code)
        if main_key and main_key in node_by_key:
            nm = _native_node_name(node_by_key[main_key])
        else:
            nm = _native_node_name(node_by_key[key])
        if not nm:
            act = act_by_code.get(code) or {}
            nm = str(act.get("name") or key)
        m = re.match(r"^\d+\s+(.*)$", nm)
        if m:
            nm = m.group(1)
        return f"{code} {nm}".strip()

    def node_lane(key: str, kind: str, n: Mapping[str, Any]) -> str:
        lane = str(_native_attr(n, "lane") or n.get("role_text") or n.get("role") or "").strip()
        if lane:
            return lane
        if kind in ("activity", "act"):
            ref = str(n.get("activity_ref") or "").strip()
            act = act_by_id.get(ref) or act_by_code.get(code_by_key.get(key, key.split("#", 1)[0]))
            if act:
                for rr in act.get("role_refs") or []:
                    nm = role_by_id.get(str(rr), "")
                    if nm:
                        return nm
                rt = str(act.get("role_text") or "").strip()
                if rt:
                    first = re.split(r"[/、,，;；]", rt)[0].strip()
                    if first:
                        return first
        return ""

    used_lanes: set[str] = set()
    for key, n in node_by_key.items():
        ln = node_lane(key, kind_by_key[key], n)
        if ln:
            used_lanes.add(ln)
    for a in acts:
        for rr in a.get("role_refs") or []:
            nm = role_by_id.get(str(rr), "")
            if nm:
                used_lanes.add(nm)
    lanes = [nm for nm in role_names if nm in used_lanes]

    spec_nodes: list[dict[str, Any]] = []
    node_manifest: list[dict[str, Any]] = []
    alias_to_spec: dict[str, str] = {}
    spec_id_by_key: dict[str, str] = {}
    spec_kind_by_id: dict[str, str] = {}
    auto_spec_ids: set[str] = set()
    band_slots: dict[str, int] = {"up": 0, "down": 0}
    node_count_by_kind: dict[str, int] = {}

    def add_alias(alias: Any, spec_id: str) -> None:
        a = str(alias or "").strip()
        if not a:
            return
        prev = alias_to_spec.get(a)
        if prev is not None and prev != spec_id:
            raise ValueError(f"DIAGRAM_NODE_ALIAS_CONFLICT: {a} -> {prev}/{spec_id}")
        alias_to_spec[a] = spec_id

    for key, n in node_by_key.items():
        kind = kind_by_key[key]
        name = _native_node_name(n)
        lane = node_lane(key, kind, n)
        is_ext_node = kind in ("ext", "external_process")
        if (not lane and not is_ext_node) or (lane and lane not in lanes):
            raise ValueError(
                f"DIAGRAM_NATIVE_LANE_UNRESOLVED: node {key} lane {lane or '<empty>'!r} is not a model role")
        auto = bool(_native_attr(n, "auto", False)) or (kind in ("activity", "act") and "#" in key)
        spec_id = key
        node: dict[str, Any]
        if kind in ("activity", "act"):
            node = {"id": spec_id, "type": "act", "lane": lane, "label": activity_label(key)}
            code = code_by_key.get(key, "")
            if bool(n.get("kcp_flag") or n.get("kcp_ref") or _native_attr(n, "kcp", False)
                    or (code and code in kcp_codes)):
                node["kcp"] = True
            if auto:
                node["auto"] = True
                auto_spec_ids.add(spec_id)
        elif kind == "term":
            if not name:
                raise ValueError(f"DIAGRAM_NODE_LABEL_MISSING: {key}")
            if name == "开始" and key != "S":
                spec_id = "S"
            node = {"id": spec_id, "type": "term", "lane": lane, "label": name}
        elif kind == "start":
            spec_id = "S"
            node = {"id": "S", "type": "term", "lane": lane, "label": "开始"}
        elif kind == "end":
            label = name or key
            m = re.match(r"^(?:流程)?结束[（(](.+)[）)]$", label)
            inner = m.group(1).strip() if m else label.strip()
            if inner in ("结束", "流程", "流程结束", "结束节点", "流程结束节点"):
                label = "结束"
            elif m:
                label = f"结束（{inner}）"
            elif not label.startswith("开始"):
                label = f"结束（{label}）"
            if spec_id == "S":
                raise ValueError(f"DIAGRAM_NODE_ID_COLLISION: {key}")
            node = {"id": spec_id, "type": "term", "lane": lane, "label": label}
        elif kind in ("terminate", "pause", "suspend"):
            if not name:
                raise ValueError(f"DIAGRAM_NODE_LABEL_MISSING: {key}")
            node = {"id": spec_id, "type": "term", "lane": lane, "label": name}
        elif kind == "evt":
            if not name:
                raise ValueError(f"DIAGRAM_NODE_LABEL_MISSING: {key}")
            node = {"id": spec_id, "type": "evt", "lane": lane, "label": name}
        elif kind in _NATIVE_GATE_KINDS:
            gate = str(_native_attr(n, "gate", None) or ("OR" if kind == "or" else "AND")).strip().upper()
            if gate not in ("AND", "OR"):
                raise ValueError(f"DIAGRAM_UNSUPPORTED_GATE: {key} gate {gate!r}")
            node = {"id": spec_id, "type": "and", "lane": lane, "gate": gate}
        elif kind == "hex":
            if not name:
                raise ValueError(f"DIAGRAM_NODE_LABEL_MISSING: {key}")
            node = {"id": spec_id, "type": "hex", "lane": lane, "label": name}
            for attr_name in ("band", "iface"):
                val = str(_native_attr(n, attr_name, "") or "").strip().lower()
                if val:
                    if val not in ("up", "down"):
                        raise ValueError(f"DIAGRAM_INTERFACE_BAND_INVALID: hex {key} {attr_name}={val!r}")
                    node[attr_name] = val
        else:  # ext / external_process
            if not name:
                raise ValueError(f"DIAGRAM_NODE_LABEL_MISSING: {key}")
            band = str(_native_attr(n, "band", "") or "").strip().lower()
            if not band:
                direction = str(n.get("direction") or _native_attr(n, "direction", "") or "").strip().lower()
                if direction in ("upstream", "up"):
                    band = "up"
                elif direction in ("downstream", "down"):
                    band = "down"
            if band not in ("up", "down"):
                raise ValueError(f"DIAGRAM_EXT_BAND_INVALID: ext {key} needs band up|down or direction")
            slot_raw = _native_attr(n, "slot", None)
            if slot_raw is None or str(slot_raw).strip() == "":
                slot = band_slots[band]
                band_slots[band] += 1
            else:
                slot = int(slot_raw)
            node = {"id": spec_id, "type": "ext", "label": name, "band": band, "slot": slot}
            if lane:
                node["lane"] = lane

        if spec_id in spec_kind_by_id:
            raise ValueError(f"DIAGRAM_NODE_ID_COLLISION: {spec_id}")
        spec_id_by_key[key] = spec_id
        spec_kind_by_id[spec_id] = kind
        add_alias(key, spec_id)
        add_alias(n.get("id"), spec_id)
        add_alias(n.get("node_id"), spec_id)
        if kind in ("activity", "act") and "#" not in key:
            add_alias(code_by_key.get(key), spec_id)
        node_count_by_kind[kind] = node_count_by_kind.get(kind, 0) + 1
        spec_nodes.append(node)
        node_manifest.append({
            "source_id": key, "spec_id": spec_id, "source_type": kind,
            "engine_type": node["type"], "lane": lane, "label": node.get("label", ""),
            "auto": bool(auto), "kcp": bool(node.get("kcp")),
        })

    def resolve_endpoint(raw: str, eid: str) -> str:
        r = str(raw or "").strip()
        if r in alias_to_spec:
            return alias_to_spec[r]
        raise ValueError(f"DIAGRAM_EDGE_ENDPOINT_UNKNOWN: {eid} endpoint {r or '<empty>'!r}")

    parsed_edges: list[dict[str, Any]] = []
    for idx, e in enumerate(raw_edges):
        eid = str(e.get("code") or e.get("id") or f"E{idx + 1:03d}")
        f = resolve_endpoint(_native_edge_end(e, "from"), eid)
        t = resolve_endpoint(_native_edge_end(e, "to"), eid)
        kind = str(e.get("kind") or "").strip().lower()
        loop = bool(_native_attr(e, "loop", False)) or kind in ("return", "loop")
        ghost = bool(_native_attr(e, "ghost", False)) or kind == "ghost"
        if loop and ghost:
            raise ValueError(f"DIAGRAM_EDGE_KIND_CONFLICT: {eid} cannot be both loop and ghost")
        if ghost and kind == "ext":
            raise ValueError(f"DIAGRAM_EDGE_KIND_CONFLICT: {eid} cannot be both ext and ghost")
        label = str(e.get("label") or e.get("condition") or "").strip()
        parsed_edges.append({
            "eid": eid, "f": f, "t": t, "kind": kind, "loop": loop, "ghost": ghost,
            "label": label, "from_act_raw": _native_attr(e, "from_act", ""),
            "up_evt": bool(_native_attr(e, "up_evt", False)),
            "ext": kind == "ext",
        })

    def is_act(spec_id: str) -> bool:
        return spec_kind_by_id.get(spec_id) in ("activity", "act")

    # Forward topology (excluding declared loops / ghost mirrors / interface
    # edges) must be acyclic.  A back edge that forgot its loop/from_act
    # declaration is rejected instead of being silently redrawn as forward.
    _forward_adj: dict[str, list[tuple[str, str]]] = {}
    for p in parsed_edges:
        if p["loop"] or p["ghost"] or p["ext"]:
            continue
        _forward_adj.setdefault(p["f"], []).append((p["t"], p["eid"]))
    _visit: dict[str, int] = {}

    def _dfs_cycle(u: str) -> None:
        _visit[u] = 1
        for v, eid in _forward_adj.get(u, []):
            if _visit.get(v) == 1:
                raise ValueError(
                    f"DIAGRAM_TOPOLOGY_CYCLE: {eid} ({u}->{v}) forms a cycle; "
                    "back edge must be declared as loop with from_act")
            if _visit.get(v, 0) == 0:
                _dfs_cycle(v)
        _visit[u] = 2

    for _sid in spec_kind_by_id:
        if _visit.get(_sid, 0) == 0:
            _dfs_cycle(_sid)

    # Gateway validation: AND/OR is a merge (>=2 incoming) and must have an outlet.
    for spec_id, kind in spec_kind_by_id.items():
        if kind not in _NATIVE_GATE_KINDS:
            continue
        ins = {p["f"] for p in parsed_edges if p["t"] == spec_id and not p["ghost"] and not p["loop"]}
        outs = [p for p in parsed_edges if p["f"] == spec_id and not p["ghost"] and not p["loop"]]
        if len(ins) < 2:
            raise ValueError(f"DIAGRAM_GATEWAY_INVALID: {spec_id} requires >=2 incoming branches (A45)")
        if not outs:
            raise ValueError(f"DIAGRAM_GATEWAY_INVALID: {spec_id} has no outgoing branch")

    # evt validation: one activity predecessor, >=1 labelled branch.
    for spec_id, kind in spec_kind_by_id.items():
        if kind != "evt":
            continue
        ins = [p for p in parsed_edges if p["t"] == spec_id and not p["ghost"] and not p["loop"]]
        outs = [p for p in parsed_edges if p["f"] == spec_id and not p["ghost"] and not p["loop"]]
        if len(ins) != 1 or not is_act(ins[0]["f"]):
            raise ValueError(f"DIAGRAM_EVT_PREDECESSOR_INVALID: evt {spec_id} requires one activity predecessor")
        if not outs:
            raise ValueError(f"DIAGRAM_EVT_ORPHAN: evt {spec_id} has no outgoing branch")
        for p in outs:
            if not p["label"]:
                raise ValueError(
                    f"DIAGRAM_EVT_BRANCH_LABEL_MISSING: {p['eid']} ({spec_id}->{p['t']}) requires a branch condition label")

    # An activity may branch directly to at most one successor activity; a
    # second direct activity exit needs an explicit event/gateway decision
    # (never an unconfirmed implicit multi-exit).
    for spec_id, kind in spec_kind_by_id.items():
        if not is_act(spec_id):
            continue
        direct_act_outs = [p["t"] for p in parsed_edges
                           if p["f"] == spec_id and not p["ghost"] and not p["loop"]
                           and not p["ext"] and is_act(p["t"])]
        if len(direct_act_outs) > 1:
            raise ValueError(
                f"DIAGRAM_UNCONFIRMED_MULTI_EXIT: activity {spec_id} has multiple direct activity exits "
                f"{sorted(set(direct_act_outs))}; declare an explicit evt/gateway branch")

    # Loop edge validation and owner derivation (loop must return to an activity).
    for p in parsed_edges:
        if not p["loop"]:
            continue
        if not is_act(p["t"]):
            raise ValueError(f"DIAGRAM_LOOP_TARGET_NOT_ACTIVITY: {p['eid']} target {p['t']} is not an activity")
        owner_raw = str(p.get("from_act_raw") or "").strip()
        owner = ""
        if owner_raw:
            owner = resolve_endpoint(owner_raw, p["eid"] + ":from_act")
        elif is_act(p["f"]):
            owner = p["f"]
        elif spec_kind_by_id.get(p["f"]) == "evt":
            preds = [q["f"] for q in parsed_edges
                     if q["t"] == p["f"] and not q["ghost"] and not q["loop"]]
            if len(preds) == 1 and is_act(preds[0]):
                owner = preds[0]
        if not owner or not is_act(owner):
            raise ValueError(
                f"DIAGRAM_LOOP_OWNER_UNRESOLVED: {p['eid']} loop {p['f']}->{p['t']} needs from_act activity")
        p["from_act"] = owner

    # Start/end presence (terminals are explicit for the native graph).
    starts = [n for n in spec_nodes if n["type"] == "term" and (n["id"] == "S" or n.get("label") == "开始")]
    ends = [n for n in spec_nodes if n["type"] == "term" and str(n.get("label", "")).startswith("结束")]
    if len(starts) != 1:
        raise ValueError(f"DIAGRAM_START_NODE_INVALID: expected exactly one start term, found {len(starts)}")
    if len(ends) < 1:
        raise ValueError("DIAGRAM_END_NODE_MISSING: explicit graph requires at least one end term")

    # ---- multi-role collaboration: copies / ghost edges / groups ----------
    spec_node_by_id = {n["id"]: n for n in spec_nodes}
    visible_roles_by_code: dict[str, list[str]] = {}
    for code, a in act_by_code.items():
        vis: list[str] = []
        for rr in a.get("role_refs") or []:
            nm = role_by_id.get(str(rr), "")
            if nm and nm in lanes and nm not in vis:
                vis.append(nm)
        visible_roles_by_code[code] = vis
    multi_codes = [c for c in [str(a.get("code") or "").strip() for a in acts]
                   if c and len(visible_roles_by_code.get(c) or []) >= 2]

    expected_groups: list[dict[str, Any]] = []
    group_of_copy: dict[str, str] = {}
    for code in multi_codes:
        main_key = raw_key_by_code.get(code) or code
        main_id = spec_id_by_key.get(main_key, main_key)
        main_node = spec_node_by_id.get(main_id)
        if main_node is None or main_node.get("type") != "act":
            raise ValueError(f"COLLABORATION_GROUPS_MISSING: activity {code} has no main node")
        vis = visible_roles_by_code[code]
        primary = main_node.get("lane", "")
        if primary not in vis:
            raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: activity {code} primary lane {primary!r} not in roles {vis}")
        others = [ln for ln in vis if ln != primary]
        copies = [n for n in spec_nodes if n["type"] == "act" and n.get("auto")
                  and str(n["id"]).split("#", 1)[0] == main_id]
        copy_by_lane: dict[str, str] = {}
        for cp in copies:
            ln = cp.get("lane", "")
            if ln not in others:
                raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: copy {cp['id']} lane {ln!r} not in activity {code} roles {others}")
            if ln in copy_by_lane:
                raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: activity {code} has duplicate copy in lane {ln}")
            copy_by_lane[ln] = str(cp["id"])
        missing = [ln for ln in others if ln not in copy_by_lane]
        if missing:
            raise ValueError(f"COLLABORATION_GROUPS_MISSING: {code} roles={vis} missing auto copies in lanes {missing}")
        members = [main_id] + [copy_by_lane[ln] for ln in others]
        gid = f"{main_id}G"
        for m in members[1:]:
            if m in group_of_copy:
                raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: copy {m} appears in multiple groups")
            group_of_copy[m] = gid
        expected_groups.append({"id": gid, "members": members, "main": main_id})

    # Every auto copy must belong to a declared multi-role activity.
    covered_copies = set(group_of_copy)
    stray = sorted(auto_spec_ids - covered_copies)
    if stray:
        raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: auto copies without multi-role activity: {stray}")

    # Ghost edges: target must be an auto copy; sources must mirror main's solid inputs.
    for p in parsed_edges:
        if not p["ghost"]:
            continue
        if p["t"] not in auto_spec_ids:
            raise ValueError(f"DIAGRAM_GHOST_EDGE_INVALID: {p['eid']} target {p['t']} is not an auto copy")
        if p["f"] in auto_spec_ids:
            raise ValueError(f"DIAGRAM_GHOST_EDGE_INVALID: {p['eid']} source {p['f']} must not be an auto copy")
    for g in expected_groups:
        main_id = g["main"]
        main_sources = {p["f"] for p in parsed_edges
                        if p["t"] == main_id and not p["ghost"] and not p["loop"] and not p["ext"]}
        for copy_id in g["members"][1:]:
            ghost_sources = {p["f"] for p in parsed_edges if p["t"] == copy_id and p["ghost"]}
            missing = main_sources - ghost_sources
            if missing:
                raise ValueError(
                    f"DIAGRAM_GHOST_EDGE_MISSING: copy {copy_id} lacks ghost input from {sorted(missing)}")
            extra = ghost_sources - main_sources
            if extra:
                raise ValueError(
                    f"DIAGRAM_GHOST_EDGE_INVALID: copy {copy_id} ghost input from non-primary source {sorted(extra)}")

    # Declared groups must agree with the derived multi-role groups (fail closed).
    declared: Any = d.get("groups")
    if declared is None and isinstance(d.get("extras"), Mapping):
        declared = d["extras"].get("diagram_groups")
    if declared is not None:
        if not isinstance(declared, list):
            raise ValueError("DIAGRAM_COLLABORATION_GROUP_INVALID: groups must be a list")
        declared_by_main: dict[str, Mapping[str, Any]] = {}
        for g in declared:
            if not isinstance(g, Mapping):
                raise ValueError("DIAGRAM_COLLABORATION_GROUP_INVALID: group entry must be an object")
            members = [str(m) for m in (g.get("members") or [])]
            mains = [m for m in members if "#" not in m]
            if len(mains) != 1 or len(set(members)) != len(members) or len(members) < 2:
                raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: group {g.get('id')!r} must be 1 main + N unique copies")
            main_id = mains[0]
            if main_id in declared_by_main:
                raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: duplicate group for main {main_id}")
            for m in members:
                if m not in spec_node_by_id:
                    raise ValueError(f"DIAGRAM_COLLABORATION_GROUP_INVALID: group {g.get('id')!r} member {m!r} missing from nodes")
            declared_by_main[main_id] = g
        expected_by_main = {g["main"]: g for g in expected_groups}
        if set(declared_by_main) != set(expected_by_main):
            missing = sorted(set(expected_by_main) - set(declared_by_main))
            extra = sorted(set(declared_by_main) - set(expected_by_main))
            raise ValueError(
                f"DIAGRAM_COLLABORATION_GROUP_INVALID: declared groups mismatch multi-role activities "
                f"(missing={missing}, extra={extra})")
        groups: list[dict[str, Any]] = []
        for main_id, exp in expected_by_main.items():
            dg = declared_by_main[main_id]
            members = [str(m) for m in (dg.get("members") or [])]
            if str(dg.get("id") or "") != exp["id"] or set(members) != set(exp["members"]):
                raise ValueError(
                    f"DIAGRAM_COLLABORATION_GROUP_INVALID: group {dg.get('id')!r} does not match "
                    f"activity {main_id} group {exp['id']!r} members {exp['members']}")
            groups.append({"id": exp["id"], "members": members})
    else:
        groups = [{"id": g["id"], "members": list(g["members"])} for g in expected_groups]

    # ---- assemble spec edges ----------------------------------------------
    spec_edges: list[dict[str, Any]] = []
    edge_manifest: list[dict[str, Any]] = []
    for p in parsed_edges:
        edge: dict[str, Any] = {"f": p["f"], "t": p["t"]}
        if p["loop"]:
            edge["loop"] = True
            edge["from_act"] = p["from_act"]
            if p["label"]:
                edge["label"] = p["label"]
        elif p["ghost"]:
            edge["ghost"] = True
        elif p["ext"]:
            edge["kind"] = "ext"
            if p["label"]:
                edge["label"] = p["label"]
        else:
            if p["label"]:
                edge["label"] = p["label"]
            if p["up_evt"]:
                edge["up_evt"] = True
        spec_edges.append(edge)
        edge_manifest.append({
            "source_edge_id": p["eid"], "from": p["f"], "to": p["t"],
            "engine_kind": ("loop" if p["loop"] else "ghost" if p["ghost"] else
                            "ext" if p["ext"] else "flow"),
            "label": p["label"], "from_act": p.get("from_act", ""),
        })

    proc = d.get("process") or {}
    process_name = ""
    if isinstance(proc, Mapping):
        process_name = str(proc.get("name") or proc.get("l4_name") or "").strip()
    if not process_name:
        process_name = str(d.get("process_name") or d.get("name") or "").strip() or "流程"

    spec = {
        "l4": process_name,
        "meta": {
            "l4": process_name, "name": process_name, "title": process_name,
            "note": "Compiled from explicit engine-native FlowModel graph: %d nodes, %d edges, %d groups"
                    % (len(spec_nodes), len(spec_edges), len(groups)),
            "round17": True,
            "options": {"round17": True},
            "compiler": "flow_expert_core.diagram_service.native_graph/1.0",
        },
        "lanes": lanes,
        "nodes": spec_nodes,
        "edges": spec_edges,
        "groups": groups,
    }
    loop_count = sum(1 for e in spec_edges if e.get("loop"))
    ghost_count = sum(1 for e in spec_edges if e.get("ghost"))
    adaptation = {
        "schema": "flow.expert.diagram-native-graph-adapter/1.0",
        "source_kind": "explicit-engine-native-graph",
        "canonical_engine": "flow_engine8",
        "source_node_kinds": node_count_by_kind,
        "source_edge_count": len(raw_edges),
        "node_count": len(spec_nodes),
        "edge_count": len(spec_edges),
        "loop_edges": loop_count,
        "ghost_edges": ghost_count,
        "groups": [g["id"] for g in groups],
        "lanes": list(lanes),
    }
    validation = {
        "ok": True, "issues": [], "native_graph": True,
        "nodes": len(spec_nodes), "edges": len(spec_edges),
        "loop_edges": loop_count, "ghost_edges": ghost_count, "groups": len(groups),
    }
    try:
        fp = fef.engine_fingerprint(engine_dir)
        contract = fef.diagram_rule_contract()
        engine_info = {
            "engine_dir": fef._display_path(Path(fp["dir"])),
            "engine_version": fp["version"],
            "engine_sources_sha256": fp["sources_sha256"],
            "diagram_rules": {
                "round17": True,
                "expected_rule_count": contract["full_count"],
                "expected_rule_ids": contract["full_rule_ids"],
                "version": contract["version"],
                "engine_sha256": contract["engine_sha256"],
            },
        }
    except Exception:  # noqa: BLE001 - manifest metadata must not mask validation errors
        engine_info = {}
    manifest = {
        "compiler": "flow_expert_core.diagram_service.native_graph/1.0",
        "schema": "flow.expert.diagram-native-manifest/1.0",
        "flow_name": process_name,
        "source_counts": {
            "roles": len(role_names), "activities": len(acts),
            "flow_nodes": len(raw_nodes), "flow_edges": len(raw_edges),
            "kcps": len(d.get("kcps") or []), "scenes": len(d.get("scenes") or []),
        },
        "spec_counts": {
            "lanes": len(lanes), "nodes": len(spec_nodes), "edges": len(spec_edges),
            "groups": len(groups), "loop_edges": loop_count, "ghost_edges": ghost_count,
        },
        "nodes": node_manifest, "edges": edge_manifest, "groups": groups,
        "warnings": [], "round17": True, "engine_fork": engine_info,
    }
    return spec, manifest, adaptation, validation


def render_source_flow_diagram(model: Any, outdir: str | Path, *,
                               engine_dir: str | Path | None = None) -> dict[str, Any]:
    """Invoke the inherited standalone engine on its complete rule set.

    ready_for_embed requires every rule in the versioned diagram rule index
    (base + round17 = full) to pass and the delivered bitmap to be the
    complete, unmodified original PNG at the renderer's registered native
    scale.  Online document width and projected type size are advisory only.
    """
    wd = Path(outdir)
    wd.mkdir(parents=True, exist_ok=True)
    d_view = model.to_dict() if callable(getattr(model, "to_dict", None)) else dict(model)
    # Generic diagram options are read from the model's ``extras`` exactly once
    # and validated fail-closed for every engine route.  An unknown policy or
    # malformed hint must never be silently downgraded to the default render.
    _raw_extras = (d_view.get("extras") if isinstance(d_view, Mapping) else None) or {}
    if not isinstance(_raw_extras, Mapping):
        raise ValueError("extras must be a mapping")
    _raw_policy = _raw_extras.get("diagram_activity_label_policy")
    label_policy = "with_code" if _raw_policy in (None, "") else str(_raw_policy)
    if label_policy not in ("with_code", "name_only"):
        raise ValueError("diagram_activity_label_policy must be with_code|name_only")
    _raw_min_layers = _raw_extras.get("diagram_layout_min_layers")
    if _raw_min_layers in (None, ""):
        _raw_min_layers = {}
    if not isinstance(_raw_min_layers, Mapping):
        raise ValueError("diagram_layout_min_layers must be a mapping of node id to non-negative integer")
    raw_min_layers: dict[str, int] = {}
    for _k, _v in _raw_min_layers.items():
        if isinstance(_v, bool) or not isinstance(_v, int) or _v < 0:
            raise ValueError("diagram_layout_min_layers[%r] must be a non-negative integer" % (_k,))
        raw_min_layers[str(_k)] = _v
    if _uses_explicit_engine_graph(d_view):
        if label_policy != "with_code" or raw_min_layers:
            raise ValueError("DIAGRAM_NATIVE_OPTIONS_UNSUPPORTED: explicit engine graph cannot honor "
                             "diagram_activity_label_policy/diagram_layout_min_layers")
        spec, manifest, adaptation, validation = _compile_engine_native_graph(
            d_view, engine_dir=engine_dir)
        comp = fe8.EightCompileResult(spec=spec, manifest=manifest, validation=validation)
        adapted = {
            "adaptation": adaptation,
            "kcps": list(d_view.get("kcps") or []),
            "scenes": list(d_view.get("scenes") or []),
        }
        engine_mode = "flow_engine8_native_graph"
        min_layers = {}
    elif _uses_full_canonical_graph(d_view):
        if any(str(n.get("kind") or n.get("type") or "") in ("term", "evt", "and", "hex", "ext")
               for n in (d_view.get("flow_nodes") or []) if isinstance(n, Mapping)):
            adapted = _canonicalize_legacy_flow2(d_view)
            engine_mode = "flow_engine8_legacy_adapter"
        else:
            adapted = dict(d_view)
            adapted.setdefault("adaptation", {"schema": "flow.expert.diagram-adapter/1.0",
                                              "source_kind": "canonical-full-graph",
                                              "canonical_engine": "flow_engine8"})
            engine_mode = "flow_engine8_canonical"
        display_map = (adapted.get("adaptation") or {}).get("display_codes_by_source_code") or {}
        display_map = dict(display_map)
        min_layers = {display_map.get(str(k), str(k)): v for k, v in raw_min_layers.items()}
        comp = fe8.compile_model8(adapted, engine_dir=engine_dir,
                                  activity_label_policy=label_policy,
                                  min_layer_hints=min_layers)
    else:
        adapted = adapt_source_flow_model(model)
        _reorder_lanes_for_crossings(adapted)
        display_map = (adapted.get("adaptation") or {}).get("display_codes_by_source_code") or {}
        min_layers = {display_map.get(str(k), str(k)): v for k, v in raw_min_layers.items()}
        flow_source = str((d_view.get("meta") or {}).get("flow_source") or "")
        if flow_source in ("caller_explicit_flowchart", "stage2_caller_update"):
            # Callers may supply only activity nodes plus an explicit branching
            # graph.  The legacy adapter used to discard edge conditions and
            # feed that graph to an engine that could not render real choice
            # outcomes from it.  Compile the same canonical graph with the
            # faithful engine in branch-only mode: only real multi-outcome
            # branches become condition events; ordinary sequence conditions
            # remain on their existing edges.  Output is still gated by every
            # base + round17 rule, presentation checks, and readback.
            comp = fe8.compile_model8(adapted, engine_dir=engine_dir,
                                      activity_label_policy=label_policy,
                                      min_layer_hints=min_layers,
                                      condition_mode="branch_only")
            engine_mode = "flow_engine8_explicit_activity_graph"
            _inject_collaboration_groups(comp.spec, model, adapted)
            _assert_multi_role_groups_materialized(comp.spec, model, adapted)
        else:
            # Let the mature AltCompiler insert the start scene event when the
            # first activity fans out to multiple roots (A60/UAT-R20); forcing
            # direct_start=True would draw illegal direct multi-way fanout.
            comp = fef.compile_model(adapted, engine_dir=engine_dir,
                                     activity_label_policy=label_policy,
                                     min_layer_hints=min_layers, direct_start=False)
            engine_mode = "flow_engine_fork_alt"
            _inject_collaboration_groups(comp.spec, model, adapted)
            _assert_multi_role_groups_materialized(comp.spec, model, adapted)
    spec_path, manifest_path = wd / "flow.spec.json", wd / "flow.manifest.json"
    write_json(spec_path, comp.spec)
    write_json(manifest_path, comp.manifest)
    rec = fef.run_engine(spec_path, wd / "out", engine_dir=engine_dir)
    fg, fa = rec.get("flowgen") or {}, rec.get("flowaudit") or {}
    gen_ok, audit_ok = bool(fg.get("exit_code") == 0), bool(fa.get("exit_code") == 0)
    full_audit = rec.get("full_audit") or {}
    png_eval = rec.get("png_evaluation") or {}
    audit_complete = bool(full_audit.get("ok"))
    png_ok = bool(png_eval.get("ok"))
    ready = bool(gen_ok and audit_ok and audit_complete and png_ok and rec.get("real_full_pass"))
    out_dir = wd / "out"
    standard = png_eval.get("standard_png") or {}
    primary = (out_dir / str(standard.get("file"))) if standard.get("file") else None
    if primary is None or not primary.is_file():
        pngs = [p for p in sorted(out_dir.glob("*.png")) if p.name != "preview.png"]
        primary = pngs[0] if pngs else None
    engine = fef.resolve_engine_dir(engine_dir)
    readiness_failures = list(full_audit.get("failures") or []) + list(png_eval.get("errors") or [])
    # Geometry rules and hashes alone do not prove artifact integrity.  Fail
    # closed if the bitmap is unreadable, blank, clipped or not at the
    # renderer's registered native scale.  Fit-width type metrics are recorded
    # only as advisory diagnostics and never make a complete original fail.
    if primary is None:
        presentation = {
            "ok": False, "errors": ["PRESENTATION_PNG_MISSING"],
            "metrics": {},
        }
    else:
        try:
            layout_file = out_dir / "routes_all.json"
            layout_data = json.loads(layout_file.read_text(encoding="utf-8")) if layout_file.is_file() else None
            labels_file = out_dir / "labels.json"
            has_edge_annotations = has_edge_annotations_from_labels(labels_file)
            present = present_classes_from_layout(layout_data, has_edge_annotations=has_edge_annotations)
            presentation = evaluate_diagram_presentation(
                primary, layout=layout_data, present_classes=present,
                viewport_px=None)
        except Exception as exc:  # unknown renderer layout/policy must block, not green
            presentation = {
                "ok": False,
                "errors": [f"PRESENTATION_CHECK_ERROR:{type(exc).__name__}:{exc}"],
                "metrics": {},
            }
    presentation_ok = bool(presentation.get("ok"))
    readiness_failures += [f"PRESENTATION:{e}" for e in (presentation.get("errors") or [])]
    # ``ok`` and ``ready_for_embed`` both require the complete original
    # artifact.  presentation_ok here means artifact integrity only; projected
    # font size and width never participate in readiness.
    ready = bool(ready and presentation_ok)
    structurally_ready = bool(ready)
    out = {
        "schema": "flow.expert.diagram-engine-result/1.0",
        "ok": structurally_ready, "ready_for_embed": ready,
        "engine_version": (engine / "VERSION").read_text(encoding="utf-8").strip() if (engine / "VERSION").is_file() else None,
        "compile": {"ok": True, "validation": comp.validation, "spec_path": str(spec_path),
                    "spec_sha256": sha256_file(spec_path), "manifest_path": str(manifest_path)},
        "flowgen": {"exit_code": fg.get("exit_code"), "stdout": fg.get("stdout", ""), "stderr": fg.get("stderr", "")},
        "flowaudit": {"exit_code": fa.get("exit_code"), "pass": fa.get("pass"), "fail": fa.get("fail"),
                      "failed": fa.get("failed"), "stdout": fa.get("stdout", ""), "stderr": fa.get("stderr", "")},
        # Historical keys retained for callers; both mean complete full-rule pass.
        "real_pass53": bool(rec.get("real_full_pass")),
        "real_full_pass": bool(rec.get("real_full_pass")),
        "full_rules_pass": audit_complete,
        "audit_complete": audit_complete,
        "expected_rule_count": full_audit.get("expected_rule_count"),
        "expected_rule_ids": list(full_audit.get("expected_rule_ids") or []),
        "observed_rule_count": full_audit.get("observed_rule_count"),
        "audit_rule_ids": list(full_audit.get("observed_rule_ids") or []),
        "missing_rules": list(full_audit.get("missing_rules") or []),
        "unexpected_rules": list(full_audit.get("unexpected_rules") or []),
        "duplicate_rules": list(full_audit.get("duplicate_rules") or []),
        "round17_complete": bool(full_audit.get("round17_complete")),
        "rule_contract_version": full_audit.get("contract_version"),
        "rule_contract_engine_sha256": full_audit.get("contract_engine_sha256"),
        "png_ok": png_ok,
        "png_errors": list(png_eval.get("errors") or []),
        "png_info": standard or (png_info(primary) if primary else None),
        "presentation_ok": presentation_ok,
        "presentation": presentation,
        "readiness_failures": readiness_failures,
        "png_path": str(primary) if primary else None,
        "png_sha256": sha256_file(primary) if primary else None,
        "embed_readback_required": True,
        "adaptation": adapted["adaptation"],
        "activity_label_policy": label_policy,
        "layout_min_layers": min_layers,
        "mapped_kcp_count": len(adapted.get("kcps") or []),
        "mapped_scene_count": len(adapted.get("scenes") or []),
        "engine_mode": engine_mode,
    }
    write_json(wd / "result.json", out)
    return out


# ---------------------------------------------------------------------------
# Legacy research compatibility (lazy; importing this module never reads
# historical asset directories or the user home).  Any historical symbol is
# resolved on demand from the archived legacy module; the runtime source keeps
# no case-specific name list.
# ---------------------------------------------------------------------------

def __getattr__(name: str) -> Any:
    if not name.startswith("__"):
        try:
            from legacy.flow_expert_core import diagram_research as _legacy
        except ImportError as exc:  # archived module is not part of the runtime package
            raise AttributeError(
                f"module {__name__!r} has no attribute {name!r} (legacy diagram research unavailable: {exc})"
            ) from exc
        exports = set(getattr(_legacy, "__all__", ()) or ())
        if name in exports or hasattr(_legacy, name):
            return getattr(_legacy, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(globals())


__all__ = [
    "REPO_ROOT", "VENDOR_ENGINE_DIR", "FLOW_DOC_TOKENS",
    "sha256_bytes", "sha256_file", "read_json", "write_json", "rel", "png_info",
    "parse_audit_payload", "load_audit", "rule_line", "run_engine", "run_flowaudit_only", "engine_info",
    "adapt_source_flow_model", "render_source_flow_diagram",
]
