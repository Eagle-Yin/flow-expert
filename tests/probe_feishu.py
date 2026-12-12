#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书实测取证：读最近的飞书会话，核对「用户看到的那一屏」。

为什么要有这个脚本（来自多平台实测第一条教训）
    历史上出现过的坑：所有自检都在测本地 docx，而用户看的是**飞书里那条消息**。
    自检报 24/24 全绿，用户却连催 4 次「重新回我流程文件消息」都催不动。
    所以验收必须落到「渠道里那条消息」上。

核对项
    F-1  本轮 request/header 里挂了多少个 mcp__flow-expert__* 工具
    F-2  模型实际调用了哪些工具（必须是 MCP 工具，不是 pwsh 绕过）
    F-3  回复里是否出现「未生成 / 权限不足 / 沙箱」这类错误归因
    F-4  回复是否是纯 bullet 列表（用户明确要求过：必须是 • 列表，不是表格）

用法：
    python -X utf8 tests/probe_feishu.py            # 看最近一轮
    python -X utf8 tests/probe_feishu.py --last 3   # 看最近 3 轮
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys
import datetime
from pathlib import Path

BASES = [
    Path.home() / ".dsh" / "sessions" / "--C-Users-blues-.dsh-im--",
    Path.home() / ".dsh" / "sessions" / "--C-Users-blues-.dsh-im-wecom--",
]

BAD_ATTRIB = ("权限不足", "沙箱", "PermissionError", "申请提权",
              "无法生成", "不能生成", "只读", "danger-full-access")


def _sessions():
    out = []
    for b in BASES:
        if not b.exists():
            continue
        for p in b.glob("session-*/session.v4.jsonl.zstd"):
            out.append((p.stat().st_mtime, p))
    return sorted(out, reverse=True)


def _read(p: Path):
    try:
        import zstandard
    except ImportError:
        return None
    with open(p, "rb") as f:
        raw = zstandard.ZstdDecompressor().stream_reader(f).read().decode("utf-8", "replace")
    recs = []
    for ln in raw.splitlines():
        if not ln.strip():
            continue
        try:
            recs.append(json.loads(ln))
        except Exception:
            pass
    return recs


def analyse(p: Path) -> dict:
    recs = _read(p)
    if recs is None:
        return {"error": "缺 zstandard 库"}
    out = {"file": str(p), "mtime": datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M:%S")}

    hdrs = [r for r in recs if r.get("type") == "request/header"]
    out["mcp_tools"] = 0
    if hdrs:
        s = json.dumps(hdrs[-1], ensure_ascii=False)
        out["mcp_tools"] = len(set(re.findall(r'"mcp__flow-expert__([A-Za-z0-9_]+)"', s)))

    calls = []
    for r in recs:
        if r.get("type") == "tool/call":
            d = r.get("data") or {}
            calls.append(d.get("name"))
    out["tool_calls"] = calls[-12:]
    out["used_mcp"] = [c for c in calls if c and "flow-expert" in c]
    out["bypass"] = [c for c in calls if c in ("pwsh", "bash", "shell")]

    txt = []
    for r in recs:
        if r.get("type") == "assistant/message":
            for c in ((r.get("data") or {}).get("message") or {}).get("content") or []:
                if c.get("type") == "text" and (c.get("text") or "").strip():
                    txt.append(c["text"])
    out["last_reply"] = txt[-1] if txt else ""
    out["bad_attrib"] = [k for k in BAD_ATTRIB if k in (out["last_reply"] or "")]
    reply = out["last_reply"] or ""
    out["is_bullet"] = ("•" in reply) and ("|" not in reply.split("\n")[0] if reply else False)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--last", type=int, default=1)
    a = ap.parse_args()

    ss = _sessions()
    if not ss:
        print("没有找到任何 IM 会话")
        return 1

    print("飞书/企微会话取证（最近 %d 个）" % a.last)
    print("=" * 70)
    fails = 0
    for _mt, p in ss[:a.last]:
        r = analyse(p)
        if "error" in r:
            print("  错误:", r["error"])
            return 1
        print("\n会话: %s" % os.path.basename(p.parent))
        print("  最后活动: %s" % r["mtime"])
        print("  F-1 MCP 工具挂载数: %d  %s" % (r["mcp_tools"], "OK" if r["mcp_tools"] >= 16 else "偏少"))
        print("  F-2 最近调用: %s" % (r["tool_calls"] or "无"))
        print("      MCP 调用数: %d / 绕过(pwsh)数: %d" % (len(r["used_mcp"]), len(r["bypass"])))
        print("  F-3 错误归因: %s" % (r["bad_attrib"] or "无（OK）"))
        rep = (r["last_reply"] or "").strip()
        print("  F-4 回复形状: %s" % ("bullet 列表 OK" if r["is_bullet"] else "非 bullet（需检查）"))
        if rep:
            print("  回复前 200 字: %s" % rep[:200].replace("\n", " ⏎ "))
        if r["mcp_tools"] < 16 or r["bad_attrib"]:
            fails += 1
    print("\n" + "=" * 70)
    print("结论: %s" % ("未发现明显问题" if fails == 0 else "有 %d 个会话存在疑点" % fails))
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
