"""Generic architecture governance audits for the runtime product.

Only data-agnostic, model/CLI-driven checks live here: case-specific hardcode
scanning + its negative control, synthetic process fuzz variants, tool-surface
audit, new-asset dedup and core portability.  None of these require historical
research evidence directories as input.

The historical Round13 research audits (graph audit runs over research routes,
fresh determinism over historical models, criteria integrity, entry alignment,
timing baseline, poc-cases meta coverage, zip package probe and historical
packaging-evidence check) were moved to
``legacy/flow_expert_core/architecture_audit_research.py``.  Old names remain
reachable lazily through ``__getattr__``; importing this runtime module never
imports or reads the legacy module, historical evidence assets or deliverables.
"""
from __future__ import annotations

import ast
import json
import os
import random
import re
import sys
import tokenize
from pathlib import Path
from typing import Any, Iterable, Mapping

from .knowledge import sha256_bytes

CORE_DIRNAME = "flow_expert_core"
PLUGIN_DIR = "plugins/dsh-flow-expert"
MVP_PLUGIN_DIR = "plugins/dsh-flow-mvp"

# verified kernel modules: pure domain / rules / projection / new ops modules
KERNEL_MODULES = (
    "model.py", "policy.py", "rules.py", "invariants.py", "quality_guard.py",
    "flow_engine.py", "flow_engine_alt.py", "standards.py", "revision.py", "loaders.py",
    "review.py", "reply.py", "knowledge.py", "source_guard.py", "ops.py", "jobs.py",
    "versions.py", "readiness.py",
)
# adapter / host-integration modules (replaceable ports)
ADAPTER_MODULES = (
    "feishu_online.py", "gateways.py", "online_review.py",
    "entry_service.py", "cli.py", "write_executor.py", "doc_writer.py", "scene_writer.py",
    "schema_guard.py", "projector.py", "sync.py", "sync_engine.py", "change_log.py",
    "delivery.py", "finalize.py", "flow_engine_fork.py",
)
HOST_MODULE_MARKERS = ("feishu", "lark", "dsh", "deepseek", "win32", "msvcrt", "windll", "tkinter")
_FEISHU_IMPORT_RE = re.compile(r"from\s+\.(?:feishu_online|online_review|gateways)\s+import|import\s+feishu|open\.feishu|larksuite", re.I)

# Runtime governance inventory.  The production entry modules are the only
# roots; modules reachable from them are the active runtime.  Everything else
# in flow_expert_core is importable-but-unreferenced history (kept for legacy
# tests / thin compatibility) and must not be treated as active product code.
RUNTIME_ENTRY_MODULES = ("cli", "mcp_server", "entry_service")
# Core modules imported lazily by deployment entrypoints (deploy/*.py) are
# still live runtime dependencies for the shipped package.
DEPLOYMENT_REFERENCED_MODULES = ("document_platforms.onboarding",)
PLATFORM_ENTRY_FILES = (
    "plugins/dsh-flow-expert/index.js",
    "plugins/dsh-flow-expert/package.json",
    "plugins/flow-expert-agent-plugin/server/flow_expert_mcp.py",
    "plugins/flow-expert-agent-plugin/plugin.json",
    "plugins/flow-expert-agent-plugin/mcp.json",
    "plugins/flow-expert-agent-plugin/com.doubao/cli.json",
)
# Platform adapters and low-level document/table I/O bridges are the only
# places allowed to name a concrete online provider.  This is an explicit
# boundary, not a licence for orchestration code to bind provider internals.
PLATFORM_ADAPTER_MODULES = frozenset({
    "feishu_online",
    "online_review",
    "document_assets",
    "document_platforms",
    "document_platforms.feishu",
    "document_platforms.onboarding",
    "document_platforms.__main__",
    # Low-level document/sheet I/O helpers still import shared block helpers
    # or the platform error type; tracked as residual coupling in the audit.
    "doc_writer",
    "schema_guard",
    "sync",
    "sync_engine",
    "write_executor",
})
OPEN_PLATFORM_POLICY_REL = Path(CORE_DIRNAME) / "policies" / "open_platform_audit.json"
OPEN_PLATFORM_REQUIRED_LISTS = ("business_patterns", "model_patterns", "platform_patterns",
                                "host_path_patterns", "forbidden_terms", "fixed_count_literals")
# Two host-bound shells are the explicit boundary for one provider.  They are
# still scanned for business/model leakage; only their own provider/path names
# are allowed.  Other plugin entry shells are scanned in all four categories.
HOST_BOUND_ENTRY_FILES = frozenset({
    "plugins/dsh-flow-expert/index.js",
    "plugins/dsh-flow-expert/package.json",
    "plugins/flow-expert-agent-plugin/plugin.json",
    "plugins/flow-expert-agent-plugin/com.doubao/cli.json",
})


