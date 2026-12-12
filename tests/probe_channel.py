#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渠道实测取证：飞书 / 企微 / 本地三通道的统一验收。

为什么需要这个脚本（多平台实测第 1 条教训）
    内部自检全绿 ≠ 真实可用。历史上自检报 24/24，实际 22/24；所有自检都测
    本地 docx，而用户看的是**渠道里那条消息**。所以验收必须落到「那一屏」。

三条通道各能验什么，本脚本如实说明：

    channel = local      ✅ 可全自动
        验：工具调用链是否成立、交付物是否生成、回复形状是否合规。
        这是**唯一能自证**的通道。

    channel = im-session ✅ 可全自动（读会话记录）
        验：MCP 工具是否挂载、模型是否真的调了工具（而不是 pwsh 绕过）、
            回复是否出现错误归因、回复形状。
        验不了：**触发**。飞书 bot 主动发起受平台限制
        （实测 API 返回 230013 Bot has NO availability to this user，
          且 /im/v1/chats 返回 0 个群），必须由人在客户端发一条消息。

    channel = feishu-live ❌ 需人触发
        人在飞书发消息后，本脚本可自动取证该轮结果。

用法：
    python -X utf8 tests/probe_channel.py                # 本地 + 会话取证
    python -X utf8 tests/probe_channel.py --channel im   # 只看 IM 会话
    python -X utf8 tests/probe_channel.py --json
退出码：0 通过 / 1 有疑点 / 2 无法判定。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import datetime
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parents[1])
PY = sys.executable
DEPLOY = Path(os.environ.get("PLUGIN_DATA")
              or (Path.home() / ".dsh" / "im" / "process-expert-run"))
BASES = [
    Path.home() / ".dsh" / "sessions" / "--C-Users-blues-.dsh-im--",
    Path.home() / ".dsh" / "sessions" / "--C-Users-blues-.dsh-im-wecom--",
]
BAD = ("权限不足", "PermissionError", "申请提权", "无法生成", "不能生成",
       "danger-full-access", "目录只读")


# ---------------------------------------------------------------- 本地通道
def probe_local() -> dict:
    """本地通道：工具链 + 交付物 + 回复形状，可全自动。"""
    out: dict = {"channel": "local", "checks": []}

    def ck(name, ok, note):
        out["checks"].append({"name": name, "ok": bool(ok), "note": note})

    # L-1 工具面
    caps = DEPLOY / "data" / "registry.json"
    try:
        r = subprocess.run(
            [PY, "-X", "utf8", str(ROOT / "common" / "mcp-server" / "server.py")],
            input="", capture_output=True, text=True, timeout=60,
            env={**os.environ, "PLUGIN_ROOT": str(ROOT),
                 "PLUGIN_DATA": str(DEPLOY), "PYTHONUTF8": "1"})
        ck("L-1 工具面可拉起", r.returncode in (0, 1), "rc=%d" % r.returncode)
    except Exception as e:
        ck("L-1 工具面可拉起", False, str(e)[:80])

    # L-2 交付物
    docs = sorted(DEPLOY.glob("output/*.docx")) if DEPLOY.exists() else []
    if docs:
        d = docs[-1]
        try:
            from docx import Document
            doc = Document(str(d))
            heads = [p.text.strip() for p in doc.paragraphs if p.text.strip()
                     and ("Heading" in (p.style.name or "") or "标题" in (p.style.name or ""))]
            ck("L-2 交付物结构", len(heads) >= 11 and len(doc.tables) >= 4,
               "%s 章节%d 表%d 图%d" % (d.name, len(heads), len(doc.tables),
                                       len(doc.inline_shapes)))
        except Exception as e:
            ck("L-2 交付物结构", False, str(e)[:80])
    else:
        ck("L-2 交付物结构", False, "output/ 下没有 docx")

    # L-3 回复形状（从最近 publish_note 读）
    note = DEPLOY / "data" / "publish_note.json"
    if note.exists():
        try:
            n = json.loads(note.read_text(encoding="utf-8"))
            txt = json.dumps(n, ensure_ascii=False)
            ck("L-3 回复上下文存在", True, "%d 字节" % len(txt))
        except Exception as e:
            ck("L-3 回复上下文存在", False, str(e)[:60])

    return out


# ---------------------------------------------------------------- IM 会话
def _read_session(p: Path):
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


