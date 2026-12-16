#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""读用户给的飞书链接 / 飞书文档 —— **标准做法**。

背景（2026-12-16 用户实测）：
    用户通过飞书机器人交互，给了两条 my.feishu.cn/wiki/… 链接，要求按这两份文档写流程文件。
    模型用 web_fetch 去抓 → 被重定向到 accounts.feishu.cn 登录页（不是文档内容）；
    然后它跑去用 computer use 操作本机飞书客户端 → 触发桌面授权询问（用户看到一条
    「Allow computer use … control Feishu?」）。
    **正确做法**：用飞书官方开放 API + 机器人（应用）自己的凭据读 —— 机器人本来就有权限；
    读不到时按飞书官方的权限路径**引导用户授权**，而不是去点桌面。

用法（CLI）：
    python feishu_read.py <url 或 token> [--json]
    python feishu_read.py --selftest

跨平台、开源：只用飞书开放 API 公开接口 + 标准库，不依赖任何宿主平台。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://open.feishu.cn/open-apis"

# ── 权限不足时的「引导」（飞书官方给出的两条路径 + 应用侧前置条件）──────────
GUIDE = [
    "① 云文档（链接是 /docx/ 形式）：打开该文档 → 右上角「…」→「更多」→「添加文档应用」→ 搜索本应用名 → 添加为「可阅读」。",
    "② 知识库（链接是 /wiki/ 形式）：进入该知识库 → 右上角「…」→「知识库设置」→「成员管理」→ 添加成员 → 搜索本应用名 → 设为「可阅读」。",
    "③ 应用侧：开发者后台「权限管理」要已开通 wiki:wiki:readonly（解析 /wiki/ 链接）与 docx:document:readonly（读正文）；"
    "改完权限要在「版本管理与发布」里创建版本并发布，权限才生效。",
    "④ 开通了权限还是被拒，就核对：应用是否真的被加为该文档/知识库的协作者（①②）。",
    "确认后请回复「已授权」，我再读一遍。",
]

PERMISSION_CODES = {1770032, 131006, 91403, 99991672, 1254040}


def _load_env() -> dict:
    """凭证：数据根 .env（宿主工作区，SKILL_HOME/PLUGIN_DATA/DATA_ROOT）→ 家目录 .env。"""
    try:
        from host_paths import env_candidates
        cands = [Path(p) for p in env_candidates()]
    except Exception:
        cands = []
    cands += [Path.home() / ".env"]
    for c in cands:
        try:
            if c.exists() and "FEISHU_APP_ID" in c.read_text(encoding="utf-8", errors="ignore"):
                d = {}
                for ln in c.read_text(encoding="utf-8", errors="ignore").splitlines():
                    ln = ln.strip()
                    if ln and not ln.startswith("#") and "=" in ln:
                        k, v = ln.split("=", 1)
                        d[k.strip()] = v.strip().strip('"').strip("'")
                return d
        except Exception:
            continue
    return {}


def _api(path: str, token: str | None = None, body: dict | None = None) -> dict:
    """调开放 API；HTTP 错误也解析出 JSON（code/msg）再交上层判断。"""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"code": e.code, "msg": "HTTP %s" % e.code}
    except Exception as e:  # 网络错
        return {"code": -1, "msg": str(e)[:200]}


def _tenant_token(env: dict) -> str | None:
    if not env.get("FEISHU_APP_ID") or not env.get("FEISHU_APP_SECRET"):
        return None
    r = _api("/auth/v3/tenant_access_token/internal",
             body={"app_id": env["FEISHU_APP_ID"], "app_secret": env["FEISHU_APP_SECRET"]})
    return r.get("tenant_access_token") if r.get("code") == 0 else None


def parse_link(s: str) -> dict:
    """从 链接/url/token 解析出 {kind: wiki|docx, token}。"""
    s = (s or "").strip()
    if not s:
        return {"kind": "", "token": ""}
    u = urllib.parse.urlparse(s)
    path = u.path if u.scheme else s
    segs = [x for x in path.split("/") if x]
    for i, x in enumerate(segs):
        if x in ("wiki", "docx") and i + 1 < len(segs):
            return {"kind": x, "token": segs[i + 1].split("?")[0]}
    # 只有 token：按 wiki 处理（对 wiki 链接最常见）
    return {"kind": "wiki", "token": segs[-1].split("?")[0] if segs else ""}


