#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""质检批注（阶段二 R1，2026-12-17）—— 把「每次出稿的逐章质检评价与修改建议」以飞书全文评论（批注）形式发到在线文档。

依据：流程文件模板「业务定义」章节批注（AI质检批注示例）：
  1) 初稿完成 → 在每个章节标题给出本章节内容的质检评价与修改建议（批注）
  2) 用户可直接改文档或批注回复
  3) AI 依据用户改动/批注 → 整体刷新校准 → 对应章节再追加质检评价
  4) 用户批准定版 → 封板并完成所有批注 → 清洁版定版文件
飞书开放 API 限制（2026-12-17 自测）：能建的是「全文评论」（is_whole=true）；不能建划词局部评论，也不能回复评论。
因此每章 = 一条全文评论，正文以【章节名】开头；定版用 PATCH is_solved 解决。

用法：
  python quality_annotate.py --doc <docx_token> --items <items.json> [--state <quality_comments.json>]
  python quality_annotate.py --doc <docx_token> --solve [--state ...]
items.json： [{"chapter":"1、业务定义与适用范围","evaluation":"…","suggestion":"…"}, …]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path


def _token_env():
    env = {}
    for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if env.get("FEISHU_APP_ID") and env.get("FEISHU_APP_SECRET"):
        return env
    try:
        import read_online_doc as R
        d = R._load_env()
        if d:
            return d
    except Exception:
        pass
    return env


def _call(method, path, body=None, tk=None):
    url = "https://open.feishu.cn/open-apis" + path
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    if tk:
        h["Authorization"] = "Bearer " + tk
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"code": -1, "msg": "http %s" % e.code}


def tenant_token(env):
    r = _call("POST", "/auth/v3/tenant_access_token/internal", {"app_id": env.get("FEISHU_APP_ID", ""), "app_secret": env.get("FEISHU_APP_SECRET", "")})
    return r.get("tenant_access_token")


def _state_path(arg):
    if arg:
        return Path(arg)
    root = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or os.getcwd()
    return Path(root) / "data" / "quality_comments.json"


def load_state(p: Path):
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": 1, "rounds": [], "comments": []}


def save_state(p: Path, st):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def annotate(tk, doc, items, st, p):
    now = datetime.now().isoformat(timespec="seconds")
    created, failed, skipped = [], [], []
    # 幂等去重（2026-12-17 实测：重复 deliver / 测试沙箱会把同一批批注重复发到线上文档 → 105 条里 98 条是重复）
    # 同一正文（评价+建议）已在 state.comments 里 → 跳过；文本变了才是「追评」（新批注）。
    seen = set()
    for c in st.get("comments") or []:
        t = str(c.get("text") or "").strip()
        # 幂等只在「同一份文档」内生效：模板克隆发布后 doc_token 变新，新文档必须重新发批注
        if t and str(c.get("doc") or "") == doc:
            seen.add(t)
    for it in items:
        chapter = str(it.get("chapter") or "").strip()
        ev = str(it.get("evaluation") or "").strip()
        sg = str(it.get("suggestion") or "").strip()
        if not chapter:
            continue
        text = "【%s】质检评价：%s" % (chapter, ev)
        if sg:
            text += "；修改建议：%s" % sg
        if text in seen:
            skipped.append(chapter)
            continue
        body = {"reply_list": {"replies": [{"content": {"elements": [{"type": "text_run", "text_run": {"text": text}}]}}]}}
        r = _call("POST", "/drive/v1/files/%s/comments?file_type=docx" % doc, body, tk)
        cid = (r.get("data") or {}).get("comment_id")
        if r.get("code") == 0 and cid:
            rec = {"chapter": chapter, "comment_id": cid, "doc": doc, "text": text, "at": now, "solved": False}
            st["comments"].append(rec)
            seen.add(text)
            created.append(cid)
        else:
            failed.append({"chapter": chapter, "code": r.get("code"), "msg": str(r.get("msg"))[:160]})
    st["rounds"].append({"at": now, "doc": doc, "created": created, "failed": failed})
    save_state(p, st)
    return {"ok": not failed, "created": created, "failed": failed, "skipped": len(skipped), "state": str(p)}


def _list_comments(tk, doc):
    out, pt = [], ""
    for _ in range(30):
        q = "/drive/v1/files/%s/comments?file_type=docx&page_size=50" % doc
        if pt:
            q += "&page_token=" + urllib.parse.quote(pt)
        j = _call("GET", q, None, tk)
        d = j.get("data") or {}
        out += d.get("items") or []
        if not d.get("has_more"):
            break
        pt = d.get("page_token") or ""
    return out


def _ctext(c):
    try:
        return c["reply_list"]["replies"][0]["content"]["elements"][0]["text_run"]["text"]
    except Exception:
        return ""


def prune_dupes(tk, doc, st, p):
    """重复批注清理：同正文的多余批注标 is_solved（保留 state 在册的那条；飞书无删除评论 API，删除会 404）。"""
    items = _list_comments(tk, doc)
    known = {str(c.get("comment_id")): c for c in st.get("comments") or [] if c.get("comment_id")}
    seen, solved, failed = set(), [], []
    for c in items:
        if str(c.get("comment_id") or "") in known:
            t = _ctext(c).strip()
            if t:
                seen.add(t)
    for c in items:
        cid = str(c.get("comment_id") or "")
        t = _ctext(c).strip()
        if not t or c.get("is_solved"):
            continue
        if t in seen and cid not in known:
            r = _call("PATCH", "/drive/v1/files/%s/comments/%s?file_type=docx" % (doc, cid),
                      {"is_solved": True}, tk)
            if r.get("code") == 0:
                solved.append(cid)
            else:
                failed.append({"comment_id": cid, "code": r.get("code"), "msg": str(r.get("msg"))[:120]})
        else:
            seen.add(t)
    st["rounds"].append({"at": datetime.now().isoformat(timespec="seconds"), "doc": doc,
                         "pruned_solved": len(solved), "failed": failed})
    save_state(p, st)
    return {"ok": not failed, "solved_dupes": len(solved), "failed": failed, "total_comments": len(items)}


def solve(tk, doc, st, p):
    done, failed = [], []
    for c in st.get("comments", []):
        if c.get("solved"):
            continue
        r = _call("PATCH", "/drive/v1/files/%s/comments/%s?file_type=docx" % (doc, c["comment_id"]), {"is_solved": True}, tk)
        if r.get("code") == 0:
            c["solved"] = True
            done.append(c["comment_id"])
        else:
            failed.append({"comment_id": c["comment_id"], "code": r.get("code"), "msg": str(r.get("msg"))[:120]})
    st["rounds"].append({"at": datetime.now().isoformat(timespec="seconds"), "doc": doc, "solved": done, "failed": failed})
    save_state(p, st)
    return {"ok": not failed, "solved": done, "failed": failed}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", required=True)
    ap.add_argument("--items", default="")
    ap.add_argument("--state", default="")
    ap.add_argument("--solve", action="store_true")
    ap.add_argument("--prune-dupes", action="store_true")
    a = ap.parse_args()
    env = _token_env()
    tk = tenant_token(env)
    if not tk:
        print(json.dumps({"ok": False, "error": "no tenant token"}, ensure_ascii=False)); sys.exit(1)
    p = _state_path(a.state)
    st = load_state(p)
    if a.prune_dupes:
        res = prune_dupes(tk, a.doc, st, p)
    elif a.solve:
        res = solve(tk, a.doc, st, p)
    else:
        items = json.loads(Path(a.items).read_text(encoding="utf-8"))
        res = annotate(tk, a.doc, items, st, p)
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
