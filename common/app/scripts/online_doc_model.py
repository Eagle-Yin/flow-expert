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


_PKMAP = {2: "text", 3: "heading1", 4: "heading2", 5: "heading3"}


def _p_style(b):
    """段落的格式属性（M3.2）：bold / link，取法与 feishu_sync.online_seq 同源。"""
    key = _PKMAP.get(b.get("block_type"))
    els = ((b.get(key) or {}).get("elements") or []) if key else []
    runs = [(e.get("text_run") or {}) for e in els if isinstance(e, dict)]
    ne = [r for r in runs if (r.get("content") or "").strip()]
    bold = bool(ne) and all(bool((r.get("text_element_style") or {}).get("bold")) for r in ne)
    link = ""
    for r in runs:
        lk = ((r.get("text_element_style") or {}).get("link") or {})
        if lk.get("url"):
            link = lk["url"]
            break
    # 导入/接口回读的链接可能是百分号编码（https%3A%2F%2F…）→ 解码成原样 URL；
    # 飞书 PATCH 接受原样 url，而编码后的链接用户点了跳不过去（见 feishu_sync.want_style）。
    if link and "%3a" in link.lower():
        link = urllib.parse.unquote(link)
    return bold, link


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
        vals, aligns = [], []
        for cid in cells:
            cb = by.get(cid) or {}
            txts, als = [], []
            for kid in cb.get("children") or []:
                kb = by.get(kid) or {}
                tt = _block_text(kb)
                if tt.strip():
                    txts.append(tt.strip())
                    key2 = _PKMAP.get(kb.get("block_type"))
                    als.append(((kb.get(key2) or {}).get("style") or {}).get("align") if key2 else None)
            vals.append("\n".join(txts))
            aligns.append(next((a for a in als if a), 1))
        rows = [vals[i:i + cols] for i in range(0, len(vals), cols)]
        arows = [aligns[i:i + cols] for i in range(0, len(aligns), cols)]
        widths = [int(x) for x in (prop.get("column_width") or [])]
        return {"rows": rows, "cols": cols, "align": arows, "widths_px": widths}

    def walk(bid):
        nonlocal cur, images
        b = by.get(bid)
        if not b:
            return
        bt = b.get("block_type")
        if bt in (3, 4, 5):
            t = _block_text(b).strip()
            if t:
                cur = {"title": t, "level": bt - 2, "paragraphs": [], "tables": [], "blocks": []}
                chapters.append(cur)
            return
        if bt == 2:
            t = _block_text(b).strip()
            if t and cur is not None:
                bold, link = _p_style(b)
                cur["paragraphs"].append(t)
                cur["blocks"].append({"kind": "p", "text": t, "bold": bool(bold),
                                      "block_type": bt, "link": link})
            return
        if bt == 31:
            tr = table_rows(b)
            if cur is not None:
                cur["tables"].append(tr)
                cur["blocks"].append({"kind": "tbl", "rows": tr["rows"], "cols": tr["cols"],
                                      "align": tr["align"], "widths_px": tr["widths_px"]})
            return
        if bt == 27:
            images += 1
            if cur is not None:
                cur["blocks"].append({"kind": "img"})
            return
        for c in (b.get("children") or []):
            walk(c)

    if root:
        title = _text(root.get("page") or {}) or ""
        for c in root.get("children") or []:
            walk(c)
    return {"doc": doc, "title": title, "chapters": chapters, "images": images, "block_count": len(bs)}


_WANT_BT = {1: 3, 2: 4, 3: 5}


