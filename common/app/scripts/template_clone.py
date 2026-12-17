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

# 连接复用：urllib 每调一次都重新握手（~0.4s/次 × ~100 次）；requests.Session 长连接把整篇填充压进 MCP 超时内。
import requests as _rq  # noqa: E402
import threading as _th  # noqa: E402
from concurrent.futures import ThreadPoolExecutor as _TPE  # noqa: E402

_TLS = _th.local()


def _sess():
    s = getattr(_TLS, "s", None)
    if s is None:
        s = _rq.Session()
        _TLS.s = s
    return s


def _par(fn, items, workers=2):
    """并发跑独立的 PATCH（插行/列、改宽），把 88 次串行往返压下来。"""
    items = list(items)
    if len(items) <= 1:
        return [fn(x) for x in items]
    with _TPE(max_workers=workers) as ex:
        return list(ex.map(fn, items))


def _sess_api(path, data=None, token=None, method=None):
    url = "https://open.feishu.cn/open-apis" + path
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = "Bearer " + token
    m = (method or ("POST" if data is not None else "GET")).upper()
    last = None
    for attempt in range(6):
        try:
            r = _sess().request(m, url, json=(data if data is not None else None), headers=headers, timeout=90)
            last = r.json()
        except Exception as e:  # noqa: BLE001
            last = {"code": -1, "msg": str(e)[:200]}
        # 飞书限流（99991400 request trigger frequency limit）：退避重试（1.5s, 3s, 4.5s…）
        if isinstance(last, dict) and (last.get("code") in (99991400, -1)
                                       or "frequency limit" in str(last.get("msg") or "")):
            import time as _tt
            _tt.sleep(1.5 * (attempt + 1))
            continue
        return last
    return last


sft.api = _sess_api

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


def set_texts_batch(doc, pairs, chunk=100):
    """批量改文字：pairs=[(block_id, text)] → PATCH /blocks/batch_update（每批 100）。
    逐格 PATCH 太慢（整篇 ~6-7 分钟 > MCP 调用超时）→ 批量写。"""
    for i in range(0, len(pairs), chunk):
        reqs = [{"block_id": bid, "update_text_elements": {"elements": [{"text_run": {"content": text}}]}}
                for bid, text in pairs[i:i + chunk]]
        _ok(sft.api("/docx/v1/documents/%s/blocks/batch_update" % doc, token=sft.tok(), method="PATCH",
                    data={"requests": reqs}), "batch_update")


def _cell_pairs(B, cell_id, text):
    """单元格 → 要写的 [(bid, text)]：只写首子块；多余有字子块由 _clean_extra 直接删除（不留空段）。"""
    cb = B.get(cell_id) or {}
    kids = list(cb.get("children") or [])
    first = None
    for k in kids:
        kb = B.get(k) or {}
        if btext(kb) or kb.get("block_type") in (2, 12, 13, 14, 15, 16, 17, 18, 19):
            first = k
            break
    if first is None:
        return None
    return [(first, text)]


def _clean_extra(doc, B, cell_id):
    """模板单元格常带多个文字子块（如 ["002","推荐提名"]）→ 除首块外有字子块必须**删除**，
    不能 set_text("")（会留下空段落 → 文档里"多处空白"，2026-12-17 用户实测 REQ-70）。"""
    kids = list((B.get(cell_id) or {}).get("children") or [])
    first = None
    for k in kids:
        kb = B.get(k) or {}
        if btext(kb) or kb.get("block_type") in (2, 12, 13, 14, 15, 16, 17, 18, 19):
            first = k
            break
    extra = [i for i, k in enumerate(kids) if k != first]      # 其余子块一律删（含空的）
    for i in sorted(extra, reverse=True):
        sft.api("/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, cell_id),
                token=sft.tok(), method="DELETE", data={"start_index": i, "end_index": i + 1})
    return len(extra)


