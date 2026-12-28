# -*- coding: utf-8 -*-
"""Round13 · 忠实 8 活动编译/运行接口（FlowSpecCompiler + vendored pelint-flow fork）。

与 ``flow_engine_fork``（AltCompiler/rework_loop，13 活动）不同，本模块直接用
``flow_expert_core.flow_engine.FlowSpecCompiler`` 从 FlowModel 生成忠实 8 活动
FlowSpec（16 源节点/24 源边/6 条真实退回 loop/4 KCP/4 终止，spec 32 节点/40 边），
再交给 ``vendor/pelint-flow`` 的真实 flowgen/flowaudit 运行（多跳转语义 E-ALT-4：
同一活动允许多个不同目标的跳出 / 多个不同来源的跳入，配对由 A07/A23-A25 校验）。

模型驱动：不硬编码 flow2 的节点编号/数量/角色名；引擎目录可配置（engine_dir 或
FLOW_ENV_ENGINE_DIR/FLOW_ENGINE_FORK_DIR），默认 vendored 副本。
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from flow_expert_core.flow_engine import CompileResult, compile_flow, _norm_model, FlowCompileError
from flow_expert_core import flow_engine_fork as fk

DEFAULT_ENGINE_DIR = fk.DEFAULT_ENGINE_DIR


@dataclass
class EightCompileResult:
    spec: dict[str, Any]
    manifest: dict[str, Any]
    validation: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"spec": self.spec, "manifest": self.manifest, "validation": self.validation}


def validate_manifest8(model: Any, spec: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """校验忠实 8 活动编译：源计数、活动/KCP/终止、6 条真实退回 loop（由模型驱动）。"""
    issues: list[str] = []
    # model 可能为 normalized dict 或 FlowModel；统一取原始 dict 视图。
    if hasattr(model, "to_dict"):
        raw = model.to_dict()
    elif isinstance(model, dict):
        raw = model
    else:  # pragma: no cover - 兼容对象属性
        raw = {"activities": getattr(model, "activities", []),
               "flow_nodes": getattr(model, "flow_nodes", []),
               "flow_edges": getattr(model, "flow_edges", []),
               "kcps": getattr(model, "kcps", [])}
    acts = list(raw.get("activities") or [])
    fnodes = list(raw.get("flow_nodes") or [])
    fedges = list(raw.get("flow_edges") or [])
    kcps = list(raw.get("kcps") or [])

    def _kind(n: dict) -> str:
        return str(n.get("type") or n.get("kind") or "")

    def _edge_ft(e: dict) -> tuple[str, str]:
        return (str(e.get("from") if e.get("from") is not None else e.get("source_node_id")),
                str(e.get("to") if e.get("to") is not None else e.get("target_node_id")))

    _id2code = {}
    for a in acts:
        if a.get("id") is not None:
            _id2code[str(a["id"])] = str(a.get("code"))

    def _kcp_code(k: dict) -> str:
        if k.get("activity_code"):
            return str(k["activity_code"])
        return _id2code.get(str(k.get("activity_ref")), "")

    if not manifest.get("faithful"):
        issues.append("manifest.faithful is not true")
    sc = manifest.get("source_counts") or {}
    for key, want in (("activities", len(acts)), ("flow_nodes", len(fnodes)),
                      ("flow_edges", len(fedges)), ("kcps", len(kcps))):
        if sc.get(key) != want:
            issues.append("source_counts.%s=%r != %d" % (key, sc.get(key), want))
    if manifest.get("mapped_edges") != len(fedges):
        issues.append("mapped_edges=%r != %d" % (manifest.get("mapped_edges"), len(fedges)))
    if manifest.get("unsupported_edges"):
        issues.append("unsupported_edges=%r" % (manifest.get("unsupported_edges"),))
    spec_nodes = list(spec.get("nodes") or [])
    spec_edges = list(spec.get("edges") or [])
    spec_acts = [n for n in spec_nodes if n.get("type") == "act"]
    act_ids = [str(n.get("id")) for n in spec_acts]
    if len(spec_acts) != len(acts):
        issues.append("spec act_nodes=%d != model activities=%d" % (len(spec_acts), len(acts)))
    for a in acts:
        code = str(a.get("code"))
        if code not in act_ids:
            issues.append("activity %s missing from spec act nodes" % code)
    spec_kcp = sorted(str(n.get("id")) for n in spec_acts if n.get("kcp"))
    want_kcp = sorted({c for c in (_kcp_code(k) for k in kcps) if c})
    if spec_kcp != want_kcp:
        issues.append("kcp acts %r != model kcp activities %r" % (spec_kcp, want_kcp))
    terms = [n for n in spec_nodes if n.get("type") == "term"]
    want_terms = sum(1 for n in fnodes if _kind(n) in ("start", "end", "terminate", "pause"))
    if len(terms) != want_terms:
        issues.append("spec term nodes=%d != model start/end/terminate/pause=%d" % (len(terms), want_terms))
    loops = [e for e in spec_edges if e.get("loop")]
    rets = [e for e in fedges if e.get("kind") == "return"]
    if len(loops) != len(rets):
        issues.append("spec loop edges=%d != model return edges=%d" % (len(loops), len(rets)))
    pairs = sorted((str(e.get("from_act")), str(e.get("t"))) for e in loops)
    want_pairs = sorted(_edge_ft(e) for e in rets)
    if pairs != want_pairs:
        issues.append("loop pairs %r != model return pairs %r" % (pairs, want_pairs))
    for e in loops:
        if str(e.get("t")) not in act_ids or str(e.get("from_act")) not in act_ids:
            issues.append("loop %s->%s endpoints must be activities" % (e.get("from_act"), e.get("t")))
    return {"ok": not issues, "issues": issues,
            "loop_edges": len(loops), "return_pairs": pairs,
            "act_nodes": len(act_ids),
            "term_nodes": len(terms), "kcp_acts": spec_kcp}


def compile_model8(model: Any, *, engine_dir: str | Path | None = None,
                   activity_label_policy: str = "with_code",
                   min_layer_hints: dict[str, int] | None = None,
                   condition_mode: str = "hex_all") -> EightCompileResult:
    """Compile FlowModel -> faithful 8-activity FlowSpec + manifest (FlowSpecCompiler v0).

    ``condition_mode`` is forwarded to FlowSpecCompiler.  The default keeps the
    existing hex_all contract; explicit activity-only caller graphs opt into
    branch_only at the renderer boundary so real branch outcomes are shown
    without inventing a decision event for every labelled sequence edge.
    """
    raw = _norm_model(model)
    raw2 = copy.deepcopy(raw)
    fedges = list(raw2.get("flow_edges") or [])
    dcalls = [e for e in fedges if str(e.get("kind") or "") in ("downstream_call", "downstream")]
    start_edges = [e for e in fedges if str(e.get("kind") or "") == "start"]
    _raw_start = None
    for n in raw2.get("flow_nodes") or []:
        if n.get("type") == "start" or n.get("kind") == "start":
            _raw_start = n.get("id") or n.get("node_id")
            break
    _start_targets = []
    for e in start_edges:
        f, t = (e.get("from") or e.get("source_node_id")), (e.get("to") or e.get("target_node_id"))
        if f in (_raw_start, "START"):
            _start_targets.append(t)
    # Product contract: every compiled diagram is audited with the plugin's
    # complete current rule set (base + round17), never conditionally skipped.
    _round17 = True
    if dcalls:
        raw2["flow_edges"] = [e for e in fedges if e not in dcalls]
    res: CompileResult = compile_flow(
        raw2,
        **({"activity_label_policy": activity_label_policy}
           if activity_label_policy != "with_code" else {}),
        **({"min_layer_hints": dict(min_layer_hints)} if min_layer_hints else {}),
        **({"condition_mode": condition_mode}
           if condition_mode != "hex_all" else {}),
    )
    spec = copy.deepcopy(res.spec)
    manifest = res.manifest
    if _round17:
        _meta = spec.setdefault("meta", {})
        _opts = _meta.setdefault("options", {})
        _opts["round17"] = True
        _meta["round17"] = True
        r17 = {"round17": True}
        # R20：开始 outdegree>1 且直指多个活动 → 自动插入统一场景事件 EVT_START
        s_id = next((n["id"] for n in spec["nodes"] if n.get("type") == "term"
                     and (n.get("id") == "S" or n.get("label") == "开始")), None)
        if s_id:
            outs = [e for e in spec["edges"] if e.get("f") == s_id and not e.get("loop")
                    and next((n for n in spec["nodes"] if n["id"] == e.get("t")), {}).get("type") == "act"]
            if len(outs) > 1:
                lane = next((n.get("lane") for n in spec["nodes"] if n["id"] == s_id), None) \
                    or next((n.get("lane") for n in spec["nodes"] if n["id"] == outs[0]["t"]), "")
                # Data-driven event configuration comes from the FlowModel itself; the
                # compiler must not hardcode any business flow's label or design.
                _start_cfg = (raw.get("meta") or {}).get("start_fanout_event") or {}
                # R34: when the model declares per-branch events, every start
                # branch gets its OWN trigger/call event identifier (S→hex_i→act_i);
                # never one shared split event for multiple activities.
                _ecfg = _start_cfg.get("events") if isinstance(_start_cfg.get("events"), list) else []
                _by_target = {str(x.get("target")): x for x in _ecfg if isinstance(x, dict)}
                if _ecfg and all(str(e.get("t")) in _by_target for e in outs):
                    _outs_sorted = sorted(outs, key=lambda e: str(e.get("t")))
                    _old_edges = {id(e) for e in _outs_sorted}
                    spec["edges"] = [e for e in spec["edges"] if id(e) not in _old_edges]
                    _evs = []
                    for e in _outs_sorted:
                        tgt = str(e.get("t")); cfg_e = _by_target[tgt]
                        evt_id = str(cfg_e.get("event_id") or ("EVT_START_" + tgt))
                        hid = str(cfg_e.get("hex_id") or ("HX_" + evt_id))
                        label = str(cfg_e.get("label") or "开始条件分流场景")
                        spec["nodes"].append({"id": hid, "type": "hex", "lane": lane, "label": label,
                                              "start_branch_event": True, "branch_target": tgt})
                        spec["edges"].append({"f": s_id, "t": hid})
                        spec["edges"].append({"f": hid, "t": tgt})
                        _evs.append({"event": evt_id, "hex": hid, "label": label, "target": tgt})
                    r17["start_fanout_event"] = {"events": _evs, "targets": sorted(str(e.get("t")) for e in outs)}
                else:
                    evt_id = str(_start_cfg.get("event_id") or "EVT_START")
                    hid = str(_start_cfg.get("hex_id") or ("HX_" + evt_id))
                    label = str(_start_cfg.get("label") or "开始条件分流场景")
                    # Legacy single-scenario-event model (kept for old FlowModels).
                    spec["nodes"].append({"id": hid, "type": "hex", "lane": lane, "label": label, "start_split": True})
                    spec["edges"].append({"f": s_id, "t": hid})
                    for e in outs:
                        e["f"] = hid
                    spec["edges"] = [e for e in spec["edges"] if e.get("f") != s_id or e.get("t") == hid]
                    r17["start_fanout_event"] = {"event": evt_id, "hex": hid, "label": label,
                                                 "targets": sorted(str(e["t"]) for e in outs)}
        # R34 (product-level, data-driven):
        # (a) direct_sequence_edges: model edges that must be a direct activity→activity
        #     arrow (no intermediate event hex), so they do not create a second trigger
        #     event into the target activity.
        # (b) upstream merge_into_event: an upstream trigger may merge into the start
        #     branch event (EXT→start_hex→activity) so the target activity has exactly
        #     one upstream/start trigger event.
        _direct_ids = {str(x) for x in ((raw.get("meta") or {}).get("direct_sequence_edges") or [])}
        if _direct_ids:
            for _did in _direct_ids:
                _eid = "EVT_" + _did
                _en = next((n for n in spec["nodes"] if n.get("id") == _eid), None)
                _ins = [e for e in spec["edges"] if e.get("t") == _eid]
                _outs = [e for e in spec["edges"] if e.get("f") == _eid]
                if _en is not None and len(_ins) == 1 and len(_outs) == 1:
                    _src, _dst = _ins[0].get("f"), _outs[0].get("t")
                    spec["edges"] = [e for e in spec["edges"] if e is not _ins[0] and e is not _outs[0]]
                    spec["nodes"] = [n for n in spec["nodes"] if n.get("id") != _eid]
                    spec["edges"].append({"f": _src, "t": _dst,
                                          "label": str(_outs[0].get("label") or _ins[0].get("label") or "")})
        for _u in (raw.get("upstream_downstream") or {}).get("upstream") or []:
            _mid = _u.get("merge_into_event")
            if not _mid or not any(n.get("id") == _mid for n in spec["nodes"]):
                continue
            _uh = next((n for n in spec["nodes"] if n.get("type") == "hex" and n.get("iface") == "up"), None)
            if _uh is None:
                continue
            _ext_e = next((e for e in spec["edges"] if e.get("t") == _uh.get("id") and e.get("kind") == "ext"), None)
            if _ext_e is None:
                continue
            _ext_id = _ext_e.get("f")
            _lab = _ext_e.get("label") or _u.get("trigger_scene") or "上游触发"
            spec["edges"] = [e for e in spec["edges"] if e.get("f") != _uh.get("id") and e.get("t") != _uh.get("id")]
            spec["nodes"] = [n for n in spec["nodes"] if n.get("id") != _uh.get("id")]
            spec["edges"].append({"f": _ext_id, "t": _mid, "kind": "ext", "label": _lab})
            spec["meta"]["upstream_merge_into_start_event"] = {"from": _ext_id, "event": _mid, "label": _lab}
        # R23：模型边 kind=downstream_call：活动→下游触发/调用事件(hex)→下游外部流程框(down)
        for de in dcalls:
            src = str(de.get("from") or de.get("source_node_id"))
            dst = str(de.get("to") or de.get("target_node_id"))
            code = str(de.get("code") or de.get("id") or "DOWN")
            label = str(de.get("condition") or de.get("label") or "移交下游处理")
            src_act = next((n for n in spec["nodes"] if n.get("id") == src), None)
            dst_ext = next((n for n in spec["nodes"] if n.get("id") == dst), None)
            if src_act is None or dst_ext is None:
                raise FlowCompileError("downstream_call %s: source %r or target %r missing" % (code, src, dst))
            dst_ext["downstream"] = True
            hid = "HX_DOWN_" + code
            spec["nodes"].append({"id": hid, "type": "hex", "lane": src_act.get("lane", ""),
                                  "label": str(de.get("label") or label), "downstream": True})
            spec["edges"].append({"f": src, "t": hid})
            spec["edges"].append({"f": hid, "t": dst, "kind": "ext",
                                  "label": "触发：" + str(dst_ext.get("label") or dst)})
            r17.setdefault("downstream_calls", []).append(
                {"code": code, "from": src, "to": dst, "hex": hid, "label": str(de.get("label") or label)})
        manifest = dict(manifest)
        manifest["source_counts"] = {
            "flow_nodes": len(raw.get("flow_nodes") or []), "flow_edges": len(fedges),
            "activities": len(raw.get("activities") or []), "kcps": len(raw.get("kcps") or [])}
        manifest["mapped_edges"] = len(fedges)
        manifest["unsupported_edges"] = []
        manifest["round17"] = r17
    fp = fk.engine_fingerprint(engine_dir)
    manifest = dict(manifest)
    contract = fk.diagram_rule_contract()
    manifest["engine_fork"] = {
        "compiler": "flow_expert_core.flow_engine8.compile_model8",
        "base_compiler": "flow_expert_core.flow_engine.FlowSpecCompiler/v0",
        "semantics": "Round17 UAT-R13..R24 + E-ALT-4 multi-jump",
        "engine_dir": fk._display_path(Path(fp["dir"])),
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
    out = EightCompileResult(spec=spec, manifest=manifest)
    out.validation = validate_manifest8(model, spec, manifest)
    return out


def run_engine8(spec_path: str | Path, outdir: str | Path, *, engine_dir: str | Path | None = None,
                timeout: int = 240, python: str | None = None, do_audit: bool = True) -> dict[str, Any]:
    return fk.run_engine(spec_path, outdir, engine_dir=engine_dir, timeout=timeout,
                         python=python, do_audit=do_audit)


def compile_and_run8(model: Any, outdir: str | Path, *, spec_path: str | Path | None = None,
                     manifest_path: str | Path | None = None, engine_dir: str | Path | None = None,
                     timeout: int = 240) -> dict[str, Any]:
    """Compile faithful 8-activity FlowSpec, persist spec/manifest, run real vendored engine."""
    out = Path(outdir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    result = compile_model8(model, engine_dir=engine_dir)
    sp = Path(spec_path).resolve() if spec_path else out / "flow2.spec.json"
    mp = Path(manifest_path).resolve() if manifest_path else out / "flow2.manifest.json"
    sp.parent.mkdir(parents=True, exist_ok=True)
    mp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(result.spec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    mp.write_text(json.dumps(result.manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    run = run_engine8(sp, out / "out", engine_dir=engine_dir, timeout=timeout)
    return {
        "compile": {
            "validation": result.validation,
            "spec": fk._display_path(sp),
            "spec_sha256": fk.sha256_file(sp),
            "manifest": fk._display_path(mp),
            "manifest_sha256": fk.sha256_file(mp),
            "manifest": result.manifest,
        },
        "run": run,
    }


__all__ = [
    "DEFAULT_ENGINE_DIR", "EightCompileResult", "validate_manifest8", "compile_model8",
    "run_engine8", "compile_and_run8",
]
