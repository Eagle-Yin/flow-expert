# -*- coding: utf-8 -*-
"""REQ-68 模板克隆：流程文件文档从 wiki《流程文件模版》docx 建副本 → 只填内容（不改格式）。

实测（2026-12-17）：copy 模板保留 6 表列宽/表头/字号/合并；PATCH update_text_elements 改文字/单元格；
insert_table_row / delete_table_rows 增删行 —— 均 code 0。
本模块只做「模板克隆 + 内容写入」两件事；**不设任何列宽/样式常量**（格式由模板副本自带）。
"""
import json
import os
import sys
import time
import urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import sheet_from_template as sft  # noqa: E402

TPL_DOCX = "QGUodU29no1DcAxP05QcwfF5ntf"     # wiki ZqoTw… → 《流程文件模版》docx
TPL_SHEET = "XOjmsIxblhQuOetLFYscX7xXnuJ"    # wiki KPSBw… → 《流程支撑文件》sheet


def _ok(r, what=""):
    if not isinstance(r, dict) or r.get("code") not in (0, None):
        raise SystemExit("TEMPLATE_CLONE_FAIL %s: %s" % (what, json.dumps(r, ensure_ascii=False)[:300]))
    return r


def copy_template(name):
    """把《流程文件模版》docx 复制成新文档（格式原样继承）。返回 (doc_token, url)。"""
    r = _ok(sft.api("/drive/v1/files/%s/copy" % TPL_DOCX,
                    {"name": name, "folder_token": sft.folder(), "type": "docx"}, token=sft.tok()), "copy")
    f = (r.get("data") or {}).get("file") or {}
    return f.get("token"), f.get("url") or ("https://my.feishu.cn/docx/" + str(f.get("token")))


def delete_doc(doc):
    return sft.api("/drive/v1/files/%s?type=docx" % doc, token=sft.tok(), method="DELETE")


def blocks(doc):
    """全部 block（分页）。返回 list。"""
    items, pt = [], ""
    for _ in range(30):
        q = "/docx/v1/documents/%s/blocks?page_size=500" % doc
        if pt:
            q += "&page_token=" + urllib.parse.quote(pt)
        j = _ok(sft.api(q, token=sft.tok()), "blocks")
        dd = j.get("data") or {}
        items += dd.get("items") or []
        if not dd.get("has_more"):
            break
        pt = dd.get("page_token") or ""
    return items


def byid(items):
    return {b["block_id"]: b for b in items}


_TXT_KEYS = ("text", "heading1", "heading2", "heading3", "heading4", "heading5", "heading6",
             "heading7", "heading8", "heading9", "bullet", "ordered", "quote", "code", "callout")


def btext(b):
    for k in _TXT_KEYS:
        v = b.get(k)
        if v and v.get("elements"):
            return "".join(e.get("text_run", {}).get("content", "") for e in v["elements"])
    return ""


def root_children(doc, B):
    return list((B[doc].get("children") or []))


def get_table(doc, B, table_id):
    """表 → (row_size, column_size, widths, cells, cell_texts)。cells: row-major cell block ids。"""
    pr = ((B[table_id].get("table") or {}).get("property") or {})
    cells = (B[table_id].get("table") or {}).get("cells") or []
    rs, cs = pr.get("row_size"), pr.get("column_size")
    texts = []
    for cid in cells:
        cb = B.get(cid) or {}
        s = "".join(btext(B.get(k, {})) for k in (cb.get("children") or []))
        texts.append(s)
    return rs, cs, list(pr.get("column_width") or []), cells, texts


def set_text(doc, bid, text):
    return _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, bid), token=sft.tok(), method="PATCH",
                       data={"update_text_elements": {"elements": [{"text_run": {"content": text}}]}}), "set_text")