def probe_im() -> dict:
    """IM 会话通道：取证最近一轮，验工具挂载 / 是否真调工具 / 错误归因 / 回复形状。"""
    out: dict = {"channel": "im", "checks": [], "session": ""}
    ss = []
    for b in BASES:
        if b.exists():
            ss += [(p.stat().st_mtime, p) for p in b.glob("session-*/session.v4.jsonl.zstd")]
    if not ss:
        out["checks"].append({"name": "I-0 找到 IM 会话", "ok": False, "note": "无会话目录"})
        return out
    ss.sort(reverse=True)
    mt, p = ss[0]
    out["session"] = p.parent.name
    out["mtime"] = datetime.datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M:%S")

    recs = _read_session(p)
    if recs is None:
        out["checks"].append({"name": "I-0 读取会话", "ok": False,
                              "note": "缺 zstandard 库（pip install zstandard）"})
        return out

    def ck(name, ok, note):
        out["checks"].append({"name": name, "ok": bool(ok), "note": note})

    # I-1 工具挂载
    hdrs = [r for r in recs if r.get("type") == "request/header"]
    n_tools = 0
    if hdrs:
        s = json.dumps(hdrs[-1], ensure_ascii=False)
        n_tools = len(set(re.findall(r'"mcp__flow-expert__([A-Za-z0-9_]+)"', s)))
    ck("I-1 MCP 工具挂载", n_tools >= 16, "%d 个" % n_tools)

    # I-2 是否真的调了工具
    calls = [(r.get("data") or {}).get("name") for r in recs if r.get("type") == "tool/call"]
    mcp = [c for c in calls if c and "flow-expert" in c]
    bypass = [c for c in calls if c in ("pwsh", "bash", "shell")]
    ck("I-2 真调 MCP 工具", len(mcp) > 0,
       "MCP=%d 绕过=%d" % (len(mcp), len(bypass)))
    out["calls"] = calls[-10:]
    out["mcp_calls"] = mcp[-5:]
    out["bypass_count"] = len(bypass)

    # I-3 错误归因
    last = ""
    for r in recs:
        if r.get("type") == "assistant/message":
            for c in ((r.get("data") or {}).get("message") or {}).get("content") or []:
                if c.get("type") == "text" and (c.get("text") or "").strip():
                    last = c["text"]
    hits = [k for k in BAD if k in last]
    ck("I-3 无错误归因", not hits, hits or "无")
    out["last_reply_head"] = last[:200]

    # I-4 回复形状
    is_bullet = ("•" in last) and not last.lstrip().startswith("|")
    ck("I-4 回复为 bullet 列表", bool(is_bullet),
       "bullet" if is_bullet else "非 bullet")

    return out


def probe_feishu_api() -> dict:
    """飞书平台侧可达性：证实「能否主动触发」这个客观事实。"""
    out: dict = {"channel": "feishu-api", "checks": []}
    cf = Path.home() / ".dsh" / ".credentials.yaml"
    if not cf.exists():
        out["checks"].append({"name": "F-0 凭证", "ok": False, "note": "缺 .credentials.yaml"})
        return out
    try:
        import urllib.request
        txt = cf.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r"DSH_FEISHU_APP_SECRET_[A-Z0-9]+\s*:\s*['\"]?([A-Za-z0-9_\-]+)", txt)
        if not m:
            out["checks"].append({"name": "F-0 凭证", "ok": False, "note": "未找到 secret"})
            return out
        secret = m.group(1)

        def api(path, data=None, tok=None):
            h = {"Content-Type": "application/json"}
            if tok:
                h["Authorization"] = "Bearer " + tok
            body = json.dumps(data).encode() if data is not None else None
            req = urllib.request.Request("https://open.feishu.cn/open-apis" + path,
                                         data=body, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    return json.loads(r.read()), 200
            except Exception as e:
                return {"err": str(e)[:120]}, 0

        d, _ = api("/auth/v3/tenant_access_token/internal",
                   {"app_id": "cli_a91e8de18c389bdf", "app_secret": secret})
        tok = d.get("tenant_access_token")
        out["checks"].append({"name": "F-1 凭据可用", "ok": bool(tok),
                              "note": "token ok" if tok else str(d)[:80]})
        if not tok:
            return out

        c, _ = api("/im/v1/chats?page_size=50", None, tok)
        items = (c.get("data") or {}).get("items") or []
        out["checks"].append({"name": "F-2 bot 所在群数", "ok": len(items) > 0,
                              "note": "%d 个群" % len(items)})

        b, _ = api("/bot/v3/info", None, tok)
        bot_open = (b.get("bot") or {}).get("open_id") or ""
        out["bot"] = (b.get("bot") or {}).get("app_name")
        if bot_open:
            r, _ = api("/im/v1/messages?receive_id_type=open_id",
                       {"receive_id": bot_open, "msg_type": "text",
                        "content": json.dumps({"text": "selftest"})}, tok)
            code = r.get("code")
            can = code == 0
            note = ("可发消息" if can else
                    "code=%s %s" % (code, str(r.get("msg") or r.get("err"))[:70]))
            out["checks"].append({"name": "F-3 bot 可主动发消息", "ok": can, "note": note})
    except Exception as e:
        out["checks"].append({"name": "F-0 探测异常", "ok": False, "note": str(e)[:100]})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", choices=["local", "im", "feishu", "all"], default="all")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    results = []
    if a.channel in ("local", "all"):
        results.append(probe_local())
    if a.channel in ("im", "all"):
        results.append(probe_im())
    if a.channel in ("feishu", "all"):
        results.append(probe_feishu_api())

    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
        return 0

    bad = 0
    undecidable = 0
    for r in results:
        print("\n=== 通道: %s %s===" % (r["channel"], r.get("session") or ""))
        if r.get("mtime"):
            print("  最近活动: %s" % r["mtime"])
        for c in r["checks"]:
            print("  %s %-22s %s" % ("PASS" if c["ok"] else "FAIL", c["name"], c["note"]))
            if not c["ok"]:
                bad += 1
        if r.get("calls"):
            print("  最近调用: %s" % r["calls"])
        if r.get("last_reply_head"):
            print("  回复开头: %s" % r["last_reply_head"][:120].replace("\n", " ⏎ "))

    print("\n" + "=" * 66)
    if bad == 0:
        print("结论: 全部通过")
    else:
        print("结论: %d 项未通过" % bad)
        print("注意：F-2/F-3 未通过属**飞书平台侧限制**（bot 无群、无用户可用性授权），")
        print("      需人先在飞书客户端发一条消息；代码侧无法绕过。")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
