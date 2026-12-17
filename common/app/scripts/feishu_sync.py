# -*- coding: utf-8 -*-
"""一份流程 = 一份飞书文档：首版导入建文档，之后每次出稿都更新那一个 doc_token。

用法:
  python feishu_sync.py --docx rendered/<流程名>流程文件<版本>.docx [--flow <流程名>]
                        [--title <流程名>流程文件] [--version <版本>]
                        [--dry-run] [--replace]

模式（末行 JSON 的 mode 字段）:
  create      注册表没有该流程 → 上传 docx、导入建文档、授权转所有者、记注册表
  patch       已有文档 → 逐块对齐：段落改字、表格改格、增删段落，doc_token 与 URL 不变
  newversion  表格行列变了（服务端建不了宽表、也没有改行列的接口）→ 导入新文档，
              旧文档保留并标记 [旧版]，注册表指针切到新文档

注册表: data/feishu_docs.json   {流程名: {doc,url,title,version,updated}}
"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import argparse
import difflib
import importlib.util
import subprocess
from urllib.parse import quote, unquote
import tempfile
import io
import json
import os
import sys as _sys
_sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sys
import time

import requests
from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = str(skill_home())
BASE = "https://open.feishu.cn/open-apis"
# 数据根：唯一事实源 _paths.data_dir（DATA_ROOT 环境变量，缺省=代码根，向后兼容）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _paths import data_dir  # noqa: E402
REG = os.path.join(data_dir("data"), "feishu_docs.json")
# updated 统一用 ISO 8601（带 T、带秒），与 registry.json 一致。
# 历史缺陷：这里是 "%Y-%m-%d %H:%M"（空格+无秒），而 registry 是
# ISO 带 T。两份注册表的时间格式不同，任何跨表比较（如
# _recent_token 的 at >= best_at 字符串排序）都不可靠。
NOTE = os.path.join(data_dir("data"), "publish_note.json")
sys.path.insert(0, os.path.join(os.path.expanduser("~"), "tools", "md2feishu"))

TXT = {2: "text", 3: "heading1", 4: "heading2", 5: "heading3", 6: "heading4", 7: "heading5",
       8: "heading6", 9: "heading7", 10: "heading8", 11: "heading9", 12: "bullet", 13: "ordered",
       14: "code", 15: "quote", 17: "todo"}


def env():
    """凭证查找：宿主工作区 .env 优先（由 host_paths 解析）。"""
    d = {}
    cands = [os.path.join(HOME, ".env"),
             os.path.join(os.path.expanduser("~"), ".env")]
    for path in cands:
        if not os.path.exists(path):
            continue
        for line in io.open(path, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                d.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return d


def api(method, path, h, **kw):
    r = requests.request(method, BASE + path, headers=h, timeout=180, **kw)
    try:
        return r.json()
    except Exception:
        return {"code": -1, "msg": r.text[:200], "http": r.status_code}


# ---------------------------------------------------------------- 本地 docx 侧

BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"


def norm(s):
    """比较用：去掉所有空白与换行。导入后单元格常被拆成多个段落块，空白不影响内容。"""
    return "".join((s or "").split())


STY2BT = {"Heading1": 3, "Heading2": 4, "Heading3": 5,
          "标题1": 3, "标题2": 4, "标题3": 5}


def docx_seq(path):
    """顶层块序列：[{kind:p|img|tbl, text, bold, block_type, link, grid, rows, cols}]
    block_type 跟着 Word 标题样式走（1→3 二级→4 三级→5），线上才能出现大纲。"""
    doc = Document(path)
    out = []
    for child in doc.element.body.iterchildren():
        tag = child.tag.split("}")[-1]
        if tag == "p":
            if child.findall(".//" + BLIP):
                out.append({"kind": "img"})
                continue
            txt = "".join(t.text or "" for t in child.iter(qn("w:t"))).strip()
            if not txt:
                continue
            pPr = child.find(qn("w:pPr"))
            sty = ""
            if pPr is not None:
                stp = pPr.find(qn("w:pStyle"))
                if stp is not None:
                    sty = stp.get(qn("w:val")) or ""
            bt = STY2BT.get(sty, 2)
            runs = [r for r in Paragraph(child, doc).runs if r.text.strip()]
            bold = bool(runs) and all(r.bold for r in runs)
            link = ""
            hl = child.find(qn("w:hyperlink"))
            if hl is not None:
                rel = doc.part.rels.get(hl.get(qn("r:id")) or "")
                link = getattr(rel, "target_ref", "") or ""
            out.append({"kind": "p", "text": txt, "bold": bold, "block_type": bt, "link": link})
        elif tag == "tbl":
            tb = Table(child, doc)
            grid = []
            align = []
            for row in tb.rows:
                texts, aligns = [], []
                for c in row.cells:
                    texts.append(c.text.strip())
                    # 水平对齐读段落 w:jc（center=居中）。单元格可能有多个段落，取第一个非空段的 jc
                    jc = ""
                    for p in c.paragraphs:
                        pPr = p._p.find(qn("w:pPr"))
                        if pPr is not None:
                            j = pPr.find(qn("w:jc"))
                            if j is not None:
                                jc = j.get(qn("w:val")) or ""
                        if jc:
                            break
                    aligns.append(2 if jc == "center" else 1)
                grid.append(texts)
                align.append(aligns)
            widths = []
            for gc in tb._tbl.tblGrid.findall(qn("w:gridCol")):
                widths.append(int(gc.get(qn("w:w")) or 0) / 20.0 / 72 * 2.54)   # twips → cm
            # 列宽走 docx 里 render_docx 写好的 tblGrid（唯一事实源 table_widths.py 的 WIDTHS_*），
            # 不再按内容字符自适应（那会漂移、且覆盖用户手工调定的列宽）
            out.append({"kind": "tbl", "grid": grid, "align": align, "rows": len(grid),
                        "cols": len(grid[0]) if grid else 0, "widths_cm": widths})
    return out


# ---------------------------------------------------------------- 线上侧

def blocks(h, doc):
    out, pt = [], None
    while True:
        q = "/docx/v1/documents/%s/blocks?page_size=500" % doc
        if pt:
            q += "&page_token=" + pt
        d = api("GET", q, h).get("data") or {}
        out += d.get("items") or []
        pt = d.get("page_token")
        if not d.get("has_more"):
            return out


def online_seq(h, doc):
    bs = blocks(h, doc)
    byid = {b["block_id"]: b for b in bs}
    root = byid.get(doc) or {}
    out, pos = [], []
    for idx, k in enumerate(root.get("children") or []):
        b = byid.get(k) or {}
        bt = b.get("block_type")
        if bt == 27:
            out.append({"kind": "img", "block_id": k})
            pos.append(idx)
        elif bt == 31:
            tb = b.get("table") or {}
            cells = tb.get("cells") or []
            style = tb.get("property") or {}
            cols = style.get("column_size") or 0
            grid = []
            for r in range(style.get("row_size") or 0):
                row = []
                for c in range(cols):
                    idx = r * cols + c
                    cell_id = cells[idx] if idx < len(cells) else None
                    cell = byid.get(cell_id) or {}
                    kids = cell.get("children") or []
                    lines = []
                    aligns = []
                    for cid in kids:
                        cb = byid.get(cid) or {}
                        key = TXT.get(cb.get("block_type"))
                        if key:
                            lines.append("".join((e.get("text_run") or {}).get("content", "")
                                                 for e in ((cb.get(key) or {}).get("elements") or [])))
                            aligns.append(((cb.get(key) or {}).get("style") or {}).get("align"))
                    cell_align = next((a for a in aligns if a), 1)
                    row.append({"text": "\n".join(lines), "ref": cell_id, "n": len(lines),
                                "align": cell_align})
                grid.append(row)
            out.append({"kind": "tbl", "block_id": k, "grid": grid,
                        "rows": style.get("row_size") or 0, "cols": cols})
            pos.append(idx)
        else:
            key = TXT.get(bt)
            if not key:
                continue
            els = (b.get(key) or {}).get("elements") or []
            txt = "".join((e.get("text_run") or {}).get("content", "") for e in els).strip()
            if not txt:
                continue
            st = (els[0].get("text_run") or {}).get("text_element_style") if els else None
            link = ""
            for e in els:
                lk = ((e.get("text_run") or {}).get("text_element_style") or {}).get("link") or {}
                if lk.get("url"):
                    link = lk["url"]; break
            out.append({"kind": "p", "text": txt, "block_id": k, "block_type": bt,
                        "style": st, "link": link})
            pos.append(idx)
    return out, byid, pos


# ---------------------------------------------------------------- 就地更新

def want_style(w):
    st = {}
    if w.get("bold"):
        st["bold"] = True
    if w.get("link"):
        st["link"] = {"url": w["link"]}          # 官方接受原样 url；编码后写成 https%3A%2F%2F 反而跳不过去
    return st or None


def patch_text(h, doc, bid, txt, style=None, align=None):
    run = {"content": txt}
    if style:
        run["text_element_style"] = style
    body = {"update_text_elements": {"elements": [{"text_run": run}]}}
    if align:
        # 水平对齐：1 左 / 2 中 / 3 右，写到 text.style.align；fields=[1] 表示只更新对齐
        body["update_text_style"] = {"style": {"align": align}, "fields": [1]}
    return api("PATCH", "/docx/v1/documents/%s/blocks/%s" % (doc, bid), h, json=body)


def rewrite_cell(h, doc, cell_id, byid, text, align=None):
    """整格改字：逐行对齐改写，多行补块，多余尾块删掉（单元格不能删空，保底留 1 块）。

    行数相等时旧实现只改首块、尾块留着旧字，格子里就拼出「新首行+旧尾行」的半截文本
    （实测：输出格只剩第一段，后一段【】标记被丢掉）。所有现存块都要覆盖。
    """
    lines = [x.strip() for x in text.split("\n") if x.strip()] or [" "]
    kids = (byid.get(cell_id) or {}).get("children") or []
    if kids:
        for i, ln in enumerate(lines[:len(kids)]):
            patch_text(h, doc, kids[i], ln, align=align)
    else:
        api("POST", "/docx/v1/documents/%s/blocks/%s/children" % (doc, cell_id), h,
            json={"children": [{"block_type": 2,
                                "text": {"elements": [{"text_run": {"content": lines[0]}}], "style": {}}}],
                  "index": 0})
        kids = [""]
    if len(lines) > len(kids):
        api("POST", "/docx/v1/documents/%s/blocks/%s/children" % (doc, cell_id), h,
            json={"children": [{"block_type": 2,
                                "text": {"elements": [{"text_run": {"content": x}}], "style": {}}}
                               for x in lines[len(kids):]], "index": len(kids)})
    elif len(kids) > len(lines):
        api("DELETE", "/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, cell_id), h,
            json={"start_index": len(lines), "end_index": len(kids)})


def patch_tables(h, doc, want, have, byid):
    """同形表格逐格改字 + 逐格对齐；线上空格不写（合并覆盖格），返回 (改了几格, 跳过几格)。"""
    changed = skipped = 0
    for r in range(want["rows"]):
        for c in range(want["cols"]):
            w = (want["grid"][r][c] if c < len(want["grid"][r]) else "").strip()
            cell = have["grid"][r][c]
            g = cell["text"].strip()
            lines = [x.strip() for x in w.split("\n") if x.strip()] or [" "]
            align = (want.get("align") or [])[r][c] if r < len(want.get("align") or []) and c < len((want.get("align") or [])[r]) else None
            if not g:                      # 线上空格 = 合并覆盖格，写进去会破坏合并
                skipped += 1
                continue
            if norm(w) == norm(g) and cell.get("n") == len(lines):
                # 文本已一致：只补对齐（线上可能还是旧左对齐，需按 docx 权威对齐覆盖）
                if align and cell.get("align") != align:
                    rewrite_cell(h, doc, cell["ref"], byid, w, align=align)
                    changed += 1
                continue
            if w:
                rewrite_cell(h, doc, cell["ref"], byid, w, align=align)
            changed += 1
    return changed, skipped


PX_PER_CM = 47.2      # 由线上既有表格实测反推：docx 版心 17.4cm ↔ 线上 820px


def disp(x):
    return sum(2 if ord(c) > 0x2E80 else 1 for c in str(x or ""))


def apply_widths(h, doc, bid, want, byid):
    """按 docx 权威 tblGrid 列宽（render_docx 由 table_widths.py WIDTHS_* 写死）改线上列宽。
    换算成 px 直接落到线上，总宽锁版心，先收窄后放宽（线上最小列宽约 50px）。"""
    prop = ((byid.get(bid) or {}).get("table") or {}).get("property") or {}
    if not prop.get("header_row"):                 # 首行为表头：飞书给灰底并随翻页重复
        api("PATCH", "/docx/v1/documents/%s/blocks/%s" % (doc, bid), h,
            json={"update_table_property": {"header_row": True}})
    cur = prop.get("column_width") or []
    cm = [x for x in (want.get("widths_cm") or []) if x]
    if not cur or len(cm) != len(cur):
        return 0
    MINPX = 60
    # 列宽走 docx 权威 tblGrid（render_docx 按 table_widths.py 的 WIDTHS_* 写死），
    # 换算成 px 直接落到线上；总宽锁版心，先收窄后放宽（线上最小列宽约 50px）
    avail = int(round(sum(cm) * PX_PER_CM)) or 820
    plan = [int(round(w * PX_PER_CM)) for w in cm]
    over = sum(plan) - avail
    for i in sorted(range(len(plan)), key=lambda i: -plan[i]):
        if over <= 0:
            break
        cut = min(over, max(0, plan[i] - MINPX))
        plan[i] -= cut
        over -= cut
    plan = [max(MINPX, int(round(x))) for x in plan]
    todo = [(i, t) for i, t in enumerate(plan) if abs(t - cur[i]) > 2]
    todo.sort(key=lambda x: x[1] - cur[x[0]])      # 先收窄再放宽，避免中间态超页宽被拒
    n = 0
    for i, tgt in todo:
        r = api("PATCH", "/docx/v1/documents/%s/blocks/%s" % (doc, bid), h,
                json={"update_table_property": {"column_width": tgt, "column_index": i}})
        if r.get("code") == 0:
            n += 1
        else:
            print("列宽 %s 第%d列 → %dpx: %s" % (bid, i, tgt, r.get("msg")), file=sys.stderr)
    return n


def _key(it):
    if it["kind"] == "tbl":
        return "tbl:%dx%d" % (it["rows"], it["cols"])
    if it["kind"] == "img":
        return "img"
    return "b%s:%s" % (it.get("block_type", 2), norm(it.get("text")))


def sync_inplace(h, doc, want):
    """按块序列做 LCS 对齐后从后往前改：改字 / 增段 / 删段 / 逐格改表。
    表格行列变了返回 mode='newversion'（服务端建不了宽表，也改不了行列）。"""
    have, byid, pos = online_seq(h, doc)
    root_n = len((byid.get(doc) or {}).get("children") or [])
    stats = {"patched_p": 0, "patched_cell": 0, "skipped_cell": 0, "inserted": 0, "deleted": 0}

    # 表格形状只在「同一位置表换表」时才判换版；整张表增删走普通块增删
    def del_blocks(i, n):
        # 表块必须单独删：与相邻块并在一个区间里服务端报 invalid param
        if n > 1 and any(have[i + k]["kind"] == "tbl" for k in range(n)):
            for k in range(n - 1, -1, -1):
                del_blocks(i + k, 1)
            return
        # 可见序列下标 → 父节点 children 真实下标（中间可能夹着线上独有的空段落）
        a = pos[i]
        b = pos[i + n - 1] + 1 if i + n - 1 < len(pos) else root_n
        r = api("DELETE", "/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, doc), h,
                json={"start_index": a, "end_index": b})
        if r.get("code") != 0:
            stats.setdefault("errors", []).append("删除失败 %s: %s" % (a, r.get("msg")))
        stats["deleted"] += n

    def add_blocks(i, items):
        at = pos[i] if i < len(pos) else root_n
        children = []
        for w in items:
            if w["kind"] != "p":
                return False
            bt = w.get("block_type", 2)
            run = {"content": w["text"]}
            st = want_style(w)
            if st:
                run["text_element_style"] = st
            children.append({"block_type": bt,
                             TXT.get(bt, "text"): {"elements": [{"text_run": run}], "style": {}}})
        r = api("POST", "/docx/v1/documents/%s/blocks/%s/children" % (doc, doc), h,
                json={"children": children, "index": at})
        if r.get("code") != 0:
            # **失败必须如实返回 False 且不计数**。
            # 历史缺陷：这里无条件 `stats["inserted"] += len(children); return True`，
            # 于是「插入失败 79: invalid param」被当成成功——
            # 统计里 inserted 照加，调用方以为补上了，
            # 实际线上**永久缺了「4、流程角色职责」这个 H1**（实测线上 6 个标题、
            # 本地 7 个，D-10 直到这一轮才抓到）。
            stats.setdefault("errors", []).append("插入失败 %s: %s" % (at, r.get("msg")))
            return False
        stats["inserted"] += len(children)
        return True

    sm = difflib.SequenceMatcher(None, [_key(x) for x in have], [_key(x) for x in want], autojunk=False)
    for tag, i1, i2, j1, j2 in reversed(sm.get_opcodes()):
        if tag == "equal":
            for cur, w in zip(have[i1:i2], want[j1:j2]):
                if w["kind"] == "tbl":
                    cur.setdefault("block_id", cur.get("ref"))
                    ch, sk = patch_tables(h, doc, w, cur, byid)
                    stats["patched_cell"] += ch
                    stats["skipped_cell"] += sk
                    stats["patched_width"] = stats.get("patched_width", 0) + \
                        apply_widths(h, doc, cur.get("block_id") or cur.get("ref"), w, byid)
                elif w["kind"] == "p":
                    if norm(cur.get("link") or "") != norm(w.get("link") or ""):
                        patch_text(h, doc, cur["block_id"], w["text"], want_style(w))
                        stats["patched_p"] += 1
            continue
        if tag == "delete":
            del_blocks(i1, i2 - i1)
            continue
        if tag == "insert":
            if not add_blocks(i1, want[j1:j2]):
                stats["structure"] = "线上缺整表，无法插入"
                return "newversion", stats
            continue
        pairs = min(i2 - i1, j2 - j1)           # replace：同位置改字，多出的删、缺的补
        for k in range(pairs - 1, -1, -1):
            cur, w = have[i1 + k], want[j1 + k]
            same_type = cur.get("block_type", 2) == w.get("block_type", 2)
            if w["kind"] == "p" and cur["kind"] == "p" and cur.get("block_id") and same_type:
                patch_text(h, doc, cur["block_id"], w["text"], want_style(w))
                stats["patched_p"] += 1
            elif w["kind"] == "tbl" and cur["kind"] == "tbl":
                if (cur["rows"], cur["cols"]) != (w["rows"], w["cols"]):
                    stats["structure"] = "%sx%s -> %sx%s" % (cur["rows"], cur["cols"],
                                                             w["rows"], w["cols"])
                    return "newversion", stats
                ch, sk = patch_tables(h, doc, w, cur, byid)
                stats["patched_cell"] += ch
                stats["skipped_cell"] += sk
                stats["patched_width"] = stats.get("patched_width", 0) + \
                    apply_widths(h, doc, cur.get("block_id") or cur.get("ref"), w, byid)
            else:
                del_blocks(i1 + k, 1)              # 类型变了（段落↔标题↔表）：删旧块、补新块
                add_blocks(i1 + k, [w])
        if i2 - i1 > pairs:
            del_blocks(i1 + pairs, (i2 - i1) - pairs)
        elif j2 - j1 > pairs:
            if not add_blocks(i1 + pairs, want[j1 + pairs:j2]):
                stats["structure"] = "线上缺整表，无法插入"
                return "newversion", stats
    return "patch", stats


# ---------------------------------------------------------------- 建档 / 换版

def create_doc(tok, docx_path, title, owner_id):
    import docx_import as DI
    ft = DI.upload(tok, docx_path, os.path.basename(docx_path))
    doc, _ = DI.import_docx(tok, ft, title)
    if not doc:
        raise SystemExit("导入失败，未拿到 document_id")
    url, _owner = DI.official_url(tok, doc)
    ok = DI.grant_and_transfer(tok, doc, owner_id) if owner_id else None
    if ok:
        url = DI.official_url(tok, doc)[0]
    return doc, url, ok


def rename(token, doc, name):
    """文档标题就是 page 块上的文字，改标题 = 改该块的文字元素（没有 rename 接口）。"""
    r = api("PATCH", "/docx/v1/documents/%s/blocks/%s" % (doc, doc),
            {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json={"update_text_elements": {"elements": [{"text_run": {"content": name}}]}})
    return r.get("code") == 0


def load_reg():
    if os.path.exists(REG):
        try:
            return json.load(io.open(REG, encoding="utf-8"))
        except Exception:
            return {}
    return {}


def load_note():
    """人话版「本次改了什么 / 待澄清」，由流程专家写；没有就退回通用一句。"""
    if os.path.exists(NOTE):
        try:
            return json.load(io.open(NOTE, encoding="utf-8"))
        except Exception:
            return {}
    return {}


def pic_blobs(p):
    """取 docx 里按出现顺序排好的图片（文件名 + 字节）。"""
    import docx as _dx
    from docx.oxml.ns import qn
    d = _dx.Document(p)
    out = []
    for blip in d.element.body.iter(qn("a:blip")):
        rid = blip.get(qn("r:embed"))
        if rid and rid in d.part.related_parts:
            part = d.part.related_parts[rid]
            out.append((os.path.basename(str(part.partname)), part.blob))
    return out


def upload_image(h, block_id, name, blob):
    r = requests.post("https://open.feishu.cn/open-apis/drive/v1/medias/upload_all",
                      headers={"Authorization": h["Authorization"]},
                      files={"file": (name, blob, "image/png")},
                      data={"file_name": name, "parent_type": "docx_image",
                            "parent_node": block_id, "size": str(len(blob))}, timeout=180)
    return r.json()["data"]["file_token"]


def _sync_images_pics(h, doc, pics):
    """图片块不吃逐块 patch：导入时按 cm 折 px 定死（15.5cm→439px），改图必须删块重建。

    重建走「空图片块 → 上传素材 → replace_image」，尺寸随原图固有像素，飞书按页宽显示、点开可放大到原图。
    """
    time.sleep(2)          # patch 刚落完，块状态有秒级延迟，立刻读会拿到无 data 的响应
    root = (api("GET", "/docx/v1/documents/%s/blocks/%s" % (doc, doc), h).get("data") or {}).get("block") or {}
    ch = root.get("children") or []
    def _btype(bid):
        return ((api("GET", "/docx/v1/documents/%s/blocks/%s" % (doc, bid), h).get("data") or {})
                .get("block") or {}).get("block_type")
    idxs = [i for i, b in enumerate(ch) if _btype(b) == 27]
    if not pics:
        return {"images": 0}
    at = idxs[0] if idxs else len(ch)
    for i in sorted(idxs, reverse=True):
        api("DELETE", "/docx/v1/documents/%s/blocks/%s/children/batch_delete" % (doc, doc), h,
            json={"start_index": i, "end_index": i + 1})
    n = 0
    for k, (name, blob) in enumerate(pics):
        r = api("POST", "/docx/v1/documents/%s/blocks/%s/children" % (doc, doc), h,
                json={"children": [{"block_type": 27, "image": {}}], "index": at + k})
        nb = r["data"]["children"][0]["block_id"]
        api("PATCH", "/docx/v1/documents/%s/blocks/%s" % (doc, nb), h,
            json={"replace_image": {"token": upload_image(h, nb, name, blob)}})
        n += 1
    return {"images": n}


def sync_images(h, doc, docx_path):
    """docx 路径：图片素材从 docx 里的内嵌图片取（与导入时同一批）。"""
    return _sync_images_pics(h, doc, pic_blobs(docx_path))


def figure_pics(flow):
    """M3.2 model 路径的图片素材：与 render_docx 同口径，取 figures/3.2-<流程名>.png。

    只认精确名字（不做 glob 取第一张 —— 同目录有多条流程的图，那样会张冠李戴）；
    找不到就返回 []（不删线上已有图片块）。
    """
    fd = data_dir("figures")
    names = [flow]
    if flow.endswith("流程"):
        names.append(flow[:-2])
    for nm in names:
        p = fd / ("3.2-%s.png" % nm)
        if p.exists():
            return [(p.name, p.read_bytes())]
    return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--docx", default="", help="不传则现场渲染临时稿，发完即删——交付物只有飞书文档")
    ap.add_argument("--keep", action="store_true", help="保留本地 Word 稿（默认删除）")
    ap.add_argument("--flow", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--version", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--replace", action="store_true", help="忽略注册表，强制导入新文档并切换指针")
    ap.add_argument("--no-owner", action="store_true", help="自测用：不转所有者，文档留在应用名下，能自删")
    a = ap.parse_args()

    dc = {}
    dcp = os.path.join(data_dir("data"), "doc_content.json")
    if os.path.exists(dcp):
        dc = json.load(io.open(dcp, encoding="utf-8"))
    flow = a.flow or dc.get("l4_name") or "流程文件"
    flow_short = flow[:-2] if flow.endswith("流程") else flow   # 命名用流程名（不带「流程」二字，与场景/支撑表名一致）
    title = a.title or (flow_short + "流程文件")
    version = a.version or dc.get("doc_version") or "V1.0"
    want_mode = (os.environ.get("PE_DOC_WANT") or "model").strip().lower()
    reg = load_reg()
    ent = reg.get(flow)

    tmp_docx = ""
    # M3.2 在线直出：PE_DOC_WANT=model 且已有在线文档 → 不出本地 docx；
    # want 由「在线模型 + 数据模型」直接产出（与 docx_seq 同形，走同一 diff/patch 引擎）。
    # 首次建档（create）/ 强制换版（--replace）仍走 docx 导入的旧链（没有在线内容可读）。
    use_model = bool(want_mode == "model" and not a.docx and ent and ent.get("doc") and not a.replace)
    if not a.docx and not use_model:
        tmp_docx = os.path.join(tempfile.gettempdir(), "flow-doc-%s.docx" % time.strftime("%Y%m%d%H%M%S"))
        r = subprocess.run([sys.executable, "-X", "utf8", os.path.join(PKG, "scripts", "render_docx.py"), "-o", tmp_docx],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
        if r.returncode != 0:
            print(json.dumps({"ok": False, "msg": "出稿失败", "err": (r.stderr or "")[-400:]}, ensure_ascii=False))
            return 2
        a.docx = tmp_docx

    e = env()
    h = {"Authorization": "", "Content-Type": "application/json; charset=utf-8"}
    import docx_import as DI
    tok = DI.get_token(e)
    h["Authorization"] = "Bearer " + tok
    owner = "" if a.no_owner else e.get("FEISHU_OWNER_OPEN_ID", "")

    report = None
    stats_model = {}
    if use_model:
        import online_doc_model as ODM
        model = ODM.build_model(ent["doc"], tok)
        dcx = dict(dc)
        try:
            dcx["_links"] = json.load(io.open(os.path.join(data_dir("data"), "links.json"), encoding="utf-8"))
        except Exception:
            pass
        want = ODM.want_from_model(model, dcx)
        stats_model = {"want_source": "model", "model_chapters": len(model.get("chapters") or []),
                       "model_blocks": model.get("block_count")}
    else:
        sp = importlib.util.spec_from_file_location("spc", os.path.join(PKG, "scripts", "spec_check.py"))
        spc = importlib.util.module_from_spec(sp); sp.loader.exec_module(spc)
        report = spc.check(a.docx)
        want = docx_seq(a.docx)
    if not want:
        print(json.dumps({"ok": False, "msg": ("want 为空（在线模型无内容）" if use_model else "docx 顶层块为空")},
                         ensure_ascii=False))
        return 1

    mode, stats, _mid = "create", {}, ""
    if ent and ent.get("doc") and not a.replace:
        probe = api("GET", "/docx/v1/documents/%s" % ent["doc"], h)
        if probe.get("code") not in (0,):
            stats["note"] = "既有文档读不到 code=%s，改走新建" % probe.get("code")
            ent = None
        else:
            if a.dry_run:
                mode = "dry-run"
            else:
                mode, stats = sync_inplace(h, ent["doc"], want)
                try:
                    if use_model:
                        stats.update(_sync_images_pics(h, ent["doc"], figure_pics(flow)))
                    else:
                        stats.update(sync_images(h, ent["doc"], a.docx))   # 图片不吃 patch，删块重建
                except Exception as ex:
                    stats["images_err"] = str(ex)[:200]

    if mode in ("create", "newversion"):
        if a.dry_run:
            mode = "dry-run:" + mode
        else:
            if ent and ent.get("doc"):
                rename(tok, ent["doc"], "[旧版] " + (ent.get("title") or title))
            doc, url, ok = create_doc(tok, a.docx, title, owner)
            reg[flow] = {"doc": doc, "url": url, "title": title, "version": version,
                         "updated": time.strftime("%Y-%m-%dT%H:%M:%S")}
            os.makedirs(os.path.dirname(REG), exist_ok=True)
            io.open(REG, "w", encoding="utf-8").write(json.dumps(reg, ensure_ascii=False, indent=1))
            stats["owner_ok"] = ok
            stats["doc"], stats["url"] = doc, url
            # M3.2 补丁：导入(create/newversion)后立刻按 want 就地规范化一次——
            # docx 导入会丢 run 级样式（超链接的文字链接属性），用同一 diff 引擎补回，
            # 让 create/newversion 的终态与 patch 一致（否则 D-11「超链接指向已登记地址」红）。
            try:
                _m2, _st2 = sync_inplace(h, doc, want)
                stats["post_import"] = {"mode": _m2, "patched_p": _st2.get("patched_p", 0),
                                        "patched_cell": _st2.get("patched_cell", 0),
                                        "patched_width": _st2.get("patched_width", 0)}
            except Exception as ex:
                stats["post_import_err"] = str(ex)[:200]
    elif mode == "patch":
        reg[flow] = dict(ent, version=version, updated=time.strftime("%Y-%m-%dT%H:%M:%S"))
        io.open(REG, "w", encoding="utf-8").write(json.dumps(reg, ensure_ascii=False, indent=1))
        stats["doc"], stats["url"] = ent["doc"], ent.get("url", "")
        # **2026-12-16 用户实测：流程文件仍未默认给用户编辑权限** —— patch 模式
        # 从不给用户授权（旧逻辑只在 create 时 grant_and_transfer，而且那个模块
        # docx_import 已缺失）。这里补：给 owner 授 full_access（type=docx）。
        if owner and not a.dry_run:
            pr = api("POST", "/drive/v1/permissions/%s/members?type=docx" % ent["doc"],
                     h, json={"member_type": "openid", "member_id": owner, "perm": "full_access"})
            stats["owner_ok"] = (pr or {}).get("code") == 0
            if not stats["owner_ok"]:
                stats["owner_msg"] = str((pr or {}).get("msg"))[:120]

    # 场景清单是交付物的一半：格式判据不过就不发（页签数、列名、边框、列宽、加粗）
    _links = json.loads(io.open(os.path.join(data_dir("data"), "links.json"), encoding="utf-8").read()) \
        if os.path.exists(os.path.join(data_dir("data"), "links.json")) else {}
    _sc_tok = ((_links.get("files") or {}).get("流程场景清单") or {}).get("token")
    if _sc_tok:
        import sheet_spec as _ss
        import sheet_from_template as _sft
        _f = _ss.check(_sc_tok, _sft.SCENE, _sft.tok())
        if _f:
            print(json.dumps({"ok": False, "error": "场景清单格式没过，交付中止", "fails": _f[:8],
                              "count": len(_f)}, ensure_ascii=False))
            return 3

    stats.update(stats_model)
    if report is None:
        spec_stat = {"skipped": True, "reason": "M3.2 model 路径不出本地 docx，spec_check 由 deliver 前置单独跑"}
    else:
        spec_stat = {"passed": report["passed"], "total": report["total"], "rate": report["rate"],
                     "fails": [f["item"] for f in report["fails"]]}
    stats.update({"ok": True, "mode": mode, "flow": flow, "title": title, "version": version,
                  "docx_blocks": len(want), "spec": spec_stat})
    print(json.dumps(stats, ensure_ascii=False))
    if tmp_docx and not a.keep and os.path.exists(tmp_docx):
        os.remove(tmp_docx)          # 本地不留 Word 稿：唯一交付物是飞书文档
        stats["local_docx"] = "deleted"
    return 0


if __name__ == "__main__":
    sys.exit(main())