def _sweep_cells(doc):
    """收尾清扫：任何仍 >1 个子块的表格单元格 → 合并全文进首块、删其余块（消除空段/多段留白）。"""
    B = byid(blocks(doc))
    n = 0
    for bid, b in B.items():
        if b.get("block_type") != 32:
            continue
        kids = list(b.get("children") or [])
        if len(kids) <= 1:
            continue
        # 多个子块 = 原来的多段 → 合并进首块时用换行连接（保住"多段落"，D-12b），空块不参与
        full = "\n".join(t for t in (btext(B.get(k, {})) for k in kids) if t.strip())
        set_text(doc, kids[0], full)
        for i in range(len(kids) - 1, 0, -1):
            sft.api("/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, bid),
                    token=sft.tok(), method="DELETE", data={"start_index": i, "end_index": i + 1})
        n += 1
    return n


def _split_multiline(doc):
    """收尾：单子块但文本含换行的表格单元格 → 按行拆成多个段落子块（保住「多段落/换行」D-12b），
    不产生空段。返回新增的段落块数。"""
    B = byid(blocks(doc))
    n = 0
    for bid, b in B.items():
        if b.get("block_type") != 32:
            continue
        kids = list(b.get("children") or [])
        if len(kids) != 1:
            continue
        txt = btext(B.get(kids[0], {}))
        if "\n" not in txt:
            continue
        lines = txt.split("\n")
        set_text(doc, kids[0], lines[0])
        rest = [{"block_type": 2, "text": {"elements": [{"text_run": {"content": ln}}]}}
                for ln in lines[1:] if ln.strip()]
        if rest:
            sft.api("/docx/v1/documents/%s/blocks/%s/children" % (doc, bid), token=sft.tok(), method="POST",
                    data={"children": rest})
            n += len(rest)
    return n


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
        # 模板单元格可能是多个文字子块 → 其余有字子块直接删除（不留空段）
        _clean_extra(doc, B, cell_id)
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


def set_rows(doc, table_id, rows, skip=(), B0=None):
    """把表调整为 len(rows) 行并逐格写内容（rows: [[str...], ...] 含表头）。
    skip: 不写的列号集合（如合并区/公式列）。返回 (rows_now, cols_now)。"""
    B = B0 if B0 is not None else byid(blocks(doc))
    rs, cs, w, cells, texts = get_table(doc, B, table_id)
    n = len(rows)
    if n > rs:
        # 注意：insert_table_row 进 batch_update 不稳定（1770001 invalid）；并发插行也不允许（1770026）→ 逐行 PATCH
        for i in range(n - rs):
            insert_row(doc, table_id, rs + i)
            time.sleep(0.03)
    elif n < rs:
        delete_rows(doc, table_id, n, rs)
        time.sleep(0.1)
    if n != rs:
        time.sleep(0.2)
        B = byid(blocks(doc))
        rs, cs, w, cells, texts = get_table(doc, B, table_id)
    _todo = []
    _delc = []
    for r in range(min(n, rs)):
        for c in range(min(cs, len(rows[r]))):
            if c in skip:
                continue
            val = rows[r][c]
            if val is None:
                continue
            idx = r * cs + c
            if idx < len(texts) and texts[idx] != val:
                _p = _cell_pairs(B, cells[idx], val)
                if _p is None:
                    set_cell(doc, B, cells[idx], val)
                else:
                    _todo.extend(_p)
                    _delc.append(cells[idx])
    if _todo:
        set_texts_batch(doc, _todo)
    for _cid in _delc:
        _clean_extra(doc, B, _cid)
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


# ── 整篇填充（S2 PoC 的正式实现；只填内容，格式=模板副本自带）────────────────


def _api_patch(doc, bid, payload):
    return _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, bid), token=sft.tok(), method="PATCH",
                       data=payload), "patch")


def _delete_child(doc, start):
    return sft.api("/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, doc), token=sft.tok(),
                   method="DELETE", data={"start_index": start, "end_index": start + 1})