def _fail(stage: str, code, msg: str, extra: dict | None = None) -> dict:
    d = {"ok": False, "stage": stage, "code": code, "msg": msg}
    if extra:
        d.update(extra)
    if stage == "permission":
        d["guide"] = GUIDE
    return d


def read(s: str) -> dict:
    """读一个飞书链接（/wiki/… 或 /docx/…）→ 正文纯文本。

    返回:
      成功  {ok:true, kind, obj_type, title, token, chars, text}
      失败  {ok:false, stage:"permission"|"not_found"|"no_credential"|"unsupported"|"api_error",
             code, msg, [guide]}
    """
    env = _load_env()
    tk = _tenant_token(env)
    if not tk:
        return _fail("no_credential", -1,
                      "没有飞书应用凭证（FEISHU_APP_ID/SECRET）→ 机器人身份都没法用")
    p = parse_link(s)
    if not p["token"]:
        return _fail("unsupported", -1, "看不懂这个链接：%s" % s)
    kind, token = p["kind"], p["token"]
    title, obj_type, obj_token = "", "", ""
    if kind == "wiki":
        r = _api("/wiki/v2/spaces/get_node?token=%s" % urllib.parse.quote(token), token=tk)
        if r.get("code") != 0:
            c = r.get("code")
            if c in PERMISSION_CODES:
                return _fail("permission", c, str(r.get("msg"))[:200],
                             {"hint": "知识库节点无权访问"})
            return _fail("api_error", c, str(r.get("msg"))[:200])
        node = (r.get("data") or {}).get("node") or {}
        title = node.get("title") or ""
        obj_type = node.get("obj_type") or ""
        obj_token = node.get("obj_token") or ""
        if obj_type != "docx":
            return _fail("unsupported", 0,
                         "这个 %s 节点是 %s 类型（不是 docx）—— 本工具只读文档正文" % (kind, obj_type),
                         {"obj_type": obj_type, "obj_token": obj_token})
    else:  # docx
        obj_token = token
        obj_type = "docx"

    r = _api("/docx/v1/documents/%s/raw_content" % obj_token, token=tk)
    if r.get("code") != 0:
        c = r.get("code")
        if c in PERMISSION_CODES:
            return _fail("permission", c, str(r.get("msg"))[:200], {"obj_token": obj_token})
        return _fail("api_error", c, str(r.get("msg"))[:200])
    text = (r.get("data") or {}).get("content") or ""
    if not title:
        r2 = _api("/docx/v1/documents/%s" % obj_token, token=tk)
        title = ((r2.get("data") or {}).get("document") or {}).get("title") or ""
    return {"ok": True, "kind": kind, "obj_type": obj_type, "title": title,
            "token": obj_token, "chars": len(text), "text": text}


def selftest() -> int:
    """不联网的自检：parse_link 的几种写法 + GUIDE 非空。"""
    cases = {
        "https://my.feishu.cn/wiki/WbzbwfjzQizP8dkhBCycEOoAnjG": ("wiki", "WbzbwfjzQizP8dkhBCycEOoAnjG"),
        "https://x.feishu.cn/wiki/ABC123?from=from_copylink": ("wiki", "ABC123"),
        "https://x.feishu.cn/docx/DocTOKEN999": ("docx", "DocTOKEN999"),
        "DocTOKEN999": ("wiki", "DocTOKEN999"),
    }
    bad = []
    for u, want in cases.items():
        g = parse_link(u)
        if (g["kind"], g["token"]) != want:
            bad.append((u, g, want))
    ok = not bad and len(GUIDE) >= 3
    print(json.dumps({"ok": ok, "cases": len(cases), "bad": bad[:3]}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    args = [a for a in sys.argv[1:] if a != "--json"]
    if not args:
        print("用法: feishu_read.py <url|token> [--json] | --selftest", file=sys.stderr)
        sys.exit(2)
    out = read(args[0])
    if out.get("ok"):
        if "--json" in sys.argv:
            print(json.dumps(out, ensure_ascii=False))
        else:
            print(json.dumps({k: v for k, v in out.items() if k != "text"}, ensure_ascii=False))
            print(out["text"][:8000])
    else:
        print(json.dumps(out, ensure_ascii=False))
    sys.exit(0 if out.get("ok") else 1)
