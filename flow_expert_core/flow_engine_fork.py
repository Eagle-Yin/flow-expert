# -*- coding: utf-8 -*-
"""Vendored pelint-flow fork: compile FlowModel -> FlowSpec and run the real engine.

Round8: the inherited engine is copied (never modified in place) to
``vendor/pelint-flow`` with a small, audited patch set (see
historical engine-fork design notes):

  * router15: endpoint-segment protection in hcross/cross_fix; downstream
    interface riser chooses a clean gap channel (no cutting existing routes or
    boxes); vertical-dedup only shifts actually overlapping vertical runs;
  * fg_layout: optional ``min_layer`` node hint (pushes a node and its forward
    descendants to at least that column);
  * flowgen: ``routes_all.json`` keeps the ``iface`` field so the audit sees
    the same interface-hex flag as the layout stage.

No audit predicate (A01-A53) is changed: ``flowaudit.py``, ``fa_common.py``,
``fa_checks_a/b/c.py`` are byte-identical to the inherited engine.

The compiler reuses :mod:`flow_expert_core.flow_engine_alt` (rework_loop,
faithful to flow2: original 24 edges, 6 real backward loop returns, 4 KCPs) and
adds fork layout policy:

  * start splitter activity lane defaults to the lower-middle lane instead of
    the second lane (so its long-haul branch does not cross upper-lane walls);
  * a start-splitter target that shares a topological column with a return-jump
    event hex gets ``min_layer = column + 1`` so the long-haul branch has a
    free descent corridor.

Everything is model driven; nothing in the compiler hard-codes flow2's node,
edge or lane counts. The engine directory is configurable (``engine_dir``
argument or ``FLOW_ENGINE_FORK_DIR`` env var) and defaults to the vendored copy.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from flow_expert_core.flow_engine_alt import AltCompiler, validate_manifest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENGINE_DIR = REPO_ROOT / "vendor" / "pelint-flow"
ENV_ENGINE_DIR = "FLOW_ENGINE_FORK_DIR"
QUALITY_RULES_FILE = REPO_ROOT / "flow_expert_core" / "standards" / "quality-rules.json"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ENGINE_SOURCE_FILES = (
    "flowgen.py", "flowaudit.py", "fg_layout.py", "fg_render.py", "fg_common.py",
    "router15.py", "r15_base.py", "fa_common.py", "fa_checks_a.py", "fa_checks_b.py",
    "fa_checks_c.py", "VERSION",
)
AUDIT_SOURCE_FILES = ("flowaudit.py", "fa_common.py", "fa_checks_a.py", "fa_checks_b.py", "fa_checks_c.py")


def default_engine_dir() -> Path:
    """Vendored engine path; overridable with FLOW_ENGINE_FORK_DIR."""
    env = os.environ.get(ENV_ENGINE_DIR)
    return Path(env).resolve() if env else DEFAULT_ENGINE_DIR


def resolve_engine_dir(engine_dir: str | Path | None = None) -> Path:
    p = Path(engine_dir).resolve() if engine_dir else default_engine_dir()
    missing = [f for f in ("flowgen.py", "flowaudit.py", "VERSION") if not (p / f).is_file()]
    if missing:
        raise FileNotFoundError("pelint-flow fork engine dir %s missing %s" % (p, missing))
    return p


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def engine_fingerprint(engine_dir: str | Path | None = None) -> dict[str, Any]:
    p = resolve_engine_dir(engine_dir)
    files = {name: sha256_file(p / name) for name in ENGINE_SOURCE_FILES if (p / name).is_file()}
    return {"dir": str(p), "version": (p / "VERSION").read_text(encoding="utf-8").strip(), "sources_sha256": files}


def diagram_rule_contract(rules_file: str | Path | None = None) -> dict[str, Any]:
    """Return the single full-rule contract from quality-rules.json#diagram_rule_index.

    The product never keeps a second copy of the rule list or re-implements the
    engine's predicates: it reads the versioned rule index and requires every
    audit run to execute exactly that complete set (base + round17 = full).
    Fail-closed on a missing/malformed/inconsistent index.
    """
    path = Path(rules_file) if rules_file else QUALITY_RULES_FILE
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"DIAGRAM_RULE_INDEX_UNREADABLE: {path}: {exc}") from exc
    idx = doc.get("diagram_rule_index") if isinstance(doc, dict) else None
    if not isinstance(idx, dict):
        raise RuntimeError("DIAGRAM_RULE_INDEX_MISSING")
    base = idx.get("base") or {}
    additions = idx.get("round17_additions") or {}
    full = idx.get("full") or {}
    base_ids = [str(x) for x in (base.get("rule_ids") or [])]
    add_ids = [str(x) for x in (additions.get("rule_ids") or [])]
    full_ids = [str(x) for x in (full.get("rule_ids") or [])]
    if not base_ids or not add_ids or not full_ids:
        raise RuntimeError("DIAGRAM_RULE_INDEX_EMPTY")
    if len(set(full_ids)) != len(full_ids) or len(set(base_ids)) != len(base_ids) or len(set(add_ids)) != len(add_ids):
        raise RuntimeError("DIAGRAM_RULE_INDEX_DUPLICATE_RULES")
    if full_ids != sorted(set(base_ids) | set(add_ids)):
        raise RuntimeError("DIAGRAM_RULE_INDEX_FULL_MISMATCH")
    if int(full.get("count") or 0) != len(full_ids) or int(base.get("count") or 0) != len(base_ids) \
            or int(additions.get("count") or 0) != len(add_ids):
        raise RuntimeError("DIAGRAM_RULE_INDEX_COUNT_MISMATCH")
    return {
        "source": str(path),
        "engine": idx.get("engine"),
        "path": idx.get("path"),
        "version": idx.get("version"),
        "engine_sha256": idx.get("engine_sha256"),
        "entry_sha256": idx.get("entry_sha256"),
        "base_rule_ids": base_ids,
        "round17_rule_ids": add_ids,
        "full_rule_ids": full_ids,
        "full_count": len(full_ids),
        "expected_pass": len(full_ids),
    }


def evaluate_full_audit(payload: Any, *, exit_code: Any = None, flowgen_exit: Any = 0,
                        skipped: bool = False, expected_rules: list[str] | None = None) -> dict[str, Any]:
    """Evaluate one audit payload against the complete engine rule contract.

    ``real_pass53``/``pass53`` remain as historical aliases in callers, but
    they now mean "the complete inherited rule set passed" — never base-53-only.
    """
    contract = diagram_rule_contract()
    expected = list(expected_rules) if expected_rules is not None else list(contract["full_rule_ids"])
    checks = payload.get("checks") if isinstance(payload, dict) else None
    checks = checks if isinstance(checks, list) else []
    observed: list[str] = []
    for chk in checks:
        if isinstance(chk, dict):
            observed.append(str(chk.get("code") or "").split(" ", 1)[0].strip())
    counts = Counter(observed)
    missing = [r for r in expected if r not in counts]
    unexpected = sorted(r for r in counts if r not in expected)
    duplicates = sorted(r for r, n in counts.items() if n > 1)
    passed = payload.get("pass") if isinstance(payload, dict) else None
    failed = payload.get("fail") if isinstance(payload, dict) else None
    failures: list[str] = []
    if flowgen_exit is not None and flowgen_exit != 0:
        failures.append("FLOWGEN_FAILED")
    if skipped:
        failures.append("AUDIT_SKIPPED")
    if exit_code != 0:
        failures.append("AUDIT_EXIT_NONZERO")
    if failed != 0:
        failures.append("AUDIT_FAILED_CHECKS")
    if passed != len(expected):
        failures.append("AUDIT_PASS_COUNT_MISMATCH")
    if len(observed) != len(expected):
        failures.append("AUDIT_RULE_COUNT_MISMATCH")
    if missing:
        failures.append("AUDIT_MISSING_RULES:" + ",".join(missing))
    if unexpected:
        failures.append("AUDIT_UNEXPECTED_RULES:" + ",".join(unexpected))
    if duplicates:
        failures.append("AUDIT_DUPLICATE_RULES:" + ",".join(duplicates))
    if not isinstance(payload, dict) or not payload:
        failures.append("AUDIT_PAYLOAD_MISSING")
    ok = not failures
    return {
        "ok": ok,
        "full_rules_pass": ok,
        "expected_rule_count": len(expected),
        "expected_rule_ids": expected,
        "observed_rule_count": len(observed),
        "observed_rule_ids": observed,
        "missing_rules": missing,
        "unexpected_rules": unexpected,
        "duplicate_rules": duplicates,
        "round17_rules_present": [r for r in contract["round17_rule_ids"] if r in counts],
        "round17_complete": all(r in counts for r in contract["round17_rule_ids"]),
        "round17_rule_ids": list(contract["round17_rule_ids"]),
        "pass": passed,
        "fail": failed,
        "exit_code": exit_code,
        "flowgen_exit": flowgen_exit,
        "skipped": bool(skipped),
        "failures": failures,
        "contract_version": contract["version"],
        "contract_engine_sha256": contract["engine_sha256"],
    }


def _display_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO_ROOT)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return str(path)


@dataclass
class ForkCompileResult:
    spec: dict[str, Any]
    manifest: dict[str, Any]
    scheme: str = "rework_loop"
    validation: dict[str, Any] = field(default_factory=dict)
    layout_hints: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"scheme": self.scheme, "spec": self.spec, "manifest": self.manifest,
                "validation": self.validation, "layout_hints": self.layout_hints}


def _topo_layers(spec: dict[str, Any]) -> dict[str, int]:
    """Topological columns matching fg_layout.stage_layers (ext/loop excluded, ghost included)."""
    nodes = {str(n["id"]): n for n in spec["nodes"]}
    preds: dict[str, list[str]] = {}
    for e in spec["edges"]:
        if e.get("loop") or e.get("kind") == "ext":
            continue
        preds.setdefault(str(e["t"]), []).append(str(e["f"]))
    layer: dict[str, int] = {}

    def topo(n: str, stack: set[str]) -> int:
        if n in layer:
            return layer[n]
        if n in stack or n not in nodes:
            return 0
        ps = [p for p in preds.get(n, []) if p in nodes]
        v = 0 if not ps else 1 + max(topo(p, stack | {n}) for p in ps)
        layer[n] = v
        return v

    for nid, n in nodes.items():
        if n.get("type") != "ext":
            topo(nid, set())
    return layer


def _layout_hints_for(spec: dict[str, Any], manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Model-driven layout hints: push a start-splitter target right when it
    shares its column with a return-jump event hex (avoids a long-haul descent
    crossing the return hex's horizontal lead)."""
    nodes = {str(n["id"]): n for n in spec["nodes"]}
    layers = _topo_layers(spec)
    return_evt = set()
    for e in spec["edges"]:
        if e.get("loop") and str(e["f"]) in nodes and nodes[str(e["f"])].get("type") == "evt":
            return_evt.add(str(e["f"]))
    return_cols = {layers[eid] for eid in return_evt if eid in layers}
    splitter_ids = {str(g["spec_id"]) for g in manifest.get("generated_nodes", [])
                    if g.get("engine_type") == "act" and g.get("source_ref") == "start-edges"}
    targets = []
    for e in spec["edges"]:
        f, t = str(e["f"]), str(e["t"])
        if f in splitter_ids and t in nodes and nodes[t].get("type") == "act" and not e.get("loop"):
            targets.append(t)
    hints: list[dict[str, Any]] = []
    for t in sorted(set(targets)):
        col = layers.get(t, 0)
        if return_evt and col in return_cols:
            hints.append({
                "node": t,
                "min_layer": col + 1,
                "reason": "start-splitter target shares column %d with return-jump hex; "
                          "push one column for a clean long-haul descent corridor" % col,
            })
    return hints


