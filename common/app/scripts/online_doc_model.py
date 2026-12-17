#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2（ADR-001 online-first）：在线文档 → 规范模型。

在线 docx = 唯一事实源。本模块读 docx blocks（分页）→ 规范化模型：
  {doc, title, chapters:[{title, level, paragraphs:[...], tables:[{rows:[[cell,...]], cols}]}],
   images:n, block_count}
后续：规则校验（C1–C3 等）、在线直出 patch 都以此模型为权威输入（替代数据根 doc_content.json/xlsx）。

用法：
  python online_doc_model.py --doc <docx_token> [--out model.json]
  不带 --doc 时：读 data/registry.json 取当前流程的 doc token。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _creds():
    env = {}
    for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if env.get("FEISHU_APP_ID"):
        return env
    try:
        import read_online_doc as R
        d = R._load_env()
        if d:
            return d
    except Exception:
        pass
    return env


def _post(path, body):
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _get(path, tk):
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + path, headers={"Authorization": "Bearer " + tk})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def tenant(e):
    return _post("/auth/v3/tenant_access_token/internal",
                 {"app_id": e.get("FEISHU_APP_ID", ""), "app_secret": e.get("FEISHU_APP_SECRET", "")}).get("tenant_access_token")


def fetch_blocks(doc, tk):
    out, pt = [], None
    for _ in range(60):
        q = "/docx/v1/documents/%s/blocks?page_size=500&document_revision_id=-1" % doc
        if pt:
            q += "&page_token=" + urllib.parse.quote(pt)
        r = _get(q, tk)
        d = r.get("data") or {}
        out += d.get("items") or []
        if not d.get("has_more"):
            break
        pt = d.get("page_token")
    return out


def _text(node):
    """从 block 的文本字段（heading1/text/... 的 elements）取纯文本。"""
    if not isinstance(node, dict):
        return ""
    els = node.get("elements") or []
    parts = []
    for e in els:
        if isinstance(e, dict):
            tr = e.get("text_run") or {}
            if tr.get("content"):
                parts.append(tr["content"])
            elif e.get("mention_doc"):
                parts.append((e.get("mention_doc") or {}).get("title", ""))
    return "".join(parts)


def _block_text(b):
    bt = b.get("block_type")
    keymap = {2: "text", 3: "heading1", 4: "heading2", 5: "heading3"}
    k = keymap.get(bt)
    return _text(b.get(k) or {}) if k else ""


def build_model(doc, tk):
    bs = fetch_blocks(doc, tk)
    by = {b["block_id"]: b for b in bs}
    root = next((b for b in bs if b.get("block_type") == 1), None)
    title = ""
    chapters = []
    cur = None
    images = 0

    def table_rows(t):
        cells = (t.get("table") or {}).get("cells") or []
        prop = (t.get("table") or {}).get("property") or {}
        cols = int(prop.get("column_size") or 0) or 1
        vals = []
        for cid in cells:
            cb = by.get(cid) or {}
            txts = []
            for kid in cb.get("children") or []:
                kb = by.get(kid) or {}
                tt = _block_text(kb)
                if tt.strip():
                    txts.append(tt.strip())
            vals.append("\n".join(txts))
        rows = [vals[i:i + cols] for i in range(0, len(vals), cols)]
        return {"rows": rows, "cols": cols}

    def walk(bid):
        nonlocal cur, images
        b = by.get(bid)
        if not b:
            return
        bt = b.get("block_type")
        if bt in (3, 4, 5):
            t = _block_text(b).strip()
            if t:
                cur = {"title": t, "level": bt - 2, "paragraphs": [], "tables": []}
                chapters.append(cur)
            return
        if bt == 2:
            t = _block_text(b).strip()
            if t and cur is not None:
                cur["paragraphs"].append(t)
            return
        if bt == 31:
            if cur is not None:
                cur["tables"].append(table_rows(b))
            return
        if bt == 27:
            images += 1
            return
        for c in (b.get("children") or []):
            walk(c)

    if root:
        title = _text(root.get("page") or {}) or ""
        for c in root.get("children") or []:
            walk(c)
    return {"doc": doc, "title": title, "chapters": chapters, "images": images, "block_count": len(bs)}


def _doc_from_registry():
    root = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or
                (Path.home() / ".dsh" / "im" / "process-expert-run"))
    p = root / "data" / "registry.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return ""
    _flows = d.get("flows") if isinstance(d, dict) else None
    if isinstance(_flows, dict):
        for v in _flows.values():
            if isinstance(v, dict) and (v.get("doc") or v.get("doc_token")):
                return v.get("doc") or v.get("doc_token")
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc", default="")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    e = _creds()
    tk = tenant(e)
    if not tk:
        print(json.dumps({"ok": False, "error": "no tenant token"}, ensure_ascii=False)); sys.exit(1)
    doc = a.doc or _doc_from_registry()
    if not doc:
        print(json.dumps({"ok": False, "error": "no doc token"}, ensure_ascii=False)); sys.exit(1)
    m = build_model(doc, tk)
    if a.out:
        Path(a.out).write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"ok": True, "doc": doc, "title": m["title"], "chapters": [c["title"] for c in m["chapters"]],
                      "tables": sum(len(c["tables"]) for c in m["chapters"]), "images": m["images"],
                      "block_count": m["block_count"], "out": a.out}, ensure_ascii=False))


if __name__ == "__main__":
    main()