def _upload_image(block_id, name, blob):
    import requests
    r = requests.post("https://open.feishu.cn/open-apis/drive/v1/medias/upload_all",
                      headers={"Authorization": "Bearer " + sft.tok()},
                      files={"file": (name, blob, "image/png")},
                      data={"file_name": name, "parent_type": "docx_image",
                            "parent_node": block_id, "size": str(len(blob))}, timeout=180)
    return r.json()["data"]["file_token"]


def _scene_fill(doc, tid, B0=None):
    """场景清单表 7 活动列 → 按 xlsx 活动数扩列（合并区内插列，合并自动扩）。"""
    import time as _t
    S = xlsx_table("流程场景清单")
    n_act = len(S[1]) - 4
    B = B0 if B0 is not None else byid(blocks(doc))
    pr = B[tid]["table"]["property"]
    cur = pr["column_size"] - 4
    for _ in range(n_act - cur):
        # 并发插列会撞（同一 index 5 的并发 insert_table_column → 返回非 JSON）→ 顺序
        _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, tid), token=sft.tok(), method="PATCH",
                    data={"insert_table_column": {"column_index": 5}}), "insert_col")
        _t.sleep(0.03)
    _t.sleep(0.1)
    B = byid(blocks(doc))
    _w_now = (B[tid]["table"]["property"].get("column_width") or [])
    for i in range(4, 4 + n_act):
        if i < len(_w_now) and _w_now[i] == 76:
            continue                                # 已是 76 的列不重复下发（省调用）
        # 注意：update_table_property 不能进 batch_update（1770001 invalid）→ 逐列 PATCH
        _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, tid), token=sft.tok(), method="PATCH",
                    data={"update_table_property": {"column_width": 76, "column_index": i}}), "col_width")
    _t.sleep(0.08)
    rs0 = B[tid]["table"]["property"]["row_size"]
    # 场景表刚插过列/改过宽 → batch 增行 1770001 invalid；逐行 PATCH（只 2 行）
    for i in range(len(S) - rs0):
        _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, tid), token=sft.tok(), method="PATCH",
                    data={"insert_table_row": {"row_index": rs0 + i}}), "insert_row_scene")
        _t.sleep(0.03)
    _t.sleep(0.3)
    B = byid(blocks(doc))
    pr = B[tid]["table"]["property"]
    rs, cs, w, cells, texts = get_table(doc, B, tid)
    mat = [[str(S[0][c] or "") for c in range(cs)],
           [""] * 4 + [str(S[1][c] or "") for c in range(4, cs)],
           ["", "", str(S[1][2] or ""), str(S[1][3] or "")] + [str(S[2][c] or "") for c in range(4, cs)]]
    for r in range(3, rs):
        mat.append([str(S[r][c] or "") for c in range(cs)])
    mg = pr.get("merge_info") or []
    _todo = []
    _delc = []
    for r in range(rs):
        for c in range(cs):
            idx = r * cs + c
            m = mg[idx] if idx < len(mg) else {}
            if m.get("col_span", 1) == 0 or m.get("row_span", 1) == 0:
                continue
            val = mat[r][c].strip()
            if texts[idx] != val:
                _p = _cell_pairs(B, cells[idx], val)
                if _p is None:
                    set_cell(doc, B, cells[idx], val)
                else:
                    _todo.extend(_p)
                    _delc.append(cells[idx])
    if _todo:
        set_texts_batch(doc, _todo)
    for _cid in _delc:
        _clean_extra(doc, B, _cid)
    # 模板语义：上游触发业务列相同值相邻合并（常规两行模板已有 C4:C5；战略两行补 C6:C7）
    rows_c = [r for r in range(3, rs)]
    for a, b in zip(rows_c, rows_c[1:]):
        if mat[a][2] and mat[a][2] == mat[b][2] and b == a + 1:
            _ok(sft.api("/docx/v1/documents/%s/blocks/%s" % (doc, tid), token=sft.tok(), method="PATCH",
                        data={"merge_table_cells": {"row_start_index": a, "row_end_index": b + 1,
                                                    "column_start_index": 2, "column_end_index": 3}}), "merge_c")