def compile_model(model: Any, *, scheme: str = "rework_loop", start_splitter_lane: str | None = None,
                  rework_lanes: dict[str, str] | None = None, hex_policy: str = "branch_only",
                  apply_layout_hints: bool = True, engine_dir: str | Path | None = None,
                  activity_label_policy: str = "with_code",
                  min_layer_hints: dict[str, int] | None = None,
                  direct_start: bool = False) -> ForkCompileResult:
    """Compile a raw FlowModel dict or normalized FlowModel into a FlowSpec + manifest."""
    if scheme != "rework_loop":
        # Only the faithful rework_loop scheme is validated by this fork.
        raise ValueError("flow_engine_fork supports scheme='rework_loop' only")
    # Determine lanes first (AltCompiler validates the lane names internally).
    from flow_expert_core.flow_engine import FlowSemantics
    sem = FlowSemantics.from_model(model)
    lanes = list(sem.lanes)
    if not lanes:
        raise ValueError("model has no roles/lanes")
    chosen_start = start_splitter_lane
    start_policy = "explicit"
    if chosen_start is None:
        chosen_start = lanes[min(len(lanes) // 2, len(lanes) - 1)]
        start_policy = "lower-middle lane (index len(lanes)//2) to keep the start splitter below upper-lane transition walls"
    if chosen_start not in lanes:
        raise ValueError("start_splitter_lane %r not in lanes %s" % (chosen_start, lanes))
    compiler = AltCompiler(scheme=scheme, start_splitter_lane=chosen_start,
                           rework_lanes=rework_lanes, hex_policy=hex_policy,
                           activity_label_policy=activity_label_policy,
                           direct_start=direct_start)
    base = compiler.compile(model)
    spec = base.spec
    manifest = base.manifest
    hints: list[dict[str, Any]] = []
    if apply_layout_hints:
        hints = _layout_hints_for(spec, manifest)
        by_id = {str(n["id"]): n for n in spec["nodes"]}
        for nid, layer in sorted((min_layer_hints or {}).items()):
            if str(nid) not in by_id:
                raise ValueError("min_layer hint references unknown spec node %r" % (nid,))
            hints.append({"node": str(nid), "min_layer": int(layer),
                          "reason": "explicit product-side layout profile hint"})
        by_id = {str(n["id"]): n for n in spec["nodes"]}
        for h in hints:
            node = by_id.get(h["node"])
            if node is None:
                continue
            prev = node.get("min_layer")
            node["min_layer"] = max(int(h["min_layer"]), int(prev)) if isinstance(prev, (int, float)) else int(h["min_layer"])
    fp = engine_fingerprint(engine_dir)
    spec.setdefault("meta", {})
    spec["meta"]["compiler"] = "flow_expert_core.flow_engine_fork (AltCompiler/%s)" % scheme
    # Product rule: every path that compiles a diagram runs the plugin's current
    # complete rule set (base + round17). The plugin stays untouched; the caller
    # only passes the documented options flag and verifies the output below.
    spec["meta"].setdefault("options", {})["round17"] = True
    spec["meta"]["round17"] = True
    contract = diagram_rule_contract()
    manifest["compiler"] = "flow_expert_core.flow_engine_fork (AltCompiler/%s)" % scheme
    manifest["engine_fork"] = {
        "compiler": "flow_expert_core.flow_engine_fork.compile_model",
        "base_compiler": "flow_expert_core.flow_engine_alt.AltCompiler",
        "scheme": scheme,
        "hex_policy": hex_policy,
        "start_splitter_lane": chosen_start,
        "start_splitter_lane_policy": start_policy,
        "rework_lanes": dict(rework_lanes) if rework_lanes is not None else None,
        "layout_hints": hints,
        "activity_label_policy": activity_label_policy,
        "engine_dir": _display_path(Path(fp["dir"])),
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
    result = ForkCompileResult(spec=spec, manifest=manifest, scheme=scheme, layout_hints=hints)
    result.validation = validate_manifest(model, result)
    return result


# Backwards-friendly alias used in experiment runners.
compile_flow2_fork = compile_model


def _run(cmd: list[str], *, cwd: Path, timeout: int, python: str) -> dict[str, Any]:
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, env=env, cwd=str(cwd))
    return {"argv": cmd, "exit_code": p.returncode, "stdout": p.stdout or "", "stderr": p.stderr or ""}


def _png_info(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"file": path.name, "bytes": path.stat().st_size, "sha256": sha256_file(path)}
    try:
        with path.open("rb") as fh:
            info["png_signature_ok"] = fh.read(8) == PNG_SIGNATURE
    except Exception as exc:  # noqa: BLE001
        info["png_signature_ok"] = False
        info["png_read_error"] = str(exc)
    try:
        import warnings
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(path) as im:
                info["width"], info["height"] = im.size
                info["format"] = im.format
    except Exception as exc:  # noqa: BLE001
        info["image_error"] = str(exc)
    return info


def evaluate_png_artifacts(outdir: str | Path, pngs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """PNG output gate: a complete audit is not embed-ready without a real PNG."""
    out = Path(outdir)
    if pngs is None:
        pngs = [_png_info(p) for p in sorted(out.glob("*.png"))]
    errors: list[str] = []
    valid: list[dict[str, Any]] = []
    if not pngs:
        errors.append("PNG_MISSING")
    for info in pngs:
        name = str(info.get("file") or "")
        path = out / name
        if not name or not path.is_file():
            errors.append("PNG_FILE_MISSING:" + (name or "<empty>"))
            continue
        if int(info.get("bytes") or 0) <= 0:
            errors.append("PNG_EMPTY:" + name)
            continue
        if not info.get("png_signature_ok", False):
            errors.append("PNG_INVALID_SIGNATURE:" + name)
            continue
        if info.get("image_error") or not info.get("width") or not info.get("height"):
            errors.append("PNG_UNREADABLE:" + name)
            continue
        valid.append(info)
    standard = next((i for i in valid if str(i.get("file") or "").startswith("3.2-")), None)
    if standard is None:
        errors.append("STANDARD_PNG_MISSING")
    return {"ok": not errors, "standard_png": standard, "files": pngs, "errors": errors}


def run_engine(spec_path: str | Path, outdir: str | Path, *, engine_dir: str | Path | None = None,
               timeout: int = 240, python: str | None = None, do_audit: bool = True) -> dict[str, Any]:
    """Run vendored flowgen + flowaudit on spec_path into outdir.

    Returns a structured record with argv/exit/stdout/stderr for both stages,
    audit pass/fail counts and failed checks, sha256 of artifacts and PNG info.
    If flowgen fails (or routes_all.json is absent) flowaudit is recorded as
    skipped with the reason; no claim of passing is manufactured.
    """
    engine = resolve_engine_dir(engine_dir)
    py = python or sys.executable
    spec = Path(spec_path).resolve()
    out = Path(outdir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    for stale in ("routes_all.json", "audit.json"):
        if (out / stale).exists():
            (out / stale).unlink()
    t0 = __import__("time").time()
    gen = _run([py, str(engine / "flowgen.py"), str(spec), str(out)], cwd=REPO_ROOT, timeout=timeout, python=py)
    (out / "flowgen.stdout.txt").write_text(gen["stdout"], encoding="utf-8")
    (out / "flowgen.stderr.txt").write_text(gen["stderr"], encoding="utf-8")
    record: dict[str, Any] = {
        "engine": engine_fingerprint(engine),
        "spec": _display_path(spec),
        "spec_sha256": sha256_file(spec),
        "outdir": _display_path(out),
        "flowgen": {k: gen[k] for k in ("exit_code", "stdout", "stderr")},
        "flowgen_argv": [_display_path(Path(c)) if i >= 2 else c for i, c in enumerate(gen["argv"])],
    }
    payload = None
    audit: dict[str, Any] = {"skipped": True,
                             "reason": "flowgen exited %s and routes_all.json is absent; flowaudit cannot run" % gen["exit_code"]}
    if gen["exit_code"] == 0 and (out / "routes_all.json").exists() and do_audit:
        aud = _run([py, str(engine / "flowaudit.py"), str(out)], cwd=REPO_ROOT, timeout=timeout, python=py)
        (out / "flowaudit.stdout.txt").write_text(aud["stdout"], encoding="utf-8")
        (out / "flowaudit.stderr.txt").write_text(aud["stderr"], encoding="utf-8")
        if (out / "audit.json").exists():
            payload = json.loads((out / "audit.json").read_text(encoding="utf-8"))
        failed = [{"code": c["code"], "detail": c["detail"]} for c in (payload or {}).get("checks", []) if not c.get("ok")]
        audit = {
            "skipped": False,
            "exit_code": aud["exit_code"],
            "stdout": aud["stdout"],
            "stderr": aud["stderr"],
            "pass": (payload or {}).get("pass"),
            "fail": (payload or {}).get("fail"),
            "checks_total": len((payload or {}).get("checks", [])),
            "failed": failed,
        }
        for key, name in (("routes_all_sha256", "routes_all.json"),
                          ("audit_json_sha256", "audit.json"),
                          ("routes_json_sha256", "routes.json"),
                          ("labels_json_sha256", "labels.json"),
                          ("avoid_routes2_json_sha256", "avoid_routes2.json"),
                          ("edges_svg_sha256", "edges.svg")):
            if (out / name).exists():
                record[key] = sha256_file(out / name)
        record["pngs"] = [_png_info(p) for p in sorted(out.glob("*.png"))]
    record["flowaudit"] = audit
    full_audit = evaluate_full_audit(
        payload,
        exit_code=(None if audit.get("skipped") else audit.get("exit_code")),
        flowgen_exit=gen["exit_code"],
        skipped=bool(audit.get("skipped")) or not do_audit,
    )
    if not do_audit and "AUDIT_SKIPPED" not in full_audit["failures"]:
        full_audit["failures"].append("AUDIT_SKIPPED")
        full_audit["ok"] = full_audit["full_rules_pass"] = False
    png_eval = evaluate_png_artifacts(out, record.get("pngs") or [])
    record["full_audit"] = full_audit
    record["audit_complete"] = bool(full_audit["ok"])
    record["expected_rule_count"] = full_audit["expected_rule_count"]
    record["observed_rule_count"] = full_audit["observed_rule_count"]
    record["audit_rule_ids"] = full_audit["observed_rule_ids"]
    record["missing_rules"] = full_audit["missing_rules"]
    record["unexpected_rules"] = full_audit["unexpected_rules"]
    record["duplicate_rules"] = full_audit["duplicate_rules"]
    record["png_evaluation"] = png_eval
    record["png_ok"] = bool(png_eval["ok"])
    record["audit_failures"] = list(full_audit["failures"])
    record["readiness_failures"] = list(full_audit["failures"]) + list(png_eval["errors"])
    record["elapsed_sec"] = round(__import__("time").time() - t0, 3)
    # Historical key names: now strictly the complete inherited rule set + PNG
    # artifact gate (never a 53-only acceptance path).
    record["real_full_pass"] = bool(full_audit["ok"] and png_eval["ok"])
    record["real_pass53"] = record["real_full_pass"]
    return record


def compile_and_run(model: Any, outdir: str | Path, *, spec_path: str | Path | None = None,
                    manifest_path: str | Path | None = None, engine_dir: str | Path | None = None,
                    timeout: int = 240, **compile_options: Any) -> dict[str, Any]:
    """Compile the model, persist spec/manifest, run the real vendored engine."""
    out = Path(outdir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    result = compile_model(model, engine_dir=engine_dir, **compile_options)
    sp = Path(spec_path).resolve() if spec_path else out / "flow2.spec.json"
    mp = Path(manifest_path).resolve() if manifest_path else out / "flow2.manifest.json"
    sp.parent.mkdir(parents=True, exist_ok=True)
    mp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(result.spec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    mp.write_text(json.dumps(result.manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    run = run_engine(sp, out / "out", engine_dir=engine_dir, timeout=timeout)
    return {
        "compile": {
            "scheme": result.scheme,
            "validation": result.validation,
            "layout_hints": result.layout_hints,
            "spec": _display_path(sp),
            "spec_sha256": sha256_file(sp),
            "manifest": _display_path(mp),
            "manifest_sha256": sha256_file(mp),
            "manifest": result.manifest,
        },
        "run": run,
    }


__all__ = [
    "DEFAULT_ENGINE_DIR", "ENV_ENGINE_DIR", "ENGINE_SOURCE_FILES", "AUDIT_SOURCE_FILES",
    "ForkCompileResult", "compile_model", "compile_flow2_fork", "compile_and_run",
    "run_engine", "engine_fingerprint", "default_engine_dir", "resolve_engine_dir", "sha256_file",
]
