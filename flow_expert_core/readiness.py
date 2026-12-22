"""Readiness self-check (PRD v4.3 RULE-OPS-01, TC-D13-08/07 deploy support).

Five independent probes, each backed by real evidence (never hard-coded PASS):

1. ``template_hash``     - read-only template assets exist and match frozen hashes
2. ``standard_version``  - standard suite manifest verifies and digest matches baseline
3. ``engine_executable`` - engine directory exists and audit CLI runs successfully
4. ``folder_binding``    - testbed config bound to an existing folder, no fallback
5. ``user_permission``   - owner/app full-access permission readback present

Any missing/failed item yields ``status="fail"`` with an actionable ``reason``
and ``hint``; overall ``ok`` is true only when all five pass.  Each probe can be
pointed at alternate inputs to inject faults for tests (temp config copies,
wrong pins, missing engine dir, failing probe result).

Model availability is owned by the host platform: this self-check carries no
model probe, no model endpoint/model/credential configuration and no built-in
model provider.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

from .knowledge import authorization_steps, mask_token, now_iso, sha256_bytes
from .ops import AuditLog

READINESS_SCHEMA = "flow.expert.ops.readiness/1.0"
CHECK_IDS = ["template_hash", "standard_version", "engine_executable",
             "folder_binding", "user_permission"]
CHECK_TITLES = {
    "template_hash": "模板资产哈希",
    "standard_version": "规范版本",
    "engine_executable": "引擎可执行",
    "folder_binding": "folder 绑定",
    "user_permission": "用户权限",
}
DEFAULT_STANDARD_MANIFEST = "flow_expert_core/standards/index.json"
DEFAULT_BASELINE_MANIFEST = os.environ.get("FLOW_EXPERT_PREFLIGHT_BASELINE", "").strip()
DEFAULT_ENGINE_CHART = os.environ.get("FLOW_EXPERT_ENGINE_CHART_REL", "").strip()


def _default_manifest_path(root: Path) -> Path:
    """Resolve the product standards index for runtime preflight.

    Explicit ``standard_manifest`` arguments (including legacy fixture
    manifests) bypass this helper entirely.  When called without one, prefer
    the product index under ``root`` and fall back to the packaged product
    index so installed CLI runs work from any working directory.
    """
    candidate = root / DEFAULT_STANDARD_MANIFEST
    if candidate.is_file():
        return candidate
    from .standards import default_standards_index_path

    packaged = default_standards_index_path()
    if packaged.is_file():
        return packaged
    return candidate


def _item(check_id: str, ok: bool, reason: str, hint: str, evidence: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": check_id, "title": CHECK_TITLES.get(check_id, check_id),
        "status": "pass" if ok else "fail", "ok": bool(ok),
        "reason": "OK" if ok else reason, "hint": "" if ok else hint,
        "evidence": dict(evidence),
    }


def default_template_pins(root: Path) -> dict[str, str]:
    """Frozen template hashes from the real PoC baseline manifest (if present)."""
    rel = os.environ.get("FLOW_EXPERT_PREFLIGHT_BASELINE", DEFAULT_BASELINE_MANIFEST).strip()
    if not rel:
        return {}
    p = root / rel
    if p.is_file():
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
            assets = ((m.get("categories") or {}).get("template") or {}).get("assets") or []
            return {str(a.get("name")): str(a.get("sha256")) for a in assets if a.get("sha256")}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def default_standard_digest(root: Path) -> str | None:
    rel = os.environ.get("FLOW_EXPERT_PREFLIGHT_BASELINE", DEFAULT_BASELINE_MANIFEST).strip()
    if not rel:
        return None
    p = root / rel
    if p.is_file():
        try:
            m = json.loads(p.read_text(encoding="utf-8"))
            return ((m.get("categories") or {}).get("standard") or {}).get("suite_digest")
        except Exception:  # noqa: BLE001
            return None
    return None


def probe_engine_cli(root: Path, engine_dir: Path, *, chart_rel: str = DEFAULT_ENGINE_CHART,
                     timeout: float = 40.0) -> dict[str, Any]:
    """Run the real engine audit CLI on a sample chart and require the full rule set.

    The sample must have been generated with the plugin's round17 option so the
    audit executes base A01-A53 + round17 A54-A63 = A01-A63 (full 63). The rule
    IDs come from quality-rules.json#diagram_rule_index; a 53-only result,
    missing A54-A63, or any failed check is red.
    """
    from .jobs import run_subprocess_utf8
    from .flow_engine_fork import diagram_rule_contract, evaluate_full_audit

    script = engine_dir / "flowaudit.py"
    if not str(chart_rel or "").strip():
        return {"ok": False, "reason": "PROBE_SAMPLE_NOT_CONFIGURED",
                "evidence": {"engine_dir_exists": engine_dir.is_dir(), "script_exists": script.is_file(),
                             "hint": "set FLOW_EXPERT_ENGINE_CHART_REL or pass chart_rel"}}
    chart = root / chart_rel
    evidence: dict[str, Any] = {"engine_dir_exists": engine_dir.is_dir(), "script_exists": script.is_file(),
                                "chart_exists": chart.is_dir(), "engine_dir": str(engine_dir)}
    version_file = engine_dir / "VERSION"
    if version_file.is_file():
        evidence["engine_version"] = version_file.read_text(encoding="utf-8").strip()[:40]
    if not script.is_file():
        return {"ok": False, "reason": "ENGINE_MISSING", "evidence": evidence}
    if not chart.is_dir():
        return {"ok": False, "reason": "PROBE_SAMPLE_MISSING", "evidence": evidence}
    try:
        contract = diagram_rule_contract()
    except Exception as exc:  # noqa: BLE001
        evidence["rule_index_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        return {"ok": False, "reason": "DIAGRAM_RULE_INDEX_INVALID", "evidence": evidence}
    evidence["expected_rule_count"] = contract["full_count"]
    evidence["rule_contract_version"] = contract["version"]
    routes_path = chart / "routes_all.json"
    evidence["routes_all_exists"] = routes_path.is_file()
    if not routes_path.is_file():
        return {"ok": False, "reason": "PROBE_SAMPLE_MISSING", "evidence": evidence}
    try:
        routes_doc = json.loads(routes_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        evidence["routes_all_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        return {"ok": False, "reason": "PROBE_SAMPLE_INVALID", "evidence": evidence}
    round17_enabled = bool((routes_doc.get("options") or {}).get("round17")) if isinstance(routes_doc, dict) else False
    evidence["round17_enabled"] = round17_enabled
    if not round17_enabled:
        evidence["hint"] = ("probe sample chart was not generated with the complete rule set "
                            "(routes_all.json options.round17 missing/false); regenerate it with round17 enabled")
        return {"ok": False, "reason": "ENGINE_PROBE_INCOMPLETE_RULES", "evidence": evidence}
    with tempfile.TemporaryDirectory(prefix="flow_expert_engine_probe_") as td:
        tmp_chart = Path(td)
        # flowaudit reads sidecar JSON (e.g. labels.json) next to routes_all.json;
        # copy non-image inputs so the sample directory itself is never mutated.
        for src in chart.iterdir():
            if src.is_file() and src.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp"):
                shutil.copyfile(src, tmp_chart / src.name)
        res = run_subprocess_utf8([sys.executable, str(script), str(tmp_chart)], timeout=timeout)
        tail = (res.get("stdout") or "").strip().splitlines()[-1:] or [""]
        err_tail = (res.get("stderr") or "").strip().splitlines()[-1:] or [""]
        payload = None
        if (tmp_chart / "audit.json").is_file():
            try:
                payload = json.loads((tmp_chart / "audit.json").read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                payload = None
        full = evaluate_full_audit(payload, exit_code=res.get("returncode"), flowgen_exit=0,
                                   skipped=payload is None)
        evidence.update({
            "returncode": res.get("returncode"), "timed_out": res.get("timed_out"),
            "stdout_tail": tail[0][:80], "duration_ms": res.get("duration_ms"),
            "stderr_tail": err_tail[0][:160],
            "audit_pass": full.get("pass"), "audit_fail": full.get("fail"),
            "observed_rule_count": full.get("observed_rule_count"),
            "round17_complete": bool(full.get("round17_complete")),
            "missing_rules": list(full.get("missing_rules") or []),
            "unexpected_rules": list(full.get("unexpected_rules") or []),
            "duplicate_rules": list(full.get("duplicate_rules") or []),
            "full_audit_failures": list(full.get("failures") or []),
        })
        ok = bool(res.get("ok")) and bool(full.get("ok"))
        if ok:
            reason = "OK"
        elif full.get("missing_rules") or full.get("pass") != contract["full_count"] \
                or not full.get("round17_complete"):
            reason = "ENGINE_PROBE_INCOMPLETE_RULES"
        else:
            reason = "ENGINE_PROBE_FAILED"
        return {"ok": ok, "reason": reason, "evidence": evidence}


def run_readiness(root: str | Path, *, config_path: str | Path | None = None,
                  standard_manifest: str | Path | None = None,
                  template_pins: Mapping[str, str] | None = None,
                  template_hide: list[str] | None = None,
                  standard_digest_expected: str | None = None,
                  engine_dir_override: str | Path | None = None,
                  engine_probe: Callable[[], Mapping[str, Any]] | None = None,
                  audit_path: str | Path | None = None) -> dict[str, Any]:
    from .standards import StandardSuite

    root = Path(root).resolve()
    cfg_path: Path | None = None
    cfg_raw = str(config_path) if config_path is not None else os.environ.get("FLOW_EXPERT_PREFLIGHT_CONFIG", "").strip()
    if cfg_raw:
        cfg_path = Path(cfg_raw)
        if not cfg_path.is_absolute():
            cfg_path = root / cfg_path
    manifest_path = Path(standard_manifest) if standard_manifest is not None else _default_manifest_path(root)
    if not manifest_path.is_absolute():
        manifest_path = root / manifest_path
    pins = dict(template_pins) if template_pins is not None else default_template_pins(root)
    hide = {str(x) for x in (template_hide or [])}
    checks: list[dict[str, Any]] = []
    suite = None
    suite_err = None
    try:
        suite = StandardSuite.from_manifest(manifest_path)
        rep = suite.verify()
        assets = list(suite.assets())
        suite_ok = bool(rep.ok)
        issues = list(rep.issues)
        digest = suite.digest()
        manifest_sha = sha256_bytes(manifest_path.read_bytes())
    except Exception as exc:  # noqa: BLE001
        assets, suite_ok, issues, digest, manifest_sha = [], False, [{"issue": "LOAD_ERROR", "detail": str(exc)[:160]}], None, None
        suite_err = f"{type(exc).__name__}: {str(exc)[:160]}"

    # 1) template_hash
    templates = [a for a in assets if a.kind == "template"]
    tpl_ev: list[dict[str, Any]] = []
    tpl_ok = bool(templates) and suite_ok
    tpl_reason = "TEMPLATE_MISSING" if not templates else "TEMPLATE_SUITE_INVALID"
    tpl_hint = "核对只读模板原件存在且未改动；从只读基线恢复模板，或经独立评审后更新基线哈希（不得静默放宽）。"
    for a in templates:
        expected = pins.get(a.name)
        actual = a.sha256
        hidden = a.name in hide
        exists = bool(a.exists) and not hidden
        match = bool(expected and actual and expected == actual) and not hidden
        if not exists:
            tpl_ok = False
            tpl_reason = "TEMPLATE_MISSING"
        elif not expected:
            tpl_ok = False
            tpl_reason = "TEMPLATE_PIN_MISSING"
            tpl_hint = "缺少模板基线哈希登记；请提供只读模板哈希清单（template_pins）后再判定就绪，不允许无基线直接放行。"
        elif not match:
            tpl_ok = False
            tpl_reason = "TEMPLATE_HASH_MISMATCH"
        tpl_ev.append({"name": a.name, "version": a.version, "exists": exists,
                       "sha256": (actual or "")[:16], "expected_sha256": (expected or "")[:16], "match": match})
    checks.append(_item("template_hash", tpl_ok, tpl_reason, tpl_hint, {
        "templates": tpl_ev, "suite_verify_ok": suite_ok, "manifest": str(manifest_path.name),
        "baseline_manifest": os.environ.get("FLOW_EXPERT_PREFLIGHT_BASELINE", DEFAULT_BASELINE_MANIFEST).strip(), "error": suite_err,
    }))

    # 2) standard_version
    expected_digest = standard_digest_expected if standard_digest_expected is not None else default_standard_digest(root)
    std_ok = bool(suite_ok and digest and expected_digest and digest == expected_digest)
    if suite_err or not assets:
        std_reason, std_hint = "STANDARD_LOAD_FAILED", "检查规范清单路径/内容是否完整，修复后重试。"
    elif not suite_ok:
        std_reason, std_hint = "STANDARD_VERIFY_FAILED", "规范资产校验未通过；核对规范文件与清单登记，不得忽略问题继续放行。"
    elif not expected_digest:
        std_reason, std_hint = "STANDARD_BASELINE_MISSING", "缺少规范版本基线 digest；先建立规范基线登记再判定就绪。"
    elif digest != expected_digest:
        std_reason, std_hint = "STANDARD_VERSION_DRIFT", "规范版本与基线不一致；确认是否已按发布流程升级并同步更新基线，否则回滚规范资产。"
    else:
        std_reason, std_hint = "OK", ""
    checks.append(_item("standard_version", std_ok, std_reason, std_hint, {
        "suite": getattr(suite, "name", None), "digest": digest,
        "expected_digest": expected_digest, "manifest_sha256": (manifest_sha or "")[:16],
        "verify_ok": suite_ok, "issues": issues[:5],
    }))

    # 3) engine_executable
    engine_asset = next((a for a in assets if a.kind == "engine"), None)
    engine_dir = Path(engine_dir_override) if engine_dir_override is not None else (
        Path(engine_asset.path) if engine_asset is not None else root / "vendor/pelint-flow")
    if engine_probe is not None:
        probe_res = dict(engine_probe())
        probe_ok = bool(probe_res.get("ok"))
        eng_ev = dict(probe_res.get("evidence") or {})
        eng_ev["probe"] = "injected"
        eng_reason = probe_res.get("reason") or ("OK" if probe_ok else "ENGINE_PROBE_FAILED")
    else:
        probe_res = probe_engine_cli(root, engine_dir)
        probe_ok = bool(probe_res.get("ok"))
        eng_ev = dict(probe_res.get("evidence") or {})
        eng_reason = str(probe_res.get("reason") or "OK")
    checks.append(_item("engine_executable", probe_ok, eng_reason,
                        "确认引擎目录与入口 flowaudit.py 存在、可执行，样例为 round17 完整规则集且审图 PASS 63 / FAIL 0（规则 A01-A63 全覆盖）；检查 Python/Pillow 依赖是否缺失。",
                        eng_ev))

    # 4) folder_binding + 5) user_permission from config
    cfg: dict[str, Any] | None = None
    cfg_err = None
    try:
        if cfg_path is None:
            cfg_err = "CONFIG_REQUIRED"
        elif cfg_path.is_file():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        else:
            cfg_err = "CONFIG_NOT_FOUND"
    except Exception as exc:  # noqa: BLE001
        cfg_err = f"CONFIG_INVALID: {type(exc).__name__}"
    folder = (cfg or {}).get("folder") or {}
    parts = {p: (cfg or {}).get(p) or {} for p in ("doc", "support", "scene")}
    folder_token = str(folder.get("token") or "")
    parent_ok = all(str(parts[p].get("parent_token") or "") == folder_token and
                    str(parts[p].get("folder_token") or "") == folder_token for p in ("doc", "support", "scene"))
    listed = bool((folder.get("verification") or {}).get("listed_in_parent"))
    guard = (cfg or {}).get("write_target_guard") or {}
    chain = folder.get("folder_chain") or {}
    existing_parent = (chain.get("existing_parent_folder") or {}).get("token")
    bound = bool(folder.get("bound")) and bool(folder_token) and (folder.get("fallback") is False)
    folder_ok = bool(cfg is not None and bound and parent_ok and listed and guard.get("folder_bound") is True and not guard.get("fallback") and existing_parent)
    if cfg is None:
        f_reason, f_hint = cfg_err or "CONFIG_NOT_FOUND", "提供有效的测试床 config.json（含 folder/doc/support/scene 与 parent_token）后重试。"
    elif not bound:
        f_reason = "FOLDER_FALLBACK_USED" if folder.get("fallback") else "FOLDER_NOT_BOUND"
        f_hint = "将新副本绑定到已有文件夹 token（folder.bound=true、fallback=false）；创建失败不得回退根目录，请修正 folder_token 后重试。"
    elif not parent_ok:
        f_reason, f_hint = "FOLDER_PARENT_MISMATCH", "核对 doc/support/scene 的 parent_token/folder_token 与 folder.token 一致；重新在目标文件夹内创建副本。"
    elif not listed or not existing_parent:
        f_reason, f_hint = "FOLDER_READBACK_MISSING", "回读父文件夹列表确认副本已落入绑定的已有文件夹，并记录 listed_in_parent=true。"
    else:
        f_reason, f_hint = "OK", ""
    checks.append(_item("folder_binding", folder_ok, f_reason, f_hint, {
        "config": cfg_path.name if cfg_path is not None else "", "bound": bool(folder.get("bound")), "fallback": folder.get("fallback"),
        "folder_token_masked": mask_token(folder_token), "parent_tokens_match": parent_ok,
        "listed_in_parent": listed, "existing_parent_masked": mask_token(existing_parent) if existing_parent else "",
        "write_target_guard_folder_bound": guard.get("folder_bound"),
    }))

    perms_ok = True
    perm_ev: list[dict[str, Any]] = []
    perm_reason, perm_hint = "OK", ""
    if cfg is None:
        perms_ok, perm_reason, perm_hint = False, cfg_err or "CONFIG_NOT_FOUND", "提供有效 config.json 以核对权限回读。"
    else:
        grants = cfg.get("grants") or cfg.get("permissions") or {}
        for p in ("doc", "support", "scene"):
            g = grants.get(p) or (cfg.get("permissions") or {}).get(p) or {}
            rb = g.get("readback") or {}
            members = rb.get("members") or g.get("members") or []
            full = [m for m in members if isinstance(m, Mapping)
                    and m.get("perm") in ("full_access", "owner", "edit") and m.get("member_type") in ("openid", "appid", "userid")]
            part_ok = (g.get("grant_code") in (0, None) and bool(rb.get("ok", g.get("grant_code") == 0))
                       and bool(g.get("owner_full_access_confirmed", rb.get("owner_full_access_confirmed"))) and bool(full))
            perms_ok = perms_ok and part_ok
            perm_ev.append({"part": p, "grant_code": g.get("grant_code"),
                            "owner_full_access_confirmed": bool(g.get("owner_full_access_confirmed", rb.get("owner_full_access_confirmed"))),
                            "full_access_members": len(full), "ok": part_ok})
        status = cfg.get("status") or {}
        if status.get("all_owner_grants_confirmed") is False:
            perms_ok = False
        perm_ev.append({"all_owner_grants_confirmed": status.get("all_owner_grants_confirmed")})
        if not perms_ok:
            perm_reason = "USER_PERMISSION_MISSING"
            perm_hint = "当前用户/应用缺少副本编辑权限；按平台标准授权路径处理：" + "；".join(authorization_steps("doc")[:2]) + "，授权后重新回读权限再重试。"
    checks.append(_item("user_permission", perms_ok, perm_reason, perm_hint, {
        "config": cfg_path.name if cfg_path is not None else "", "parts": perm_ev,
        "auth_steps": authorization_steps("doc") if not perms_ok else [],
    }))

    failing = [c["id"] for c in checks if not c["ok"]]
    result = {
        "ok": not failing, "schema": READINESS_SCHEMA, "status": "ready" if not failing else "not_ready",
        "generated_at": now_iso(), "root": str(root), "config_path": (
            str(cfg_path.relative_to(root)) if cfg_path.is_relative_to(root) else str(cfg_path)
        ) if cfg_path is not None else "",
        "checks": checks, "failing": failing, "passed": len(checks) - len(failing),
        "total": len(checks), "check_ids": list(CHECK_IDS),
        "check_titles": dict(CHECK_TITLES),
    }
    if audit_path is not None:
        audit = AuditLog(audit_path)
        for c in checks:
            audit.append({"stage": "readiness", "step": c["id"], "reason": c["reason"] if not c["ok"] else "OK",
                          "hint": c["hint"] or "就绪自检通过", "result": "ok" if c["ok"] else "failed",
                          "data": {"title": c["title"], "status": c["status"]}})
        audit.append({"stage": "readiness", "step": "summary", "reason": "OK" if not failing else "NOT_READY",
                      "hint": f"全部 {len(checks)} 类就绪项通过" if not failing else f"未就绪项：{', '.join(failing)}",
                      "result": "ok" if not failing else "failed", "data": {"failing": failing, "total": len(checks)}})
        result["audit_path"] = str(audit_path)
        result["audit_verify"] = audit.verify()
    return result