def fill_document(doc, flow_name=""):
    """把数据根内容填进已 copy 的模板副本（§1 正文/§2 KCP/§3.1 场景/§3.2 图/§4 角色/§5 L5/§6 指标/§7.1 链接）。
    返回回读摘要 dict。只写内容，不设任何格式常量。"""
    import time as _t
    root = _data_root()
    dc = load_content()
    links = json.load(open(os.path.join(root, "data", "links.json"), encoding="utf-8")).get("files") or {}
    B = byid(blocks(doc))
    ch = root_children(doc, B)
    set_text(doc, ch[1], dc.get("biz_definition") or "")
    set_text(doc, ch[2], dc.get("scope") or "")
    # 删「模板说明」callout（quote_container，含"模板说明，正式文件删除"）
    for i, c in enumerate(ch):
        if (B[c].get("block_type") == 34) and ("模板说明" in " ".join(
                btext(B.get(k, {})) for k in (B[c].get("children") or []))):
            _delete_child(doc, i)
            break
    _t.sleep(0.3)
    B = byid(blocks(doc))
    ch = root_children(doc, B)
    tables = [c for c in ch if B[c].get("block_type") == 31]

    def _hdr(tid):
        return [str(x or "") for x in (template_header(doc, B, tid) or [])]

    def _pick(kw):
        for _t in tables:
            if kw in " ".join(_hdr(_t)):
                return _t
        return None

    # §2 KCP（按表头识别；兼容模板换版：旧版 6 表 / 新版 4 表，不再写死下标）
    _kcp = _pick("质量与风险控制要求") or _pick("活动编号")
    if _kcp:
        set_rows(doc, _kcp, kcp_rows(dc), B0=B)
    # §3.1 旧版模板若还带场景表 → 删（我们只留在线表）；新版模板已无场景表
    _scene = _pick("流程场景")
    if _scene:
        _si = ch.index(_scene)
        _delete_child(doc, _si)
        ch = ch[:_si] + ch[_si + 1:]
        tables = [x for x in tables if x != _scene]
    # §4 §5 §6
    for _kw, _sheet in (("角色职责", "流程角色职责"), ("活动描述", "L5活动说明"), ("指标名称", "流程绩效指标")):
        _tid = _pick(_kw)
        if not _tid:
            continue
        _hdrv = template_header(doc, B, _tid)
        _data = xlsx_table(_sheet)
        set_rows(doc, _tid, [_hdrv] + [r[:len(_hdrv)] for r in _data[1:]], B0=B)
    # §3.2 图：删模板画板(43) → 同位置插 image 块 → 上传 → replace_image（引擎原图）
    # 根级 children 顺序/块 id 未变 → 复用上面的 B/ch 快照（不再整读 blocks）
    bi = [i for i, c in enumerate(ch) if B[c].get("block_type") == 43]
    l4 = dc.get("l4_name") or flow_name
    fig = os.path.join(root, "figures", "3.2-%s.png" % l4)
    if bi and os.path.exists(fig):
        i = bi[0]
        sft.api("/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, doc), token=sft.tok(),
                method="DELETE", data={"start_index": i, "end_index": i + 1})
        _t.sleep(0.3)
        r = _ok(sft.api("/docx/v1/documents/%s/blocks/%s/children" % (doc, doc), token=sft.tok(), method="POST",
                        data={"children": [{"block_type": 27, "image": {}}], "index": i}), "add_image")
        nb = ((r.get("data") or {}).get("children") or [{}])[0].get("block_id")
        blob = open(fig, "rb").read()
        ft = _upload_image(nb, os.path.basename(fig), blob)
        _api_patch(doc, nb, {"replace_image": {"token": ft}})
    # §7.1 链接段（bullet 改成带超链接 text_run）
    url = (links.get("流程支撑文件") or {}).get("url", "")
    if url:
        _done7 = False
        for c in ch:
            if (B[c].get("block_type") == 12 and btext(B[c]).strip()
                    and "mention_doc" in json.dumps(B[c], ensure_ascii=False)):
                el = {"text_run": {"content": "• %s流程支撑文件" % flow_name,
                                   "text_element_style": {"link": {"url": url}}}}
                _api_patch(doc, c, {"update_text_elements": {"elements": [el]}})
                _done7 = True
                break
        if not _done7:
            # 新版模板 7.1 的 bullet 没有 mention_doc → 按标题定位，写文字+超链接
            _h71 = next((i for i, c in enumerate(ch) if B[c].get("block_type") == 4 and "7.1" in btext(B[c])), None)
            if _h71 is not None:
                for c in ch[_h71 + 1:]:
                    if B[c].get("block_type") == 12:
                        el = {"text_run": {"content": "• %s流程支撑文件" % flow_name,
                                           "text_element_style": {"link": {"url": url}}}}
                        _api_patch(doc, c, {"update_text_elements": {"elements": [el]}})
                        break
    # §3.1 场景清单短链：模板「流程场景清单：」bullet 挂超链接 → 在线场景清单（D-11 要两个登记链接都在）
    surl = (links.get("流程场景清单") or {}).get("url", "")
    if surl:
        _done = False
        for c in ch:
            if B[c].get("block_type") == 12 and btext(B[c]).startswith("流程场景清单"):
                el = {"text_run": {"content": btext(B[c]),
                                   "text_element_style": {"link": {"url": surl}}}}
                _api_patch(doc, c, {"update_text_elements": {"elements": [el]}})
                _done = True
                break
        if not _done:
            # 新版模板 3.1 下的 bullet 是空的 → 补「流程场景清单：」文字 + 超链接
            _h31 = next((i for i, c in enumerate(ch) if B[c].get("block_type") == 4 and "3.1" in btext(B[c])), None)
            if _h31 is not None:
                for c in ch[_h31 + 1:]:
                    if B[c].get("block_type") == 12:
                        el = {"text_run": {"content": "流程场景清单：",
                                           "text_element_style": {"link": {"url": surl}}}}
                        _api_patch(doc, c, {"update_text_elements": {"elements": [el]}})
                        break
    _t.sleep(0.4)
    _sweep_cells(doc)
    _split_multiline(doc)
    return readback(doc)


