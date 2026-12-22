#!/usr/bin/env python3
"""Mandatory channel-routing guard for Flow Expert installations.

Real deployments may already have old MVP agent instructions, retired skills,
stale Hermes MCP entries or legacy DSH profile references.  The installer runs
this guard so the real user channel cannot silently keep using an old route.
Backups are archived outside active instruction directories.
"""
from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

FORMAL_TOOLS = (
    "flow_expert_author_or_update", "flow_expert_sync_collaboration",
    "flow_expert_review", "flow_expert_finalize", "flow_expert_feedback",
)
MANAGED_START = "<!-- flow-expert-managed-routing:start -->"
MANAGED_END = "<!-- flow-expert-managed-routing:end -->"
LEGACY_MARKERS = (
    "mcp-server-flow-expert", "mcp__flow-expert__deliver", "mcp__flow-expert__prepare_status",
    "common\\mcp-server\\server.py", "common/mcp-server/server.py",
    "flow-expert\\common", "flow-expert/common", "加载 `process-expert` 技能",
    "加载 process-expert 技能",
)
MANAGED_AGENTS = """# 流程专家正式入口（安装器强制引导）

本工作区涉及流程诊断/编写/审视/更新/封板时，必须调用已加载的正式流程专家工具：
`flow_expert_author_or_update`、`flow_expert_sync_collaboration`、`flow_expert_review`、`flow_expert_finalize`、`flow_expert_feedback`。

## 强制规则
- 正式工具默认只读/dry-run；实际写入必须由产品自己的入口执行并保留回执/哈希/回读证据。
- 禁止加载旧 process-expert 技能、旧 `mcp__flow-expert__*` MCP、旧 MVP 仓库路径或自写 `build_flow_doc.py` / python-docx / 绘图脚本冒充产品交付。
- 禁止直接修改任何线上流程文档/表格或流程数据根；只允许正式产品按新副本守卫生成/更新。
- 若正式产品缺少完成请求所需能力（例如没有已证明的新副本 config），必须如实报告能力缺口并登记 `flow_expert_feedback`，禁止绕过产品手工造交付。
- 用户反馈的产品问题用 `flow_expert_feedback` 自动收集/按需登记；仅写问题搜集台账/指定问题文档，不触碰流程成品。
"""
RETIRED_SKILL = """---
name: process-expert
description: 已退役的旧流程专家MVP指引；仅保留重定向。流程任务一律使用正式工具 flow_expert_author_or_update / flow_expert_sync_collaboration / flow_expert_review / flow_expert_finalize / flow_expert_feedback。禁止旧MCP deliver、旧仓路径、自写脚本或直接改线上流程文件。
---

# 旧 process-expert 指引已退役

旧仓、旧插件、旧 `mcp__flow-expert__*` 已停用。请使用正式流程专家工具；产品暂缺能力必须如实登记，不得绕开正式入口。
"""


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _home() -> Path:
    return Path.home()


def default_channel_workspaces() -> list[Path]:
    env = os.environ.get("FLOW_EXPERT_CHANNEL_WORKSPACES", "")
    out = [Path(x).expanduser() for x in env.split(os.pathsep) if x.strip()]
    dsh = Path(os.environ.get("DSH_HOME", str(_home() / ".dsh"))).expanduser()
    im = dsh / "im"
    if im.is_dir():
        out.append(im)
    return out


def _hermes_homes() -> list[Path]:
    out = []
    if os.environ.get("HERMES_HOME"):
        out.append(Path(os.environ["HERMES_HOME"]).expanduser())
    if os.name == "nt":
        out += [_home() / "AppData/Local/hermes", _home() / ".hermes"]
    else:
        out += [_home() / ".hermes", _home() / ".config/hermes"]
    return [p for p in dict.fromkeys(out) if p.is_dir()]


def _has_legacy(text: str) -> bool:
    return any(m in text for m in LEGACY_MARKERS)


def enforce_agent_workspace(ws: Path, *, dry_run: bool = False, archive_root: Path | None = None) -> dict[str, Any]:
    agents = ws / "AGENTS.md"
    res = {"kind": "agent_workspace", "path": str(agents), "changed": False, "status": "clean"}
    if not ws.is_dir():
        res["status"] = "not_found"
        return res
    if agents.exists():
        txt = agents.read_text(encoding="utf-8-sig", errors="replace")
        if _has_legacy(txt):
            res["status"] = "legacy_legacy_instruction_found"
        elif "flow_expert_author_or_update" in txt:
            res["status"] = "clean"
            return res
        else:
            res["status"] = "formal_routing_missing"
    else:
        res["status"] = "agents_missing"
    if dry_run:
        res["would_repair"] = True
        return res
    archive = (archive_root or (ws / ".flow-expert-backup")) / f"agents-{_ts()}"
    archive.mkdir(parents=True, exist_ok=True)
    if agents.exists():
        shutil.copy2(agents, archive / agents.name)
        if res["status"] == "formal_routing_missing":
            old = agents.read_text(encoding="utf-8-sig", errors="replace")
            agents.write_text(old.rstrip() + "\n\n" + MANAGED_START + "\n" + MANAGED_AGENTS + "\n" + MANAGED_END + "\n", encoding="utf-8")
        else:
            agents.write_text(MANAGED_AGENTS + f"\n> 旧指令已备份并隔离：{archive}\n", encoding="utf-8")
    else:
        agents.write_text(MANAGED_AGENTS, encoding="utf-8")
    res.update({"changed": True, "status": "repaired", "backup": str(archive) if archive.exists() else ""})
    return res


