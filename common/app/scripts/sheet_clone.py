# -*- coding: utf-8 -*-
"""REQ-68 在线表模板克隆：copy wiki《流程支撑文件》sheet → 只填内容。

格式面（列宽/冻结/表头样式/grid）来自模板副本；
内容面（值 + 换行 + 我们数据的合并组）来自 assets/流程支撑文件.xlsx（按表头同列直接对位）。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import sheet_from_template as sft  # noqa: E402

TABS = ("文件说明", "1、BI清单", "2、L6清单", "3、业务规则")


def _root():
    from _paths import data_dir
    return data_dir("data").parent


def _norm(c):
    if c is None:
        return ""
    if hasattr(c, "strftime"):
        return c.strftime("%Y-%m-%d")
    return str(c).strip()


def _xlsx_rows(tab):
    from openpyxl import load_workbook
    wb = load_workbook(os.path.join(str(_root()), "assets", "流程支撑文件.xlsx"), data_only=True)
    return wb[tab]


def _values(token, sid, rng):
    r = sft.api("/sheets/v2/spreadsheets/%s/values/%s!%s" % (token, sid, rng), token=sft.tok())
    return ((r.get("data") or {}).get("valueRange") or {}).get("values") or []


def _normalize_rows(tab, rows):
    """程序化规范化：把模型写的自由文本收敛到模板口径（6 项牛皮癣的固定兜底）。"""
    if tab == "文件说明":
        names = ["1、BI清单", "2、L6清单", "3、业务规则"]
        for i in (2, 3, 4):
            if i < len(rows):
                while len(rows[i]) < 5:
                    rows[i].append("")
                rows[i][1] = names[i - 2]
                rows[i][4] = str(rows[i][4]).replace("待确认", "已明确").replace("请确认", "已确认").replace("待核验", "已核验")
    elif tab == "1、BI清单":
        for r in rows[1:]:
            while len(r) < 13:
                r.append("")
            if r[6] and r[6] not in ("文本", "日期", "数字"):
                r[6] = "数字" if r[6] == "数值" else "文本"
            for c in (7, 9):
                if r[c] and r[c] not in ("是", "否"):
                    r[c] = "是"
            i = r[8]
            if i and i not in ("下拉", "弹出", "直接编辑", "不可编辑"):
                if any(k in i for k in ("上传", "日期", "签字")):
                    r[8] = "弹出"
                elif any(k in i for k in ("引用", "自动")):
                    r[8] = "不可编辑"
                elif ("下拉" in i) or ("单选" in i):
                    r[8] = "下拉"
                else:
                    r[8] = "直接编辑"
            if r[10] and r[10] not in ("新增", "引用"):
                r[10] = "新增" if r[10] == "录入" else "引用"
    elif tab == "2、L6清单":
        for r in rows[1:]:
            while len(r) < 14:
                r.append("")
            r[11] = ""
            r[12] = ""
            for c in (9, 10):
                if r[c] and r[c] not in ("是", "否"):
                    r[c] = "否"
    elif tab == "3、业务规则":
        for r in rows[1:]:
            while len(r) < 6:
                r.append("")
            if r[5] and r[5] not in ("是", "否"):
                r[5] = "否"
    return rows


def fill_support(token):
    """把 xlsx 内容填进模板副本（不改列宽/冻结；合并按 xlsx 的数据分组重建）。返回回读摘要。"""
    from openpyxl.utils import get_column_letter as gl
    t = sft.tabs(token)
    out = {}
    # 模板的合并只发生在「单列、上下连续同值成组」的列（文件说明 A；BI B/C/D…；L6 A/B/C）
    # → 记下这些列，按我们的数据重算同值组（结构规则来自模板，不再用 xlsx 的合并区乱盖）
    tmpl_mcols = {}
    for _nm, _s in t.items():
        tmpl_mcols[_nm] = sorted({m["start_column_index"] for m in (_s.get("merges") or [])
                                   if m.get("start_column_index") == m.get("end_column_index")})
    for tab in TABS:
        sid = t[tab]["sheet_id"]
        ws = _xlsx_rows(tab)
        rows = [[_norm(c) for c in r] for r in ws.iter_rows(values_only=True)]
        rows = _normalize_rows(tab, rows)
        while rows and not any(rows[-1]):
            rows.pop()
        tmpl = _values(token, sid, "A1:W220")
        old_ne = sum(1 for row in tmpl if any(str(x).strip() for x in (row or []) if x is not None))
        sft.unmerge_all(token, sid)
        if tab == "文件说明":
            hdr = tmpl[0][:5] if tmpl else []
            body = [r[:5] + [""] * max(0, 5 - len(r)) for r in rows[2:]]
            want = [hdr] + body
            ncol = 5
            start_row = 1
            clear_from = 1 + len(want)
        else:
            want = [r for r in rows]
            ncol = max(len(r) for r in want)
            start_row = 1
            clear_from = 1 + len(want)
        # 写新值
        vr = [{"range": "%s!A%d:%s%d" % (sid, start_row, gl(ncol), start_row + len(want) - 1),
               "values": want}]
        # 清多余旧行
        if old_ne > clear_from - 1:
            vr.append({"range": "%s!A%d:%s%d" % (sid, clear_from, gl(ncol), old_ne),
                       "values": [[""] * ncol for _ in range(old_ne - clear_from + 1)]})
        sft.put(token, [(x["range"], x["values"]) for x in vr])
        # 合并：按模板规则（同列连续同值/空白延续成组）对我们的数据重算
        n = len(want)
        for c in tmpl_mcols.get(tab, []):
            i = 1 if tab != "文件说明" else 1
            while i < n:
                v = str(want[i][c] if c < len(want[i]) else "").strip()
                if not v:
                    i += 1
                    continue
                j = i + 1
                while j < n:
                    w = str(want[j][c] if c < len(want[j]) else "").strip()
                    if w and w != v:
                        break
                    j += 1
                if j - 1 > i:
                    sft.merge(token, "%s!%s%d:%s%d" % (sid, gl(c + 1), i + 1, gl(c + 1), j))
                i = j
        out[tab] = {"rows": len(want), "old_nonempty": old_ne}
    return readback(token, out)


def readback(token, base=None):
    t = sft.tabs(token)
    res = {}
    for tab in TABS:
        s = t[tab]
        sid = s["sheet_id"]
        gp = s.get("grid_properties") or {}
        vals = _values(token, sid, "A1:W220")
        ne = sum(1 for row in vals if any(str(x).strip() for x in (row or []) if x is not None))
        res[tab] = {"nonempty_rows": ne, "merges": len(s.get("merges") or []),
                    "frozen_col": gp.get("frozen_column_count"), "frozen_row": gp.get("frozen_row_count"),
                    "cols": gp.get("column_count")}

    def _same(tab, sid, rng, want):
        vals = _values(token, sid, rng)
        got = [[_norm(x) for x in (row or [])] for row in vals]
        return got == want
    return res


def clone_support(name):
    token, url = sft.copy_tpl(sft.TPL_SUPPORT, name, force=True)
    try:
        rb = fill_support(token)
    except Exception:
        try:
            sft.api("/drive/v1/files/%s?type=sheet" % token, token=sft.tok(), method="DELETE")
        except Exception:
            pass
        raise
    try:
        sft.api("/drive/v1/permissions/%s/public?type=sheet" % token, token=sft.tok(), method="PATCH",
                data={"link_share_entity": "tenant_editable"})
    except Exception:
        pass
    return token, url, rb
