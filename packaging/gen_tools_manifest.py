# -*- coding: utf-8 -*-
"""生成/校验 common/mcp-server/tools.json（工具面快照）。

工具面的唯一事实源是 common/mcp-server/server.py 的 MCP 注册表；本脚本只把注册表导出成
可提交的快照，供自检、验收、部署验证与文档数字门禁读取，避免多处手写清单。

用法：
    python packaging/gen_tools_manifest.py --write   # 重新生成
    python packaging/gen_tools_manifest.py --check   # 漂移则 exit 1
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PKG = Path(os.environ.get("FLOW_EXPERT_HOME") or Path(__file__).resolve().parents[1])
MANIFEST = PKG / "common" / "mcp-server" / "tools.json"
ENGINE_VERSION = PKG / "common" / "engine" / "pelint-flow" / "VERSION"


def surface() -> dict:
    os.environ.setdefault("PROCESS_ROOT", str(PKG))
    sys.path.insert(0, str(PKG))
    sys.path.insert(0, str(PKG / "common" / "mcp-server"))
    import server  # noqa: E402  （导入即注册工具）

    data = server.tool_surface()
    try:
        data["engine_version"] = ENGINE_VERSION.read_text(encoding="utf-8").strip()
    except Exception:
        data["engine_version"] = ""
    data["_note"] = "由 packaging/gen_tools_manifest.py 从 common/mcp-server/server.py 生成，不手改"
    return data


def write() -> int:
    data = surface()
    MANIFEST.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("MANIFEST WRITTEN: %s（tool_count=%d surface=%s）" % (
        MANIFEST, data["tool_count"], data["surface_sha256"][:16]))
    return 0


def check() -> int:
    if not MANIFEST.exists():
        print("SURFACE FAIL: 缺少 %s，先跑 --write" % MANIFEST)
        return 1
    try:
        old = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except Exception as e:
        print("SURFACE FAIL: %s 无法解析: %s" % (MANIFEST, e))
        return 1
    new = surface()
    problems = []
    for key in ("name", "tool_count", "surface_sha256", "engine_version"):
        if old.get(key) != new.get(key):
            problems.append("%s: %r != %r" % (key, old.get(key), new.get(key)))
    old_names = [t.get("name") for t in old.get("tools") or []]
    new_names = [t.get("name") for t in new.get("tools") or []]
    if old_names != new_names:
        problems.append("工具名单漂移: 缺 %s 多 %s" % (
            sorted(set(new_names) - set(old_names)), sorted(set(old_names) - set(new_names))))
    if problems:
        for p in problems:
            print("DRIFT:", p)
        print("SURFACE FAIL: %d 项漂移（跑 gen_tools_manifest.py --write）" % len(problems))
        return 1
    print("SURFACE PASS: %s / %d 工具 / surface %s" % (
        new["engine_version"], new["tool_count"], new["surface_sha256"][:16]))
    return 0


def main() -> int:
    if "--write" in sys.argv:
        return write()
    return check()


if __name__ == "__main__":
    sys.exit(main())
