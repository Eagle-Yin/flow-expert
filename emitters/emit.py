#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发射器：把一份内核按**标准形状**发射成各平台可安装的产物。

设计依据（见 docs/05-research.md）：
    Agent Plugins 1.0.0 —— 开放标准，根清单 plugin.json + 固定位置 skills/ 与 mcp.json。
    官方 JSON Schema 已离线内置于 emitters/schemas/（规范禁止加载期取 schema）。

四种发射物：
    agent_plugins   plugin.json + skills/<name>/ + mcp.json   （豆包工作 / VS Code / Copilot / Cursor / ChatGPT / Codex / Kiro）
    skill_zip       zip，SKILL.md 位于 zip 根                  （WorkBuddy / 豆包纯技能 / 学习平台）
    connector       mcp.json 片段 + env 说明                   （OpenCode / DSH / Hermes 自托管）
    source          源码目录（= 仓库本身，不发射）

用法：
    python emitters/emit.py --kind agent_plugins --out dist/agent-plugins
    python emitters/emit.py --kind skill_zip     --out dist/skill
    python emitters/emit.py --kind connector     --out dist/connector
    python emitters/emit.py --kind all           --out dist/
    python emitters/emit.py --kind agent_plugins --out X --platform doubao
输出：一行 JSON（产物路径、文件清单、sha256）；退出码 0 成功，1 失败。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
SCHEMAS = Path(__file__).resolve().parent / "schemas"

PLUGIN_SCHEMA_ID = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA_ID = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"

# 插件元信息（唯一事实源）
PLUGIN_NAME = "process-expert"
PLUGIN_DESC = ("企业流程文件专家：诊断、编写、审视流程；出稿、校验、出图、交付。"
               "覆盖流程场景清单、角色职责、L5 活动说明、绩效指标、KPI 与泳道图。")
PLUGIN_KEYWORDS = ["process", "flow", "bpm", "sop", "workflow", "kpi", "swimlane"]


def _version() -> str:
    """产品版本：取包 CHANGELOG 顶条目里的版本号，取不到就用引擎版本。"""
    for p in (ROOT / "CHANGELOG.md", ROOT / "common" / "engine" / "pelint-flow" / "VERSION"):
        try:
            t = p.read_text(encoding="utf-8")
        except Exception:
            continue
        import re
        m = re.search(r"^##\s*([0-9]+\.[0-9]+\.[0-9]+)", t, re.M)
        if m:
            return m.group(1)
        m = re.search(r"^\s*([0-9]+\.[0-9]+\.[0-9]+)\s*$", t, re.M)
        if m:
            return m.group(1)
    return "0.0.0"


def _engine_version() -> str:
    try:
        return (ROOT / "common" / "engine" / "pelint-flow" / "VERSION").read_text(
            encoding="utf-8").strip()
    except Exception:
        return ""


def _skill_src() -> Path:
    return ROOT / "common" / "skill" / "process-expert"


def _python() -> str:
    """连接器要用的解释器 token。规范禁止在 command 里用占位符，故写单 token。"""
    return sys.executable or "python"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, (dict, list)):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8", newline="")
    else:
        path.write_text(data, encoding="utf-8", newline="")