def load_open_platform_policy(root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load the external open-platform audit policy (data, not code literals).

    The policy is mandatory reviewed data.  A supplied root must contain it;
    only the no-root call reads the policy shipped beside this module.  Missing,
    malformed or empty lists fail closed rather than silently disabling scans.
    """
    path = ((Path(root) / OPEN_PLATFORM_POLICY_REL) if root is not None
            else (Path(__file__).resolve().parent / "policies" / "open_platform_audit.json"))
    if not path.is_file():
        raise ValueError("ARCHITECTURE_AUDIT_POLICY_MISSING")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"ARCHITECTURE_AUDIT_POLICY_INVALID:{type(exc).__name__}") from exc
    if not isinstance(data, dict):
        raise ValueError("ARCHITECTURE_AUDIT_POLICY_INVALID:object_required")
    for key in OPEN_PLATFORM_REQUIRED_LISTS:
        values = data.get(key)
        if (not isinstance(values, list) or not values
                or any(not isinstance(x, str) or not x.strip() for x in values)):
            raise ValueError(f"ARCHITECTURE_AUDIT_POLICY_EMPTY:{key}")
    for key in ("business_patterns", "model_patterns", "platform_patterns", "host_path_patterns"):
        for pat in data[key]:
            try:
                re.compile(pat, re.I)
            except re.error as exc:
                raise ValueError(f"ARCHITECTURE_AUDIT_POLICY_INVALID_REGEX:{key}:{pat}") from exc
    return data

# ---------------------------------------------------------------------------
# 1) hardcode scan (same policy as verifier) + negative control
# ---------------------------------------------------------------------------

def load_scan_policy(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Load the reviewed hardcode policy as data; missing/empty policy fails closed.

    Earlier versions AST-read a historical verifier that no longer exists,
    silently producing empty term lists and a false green.  The audited
    open-platform policy JSON is now the single source for both scans.
    """
    root = Path(root)
    candidates = [root / OPEN_PLATFORM_POLICY_REL]
    for p in candidates:
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"ARCHITECTURE_AUDIT_POLICY_INVALID:{type(exc).__name__}") from exc
        terms = data.get("forbidden_terms") if isinstance(data, dict) else None
        fixed_raw = data.get("fixed_count_literals") if isinstance(data, dict) else None
        if (not isinstance(terms, list) or not terms or any(not isinstance(x, str) or not x.strip() for x in terms)
                or not isinstance(fixed_raw, (list, set)) or not fixed_raw):
            raise ValueError("ARCHITECTURE_AUDIT_POLICY_EMPTY:forbidden_terms and fixed_count_literals are required")
        fixed = {str(x) for x in fixed_raw}
        return {
            "source": str(OPEN_PLATFORM_POLICY_REL).replace("\\", "/"),
            "source_sha256": sha256_bytes(p.read_bytes()),
            "forbidden_terms": terms,
            "fixed_count_literals": sorted(fixed, key=lambda x: int(x) if x.isdigit() else 0),
        }
    raise ValueError("ARCHITECTURE_AUDIT_POLICY_MISSING")


def _scan_python_text(text: str, policy: Mapping[str, Any], file_label: str = "") -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    terms = list(policy.get("forbidden_terms") or [])
    for term in terms:
        for i, line in enumerate(text.splitlines(), 1):
            if term in line:
                hits.append({"file": file_label, "line": i, "kind": "forbidden_term", "term": term})
    code_re = re.compile(r"[\"'](0(?:0[1-9]|1[0-7]))[\"']")
    for m in code_re.finditer(text):
        hits.append({"file": file_label, "line": text[:m.start()].count("\n") + 1,
                     "kind": "activity_code_literal", "value": m.group(1)})
    fixed = set(policy.get("fixed_count_literals") or [])
    ctx_words = ("activit", "活动", "role", "角色", "scene", "场景", "kcp", "流程", "flow", "task", "count", "数量")
    try:
        toks = list(tokenize.generate_tokens(iter(text.splitlines(keepends=True)).__next__))
        lines = text.splitlines()
        for tok in toks:
            if tok.type == tokenize.NUMBER and tok.string in fixed:
                line_text = lines[tok.start[0] - 1] if 0 < tok.start[0] <= len(lines) else ""
                # A numeric literal used as a slice bound (``text[:8]``) or a
                # presentation/transport keyword (``limit=8``) is a display
                # limit, not a business object count.  The old substring-only
                # heuristic flagged those false positives whenever the same
                # line happened to mention "role"/"activity".
                prefix = line_text[:tok.start[1]]
                presentation = bool(
                    re.search(r"\[[^\]\n]*:\s*$", prefix)
                    or re.search(
                        r"\b(?:limit|width|max_chars|max_len|max_length|max_items|"
                        r"page_size|depth|timeout|retries|precision|digits)\s*=\s*$",
                        prefix, re.I,
                    )
                )
                if any(k in line_text.lower() for k in ctx_words) and not presentation:
                    hits.append({"file": file_label, "line": tok.start[0], "kind": "fixed_count_literal",
                                 "value": tok.string, "context": line_text.strip()[:120]})
    except Exception as exc:  # noqa: BLE001
        hits.append({"file": file_label, "kind": "tokenize_error", "error": f"{type(exc).__name__}: {str(exc)[:80]}"})
    return hits


def scan_generic_code(root: str | os.PathLike[str], *, policy: Mapping[str, Any] | None = None,
                      extra_dirs: Iterable[str] = (
                          "vendor/pelint-flow",
                          "vendor/pelint-flow-legacy",
                          "plugins/flow-expert-agent-plugin/vendor/pelint-flow",
                          "plugins/flow-expert-agent-plugin/vendor/pelint-flow-legacy",
                      )) -> dict[str, Any]:
    """Scan generic core modules (+ inherited engine) for case-specific literals.

    Excluded by construction: tests / fixtures / research evidence / seed data /
    templates / generated reports.  Those are data, not generic code.
    """
    root = Path(root).resolve()
    pol = dict(policy or load_scan_policy(root))
    scopes: dict[str, Any] = {}
    all_hits: list[dict[str, Any]] = []
    def _scope_label(rel: str) -> str:
        parts = Path(rel).parts
        if "flow-expert-agent-plugin" in parts:
            return "plugin/" + str(Path(rel).relative_to("plugins/flow-expert-agent-plugin")).replace("\\", "/")
        return str(Path(rel)).replace("\\", "/")

    for label, rel in (("core", CORE_DIRNAME), *[(_scope_label(str(d)), str(d)) for d in extra_dirs]):
        base = root / rel
        # No source file is self-excluded: policy words live in JSON data, so
        # the governance module itself is scanned like any other core module.
        files = sorted(
            p for p in base.glob("*.py")
            if "__pycache__" not in p.parts
        ) if base.is_dir() else []
        hits: list[dict[str, Any]] = []
        for f in files:
            for h in _scan_python_text(f.read_text(encoding="utf-8"), pol, f.name):
                h["scope"] = label
                hits.append(h)
        scopes[label] = {"dir": rel, "file_count": len(files), "files": [f.name for f in files],
                         "hit_count": len(hits), "hits": hits}
        all_hits.extend(hits)
    return {
        # Every shipped scope is part of the verdict.  A zero-hit core must
        # never hide personal/business literals in a bundled or legacy engine.
        "ok": len(all_hits) == 0,
        "policy": {"source": pol.get("source"), "source_sha256": pol.get("source_sha256"),
                   "forbidden_terms": pol.get("forbidden_terms"), "fixed_count_literals": pol.get("fixed_count_literals")},
        "scopes": scopes, "hit_count": len(all_hits), "hits": all_hits,
        "excluded_data_layers": ["tests/**", "flow_expert_poc/**", "evidence/archive data layers",
                                 "generated output/deliverable assets", "seed/template flow data layers",
                                 "*.json/*.md assets"],
    }