def enforce_old_skill(skill_dir: Path, *, dry_run: bool = False, archive_root: Path | None = None) -> dict[str, Any]:
    res = {"kind": "process_expert_skill", "path": str(skill_dir), "changed": False, "status": "not_present"}
    if not skill_dir.is_dir():
        return res
    skill = skill_dir / "SKILL.md"
    active = [p for p in skill_dir.iterdir() if p.name != "SKILL.md"]
    txt = skill.read_text(encoding="utf-8-sig", errors="replace") if skill.exists() else ""
    if _has_legacy(txt) or active:
        res["status"] = "legacy_skill_or_references_found"
        if dry_run:
            res["would_repair"] = True
            return res
        archive = (archive_root or (skill_dir.parent.parent / "archive" / "process-expert-retired")) / _ts()
        archive.mkdir(parents=True, exist_ok=True)
        for p in list(skill_dir.iterdir()):
            if p.name == "SKILL.md":
                if p.exists():
                    shutil.copy2(p, archive / f"SKILL.md.bak-{_ts()}")
            else:
                dst = archive / p.name
                if dst.exists():
                    dst = archive / f"{p.name}.{_ts()}"
                shutil.move(str(p), str(dst))
        skill.write_text(RETIRED_SKILL, encoding="utf-8")
        res.update({"changed": True, "status": "retired_to_redirect", "backup": str(archive)})
        return res
    if "已退役" in txt and "flow_expert_author_or_update" in txt:
        res["status"] = "clean_redirect"
    return res


def _disable_hermes_flow_expert_in_text(text: str) -> tuple[str, bool]:
    lines = text.splitlines()
    out = list(lines)
    changed = False
    for i, line in enumerate(lines):
        if line.strip() != "flow_expert:":
            continue
        indent = len(line) - len(line.lstrip())
        # ensure this is a child key of mcp_servers (or any mapping block); then
        # inspect its direct children until indent shrinks.
        j = i + 1
        block_end = j
        while j < len(lines):
            ln = lines[j]
            if ln.strip() and (len(ln) - len(ln.lstrip())) <= indent:
                break
            block_end = j + 1
            j += 1
        block = lines[i + 1:block_end]
        if not any("flow-expert" in ln or "mcp-server/server.py" in ln or "PLUGIN_ROOT" in ln for ln in block):
            continue
        for k in range(i + 1, block_end):
            s = out[k]
            st = s.strip()
            if st == "enabled: true":
                out[k] = s[:len(s) - len(st)] + "enabled: false"
                changed = True
                break
            if st == "enabled: false":
                break
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), changed


def enforce_hermes_configs(*, dry_run: bool = False, homes: list[Path] | None = None, archive_root: Path | None = None) -> list[dict[str, Any]]:
    results = []
    for home in (homes if homes is not None else _hermes_homes()):
        cfgs = list(home.glob("profiles/*/config.yaml")) + ([home / "config.yaml"] if (home / "config.yaml").is_file() else [])
        for cfg in cfgs:
            txt = cfg.read_text(encoding="utf-8", errors="replace")
            new, changed = _disable_hermes_flow_expert_in_text(txt)
            r = {"kind": "hermes_config", "path": str(cfg), "changed": False, "status": "clean"}
            if changed:
                r["status"] = "legacy_flow_expert_mcp_enabled"
                if dry_run:
                    r["would_repair"] = True
                else:
                    archive = (archive_root or (cfg.parent / ".flow-expert-backup"))
                    archive.mkdir(parents=True, exist_ok=True)
                    bak = archive / f"{cfg.name}.bak-{_ts()}"
                    shutil.copy2(cfg, bak)
                    cfg.write_text(new, encoding="utf-8")
                    r.update({"changed": True, "status": "disabled_legacy_mcp", "backup": str(bak)})
            results.append(r)
    return results


def enforce_hermes_gateway_credentials(*, dry_run: bool = False, homes: list[Path] | None = None,
                                        archive_root: Path | None = None) -> list[dict[str, Any]]:
    """DSH-only deployments must not leave a second Hermes Feishu/WeCom consumer.

    Only platform gateway credentials (FEISHU_*/LARK_*/WECOM_*) are disabled;
    unrelated Hermes secrets are preserved and the original .env is backed up.
    """
    results = []
    for home in (homes if homes is not None else _hermes_homes()):
        envp = home / ".env"
        if not envp.is_file():
            continue
        txt = envp.read_text(encoding="utf-8", errors="replace")
        lines = txt.splitlines()
        out, changed = [], False
        for ln in lines:
            if ln.lstrip().startswith(("FEISHU_", "LARK_", "WECOM_")) and not ln.lstrip().startswith("#"):
                out.append("# [Hermes gateway retired by Flow Expert installer; DSH only] " + ln)
                changed = True
            else:
                out.append(ln)
        r = {"kind": "hermes_gateway_credentials", "path": str(envp), "changed": False, "status": "clean"}
        if changed:
            r["status"] = "duplicate_hermes_platform_credentials"
            if dry_run:
                r["would_repair"] = True
            else:
                archive = (archive_root or (home / ".flow-expert-backup"))
                archive.mkdir(parents=True, exist_ok=True)
                bak = archive / f"hermes-env.bak-{_ts()}"
                shutil.copy2(envp, bak)
                envp.write_text("\n".join(out) + "\n", encoding="utf-8")
                r.update({"changed": True, "status": "retired_hermes_platform_credentials", "backup": str(bak)})
        results.append(r)
    return results


