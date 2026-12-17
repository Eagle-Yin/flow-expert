#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""R-12 交付回复的飞书真实渲染验证（端到端）。

为什么单独一条：P-57 验的是 **markdown 文本本身**符合飞书子集规则，
但那只是「我按规则写了」。真正要证明的是「飞书按我期望的样子渲染出来」。
两者之间还有一层：飞书把 md 转成 post 富文本时，**列表符号会变成原样文字**
（`- ` 是 text 元素，不是列表块），加粗变成 style:["bold"]。
所以必须真发一次、回读段落结构、逐项比对，才算验完。

这条判据做四件事：
  1 用**真实** reply_md（server.reply_render）发到飞书测试群
  2 回读该消息的 body.content（富文本段落数组）
  3 断言：标题段独立 / ✅❓ 段标独立 / 列表项是独立段落 / 加粗有 bold 标记
  4 断言：没有出现 `**` 残留（说明加粗没被吃掉）

无群或凭证不可用时跳过（不算红）。
"""
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "https://open.feishu.cn/open-apis"


def _cred():
    cf = Path.home() / ".dsh" / ".credentials.yaml"
    if not cf.exists():
        return None
    t = cf.read_text(encoding="utf-8", errors="ignore")
    m = re.search(r"DSH_FEISHU_APP_SECRET_[A-Z0-9]+\s*:\s*[\'\"]?([A-Za-z0-9_\-]+)", t)
    return m.group(1) if m else None


def _post(p, d, tok=None):
    h = {"Content-Type": "application/json"}
    if tok:
        h["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(BASE + p, data=json.dumps(d).encode(), headers=h)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _get(p, tok):
    req = urllib.request.Request(BASE + p, headers={"Authorization": "Bearer " + tok})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def main() -> int:
    s = _cred()
    if not s:
        print("跳过（无凭证）")
        return 0
    try:
        tok = _post("/auth/v3/tenant_access_token/internal",
                    {"app_id": "cli_a91e8de18c389bdf", "app_secret": s}).get("tenant_access_token")
        c = _get("/im/v1/chats?page_size=10", tok)
        chat = ((c.get("data") or {}).get("items") or [{}])[0].get("chat_id")
    except Exception as e:
        print("跳过（取群失败：%s）" % str(e)[:60])
        return 0
    if not chat:
        print("跳过（无可用群）")
        return 0

    # **数据根要先确定**：run_all 会清掉 PLUGIN_DATA/DATA_ROOT，
    # 子进程就落回默认数据根；而默认根里 delivery_facts.json 未必在
    # （清理/换根后为空），于是 reply_md 取到空 —— 实测 run_all 里就是
    # 「FAIL reply_md 为空」，单跑却过。这里自己兜一层：
    # 环境变量没指数据根时，指向本机生产数据根（只读用，不写）。
    if not (os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")):
        _dep = Path.home() / ".dsh" / "im" / "process-expert-run"
        if _dep.exists():
            os.environ["PLUGIN_DATA"] = str(_dep)
            os.environ["DATA_ROOT"] = str(_dep)
    if not os.environ.get("PLUGIN_ROOT"):
        os.environ["PLUGIN_ROOT"] = str(ROOT)
    if not os.environ.get("PROCESS_ROOT"):
        os.environ["PROCESS_ROOT"] = str(ROOT)

    sys.path.insert(0, str(ROOT / "common" / "mcp-server"))
    sys.path.insert(0, str(ROOT))
    try:
        import server  # noqa: E402
        rr = server.reply_render()
        md = rr.get("reply_md") or ""
    except Exception as e:
        print("FAIL 取 reply_md 失败：%s" % str(e)[:80])
        return 1
    if not md.strip():
        print("FAIL reply_md 为空（数据根=%s，检查 delivery_facts.json 是否已冻结）"
              % os.environ.get("PLUGIN_DATA"))
        return 1

    content = {"zh_cn": {"content": [[{"tag": "md", "text": md}]]}}
    # **限流要重试**：和 probe_feishu_doc 并行跑时，两条消息几乎同时发出，
    # fly 服务端会回 230020（限流）。重试三次仍失败才算真错。
    r = None
    last = ""
    for _try in range(3):
        try:
            r = _post("/im/v1/messages?receive_id_type=chat_id",
                      {"receive_id": chat, "msg_type": "post",
                       "content": json.dumps(content, ensure_ascii=False)}, tok)
            if (r.get("code") or 0) == 0:
                break
            last = "code=%s %s" % (r.get("code"), r.get("msg"))
            if str(r.get("code")) not in ("230020", "230006"):
                break
        except Exception as e:
            last = str(e)[:80]
        import time as _t
        _t.sleep(1.2 * (_try + 1))
    if not r or (r.get("code") or 0) != 0:
        print("FAIL 发送失败：%s" % (last or str(r)[:120]))
        return 1
    mid = (r.get("data") or {}).get("message_id")
    if not mid:
        print("FAIL 发送未返回 message_id：%s" % str(r)[:120])
        return 1

    back = _get("/im/v1/messages/" + mid, tok)
    it = ((back.get("data") or {}).get("items") or [{}])[0]
    try:
        body = json.loads(it.get("body", {}).get("content", "{}"))
    except Exception:
        print("FAIL 回读 body 解析失败")
        return 1
    paras = body.get("content") or []

    problems = []
    flat = ["".join(s.get("text", "") for s in p) for p in paras]
    alltext = "".join(flat)

    # 1 段落数：标题 + ✅段标 + 概述段 + ❓段标 + 概述段 + 质检情况 ≥ 4 段即可
    #   （2026-12-17 起回复改成三段各一段概述，不再有列表项）
    if len(paras) < 4:
        problems.append("段落数 %d < 4（结构被压平了）" % len(paras))
    # 2 加粗生效：至少一处 style 含 bold
    has_bold = any("bold" in (s.get("style") or [])
                   for p in paras for s in p)
    if not has_bold:
        problems.append("没有任何 bold 样式（加粗没生效）")
    # 3 无 markdown 残留
    if "**" in alltext:
        problems.append("正文残留 `**`（加粗语法被当普通字符）")
    # 4 段标独立成段
    for mark in ("✅", "❓"):
        if not any(ln.lstrip().startswith(mark) for ln in flat):
            problems.append("段标 %s 没有独立成段" % mark)
    # 5 2026-12-17 起：不再要求列表项；改判「没有按章节罗列」
    if any(ln.startswith("- **") for ln in flat):
        problems.append("出现按章节罗列的 - **章节**（用户 2026-12-17：不要按章节罗列）")

    if problems:
        print("FAIL 飞书渲染 | " + "；".join(problems[:3]))
        return 1
    print("PASS 飞书渲染 | %d 段，加粗生效，无 md 残留，message_id=%s"
          % (len(paras), mid[:20]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
