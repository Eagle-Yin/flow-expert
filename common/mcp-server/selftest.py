#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""连接器自检：静态 → 清单 → 真实握手 → 反向对照，四段都能独立判红。

判据（任一段红即整体红）：
  1. 静态：server/common/mcp-server/adapters/app 脚本可编译，engine 关键文件在位；
  2. 清单：common/mcp-server/tools.json 与运行时注册表逐项一致（工具数/名单/schema 指纹）；
  3. 握手：按真实客户端方式拉起 stdio，走 initialize→tools/list→tools/call，
     用库根、库文件数、server.py sha256、工具面 sha256 做不可伪造取证；
  4. 对照：把 PROCESS_ROOT 指到空目录，工具面必须不变、库文件数必须归零。

用法：python common/mcp-server/selftest.py   （stdout 只输出一行 JSON，退出码 0=绿）
"""
from __future__ import annotations

import json
import os
import py_compile
import sys
from pathlib import Path

ROOT = Path(os.environ.get("PROCESS_ROOT") or Path(__file__).resolve().parents[2])
PLUGIN = ROOT / "common" / "mcp-server"
APP = ROOT / "common" / "app"
ENGINE = ROOT / "common" / "engine" / "pelint-flow"
MANIFEST = PLUGIN / "tools.json"


def _compile(problems: list[str], paths) -> None:
    cache = Path(os.environ.get("TEMP", "."))
    for p in paths:
        try:
            py_compile.compile(
                str(p), doraise=True,
                cfile=str(cache / ("%s.%s.pyc" % (p.stem, abs(hash(str(p)))))))
        except Exception as e:
            problems.append("编译失败 %s: %s" % (p, e))


def _manifest_problems() -> tuple[dict, list[str]]:
    problems: list[str] = []
    if not MANIFEST.exists():
        return {}, ["缺少 common/mcp-server/tools.json（跑 packaging/gen_tools_manifest.py --write）"]
    try:
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception as e:
        return {}, ["tools.json 无法解析: %s" % e]

    try:
        os.environ.setdefault("PROCESS_ROOT", str(ROOT))
        if str(PLUGIN) not in sys.path:
            sys.path.insert(0, str(PLUGIN))
        import server  # noqa: E402  （导入即注册工具）

        live = server.tool_surface()
    except Exception as e:
        return data, ["无法读取运行时注册表: %s: %s" % (type(e).__name__, e)]

    if data.get("tool_count") != live.get("tool_count"):
        problems.append("tool_count 漂移: 清单=%s 运行时=%s" % (
            data.get("tool_count"), live.get("tool_count")))
    if data.get("surface_sha256") != live.get("surface_sha256"):
        problems.append("surface_sha256 漂移: 清单=%s 运行时=%s" % (
            str(data.get("surface_sha256"))[:16],
            str(live.get("surface_sha256"))[:16]))
    old = [t.get("name") for t in data.get("tools") or []]
    new = [t.get("name") for t in live.get("tools") or []]
    if old != new:
        problems.append("工具名单漂移: 缺 %s 多 %s" % (
            sorted(set(new) - set(old)), sorted(set(old) - set(new))))
    if len(set(new)) != len(new):
        problems.append("工具名重复: %s" % new)
    return data, problems


def main() -> int:
    problems: list[str] = []

    server = PLUGIN / "server.py"
    if not server.exists():
        print(json.dumps({"ok": False, "problems": ["缺少 common/mcp-server/server.py"]},
                         ensure_ascii=False))
        return 1

    _compile(problems, [server, *PLUGIN.glob("*.py"),
                        *ROOT.joinpath("adapters").joinpath("delivery").glob("*.py"),
                        *APP.glob("scripts/*.py")])

    manifest, m_problems = _manifest_problems()
    problems.extend(m_problems)
    tools = [t.get("name") for t in manifest.get("tools") or []]

    try:
        ver = (ENGINE / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        ver = ""
    if not ver:
        problems.append("读不到 common/engine/pelint-flow/VERSION")
    elif manifest.get("engine_version") and manifest["engine_version"] != ver:
        problems.append("清单 engine_version=%r != VERSION=%r" % (
            manifest.get("engine_version"), ver))
    fb = ENGINE / "fa_checks_b.py"
    if not fb.exists() or "A45" not in fb.read_text(encoding="utf-8", errors="replace"):
        problems.append("fa_checks_b.py 缺 A45")

    for rel in ("scripts/render_docx.py", "scripts/validate_structure.py",
                "scripts/support_links.py", "assets/流程文件模版.xlsx",
                "docs/errata.md"):
        if not (APP / rel).exists():
            problems.append("app 关键文件缺失: " + rel)

    # ---- 真实 stdio 握手 + 反向对照 -----------------------------------------
    probe_result: dict = {}
    control: dict = {}
    if not problems:
        try:
            if str(PLUGIN) not in sys.path:
                sys.path.insert(0, str(PLUGIN))
            import probe  # noqa: E402

            cmd = sys.executable
            args = ["-X", "utf8", str(server)]
            expected = {
                "tool_count": manifest.get("tool_count"),
                "tools": tools,
                "surface_sha256": manifest.get("surface_sha256"),
                "engine_version": manifest.get("engine_version"),
                "root": str(ROOT),
            }
            probe_result = probe.run_probe(
                cmd, args, {"PROCESS_ROOT": str(ROOT)},
                cwd=str(ROOT), mutate=True, expected=expected)
            if not probe_result.get("ok"):
                problems.extend("握手: " + p for p in probe_result.get("problems") or [])

            control = probe.probe_data_root(
                cmd, args, {"PROCESS_ROOT": str(ROOT)},
                cwd=str(ROOT), expected_tools=tools)
            if not control.get("ok"):
                problems.append("反向对照失败: %s" % (control.get("detail") or control))
        except Exception as e:
            problems.append("探针执行失败 %s: %s" % (type(e).__name__, e))

    out = {
        "ok": not problems,
        "tools": tools,
        "tool_count": len(tools),
        "engine_version": ver,
        "root": str(ROOT),
        "surface_sha256": manifest.get("surface_sha256", ""),
        "probe_checks": len(probe_result.get("checks") or []),
        "control_file_count": control.get("library_file_count"),
        "problems": problems,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