def set_cell(doc, B, cell_id, text):
    """把表格单元格的文字块内容替换为 text（只改第一个文字子块）。"""
    cb = B.get(cell_id) or {}
    kids = list(cb.get("children") or [])
    first = None
    for k in kids:
        kb = B.get(k) or {}
        if btext(kb) or kb.get("block_type") in (2, 12, 13, 14, 15, 16, 17, 18, 19):
            first = k
            break
    if first is not None:
        set_text(doc, first, text)
        # 模板单元格可能是多个文字子块（如 ["002","推荐提名"]）→ 其余子块必须清空，否则残留旧字
        for k in kids:
            if k != first and btext(B.get(k, {})):
                set_text(doc, k, "")
        return
    # 没有文字子块 → 新建
    _ok(sft.api("/docx/v1/documents/%s/blocks/%s/children" % (doc, cell_id), token=sft.tok(), method="POST",
                data={"children": [{"block_type": 2, "text": {"elements": [{"text_run": {"content": text}}]}}]}), "add_cell_text")


def insert_row(doc, table_id, row_index):
    return _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, table_id), token=sft.tok(), method="PATCH",
                       data={"insert_table_row": {"row_index": row_index}}), "insert_row")


def delete_rows(doc, table_id, start, end):
    return _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, table_id), token=sft.tok(), method="PATCH",
                       data={"delete_table_rows": {"row_start_index": start, "row_end_index": end}}), "delete_rows")


def set_rows(doc, table_id, rows, skip=()):
    """把表调整为 len(rows) 行并逐格写内容（rows: [[str...], ...] 含表头）。
    skip: 不写的列号集合（如合并区/公式列）。返回 (rows_now, cols_now)。"""
    B = byid(blocks(doc))
    rs, cs, w, cells, texts = get_table(doc, B, table_id)
    n = len(rows)
    if n > rs:
        for i in range(n - rs):
            insert_row(doc, table_id, rs + i)
            time.sleep(0.25)
    elif n < rs:
        delete_rows(doc, table_id, n, rs)
        time.sleep(0.5)
    if n != rs:
        time.sleep(0.8)
        B = byid(blocks(doc))
        rs, cs, w, cells, texts = get_table(doc, B, table_id)
    for r in range(min(n, rs)):
        for c in range(min(cs, len(rows[r]))):
            if c in skip:
                continue
            val = rows[r][c]
            if val is None:
                continue
            idx = r * cs + c
            if idx < len(texts) and texts[idx] != val:
                set_cell(doc, B, cells[idx], val)
    return rs, cs


# ── 内容来源（数据根）──────────────────────────────────────────────────────

def _data_root():
    from _paths import data_dir
    return str(data_dir("data").parent)


def load_content():
    root = _data_root()
    dc = json.load(open(os.path.join(root, "data", "doc_content.json"), encoding="utf-8"))
    return dc


def kcp_rows(dc):
    """§2 关键风险控制点表（模板表头 4 列：活动编号/活动名称/质量与风险控制要求/配套PPI）。"""
    rows = [["活动编号", "活动名称", "质量与风险控制要求", "配套PPI"]]
    for rc in dc.get("risk_controls") or []:
        reqs = list(rc.get("requirements") or [])
        body = "\n".join("%d、%s" % (i + 1, x) for i, x in enumerate(reqs))
        kpi = "、".join(rc.get("kpi") or [])
        ppi = ("配套指标：%s。%s" % (kpi, rc.get("kpi_note") or "")).strip()
        rows.append([rc.get("code") or "", rc.get("activity") or "", body, ppi])
    return rows


def xlsx_table(name):
    """读 assets/流程文件模版.xlsx 的一张内容表 → [[str,...],...]（含表头行）。只取内容，不取样式。"""
    from openpyxl import load_workbook
    root = _data_root()
    wb = load_workbook(os.path.join(root, "assets", "流程文件模版.xlsx"), data_only=True)
    ws = wb[name]
    out = []
    for r in ws.iter_rows(values_only=True):
        out.append(["" if c is None else (c.strftime("%Y-%m-%d") if hasattr(c, "strftime") else str(c).strip())
                    for c in r])
    return out


def template_header(doc, B, table_id):
    rs, cs, w, cells, texts = get_table(doc, B, table_id)
    return texts[:cs]