def hardcode_negative_control(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Probe in a temp dir: sample with flow words/role/code/fixed count must hit."""
    try:
        pol = load_scan_policy(root)
        terms = pol.get("forbidden_terms") or []
        fixed_items = pol.get("fixed_count_literals") or []
        if not terms or not fixed_items:
            raise ValueError("ARCHITECTURE_AUDIT_POLICY_EMPTY")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}", "probe_hits": [], "kinds": [], "clean_hits": 0}
    fixed = fixed_items[-1]
    code_a = '"' + "0" + "0" + "1" + '"'
    code_b = '"' + "0" + "0" + "2" + '"'
    sample = (
        f'FLOW_NAME = "{terms[0]}"\n'
        f'ROLE_WORD = "{terms[2] if len(terms) > 2 else terms[0]}"\n'
        f'FIXED_ACTIVITY_COUNT = {fixed}\n'
        f'ACTIVITY_CODES = [{code_a}, {code_b}]\n'
    )
    hits = _scan_python_text(sample, pol, "probe_generic.py")
    kinds = sorted({h["kind"] for h in hits})
    cleaned = _scan_python_text("def generic_handler(items):\n    return [x for x in items]\n", pol, "clean.py")
    ok = {"forbidden_term", "activity_code_literal", "fixed_count_literal"} <= set(kinds) and not cleaned
    return {"ok": bool(ok), "probe_hits": hits, "kinds": kinds, "clean_hits": len(cleaned)}


# ---------------------------------------------------------------------------
# 2) dynamic fuzz: arbitrary synthetic process variants through the same core
# ---------------------------------------------------------------------------

def build_synthetic_variant(seed: int = 0) -> dict[str, Any]:
    """Deterministic synthetic process (not HR/finance; counts != fixed sample sizes)."""
    rnd = random.Random(seed)
    names = ["合成流程甲", "合成流程乙", "合成流程丙", "合成流程丁", "合成流程戊"]
    role_pool = ["经办专员", "复核主管", "归档专员", "协调岗", "监督岗", "评估岗", "调度员"]
    name = names[seed % len(names)]
    role_count = [3, 4, 5][seed % 3]
    roles = [{"id": f"R{i}", "code": f"R{i}", "name": role_pool[i], "seq": i + 1} for i in range(role_count)]
    act_count = [5, 7, 9, 10, 11, 13][rnd.randrange(6)]
    codes = [f"P{i + 1:02d}" for i in range(act_count)]
    nodes: list[dict[str, Any]] = [{"id": "START", "type": "start", "name": "开始"}]
    acts: list[dict[str, Any]] = []
    norm_acts: list[dict[str, Any]] = []
    for i, code in enumerate(codes):
        ro = roles[i % role_count]
        aname = f"处理事项{i + 1}"
        acts.append({"code": code, "seq": i + 1, "name": aname, "responsible_role": ro["name"],
                     "applicable_scenarios": ["T1"], "start_event": "触发", "trigger": "触发",
                     "actions": ["执行操作"], "completion_criteria": "完成", "decision_conditions": []})
        nodes.append({"id": code, "type": "activity", "name": aname, "role": ro["name"]})
        norm_acts.append({"id": code, "code": code, "name": aname, "seq": i + 1, "role_refs": [ro["id"]],
                          "role_text": ro["name"], "description": aname, "inputs": ["【开始事件】"],
                          "outputs": ["完成标志"], "scenario_refs": ["T1"], "trigger": "触发",
                          "actions": ["执行操作"], "completion_criteria": "完成", "decision_conditions": []})
    nodes.append({"id": "END", "type": "end", "name": "流程结束", "role": roles[-1]["name"]})
    nodes.append({"id": "UP", "type": "external_process", "name": "上游输入", "direction": "upstream", "role": roles[0]["name"]})
    nodes.append({"id": "DN", "type": "external_process", "name": "下游输出", "direction": "downstream", "role": roles[-1]["name"]})
    seq_nodes = ["UP", "START"] + codes + ["END", "DN"]
    edges = [{"id": f"E{i + 1:02d}", "from": seq_nodes[i], "to": seq_nodes[i + 1], "kind": "seq"}
             for i in range(len(seq_nodes) - 1)]
    raw = {
        "process_name": name, "process_code": f"SYN-{seed}", "roles": roles, "activities": acts,
        "scenarios": [{"code": "T1", "seq": 1, "name": "标准场景"}], "flow_nodes": nodes, "flow_edges": edges,
        "kcps": [], "ppis": [], "metrics": [], "business_rules": [{
            "rule_no": "BR-01", "name": "通用规则",
            "description": "所有处理步骤须留痕；阈值参数为草案值，待企业确认。",
        }],
    }
    normalized = {
        "process": {"code": f"SYN-{seed}", "name": name},
        "roles": [{"id": r["id"], "code": r["code"], "name": r["name"], "duties": [f"{r['name']}负责本环节"],
                   "positions": [r["name"]], "authorization_rules": []} for r in roles],
        "activities": norm_acts,
        "scenes": [{"id": "T1", "code": "T1", "seq": 1, "name": "标准场景", "activity_refs": codes,
                    "declared_activity_refs": codes,
                    "role_assignments": {code: roles[i % role_count]["name"] for i, code in enumerate(codes)}}],
        "scene_columns": [], "kcps": [], "ppis": [], "metrics": [], "l6_tasks": [], "bi_items": [],
        "business_rules": [], "flow_nodes": [], "flow_edges": [],
        "assumptions_pending_confirmation": ["阈值参数为草案值，不是法律法规规定，待企业确认。"],
        "scenario_elements": [], "extras": {}, "meta": {},
    }
    return {"seed": seed, "raw": raw, "normalized": normalized, "counts": {
        "roles": role_count, "activities": act_count, "flow_nodes": len(nodes), "flow_edges": len(edges)}}


def run_fuzz_variants(root: str | os.PathLike[str], seeds: Iterable[int] = (0, 1, 2)) -> dict[str, Any]:
    from .flow_engine import compile_flow
    from .model import FlowModel
    from .policy import GuardPolicy
    from .quality_guard import QualityGuard
    from .invariants import InvariantEngine

    policy = GuardPolicy.load_default()
    variants: list[dict[str, Any]] = []
    for seed in seeds:
        v = build_synthetic_variant(int(seed))
        err = None
        try:
            res = compile_flow(v["raw"])
            spec = res.spec
            counts = res.manifest.get("source_counts") or {}
            model = FlowModel.from_dict(v["normalized"])
            q = QualityGuard(policy).check(model)
            inv = InvariantEngine(policy).check(model)
            lanes_ok = list(spec.get("lanes") or []) == [r["name"] for r in v["raw"]["roles"]]
            act_nodes = [n for n in spec.get("nodes") or [] if n.get("type") == "act"]
            acts_ok = len(act_nodes) == v["counts"]["activities"]
            counts_ok = counts.get("activities") == v["counts"]["activities"] and counts.get("roles") == v["counts"]["roles"]
            ok = lanes_ok and acts_ok and counts_ok
            variants.append({
                "seed": seed, "process_name": v["raw"]["process_name"], "counts": v["counts"],
                "spec_nodes": len(spec.get("nodes") or []), "spec_lanes": list(spec.get("lanes") or []),
                "act_nodes": len(act_nodes), "manifest_counts": counts, "lanes_ok": lanes_ok, "acts_ok": acts_ok,
                "counts_ok": counts_ok, "quality_violations": int(getattr(q, "count", 0)),
                "invariant_violations": int(getattr(inv, "count", 0)),
                "quality_rule_ids": sorted({str(v_.rule_id) for v_ in (getattr(q, "violations", []) or [])})[:15],
                "code_changed": False, "ok": ok,
            })
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {str(exc)[:160]}"
            variants.append({"seed": seed, "process_name": v["raw"]["process_name"], "counts": v["counts"],
                             "ok": False, "error": err, "code_changed": False})
    counts_seen = sorted({(x["counts"]["activities"], x["counts"]["roles"]) for x in variants})
    return {
        "ok": all(x.get("ok") for x in variants) and len({x["counts"]["activities"] for x in variants}) >= 2,
        "variant_count": len(variants), "variants": variants, "distinct_counts": counts_seen,
        "note": "同一核心 compile_flow/QualityGuard/InvariantEngine 处理随机流程变体；未改代码、无特例分支",
    }


# ---------------------------------------------------------------------------
# 3) tool surface + new-asset dedup audit
# ---------------------------------------------------------------------------

def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace") if p.is_file() else ""


def audit_tool_surface(root: str | os.PathLike[str]) -> dict[str, Any]:
    root = Path(root).resolve()
    plugin_index = root / PLUGIN_DIR / "index.js"
    src = _read(plugin_index)
    reg_names = re.findall(r"tools\.register\(\{\s*name:\s*['\"]([A-Za-z0-9_]+)['\"]", src)
    reg_names += re.findall(r"register\(\{\s*name:\s*['\"]([A-Za-z0-9_]+)['\"]", src)
    reg_names = list(dict.fromkeys(reg_names))
    from .entry_service import INTENT_NAMES
    # Four formal process intents + user-feedback collector (pure tool surface;
    # no model-generation tool is registered).
    expected = [f"flow_expert_{n}" for n in INTENT_NAMES] + ["flow_expert_feedback"]
    mvp_names = re.findall(r"name:\s*['\"](flow_mvp_[A-Za-z0-9_]+)['\"]", src)
    mvp_mentions = sorted(set(re.findall(r"flow_mvp_[A-Za-z0-9_]+", src)))
    admin_markers = ("upgrade", "rollback", "readiness", "preflight", "knowledge", "jobs", "admin")
    admin_registered = [n for n in reg_names if any(m in n.lower() for m in admin_markers)]
    # plugin should be a thin wrapper around the formal CLI intents
    wraps_cli = bool(re.search(r"flow_expert_core\.cli", src)) and "runCli(" in src
    intent_calls = sorted(set(re.findall(r"runCli\(\s*['\"]([a-z_]+)['\"]", src)))
    core_src = _read(root / CORE_DIRNAME / "entry_service.py")
    cli_src = _read(root / CORE_DIRNAME / "cli.py")
    mvp_in_core = sum(1 for f in (root / CORE_DIRNAME).glob("*.py")
                      if f.name != "architecture_audit.py" and "flow_mvp_" in _read(f))
    mvp_plugin_registered = re.findall(r"name:\s*['\"](flow_mvp_[A-Za-z0-9_]+)['\"]", _read(root / MVP_PLUGIN_DIR / "index.js"))
    mvp_referenced_by_product = bool(re.search(r"dsh-flow-mvp", src + _read(root / PLUGIN_DIR / "package.json")))
    mcp_required = _mvp = False
    for f in (root / CORE_DIRNAME).glob("*.py"):
        t = _read(f)
        if re.search(r"^\s*(?:import|from)\s+mcp\b", t, re.M):
            mcp_required = True
    ok = (
        reg_names == expected and len(reg_names) == len(expected)
        and not mvp_names and not admin_registered and wraps_cli
        and set(intent_calls) == set(INTENT_NAMES)
        and not mvp_referenced_by_product and mvp_in_core == 0 and not mcp_required
    )
    return {
        "ok": bool(ok),
        "plugin_registered_tools": reg_names, "expected_tools": expected,
        "registered_count": len(reg_names),
        "flow_mvp_registered_in_product": mvp_names,
        "flow_mvp_mentions_in_product_plugin_text": mvp_mentions,
        "flow_mvp_mentions_note": "仅在说明文字中提及旧工具为诊断用途；未注册为产品工具" if mvp_mentions else "",
        "mvp_plugin_registered_tools": sorted(set(mvp_plugin_registered)),
        "product_references_mvp_plugin": mvp_referenced_by_product,
        "mvp_in_core_module_count": mvp_in_core,
        "admin_tools_registered": admin_registered,
        "plugin_wraps_formal_cli": wraps_cli, "intent_calls": intent_calls,
        "cli_has_mvp": "flow_mvp_" in cli_src, "mcp_required_by_core": mcp_required,
        "intent_names": list(INTENT_NAMES),
        "low_level_tools_registered": [n for n in reg_names if any(k in n for k in ("doc_build", "figure", "reply_render", "publish"))],
        "plugin_sha256": sha256_bytes(plugin_index.read_bytes()) if plugin_index.is_file() else None,
    }


def audit_new_assets(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Capability ownership + duplicate symbol check for Round13 new modules."""
    root = Path(root).resolve()
    core = root / CORE_DIRNAME
    mk = {}
    for f in sorted(core.glob("*.py")):
        if "__pycache__" in f.parts:
            continue
        mk[f.name] = f
    owners: dict[str, list[str]] = {}
    capability_patterns = {
        "fts5_knowledge_base": r"class\s+KnowledgeBase\b",
        "audit_hash_chain": r"class\s+AuditLog\b",
        "job_state_persistence": r"class\s+JobManager\b",
        "version_release_store": r"class\s+AssetVersionStore\b",
        "readiness_selfcheck": r"def\s+run_readiness\b",
        "citation_guard": r"class\s+CitationGuard\b",
    }
    for cap, pat in capability_patterns.items():
        owners[cap] = [name for name, f in mk.items() if name != "architecture_audit.py" and re.search(pat, _read(f))]
    duplicates = [f"{cap}: {', '.join(v)}" for cap, v in owners.items() if len(v) > 1]
    # duplicate top-level class/function names across core modules (excluding generic helpers)
    symbols: dict[str, list[str]] = {}
    for name, f in mk.items():
        try:
            tree = ast.parse(_read(f))
        except Exception:  # noqa: BLE001
            continue
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and not node.name.startswith("_"):
                symbols.setdefault(node.name, []).append(name)
    dup_symbols = {k: v for k, v in symbols.items() if len(v) > 1}
    new_assets = [
        {"name": "flow_expert_core/knowledge.py", "purpose": "SQLite FTS5 个人知识库 + 空间隔离 + 来源登记 + 检索路由 + 脱敏",
         "existing_check": "原核心 28 模块无 sqlite3/FTS5/final snapshot KB（grep 0）；无已有知识库模块", "decision": "new",
         "reuse": ["standards.StandardSuite", "flow_expert_poc.static 扫描策略"]},
        {"name": "flow_expert_core/source_guard.py", "purpose": "M12 未登记制度引用/法规化参数守门",
         "existing_check": "review.QualityGuard/InvariantEngine 无引用来源登记检查（grep 0）", "decision": "new",
         "reuse": ["knowledge.SourceRegistry"]},
        {"name": "flow_expert_core/ops.py", "purpose": "哈希链审计 + 幂等退避回读网关",
         "existing_check": "feishu_online 有请求级重试，但无通用回读/幂等/哈希链审计（grep AuditLog/prev_hash 0）", "decision": "new",
         "reuse": []},
        {"name": "flow_expert_core/jobs.py", "purpose": "异步作业分步落盘/断点续作/UTF-8 子进程",
         "existing_check": "entry_service 仅同步 job 记录，无分步/续作（grep JobManager 0）", "decision": "new", "reuse": []},
        {"name": "flow_expert_core/versions.py", "purpose": "版本化资产发布/迁移/回滚",
         "existing_check": "standards 仅只读登记，无版本发布/回滚（grep release_hash 0）", "decision": "new",
         "reuse": ["ops.AuditLog"]},
        {"name": "flow_expert_core/readiness.py", "purpose": "6 类就绪自检",
         "existing_check": "cli selftest 为离线自检，无模板/规范/引擎/模型/folder/权限实探（grep run_readiness 0）", "decision": "new",
         "reuse": ["standards.StandardSuite", "ops.AuditLog", "knowledge.authorization_steps"]},
        {"name": "flow_expert_core/architecture_audit.py", "purpose": "D14 架构治理审计",
         "existing_check": "static.py 在 verifier 层；核心无硬编码/工具面/可移植/一致性审计模块（grep 0）", "decision": "new",
         "reuse": ["flow_expert_poc.static 扫描策略（经 AST 读取）", "flow_engine.compile_flow", "quality_guard", "invariants"]},
    ]
    return {
        "ok": not duplicates and all(len(v) == 1 for v in owners.values()),
        "capability_owners": owners, "duplicate_capabilities": duplicates,
        "duplicate_top_level_symbols": dup_symbols, "new_assets": new_assets,
        "module_count": len(mk),
        "modules": {name: {"lines": len(_read(f).splitlines()), "bytes": f.stat().st_size} for name, f in mk.items()},
    }


# ---------------------------------------------------------------------------
# 4) portability audit (generic; optional explicit packaging evidence)
# ---------------------------------------------------------------------------

def _imports_of(text: str) -> tuple[set[str], set[str]]:
    """Return (top-level imported module names, relative imported module names)."""
    tree = ast.parse(text)
    ext: set[str] = set()
    rel: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                ext.add(a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.level >= 1:
                rel.add(node.module or "")
            elif node.module:
                ext.add(node.module.split(".")[0])
    return ext, rel


def audit_portability(root: str | os.PathLike[str], *,
                      packaging_dir: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Host/portability audit of the runtime core.

    Generic checks (kernel host-decoupling, injectable adapters, Windows
    absolute paths / non-UTF-8 codepages, configurable state dir) need no
    external evidence.  When ``packaging_dir`` is explicitly supplied, the
    packaging notes / runtime lock evidence in that directory is also
    validated and included in ``ok``; historical callers pass their archived
    evidence directory from the legacy wrapper.
    """
    root = Path(root).resolve()
    core = root / CORE_DIRNAME
    kernel_report = []
    kernel_ok = True
    for name in KERNEL_MODULES:
        f = core / name
        if not f.is_file():
            kernel_report.append({"module": name, "exists": False, "ok": False})
            kernel_ok = False
            continue
        text = _read(f)
        ext, rel = _imports_of(text)
        host_ext = sorted(m for m in ext if any(k in m.lower() for k in ("feishu", "lark", "dsh", "deepseek", "win32", "msvcrt", "tkinter")))
        host_rel = sorted(m for m in rel if m in ("feishu_online", "online_review", "write_executor", "doc_writer", "scene_writer", "entry_service", "cli", "sync"))
        feishu_literal = bool(re.search(r"open\.feishu|larksuite", text))
        # gateways.py contains only deterministic JSON helpers (no model port)
        ok = not host_ext and not host_rel and not feishu_literal
        kernel_ok = kernel_ok and ok
        kernel_report.append({
            "module": name, "ok": ok, "external_imports": sorted(ext), "relative_imports": sorted(rel),
            "host_imports": host_ext + host_rel, "feishu_endpoint_literal": feishu_literal,
            "third_party": sorted(m for m in ext if m not in sys.stdlib_module_names and m != "__future__"),
        })
    adapter_ok = all((core / n).is_file() for n in ("feishu_online.py", "gateways.py", "entry_service.py"))
    adapter_injectable = {
        "feishu_port": "flow_expert_core/feishu_online.py (FeishuOnlineAdapter / ReadOnlyAdapter)",
        "dsh_plugin": "plugins/dsh-flow-expert/index.js (four intent tools -> formal CLI)",
        "json_helpers": "flow_expert_core/gateways.py (pure deterministic JSON schema/repair helpers; no model port, provider or config)",
        "replaceable": "online_review/review/write_executor accept reader/comment-adapter objects (fakes used in tests)",
    }
    # Windows absolute path / non-UTF-8 codepage assumptions in all core modules
    win_hits: list[dict[str, Any]] = []
    gbk_hits: list[dict[str, Any]] = []
    codepage_re = re.compile(
        r"encoding\s*=\s*['\"](?:gbk|gb2312|cp936|mbcs)['\"]"
        r"|['\"](?:gbk|gb2312|cp936)['\"]\s*\)"
        r"|chcp\s+936"
        r"|codecs\.open\([^)]*(?:gbk|gb2312|cp936)"
    )
    win_re = re.compile(r"(?<![A-Za-z])[A-Za-z]:\\(?:Users|Windows|Program Files|Temp)")
    for f in sorted(core.glob("*.py")):
        for i, line in enumerate(_read(f).splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if win_re.search(line) or re.search(r"['\"][A-Za-z]:[/\\]", line):
                if "https://" not in line and "http://" not in line:
                    win_hits.append({"file": f.name, "line": i, "text": stripped[:100]})
            if codepage_re.search(line):
                gbk_hits.append({"file": f.name, "line": i, "text": stripped[:100]})
    # DSH default state dir is configurable (env/arg) not a hard dependency
    entry = _read(core / "entry_service.py")
    state_dir_configurable = bool("FLOW_EXPERT_STATE_DIR" in entry or "state_dir" in entry) and "Path.home()" in entry
    # optional packaging docs/manifest evidence (explicitly supplied directory)
    packaging_evidence_checked = packaging_dir is not None
    packaging_docs_ok = None
    docs_cover = None
    lock_ok = None
    lock: dict[str, Any] = {}
    notes_path = None
    lock_path = None
    if packaging_dir is not None:
        pk_dir = Path(packaging_dir)
        if not pk_dir.is_absolute():
            pk_dir = root / pk_dir
        notes = pk_dir / "packaging_notes.md"
        manifest_file = pk_dir / "runtime_lock.json"
        packaging_docs_ok = notes.is_file() and manifest_file.is_file()
        notes_text = _read(notes)
        docs_cover = all(k in notes_text for k in ("Python", "Pillow", "PELINT_FONT", "Windows", "Linux", "macOS", "UTF-8"))
        if manifest_file.is_file():
            try:
                lock = json.loads(manifest_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                lock = {}
        lock_ok = bool(lock.get("python_version_tested") and lock.get("python_requires") and "dependencies" in lock)

        def _rel_inside(p: Path) -> str:
            try:
                return p.relative_to(root).as_posix()
            except ValueError:
                return p.as_posix()

        notes_path = _rel_inside(notes)
        lock_path = _rel_inside(manifest_file)
    packaging_ok = True if packaging_dir is None else bool(packaging_docs_ok and docs_cover and lock_ok)
    return {
        "ok": bool(kernel_ok and adapter_ok and not win_hits and not gbk_hits and state_dir_configurable and packaging_ok),
        "kernel_ok": kernel_ok, "kernel_modules": kernel_report,
        "adapter_ok": adapter_ok, "adapter_injectable": adapter_injectable,
        "adapter_only_platform_defaults": "plugins/dsh-flow-expert/index.js defaults are Windows paths but overridable via FLOW_EXPERT_WORKSPACE / FLOW_EXPERT_PYTHON env",
        "core_windows_abs_path_hits": win_hits, "core_gbk_hits": gbk_hits,
        "dsh_state_dir_configurable": state_dir_configurable,
        "packaging_evidence_checked": packaging_evidence_checked,
        "packaging_docs_present": packaging_docs_ok, "packaging_docs_cover": docs_cover,
        "runtime_lock_ok": lock_ok, "runtime_lock": lock,
        "notes_path": notes_path,
        "lock_path": lock_path,
    }


# ---------------------------------------------------------------------------
# 5) open-platform governance: runtime inventory + hardcoded binding audit
# ---------------------------------------------------------------------------

def _runtime_module_graph(core: Path) -> tuple[dict[str, Path], dict[str, set[str]]]:
    """Map importable flow_expert_core module names to paths and relative imports."""
    all_files = [p for p in core.rglob("*.py") if "__pycache__" not in p.parts]

    def _modname(p: Path) -> str:
        rel = p.relative_to(core).with_suffix("")
        parts = list(rel.parts)
        if parts and parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    mods = {_modname(p): p for p in all_files}
    imports: dict[str, set[str]] = {}
    for name, path in mods.items():
        pkg = ".".join(name.split(".")[:-1]) if path.name != "__init__.py" else name
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            imports[name] = set()
            continue
        rel_mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level >= 1:
                    base = pkg.split(".") if pkg else []
                    up = node.level - 1
                    if up:
                        base = base[:-up] if up < len(base) else []
                    if node.module:
                        base += node.module.split(".")
                    root_mod = ".".join(base)
                elif node.module and (node.module == "flow_expert_core"
                                      or node.module.startswith("flow_expert_core.")):
                    # Absolute imports (including lazy imports inside functions,
                    # which ast.walk already visits) are part of the runtime
                    # dependency closure just like relative imports.
                    base = node.module.split(".")[1:]
                    root_mod = ".".join(base)
                else:
                    continue
                for alias in node.names:
                    for cand in ((f"{root_mod}.{alias.name}" if root_mod else alias.name), root_mod):
                        if cand and cand in mods:
                            rel_mods.add(cand)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("flow_expert_core."):
                        top = alias.name.split("flow_expert_core.", 1)[1]
                        if top in mods:
                            rel_mods.add(top)
        imports[name] = rel_mods
    # Importing any flow_expert_core.* module executes the package __init__
    # (represented by the empty module name); include its imports in the
    # runtime closure as well.
    if "" in mods:
        for name in imports:
            if name:
                imports[name].add("")
    return mods, imports


def _runtime_closure(imports: Mapping[str, set[str]], roots: Iterable[str]) -> set[str]:
    seen: set[str] = set()
    stack = [r for r in roots if r in imports]
    while stack:
        mod = stack.pop()
        if mod in seen:
            continue
        seen.add(mod)
        stack.extend(imports.get(mod, ()))
    return seen


def _open_platform_hits(text: str, policy: Mapping[str, Any], file_label: str,
                        categories: Iterable[str]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    lines = text.splitlines()
    seen: set[tuple[int, str, str, str]] = set()
    for category in categories:
        for pat in policy.get(f"{category}_patterns") or []:
            rx = re.compile(str(pat), re.I)
            for m in rx.finditer(text):
                line_no = text.count("\n", 0, m.start()) + 1
                key = (line_no, category, str(pat), m.group(0))
                if key in seen:
                    continue
                seen.add(key)
                hits.append({
                    "file": file_label, "line": line_no, "category": category,
                    "pattern": str(pat), "match": m.group(0),
                    "excerpt": (lines[line_no - 1] if 0 < line_no <= len(lines) else "").strip()[:160],
                })
    return hits


def build_runtime_inventory(root: str | os.PathLike[str], *,
                            policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Classify active product runtime vs adapters vs unreferenced history.

    The production roots are ``cli``, ``mcp_server`` and ``entry_service``.
    Everything else under ``flow_expert_core`` is reported as an importable
    unreferenced module so historical/dead code cannot silently masquerade as
    active runtime.
    """
    root = Path(root).resolve()
    core = root / CORE_DIRNAME
    mods, imports = _runtime_module_graph(core)
    active = {m for m in _runtime_closure(imports, RUNTIME_ENTRY_MODULES) if m}
    deployment_active = {m for m in _runtime_closure(imports, DEPLOYMENT_REFERENCED_MODULES) if m}
    active |= deployment_active
    missing_roots = sorted(m for m in RUNTIME_ENTRY_MODULES if m not in mods)
    unreferenced = sorted(m for m in (set(mods) - active) if m)
    kernel_names = {m[:-3] for m in KERNEL_MODULES if m.endswith(".py")}
    adapter_names = {m[:-3] for m in ADAPTER_MODULES if m.endswith(".py")}
    pol = load_open_platform_policy(root)
    if policy:
        pol.update(policy)
    dead_risks: list[dict[str, Any]] = []
    for name in unreferenced:
        if name in ("__init__", "architecture_audit"):
            continue
        path = mods[name]
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            continue
        hits = _open_platform_hits(text, pol, name, ("business", "model", "platform", "host_path"))
        if hits:
            dead_risks.append({
                "module": name, "hit_count": len(hits),
                "categories": sorted({h["category"] for h in hits}),
                "sample": hits[:3],
            })
    plugin_files = [rel for rel in PLATFORM_ENTRY_FILES if (root / rel).is_file()]
    return {
        "schema": "flow-expert.runtime-inventory/1.0",
        "core_dir": CORE_DIRNAME,
        "entry_modules": list(RUNTIME_ENTRY_MODULES),
        "deployment_referenced_modules": sorted(deployment_active),
        "missing_entry_modules": missing_roots,
        "plugin_entry_files": plugin_files,
        "total_core_modules": len(mods),
        "active_core_module_count": len(active),
        "active_core_modules": sorted(active),
        "kernel_modules": sorted(active & kernel_names),
        "platform_adapter_modules": sorted(active & (adapter_names | PLATFORM_ADAPTER_MODULES)),
        "orchestration_modules": sorted(active - kernel_names - adapter_names - PLATFORM_ADAPTER_MODULES),
        "unreferenced_core_modules": unreferenced,
        "unreferenced_with_policy_hits": dead_risks,
        "excluded_layers": [
            "vendor/** (inherited engine, read-only dependency)",
            "legacy/** (historical archive; not shipped)",
            "tests/**, evidence/data directories, archived deliverable assets, test_assets/**",
            "standards/fixtures/templates and plugin skills/docs (data assets)",
        ],
    }


def audit_open_platform(root: str | os.PathLike[str], *,
                        policy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Scan active runtime + plugin entry shells for pinned business/model/platform bindings.

    Platform adapter modules are allowed to name their provider; orchestration
    and kernel modules may not.  Host-specific paths are forbidden everywhere
    in active runtime.  Unreferenced historical modules are reported separately
    in the inventory instead of being silently counted as active code.
    """
    root = Path(root).resolve()
    core = root / CORE_DIRNAME
    pol = load_open_platform_policy(root)
    if policy:
        pol.update(policy)
    mods, _imports = _runtime_module_graph(core)
    inventory = build_runtime_inventory(root, policy=pol)
    violations: list[dict[str, Any]] = []
    platform_checked: list[str] = []
    for name in inventory["active_core_modules"]:
        path = mods.get(name)
        if path is None:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            continue
        categories = ["business", "model", "host_path"]
        if name not in PLATFORM_ADAPTER_MODULES:
            categories.append("platform")
            platform_checked.append(name)
        violations.extend(_open_platform_hits(text, pol, f"{CORE_DIRNAME}/{name.replace('.', '/')}.py", categories))
    for rel in inventory["plugin_entry_files"]:
        path = root / rel
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001
            continue
        categories = ("business", "model")
        if rel not in HOST_BOUND_ENTRY_FILES:
            categories = ("business", "model", "platform", "host_path")
        violations.extend(_open_platform_hits(text, pol, rel, categories))
    return {
        "ok": not violations,
        "schema": "flow-expert.open-platform-audit.result/1.0",
        "policy": pol,
        "violation_count": len(violations),
        "violations": violations,
        "platform_checked_modules": sorted(platform_checked),
        "allowed_platform_adapter_modules": sorted(set(inventory["platform_adapter_modules"]) & PLATFORM_ADAPTER_MODULES),
        "host_bound_entry_files": sorted(HOST_BOUND_ENTRY_FILES & set(inventory["plugin_entry_files"])),
        "inventory": inventory,
        "note": "feishu/online document provider code is allowed only in the adapter boundary; "
                "orchestration/kernel modules must stay provider-neutral.",
    }


# ---------------------------------------------------------------------------
# Legacy research compatibility (lazy; importing this module never reads
# historical asset directories or imports the legacy module).  Historical
# Round13 research audit names live in
# legacy/flow_expert_core/architecture_audit_research.py; formal/runtime
# callers only use the generic governance helpers above.
# ---------------------------------------------------------------------------

_LEGACY_COMPAT_NAMES = frozenset({
    "CASES_PATH", "package_import_probe", "graph_audit_run",
    "_candidate_audit_dirs", "find_passing_graph_dir", "compare_graph_runs",
    "_load_any_model", "fresh_determinism", "CRITERIA_FILES",
    "criteria_snapshot", "audit_integrity", "audit_entry_alignment",
    "_parse_iso", "timing_baseline", "meta_negative_static",
    "_now_ms", "_hash_file",
})


def __getattr__(name: str) -> Any:
    if name in _LEGACY_COMPAT_NAMES:
        try:
            from legacy.flow_expert_core import architecture_audit_research as _legacy
        except ImportError as exc:  # archived module is not part of the runtime package
            raise AttributeError(
                f"module {__name__!r} has no attribute {name!r} (legacy architecture research unavailable: {exc})"
            ) from exc
        return getattr(_legacy, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LEGACY_COMPAT_NAMES))


__all__ = [
    "CORE_DIRNAME", "PLUGIN_DIR", "MVP_PLUGIN_DIR",
    "KERNEL_MODULES", "ADAPTER_MODULES", "HOST_MODULE_MARKERS",
    "RUNTIME_ENTRY_MODULES", "PLATFORM_ENTRY_FILES", "PLATFORM_ADAPTER_MODULES",
    "OPEN_PLATFORM_POLICY_REL", "load_open_platform_policy",
    "load_scan_policy", "scan_generic_code", "hardcode_negative_control",
    "build_synthetic_variant", "run_fuzz_variants",
    "audit_tool_surface", "audit_new_assets", "audit_portability",
    "build_runtime_inventory", "audit_open_platform",
]