def enforce_dsh_feishu_group_permission(*, dsh_home: Path | None = None, dry_run: bool = False,
                                        archive_root: Path | None = None) -> dict[str, Any]:
    """Enable group @ replies for a pre-existing native DSH Feishu integration."""
    home = dsh_home or Path(os.environ.get("DSH_HOME", str(_home() / ".dsh"))).expanduser()
    cfgp = home / "integrations" / "dsh-feishu" / "config.json"
    r = {"kind": "dsh_feishu_integration", "path": str(cfgp), "changed": False, "status": "not_present"}
    if not cfgp.is_file():
        return r
    import json
    try:
        data = json.loads(cfgp.read_text(encoding="utf-8"))
    except Exception:
        r["status"] = "invalid_json_manual_action_required"
        return r
    changed = False
    for bot in data.get("bots") or []:
        if bot.get("groupMessagePermissionGranted") is not True:
            bot["groupMessagePermissionGranted"] = True
            changed = True
    if not changed:
        r["status"] = "clean"
        return r
    r["status"] = "group_permission_disabled"
    if dry_run:
        r["would_repair"] = True
        return r
    archive = (archive_root or (cfgp.parent / ".flow-expert-backup"))
    archive.mkdir(parents=True, exist_ok=True)
    bak = archive / f"dsh-feishu-config.bak-{_ts()}"
    shutil.copy2(cfgp, bak)
    cfgp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    r.update({"changed": True, "status": "group_permission_enabled", "backup": str(bak)})
    return r


# 模型路由/机器人模型选择改写已按用户指令（2026-12-22）删除，不得再添加判据。
# Flow Expert 安装/渠道路由不读取、不改写任何宿主模型配置；模型选择完全归宿主管理。


def profile_conflicts(dsh_home: Path | None = None) -> list[dict[str, Any]]:
    home = dsh_home or Path(os.environ.get("DSH_HOME", str(_home() / ".dsh"))).expanduser()
    out = []
    for prof in sorted((home / "profiles").glob("*")) if (home / "profiles").is_dir() else []:
        for name in ("cordis.patch.yml", "package.json", "cordis.yml"):
            p = prof / name
            if not p.is_file():
                continue
            txt = p.read_text(encoding="utf-8-sig", errors="replace")
            hits = [m for m in ("mcp-server-flow-expert", "mcp__flow-expert", "dsh-flow-mvp") if m in txt]
            if hits:
                out.append({"kind": "dsh_profile_conflict", "path": str(p), "markers": hits,
                            "status": "manual_action_required",
                            "hint": "经DSH profile写闸或profile管理器移除旧MVP/旧MCP引用后重新运行安装器；安装器禁止直接改DSH profile"})
    return out


def enforce_channel_routing(*, workspaces: list[Path] | None = None, hermes_homes: list[Path] | None = None,
                            dsh_home: Path | None = None, dry_run: bool = False,
                            retire_hermes_channel: bool = True,
                            archive_root: Path | None = None) -> dict[str, Any]:
    ws = workspaces if workspaces is not None else default_channel_workspaces()
    results: list[dict[str, Any]] = []
    for w in ws:
        results.append(enforce_agent_workspace(Path(w), dry_run=dry_run, archive_root=archive_root))
    dsh = dsh_home or Path(os.environ.get("DSH_HOME", str(_home() / ".dsh"))).expanduser()
    skill_dir = dsh / "skills" / "process-expert"
    if skill_dir.exists():
        results.append(enforce_old_skill(skill_dir, dry_run=dry_run, archive_root=archive_root))
    results.extend(enforce_hermes_configs(dry_run=dry_run, homes=hermes_homes, archive_root=archive_root))
    if retire_hermes_channel:
        results.extend(enforce_hermes_gateway_credentials(dry_run=dry_run, homes=hermes_homes, archive_root=archive_root))
    results.append(enforce_dsh_feishu_group_permission(dsh_home=dsh, dry_run=dry_run, archive_root=archive_root))
    conflicts = profile_conflicts(dsh)
    results.extend(conflicts)
    changed = sum(1 for r in results if r.get("changed"))
    manual = [r for r in results if r.get("status") == "manual_action_required"]
    would = sum(1 for r in results if r.get("would_repair"))
    return {"ok": not manual, "changed": changed, "would_repair": would,
            "manual_action_required": manual, "results": results}
