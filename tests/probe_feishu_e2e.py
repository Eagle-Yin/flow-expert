#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书端到端验证：把「飞书实测」拆成可独立验证的环节。

背景
    「飞书实测」过去一直卡在「谁去点一下」上，结果整条链路没法验收。
    本脚本把它拆成四个可独立验证的环节，每一环都有明确的通过判据：

    F-1 平台可达      bot 激活、权限齐、能读会话语义
    F-2 内容可渲染    把工具产出的 reply_md 发到飞书，读回确认结构未失真
    F-3 渠道可接收    通道收到真人消息后会起会话（需真人发，脚本如实标注）
    F-4 交付物可生成  飞书等效环境下出稿成功（= R-8）

    **F-3 是唯一需要真人的环节**，其余全部可自动。
    本脚本不会把 F-3 的「未触发」伪装成通过，也不会因此判定整体失败。

用法：
    python -X utf8 tests/probe_feishu_e2e.py          # 只跑可自动的
    python -X utf8 tests/probe_feishu_e2e.py --send   # 额外把 reply_md 发到飞书群
退出码：0 = 可自动项全过；1 = 有自动项失败。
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
APP = ROOT / "common" / "app"
DEPLOY = Path(os.environ.get("PLUGIN_DATA")
              or (Path.home() / ".dsh" / "im" / "process-expert-run"))
SESS = Path.home() / ".dsh" / "sessions" / "--C-Users-blues-.dsh-im--"
CRED = Path.home() / ".dsh" / ".credentials.yaml"
APP_ID = "cli_a91e8de18c389bdf"


def _token() -> str | None:
    if not CRED.exists():
        return None
    txt = CRED.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"DSH_FEISHU_APP_SECRET_[A-Z0-9]+\s*:\s*['\"]?([A-Za-z0-9_\-]+)", txt)
    if not m:
        return None
    try:
        import urllib.request
        body = json.dumps({"app_id": APP_ID, "app_secret": m.group(1)}).encode()
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read()).get("tenant_access_token")
    except Exception:
        return None


def _api(tok: str, path: str, data=None, method=None):
    import urllib.request
    import urllib.error
    h = {"Content-Type": "application/json", "Authorization": "Bearer " + tok}
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + path,
                                 data=body, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read()[:300].decode("utf-8", "replace")}
    except Exception as e:
        return {"err": str(e)[:140]}


def f1_platform(tok) -> list[dict]:
    out = []
    b = _api(tok, "/bot/v3/info")
    bot = b.get("bot") or {}
    out.append({"id": "F-1a", "name": "bot 已激活",
                "ok": bot.get("activate_status") == 2,
                "note": "%s status=%s" % (bot.get("app_name"), bot.get("activate_status"))})

    sc = _api(tok, "/application/v6/scopes")
    scopes = [s.get("scope_name") for s in ((sc.get("data") or {}).get("scopes") or [])]
    im = [s for s in scopes if s and s.startswith("im:")]
    out.append({"id": "F-1b", "name": "IM 权限齐全",
                "ok": len(im) >= 5, "note": "%d 项 im:*" % len(im)})

    ch = _api(tok, "/im/v1/chats?page_size=100")
    items = (ch.get("data") or {}).get("items") or []
    out.append({"id": "F-1c", "name": "bot 在至少一个会话里",
                "ok": len(items) > 0,
                "note": "%d 个会话%s" % (len(items),
                                        ("：" + (items[0].get("name") or "")) if items else "（需人拉群）")})
    return out


