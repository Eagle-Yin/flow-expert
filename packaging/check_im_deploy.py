#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书渠道 MCP 装载自证：判断 IM 渠道是否也拿到了流程专家的 16 个工具。

为什么单独一个脚本：
    Web 端已经验证过 16 个工具可见（check_deploy_selfproof.py），但飞书走的是
    另一个工作区（~/.dsh/im），MCP 是否按工作区隔离**不能靠推断**。
    历史事实：12-03 的飞书会话有 26 个 mcp 工具（但那是旧工具面），
    12-11 之后三次会话 mcp__ = 0。所以必须实测。

判据：
    I1 找到飞书渠道的会话文件
    I2 该会话有 request/header 记录
    I3 是否出现 mcp__flow-expert__ 前缀的工具（本产品的 16 个）
    I4 与 Web 端工具面一致的数（16）

用法：
    python packaging/check_im_deploy.py                  # 看最近会话
    python packaging/check_im_deploy.py --since 12:30    # 只看某时刻之后的会话
    python packaging/check_im_deploy.py --json
退出码：0 = 飞书渠道已装载；2 = 未装载；1 = 无法判断（无会话记录）。
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
SESS_ROOT = Path.home() / ".dsh" / "sessions"

# 飞书 / 企微渠道的会话根（按目录名匹配）
IM_DIRS = ["--C-Users-blues-.dsh-im--", "--C-Users-blues-.dsh-im-wecom--"]

# 期望工具数从快照推导，不写死（工具面会随版本变化）
def _expected_count() -> int:
    import json as _json
    p = ROOT / "common" / "mcp-server" / "tools.json"
    try:
        return int(_json.loads(p.read_text(encoding="utf-8")).get("tool_count") or 0)
    except Exception:
        return 0


EXPECT = _expected_count()
# 本产品当前的 MCP 服务名（取自 cordis.patch.yml 的 serverName）
PREFIX = "mcp__flow-expert__"
# 历史服务名（旧版工具面），仅用于诊断区分「从没装过」与「装的是旧版」
LEGACY_PREFIX = "mcp__process-expert__"


def _im_sessions() -> list[Path]:
    out = []
    for name in IM_DIRS:
        base = SESS_ROOT / name
        if not base.exists():
            continue
        for p in base.glob("session-*/session.v4.jsonl.zstd"):
            if p.is_file():
                out.append(p)
    return sorted(out, key=lambda p: p.stat().st_mtime, reverse=True)


def _tools_of(path: Path) -> tuple[list[str], int]:
    """返回 (最后一次 request/header 的工具名列表, header 条数)。"""
    try:
        import zstandard
    except ImportError:
        return [], 0
    try:
        with path.open("rb") as f:
            raw = zstandard.ZstdDecompressor().stream_reader(f).read()
    except Exception:
        return [], 0
    tools: list[str] = []
    n = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("type") != "request/header":
            continue
        n += 1
        found: list[str] = []

        def walk(x, d=0):
            if d > 4:
                return
            if isinstance(x, dict):
                for k, v in x.items():
                    if k == "tools" and isinstance(v, list):
                        found.extend(str(t.get("name") if isinstance(t, dict) else t)
                                     for t in v)
                        return
                    walk(v, d + 1)
            elif isinstance(x, list):
                for it in x[:8]:
                    walk(it, d + 1)

        walk(rec.get("data") or rec)
        found = [f for f in found if f]
        if found:
            tools = found
    return tools, n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="", help="只看 HH:MM 之后的会话（今天）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true", help="列出所有飞书会话明细")
    a = ap.parse_args()

    since_ts = None
    if a.since:
        try:
            hh, mm = a.since.split(":")
            now = datetime.datetime.now()
            since_ts = now.replace(hour=int(hh), minute=int(mm),
                                   second=0, microsecond=0).timestamp()
        except Exception:
            print(json.dumps({"ok": False, "error": "--since 格式应为 HH:MM"},
                             ensure_ascii=False))
            return 1

    sessions = _im_sessions()
    if not sessions:
        print(json.dumps({"ok": False, "verdict": "NO IM SESSION",
                          "detail": "未找到飞书/企微渠道的会话文件，请先在飞书里说一句话"},
                         ensure_ascii=False))
        return 1

    rows = []
    for p in sessions:
        mt = p.stat().st_mtime
        if since_ts is not None and mt < since_ts:
            continue
        tools, n = _tools_of(p)
        prod = [t for t in tools if t.startswith(PREFIX)]
        legacy = [t for t in tools if t.startswith(LEGACY_PREFIX)]
        rows.append({
            "session": p.parent.name,
            "mtime": datetime.datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M:%S"),
            "total_tools": len(tools),
            "headers": n,
            "product_tools": len(prod),
            "legacy_tools": len(legacy),
            "sample": sorted(prod)[:4],
        })

    if not rows:
        print(json.dumps({"ok": False, "verdict": "NO SESSION IN RANGE",
                          "detail": "该时间之后没有飞书会话，请在飞书里发一句话再跑"},
                         ensure_ascii=False))
        return 1

    latest = rows[0]
    ok = latest["product_tools"] >= EXPECT
    verdict = ("IM DEPLOY VERIFIED" if ok
               else "IM DEPLOY NOT VERIFIED")

    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "expect": EXPECT,
                          "rows": rows if a.all else rows[:3]}, ensure_ascii=False))
    else:
        for r in (rows if a.all else rows[:5]):
            print("%s  %s  tools=%d  %s=%d  %s"
                  % (r["mtime"], r["session"][:24], r["total_tools"],
                     PREFIX.split("__")[1] + "__*", r["product_tools"],
                     " ".join(r["sample"]) if r["sample"] else ""))
        print()
        print("%s | 期望 %d 个 %s*，最新会话实际 %d 个"
              % (verdict, EXPECT, PREFIX, latest["product_tools"]))
        if not ok:
            print("诊断：")
            if latest["headers"] == 0:
                print("  · 该会话没有 request/header（可能还没开始对话）")
            elif latest["total_tools"] == 0:
                print("  · 取不到工具清单（会话记录格式异常）")
            else:
                if latest.get("legacy_tools"):
                    print("  · 飞书渠道装的是**旧版**工具面（mcp__process-expert__，%d 个），"
                          "不是当前 16 个" % latest["legacy_tools"])
                else:
                    print("  · 飞书渠道已加载 %d 个工具，但没有本产品的 16 个"
                          % latest["total_tools"])
                print("  · 说明 IM 渠道未装载该 MCP：需确认它是否共享 desktop profile，"
                      "或单独为 IM 配一份 insert 条目")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
