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

# 数据根：默认在用户工作区下，可用 PLUGIN_DATA 覆盖
DATA_ROOT = Path(os.environ.get("PLUGIN_DATA")
                  or (Path.home() / ".dsh" / "im" / "process-expert-run"))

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
                # command 只写裸解释器名 "python"，不写本机绝对路径。
                # 这个包是**发出去的跨平台包**，装到别人机器上时
                # C:\\Users\\<某人>\\...\\python.exe 根本不存在。
                # 同一个文件里 args/cwd 已经用了 ${PLUGIN_ROOT} 变量，
                # command 却写死绝对路径——自己跟自己不一致。
                # 需要绝对路径的是 connector.json（本机部署配置），不是这里。
                "command": "python",
                "args": ["-X", "utf8", "${PLUGIN_ROOT}/common/mcp-server/server.py"],
                # **必须给 PLUGIN_DATA**。实测：不给它时 server 把 data_root 退化成
            # ROOT（代码根，向后兼容的默认），于是产物写进代码目录，违反
            # 开发/部署分离。agent-plugins 的 ${PLUGIN_ROOT} 只是安装根，
            # 不是数据根，两者不能混。
            "env": {
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PLUGIN_DATA": "${PLUGIN_DATA}",
            },
                "cwd": "${PLUGIN_ROOT}",
            }
        },
    }
    _write(d / "mcp.json", mcp)

    # 这个包**不含 MCP 服务本体**（common/ 不在包里），只带插件身份
    # （plugin.json）+ 技能 + 连接器配置。宿主按 mcp.json 拉起服务时，
    # ${PLUGIN_ROOT} 指的是**完整仓库的安装根**，不是本包解压目录。
    # 实测过：把包单独解到临时目录、按 mcp.json 启动 → 找不到 server.py。
    # 这条必须写在包里，否则用户会以为解压即可用。
    _write(d / "README.md", """# 流程专家 · Agent Plugins 包

本包含三样东西：

| 文件 | 作用 |
|---|---|
| `plugin.json` | 插件身份（名称 / 版本 / 描述） |
| `skills/process-expert/` | 技能（方法论，含 13 篇参考） |
| `mcp.json` | 连接器配置（stdio） |

## 必读：`${PLUGIN_ROOT}` 指什么

**指完整仓库的安装根目录，不是本包的解压目录。**

本包**不包含 MCP 服务本体**（`common/mcp-server/`、`common/app/`、`common/engine/`
都在完整仓库里）。所以：

1. 先拿到完整仓库（`git clone` 或发布包），装到某个目录，记为 `<安装根>`；
2. 再让宿主用本包的 `mcp.json`，并把 `${PLUGIN_ROOT}` 解析为 `<安装根>`；
3. 装完必须验证：让 agent 调 `capabilities`，核对
   `tool_count=17`、`surface_sha256` 与 `common/mcp-server/tools.json` 一致、
   `paths.data_root` 指向预期数据目录。

**只解压本包是跑不起来的** —— 这是包的设计，不是缺陷。需要「解压即用」的
单目录配置请用 `dist/v3/connector/connector.json`（本机部署用，含绝对路径）。

## 必读：`${PLUGIN_DATA}` 指什么

**指数据根（宿主管理的持久可写目录），不是安装根。** `mcp.json` 的 `env` 里给了它。

不给这个变量时，服务会把数据根**退化成安装根**，于是产物写进代码目录 ——
开发与部署混在一起，升级插件时数据可能被覆盖。实测过：只靠 `cwd` 不够，
`paths.data_root` 会等于 `paths.root`。

装完必须核对 `capabilities` 返回的 **`paths.data_root ≠ paths.root`**，
且 `paths.data_root` 指向宿主给的可写目录。
""")

    for extra in ("LICENSE", "CHANGELOG.md"):
        if (ROOT / extra).exists():
            shutil.copy2(ROOT / extra, d / extra)

    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
    return {"artifact": "agent_plugins", "dir": str(d), "version": ver,
            "file_count": len(files), "files": files[:60],
            "sha256": _sha256(d / "plugin.json")}


# ---------------------------------------------------------------- 发射物 B
def emit_skill_zip(out: Path) -> dict:
    """技能包 zip：所有条目必须落在 **process-expert/** 下。

    为什么是这个结构（此前写错过）：宿主上传校验要求 zip 根目录是 `process-expert/`，
    权威判据在 packaging/build_skill_zip.py 的 check()：
        bad = [n for n in names if not n.startswith("process-expert/")]
        if "process-expert/SKILL.md" not in names: FAIL
        if bad: FAIL
    历史缺陷：这里曾把 SKILL.md 放在 zip 根，产出 `*-skill-<ver>.zip`，
    与 build_skill_zip.py 产出的 `process-expert-<ver>.zip`（SKILL.md 在
    process-expert/ 下）**两套包名、两种结构**并存，用户不知道该传哪个。
    现在统一：包名与结构都以 build_skill_zip.py 为准。
    """
    out.mkdir(parents=True, exist_ok=True)
    ver = _version()
    zp = out / ("%s-%s.zip" % (PLUGIN_NAME, ver))
    if zp.exists():
        zp.unlink()
    src = _skill_src()
    with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(src.rglob("*")):
            if not f.is_file():
                continue
            arc = "%s/%s" % (PLUGIN_NAME, f.relative_to(src).as_posix())
            z.write(f, arc)
    with zipfile.ZipFile(zp) as z:
        names = z.namelist()
    root_skill = ("%s/SKILL.md" % PLUGIN_NAME) in names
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
                    # PLUGIN_DATA = 数据根。缺了它，服务会退化成把数据写回代码根，
                    # 违反开发/部署分离。实际部署（DSH 的 cordis.patch.yml）里
                    # 这一项是必须的，发射物却漏了——照着 connector.json 配出来
                    # 的服务会和实跑的不一致。
                    "PLUGIN_DATA": str(DATA_ROOT.resolve()),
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