def readback(doc):
    """回读摘要：标题 / 各表 dims+列宽 / 图片数 / 画板数 / 模板说明是否残留。"""
    B = byid(blocks(doc))
    ch = root_children(doc, B)
    tabs = []
    for c in ch:
        if B[c].get("block_type") == 31:
            rs, cs, w, cells, texts = get_table(doc, B, c)
            tabs.append({"rows": rs, "cols": cs, "widths": w})
    _etb = sum(1 for b in B.values() if b.get("block_type") == 2 and not btext(b).strip())
    _mcc = 0
    _bcp = 0
    for b in B.values():
        if b.get("block_type") == 32:
            _kids = b.get("children") or []
            if len(_kids) > 1:
                _mcc += 1
            _ts = [btext(B.get(k, {})) for k in _kids]
            if any(not t.strip() for t in _ts) and any(t.strip() for t in _ts):
                _bcp += 1
    return {"root_children": len(ch),
            "headings": [btext(B[c]) for c in ch if B[c].get("block_type") in (3, 4)],
            "h1": sum(1 for c in ch if B[c].get("block_type") == 3),
            "h2": sum(1 for c in ch if B[c].get("block_type") == 4),
            "tables": tabs,
            "images": sum(1 for c in ch if B[c].get("block_type") == 27),
            "boards": sum(1 for c in ch if B[c].get("block_type") == 43),
            "template_note_left": any("模板说明" in btext(B[c]) for c in ch),
            "empty_text_blocks": _etb, "multi_child_cells": _mcc, "cells_with_blank_para": _bcp}


def build_from_template(name, flow_name=""):
    """copy 模板 docx → fill_document → 返回 (doc_token, url, 回读摘要)。"""
    doc, url = copy_template(name)
    try:
        rb = fill_document(doc, flow_name=flow_name)
    except Exception:
        try:
            delete_doc(doc)
        except Exception:
            pass
        raise
    return doc, url, rb
