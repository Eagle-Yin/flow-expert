#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""部署后自证：读取最新会话的 request/header，判定 MCP 工具是否真的装载。

为什么要有这个脚本：
    「配置写了」不等于「工具挂上了」。历史教训（DSH 飞书三会话零 mcp__ 工具）
    与本次复现都说明：客户端装载失败时**不报错**，只能靠证据判。
    本脚本读的正是客户端实际发给模型的东西 —— 唯一不可伪造的判据。

判据：
    P1 最新会话的 request/header 存在
    P2 tools 列表含 mcp__ 前缀工具
    P3 mcp__ 工具数量 == 期望值（默认 16）
    P4 工具名与 tools.json 快照一致（集合相等）

用法：
    python packaging/check_deploy_selfproof.py
    python packaging/check_deploy_selfproof.py --expect 16 --json
输出：一行 JSON 或人话；退出码 0 = 已部署 / 2 = 未部署 / 1 = 运行错误。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
SESSIONS = Path.home() / ".dsh" / "sessions"


def _expected_count() -> int:
    """期望工具数：从 tools.json 快照推导，不写死（工具面随版本变化）。"""
    p = ROOT / "common" / "mcp-server" / "tools.json"
    try:
        return int(json.loads(p.read_text(encoding="utf-8")).get("tool_count") or 0)
    except Exception:
        return 0


def _latest_session() -> Path | None:
    best = None
    for p in SESSIONS.rglob("session.v4.jsonl.zstd"):
        try:
            m = p.stat().st_mtime
        except OSError:
            continue
        if best is None or m > best[1]:
            best = (p, m)
    return best[0] if best else None


def _read_records(path: Path) -> list[dict]:
    try:
        import zstandard
    except ImportError:
        return []
    out = []
    with path.open("rb") as f:
        raw = zstandard.ZstdDecompressor().stream_reader(f).read()
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _extract_tools(records: list[dict]) -> tuple[list[str], int]:
    """从 request/header 里取模型实际看到的工具名列表（取最后一次）。"""
    names: list[str] = []
    total = 0
    for rec in records:
        if rec.get("type") != "request/header":
            continue
        blob = rec.get("data") or rec

        def walk(x, depth=0):
            nonlocal names, total
            if depth > 4:
                return
            if isinstance(x, dict):
                for k, v in x.items():
                    if k == "tools" and isinstance(v, list):
                        found = []
                        for t in v:
                            if isinstance(t, dict):
                                found.append(str(t.get("name") or t.get("toolName") or ""))
                            else:
                                found.append(str(t))
                        found = [f for f in found if f]
                        if found:
                            names, total = found, len(found)
                        return
                    walk(v, depth + 1)
            elif isinstance(x, list):
                for it in x[:8]:
                    walk(it, depth + 1)

        walk(blob)
    return names, total


def _expected_tools() -> list[str]:
    """期望的工具名：来自 tools.json 快照（唯一事实源）。"""
    p = ROOT / "common" / "mcp-server" / "tools.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return sorted(t["name"] for t in d.get("tools") or [])
    except Exception:
        return []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    checks: list[dict] = []

    def ck(cid, ok, detail):
        checks.append({"id": cid, "ok": bool(ok), "detail": detail})
        return ok

    try:
        sp = _latest_session()
        if not ck("P1", sp is not None, "最新会话文件: %s" % (sp or "未找到")):
            raise SystemExit(_finish(checks, a.json))

        records = _read_records(sp)
        names, total = _extract_tools(records)
        mcp = sorted(n for n in names if n.startswith("mcp__"))

        ck("P2", bool(mcp), "mcp__ 工具 %d 个（工具总数 %d）" % (len(mcp), total))
        exp = a.expect or _expected_count()
        ck("P3", len(mcp) == exp, "期望 %d 个，实际 %d 个" % (exp, len(mcp)))

        exp = _expected_tools()
        if exp:
            # 客户端命名通常是 mcp__<server>__<tool>；只要工具名后缀能对上即可
            tails = set()
            for n in mcp:
                parts = n.split("__")
                tails.add(parts[-1] if parts else n)
            missing = [t for t in exp if t not in tails]
            ck("P4", not missing, "快照 %d 个工具，客户端缺失: %s"
               % (len(exp), missing[:6] if missing else "无"))
        else:
            ck("P4", False, "读不到 tools.json 快照，无法比对")

        if not a.json:
            print("最新会话: %s" % sp)
            for c in checks:
                print("%s %s | %s" % ("PASS" if c["ok"] else "FAIL", c["id"], c["detail"]))
            if mcp:
                print("\n客户端可见的 MCP 工具：")
                for n in mcp:
                    print("  •", n)
    except SystemExit:
        pass
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    return _finish(checks, a.json)


def _finish(checks, as_json) -> int:
    ok = bool(checks) and all(c["ok"] for c in checks)
    verdict = "DEPLOY VERIFIED" if ok else "DEPLOY NOT VERIFIED"
    if as_json:
        print(json.dumps({"ok": ok, "verdict": verdict, "checks": checks},
                         ensure_ascii=False))
    else:
        print("\n" + verdict + " | %d/%d"
              % (sum(1 for c in checks if c["ok"]), len(checks)))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