def want_from_model(model, doc_content=None):
    """M3.2 在线直出：在线模型 → 与 feishu_sync.docx_seq() 同形的 want 序列。

    model       = build_model() 的输出（chapters[].blocks 按文档顺序：p/tbl/img）
    doc_content = doc_content.json（可选）；只用两处：
      · institution_files → 7.2 制度支撑文件的条目（在线没有时补成 p 块，与 render_docx 一致）
      · _links（links.json）→ 在线段落丢了链接时按名称兜底找回 url
    输出项：p {kind,text,bold,block_type,link} / tbl {kind,grid,align,rows,cols,widths_cm} / img {kind}。
    对齐取在线自身的值；列宽取 table_widths 唯一事实源（与 render_docx 同源，四张表按表头识别）。
    """
    from table_widths import (PX_PER_CM, AVAIL_CM, LAND_CM, px2cm,
                              WIDTHS_KCP, WIDTHS_ROLES, WIDTHS_L5, WIDTHS_KPI)
    dc = doc_content or {}
    links = ((dc.get("_links") or {}).get("files") or {}) if isinstance(dc.get("_links"), dict) else {}

    def link_for(text):
        t = (text or "").rstrip()
        for name, ent in links.items():
            if isinstance(ent, dict) and ent.get("url") and t.endswith(str(name)):
                return ent["url"]
        return ""

    out = []
    for c in model.get("chapters") or []:
        title = (c.get("title") or "").strip()
        if not title:
            continue
        bt = _WANT_BT.get(int(c.get("level") or 1), 5)
        out.append({"kind": "p", "text": title, "bold": True, "block_type": bt, "link": ""})
        blocks = c.get("blocks")
        if blocks is None:      # 旧模型（无 blocks 字段）：段落在前、表格在后
            blocks = [{"kind": "p", "text": t} for t in (c.get("paragraphs") or [])]
            blocks += [dict(t, kind="tbl") for t in (c.get("tables") or [])]
        has_inst = False
        for b in blocks:
            k = b.get("kind")
            if k == "p":
                txt = b.get("text") or ""
                if "制度支撑文件" in title:
                    has_inst = True
                out.append({"kind": "p", "text": txt, "bold": bool(b.get("bold")),
                            "block_type": int(b.get("block_type") or 2),
                            "link": b.get("link") or link_for(txt)})
            elif k == "img":
                out.append({"kind": "img"})
            elif k == "tbl":
                rows = b.get("rows") or []
                cols = int(b.get("cols") or (len(rows[0]) if rows else 0))
                grid = [[("" if v is None else str(v)) for v in list(r + [""] * cols)[:cols]] for r in rows]
                al = b.get("align")
                if al:
                    align = [[int(v or 1) for v in list(r + [1] * cols)[:cols]] for r in al]
                else:
                    align = [[1] * cols for _ in rows]
                # 列宽：与 render_docx 同源（table_widths 唯一事实源）。按表头识别四张表；
                # 认不出的表（新表/测试表）退回在线自身列宽 px→cm，不编造常量。
                hdr = grid[0] if grid else []
                h0 = (hdr[0] if hdr else "").strip()
                widths = []
                if cols == 4 and h0 == "活动编号":
                    widths = px2cm(WIDTHS_KCP, AVAIL_CM)
                elif cols == 5 and any("角色名称" in x for x in hdr):
                    widths = px2cm(WIDTHS_ROLES, AVAIL_CM)
                elif cols == 6 and h0 == "编号":
                    widths = px2cm(WIDTHS_L5, AVAIL_CM)
                elif cols == 14 and any("指标名称" in x for x in hdr):
                    widths = px2cm(WIDTHS_KPI, LAND_CM)
                else:
                    wpx = b.get("widths_px") or []
                    if wpx:
                        widths = [w / PX_PER_CM for w in wpx]
                out.append({"kind": "tbl", "grid": grid, "align": align, "rows": len(grid),
                            "cols": cols, "widths_cm": widths})
        if "7.2" in title and not has_inst:
            for n in dc.get("institution_files") or []:
                t = str(n).strip()
                if t:
                    out.append({"kind": "p", "text": "· " + t, "bold": False,
                                "block_type": 2, "link": ""})
    return out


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
