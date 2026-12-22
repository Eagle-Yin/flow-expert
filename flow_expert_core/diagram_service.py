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
        edges_view.append({"id": str(e.get("code") or e.get("id") or f"{src}->{dst}"),
                           "from": src, "to": dst, "kind": kind})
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
    return {
        "schema": "flow.expert.diagram-engine-input/1.0",
        "process_name": str(proc.get("name") or d.get("process_name") or d.get("name") or "").strip(),
        # Diagram lanes are responsibilities that own at least one activity in
        # this flow; unused role definitions stay in the FlowModel but must not
        # render as blank swimlanes.
        "roles": [{"id": r.get("id"), "code": r.get("code"), "name": r.get("name")}
                  for r in roles if str(r.get("name") or "").strip() in set(primary_by_code.values())],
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
    if kinds & {"term", "evt", "and", "hex", "ext"}:
        return True
    if kinds & {"terminate", "pause", "external_process"}:
        return True
    for e in d.get("flow_edges") or []:
        if isinstance(e, Mapping) and str(e.get("kind") or "") in ("return", "terminate", "external_in", "external_out", "external"):
            return True
    return False


def render_source_flow_diagram(model: Any, outdir: str | Path, *,
                               engine_dir: str | Path | None = None) -> dict[str, Any]:
    """Invoke the inherited standalone engine on its complete rule set.

    ready_for_embed requires every rule in the versioned diagram rule index
    (base + round17 = full) to pass AND a real generated PNG to be readable.
    """
    wd = Path(outdir)
    wd.mkdir(parents=True, exist_ok=True)
    d_view = model.to_dict() if callable(getattr(model, "to_dict", None)) else dict(model)
    if _uses_full_canonical_graph(d_view):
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
        comp = fe8.compile_model8(adapted, engine_dir=engine_dir)
        label_policy = str((adapted.get("extras") or {}).get("diagram_activity_label_policy") or "with_code")
        min_layers = {}
    else:
        adapted = adapt_source_flow_model(model)
        extras = (model.get("extras") if isinstance(model, Mapping) else getattr(model, "extras", None)) or {}
        label_policy = str(extras.get("diagram_activity_label_policy") or "with_code")
        min_layers = dict(extras.get("diagram_layout_min_layers") or {})
        display_map = (adapted.get("adaptation") or {}).get("display_codes_by_source_code") or {}
        min_layers = {display_map.get(str(k), str(k)): v for k, v in min_layers.items()}
        # Let the mature AltCompiler insert the start scene event when the
        # first activity fans out to multiple roots (A60/UAT-R20); forcing
        # direct_start=True would draw illegal direct multi-way fanout.
        comp = fef.compile_model(adapted, engine_dir=engine_dir,
                                 activity_label_policy=label_policy,
                                 min_layer_hints=min_layers, direct_start=False)
        engine_mode = "flow_engine_fork_alt"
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
    out = {
        "schema": "flow.expert.diagram-engine-result/1.0",
        "ok": ready, "ready_for_embed": ready,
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