# ---------------------------------------------------------------- 发射物 A
def emit_agent_plugins(out: Path, platform: str = "") -> dict:
    """Agent Plugins 1.0.0 包：plugin.json + skills/<name>/ + mcp.json。"""
    d = out / PLUGIN_NAME
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)

    ver = _version()
    manifest = {
        "$schema": PLUGIN_SCHEMA_ID,
        "name": PLUGIN_NAME,
        "version": ver,
        "description": PLUGIN_DESC,
        "license": "MIT",
        "keywords": PLUGIN_KEYWORDS,
    }
    # 平台私有内容只能进 extensions（反向域名命名空间）
    if platform:
        ns = "com." + platform
        manifest["extensions"] = {
            ns: {"mcpServers": {"flow-expert": {
                "displayName": {"zh": "流程专家"},
                "displayDescription": {"zh": "流程文件的诊断、编写、校验、出图与交付。"},
            }}}
        }
    _write(d / "plugin.json", manifest)

    # skills/<name>/ —— 严格按 Agent Skills：目录名 == frontmatter name
    sk_dst = d / "skills" / PLUGIN_NAME
    shutil.copytree(_skill_src(), sk_dst)

    # mcp.json —— 封闭联合：stdio 只准 type/command/args/env/cwd
    mcp = {
        "$schema": MCP_SCHEMA_ID,
        "mcpServers": {
            "flow-expert": {
                "type": "stdio",
                "command": _python(),
                "args": ["-X", "utf8", "${PLUGIN_ROOT}/common/mcp-server/server.py"],
                "env": {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                "cwd": "${PLUGIN_ROOT}",
            }
        },
    }
    _write(d / "mcp.json", mcp)

    for extra in ("LICENSE", "CHANGELOG.md"):
        if (ROOT / extra).exists():
            shutil.copy2(ROOT / extra, d / extra)

    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
    return {"artifact": "agent_plugins", "dir": str(d), "version": ver,
            "file_count": len(files), "files": files[:60],
            "sha256": _sha256(d / "plugin.json")}


# ---------------------------------------------------------------- 发射物 B
def emit_skill_zip(out: Path) -> dict:
    """技能包 zip：解压后 **SKILL.md 直接位于根目录**（豆包/WorkBuddy 上传校验要求）。"""
    out.mkdir(parents=True, exist_ok=True)
    ver = _version()
    zp = out / ("%s-skill-%s.zip" % (PLUGIN_NAME, ver))
    if zp.exists():
        zp.unlink()
    src = _skill_src()
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(src / "SKILL.md", "SKILL.md")
        for p in sorted((src / "references").rglob("*")):
            if p.is_file():
                z.write(p, "references/" + p.relative_to(src / "references").as_posix())
    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
    root_skill = "SKILL.md" in names
    return {"artifact": "skill_zip", "zip": str(zp), "version": ver,
            "entry_count": len(names), "skill_at_root": root_skill,
            "sha256": _sha256(zp)}


# ---------------------------------------------------------------- 发射物 C
def emit_connector(out: Path) -> dict:
    """自托管宿主的连接器片段（stdio），供 OpenCode / DSH / Hermes 等登记。"""
    out.mkdir(parents=True, exist_ok=True)
    cfg = {
        "mcpServers": {
            "flow-expert": {
                "type": "stdio",
                "command": _python(),
                "args": [str((ROOT / "common" / "mcp-server" / "server.py").resolve())],
                "env": {
                    "PLUGIN_ROOT": str(ROOT.resolve()),
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "MCP_TRANSPORT": "stdio",
                },
            }
        }
    }
    p = out / "connector.json"
    _write(p, cfg)
    readme = (
        "# 连接器配置（自托管宿主）\n\n"
        "把 connector.json 里的 `mcpServers` 条目并入宿主的 MCP 配置。\n\n"
        "## 必读：装配失败的首要原因\n\n"
        "**配置行被写成注释就等于没配。** 很多宿主配置是 YAML/JSON，补齐缩进时很容易\n"
        "把整段变成注释，于是进程从不启动、工具永远不可见，而表面上“看起来配过了”。\n\n"
        "## 装配完成判据（不是“进程起来了”）\n\n"
        "1. 走一次真实握手，`tools/list` 能列出工具；\n"
        "2. `capabilities` 的 `tool_count` 与工具面快照一致；\n"
        "3. `capabilities.paths.data_root` 指向预期的数据目录；\n"
        "4. 把数据根指到空目录时，工具面不变、库文件数归零。\n\n"
        "用 `python adapters/assembly/verify.py --platform <名字>` 一次跑完以上四项。\n"
    )
    _write(out / "README.md", readme)
    return {"artifact": "connector", "json": str(p), "readme": str(out / "README.md")}


# ---------------------------------------------------------------- 入口
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", required=True,
                    choices=["agent_plugins", "skill_zip", "connector", "all"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--platform", default="", help="平台扩展命名空间后缀（如 doubao）")
    a = ap.parse_args()

    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    results = []
    try:
        if a.kind in ("agent_plugins", "all"):
            results.append(emit_agent_plugins(out / "agent-plugins", a.platform))
        if a.kind in ("skill_zip", "all"):
            results.append(emit_skill_zip(out / "skill"))
        if a.kind in ("connector", "all"):
            results.append(emit_connector(out / "connector"))
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    print(json.dumps({"ok": True, "version": _version(), "engine": _engine_version(),
                      "artifacts": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