def f2_render(tok, do_send: bool) -> list[dict]:
    """把 reply_md 发到飞书，读回确认结构未失真。"""
    out = []
    env = {**os.environ, "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
           "PLUGIN_DATA": str(DEPLOY), "DATA_ROOT": str(DEPLOY),
           "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    code = ("import sys,json;"
            "sys.path.insert(0,%r);sys.path.insert(0,%r);"
            "import server;"
            # 必须带 rebind=True：注册表可能已绑在线后端，换后端要显式声明。
            # 历史缺陷：不带 rebind 时 doc_publish 直接失败（ok=false），
            # reply_md 为空，于是 F-2a/F-2b 报「0 字符 / 非 bullet」，
            # 看起来像产品坏了，实为调用方式不对。
            # 本地文件后端已按用户指令删除，交付形态只剩在线文档。
            "r=server.doc_publish(flow=server._flow_name(''),backend='feishu',rebind=True);"
            "print(json.dumps({'ok':r.get('ok'),'md':r.get('reply_md') or '',"
            "'sha':r.get('reply_md_sha256') or ''},ensure_ascii=False))"
            % (str(ROOT / "common" / "mcp-server"), str(ROOT)))
    r = subprocess.run([PY, "-X", "utf8", "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=600, env=env)
    md = ""
    try:
        d = json.loads((r.stdout or "").strip().splitlines()[-1])
        md = d.get("md") or ""
        out.append({"id": "F-2a", "name": "reply_md 生成", "ok": bool(md),
                    "note": "%d 字符" % len(md)})
    except Exception as e:
        out.append({"id": "F-2a", "name": "reply_md 生成", "ok": False, "note": str(e)[:100]})
        return out

    # 形状：无表格、有 bullet、四段齐
    bad = []
    if "|" in md:
        bad.append("含表格符号")
    if "•" not in md:
        bad.append("非 bullet")
    for k in ("✅", "❓", "规范自检"):
        if k not in md:
            bad.append("缺" + k)
    out.append({"id": "F-2b", "name": "reply_md 形状合规", "ok": not bad,
                "note": "、".join(bad) if bad else "bullet 四段、无表格"})

    if not (do_send and tok):
        out.append({"id": "F-2c", "name": "飞书渲染验证", "ok": True,
                    "note": "跳过（未加 --send）"})
        return out

    chat = _pick_chat(tok)
    if not chat:
        out.append({"id": "F-2c", "name": "飞书渲染验证", "ok": False,
                    "note": "无可用会话"})
        return out

    paras = [[{"tag": "text", "text": ln}] for ln in md.split("\n")]
    content = {"zh_cn": {"title": "流程文件（渲染验证）", "content": paras}}
    r2 = _api(tok, "/im/v1/messages?receive_id_type=chat_id",
              {"receive_id": chat, "msg_type": "post",
               "content": json.dumps(content, ensure_ascii=False)})
    mid = (r2.get("data") or {}).get("message_id")
    if not mid:
        out.append({"id": "F-2c", "name": "飞书渲染验证", "ok": False,
                    "note": "发送失败 %s" % str(r2)[:120]})
        return out

    back = _api(tok, "/im/v1/messages/" + mid)
    items = (back.get("data") or {}).get("items") or []
    ok = bool(items) and items[0].get("msg_type") == "post"
    segs = 0
    if ok:
        try:
            b = json.loads(items[0].get("body", {}).get("content", "{}"))
            segs = len(b.get("content") or [])
        except Exception:
            pass
    out.append({"id": "F-2c", "name": "飞书渲染验证", "ok": ok,
                "note": "message_id=%s 段落=%d" % (mid[:20], segs)})
    return out


def _pick_chat(tok) -> str | None:
    r = _api(tok, "/im/v1/chats?page_size=100")
    items = (r.get("data") or {}).get("items") or []
    if items:
        return items[0].get("chat_id")
    # 退回：从历史消息里找
    return None


def f3_receive() -> list[dict]:
    """渠道可接收：看 session 最近活动时间。需真人发消息。"""
    out = []
    fs = glob.glob(str(SESS / "session-*" / "session.v4.jsonl.zstd")) if SESS.exists() else []
    if not fs:
        out.append({"id": "F-3", "name": "渠道有会话记录", "ok": False, "note": "无会话"})
        return out
    newest = max(os.path.getmtime(f) for f in fs)
    age_min = (datetime.datetime.now().timestamp() - newest) / 60
    fresh = age_min < 10
    note = ("最近活动 %s（%.0f 分钟前）"
            % (datetime.datetime.fromtimestamp(newest).strftime("%m-%d %H:%M"), age_min))
    if not fresh:
        note += "  ← 需真人在飞书发一条消息"
    out.append({"id": "F-3", "name": "渠道最近 10 分钟内有活动",
                "ok": fresh, "note": note})
    return out


def f4_deliverable() -> list[dict]:
    out = []
    im = Path.home() / ".dsh" / "im"
    if not im.exists() or not DEPLOY.exists():
        out.append({"id": "F-4", "name": "飞书等效环境出稿", "ok": False, "note": "环境缺失"})
        return out
    o = DEPLOY / "output" / "_e2e_probe.docx"
    try:
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT),
               "PLUGIN_DATA": str(DEPLOY), "DATA_ROOT": str(DEPLOY)}
        r = subprocess.run([PY, "-X", "utf8", str(APP / "scripts" / "render_docx.py"),
                            "-o", str(o)], cwd=str(im), env=env, capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=900)
        err = (r.stderr or "") + (r.stdout or "")
        if not o.exists():
            out.append({"id": "F-4", "name": "飞书等效环境出稿", "ok": False,
                        "note": "未出稿：" + err[-160:]})
            return out
        perms = [k for k in ("Permission denied", "PermissionError", "只读") if k in err]
        out.append({"id": "F-4", "name": "飞书等效环境出稿",
                    "ok": not perms,
                    "note": "%d 字节%s" % (o.stat().st_size,
                                          "；有权限错误：" + str(perms) if perms else "；无权限错误")})
        return out
    finally:
        # 探针文件用完即删，不在生产 output/ 留残留。
        try:
            if o.exists():
                o.unlink()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true", help="把 reply_md 发到飞书验证渲染")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    tok = _token()
    checks: list[dict] = []
    if tok:
        checks += f1_platform(tok)
        checks += f2_render(tok, a.send)
    else:
        checks.append({"id": "F-0", "name": "飞书凭据", "ok": False, "note": "拿不到 token"})
    checks += f3_receive()
    checks += f4_deliverable()

    auto = [c for c in checks if c["id"] != "F-3"]
    need_human = [c for c in checks if c["id"] == "F-3"]
    failed = [c for c in auto if not c["ok"]]

    if a.json:
        print(json.dumps({"checks": checks, "auto_failed": len(failed)},
                         ensure_ascii=False, indent=1))
        return 0 if not failed else 1

    print("飞书端到端验证  %s" % datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 68)
    for c in checks:
        tag = "PASS" if c["ok"] else ("需人" if c["id"] == "F-3" else "FAIL")
        print("  %-4s %-9s %-26s %s" % (c["id"], tag, c["name"], c["note"]))
    print("=" * 68)
    if failed:
        print("结论：可自动项有 %d 个失败" % len(failed))
        return 1
    print("结论：可自动项全部通过（%d 项）" % len(auto))
    for c in need_human:
        if not c["ok"]:
            print("      F-3 需真人在飞书发一条消息，之后本脚本可自动取证")
    return 0


if __name__ == "__main__":
    sys.exit(main())
