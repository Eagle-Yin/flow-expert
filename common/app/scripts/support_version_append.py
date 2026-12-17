# -*- coding: utf-8 -*-
"""[DEPRECATED 2026-12-17 M1] 在《流程支撑文件》的「文件说明」页追加一条版本记录——一次性脚本，已退出主链，保留仅供排障对照。

**2026-12-15 重写**：模板列序已按用户要求变更，本脚本同步。

新列序（5 列）：
  1 归属L4名称      2 流程支撑文件名称    3 拟制/修订责任人
  4 拟制/修订日期    5 拟制/修订说明

被删掉的列（不要再写回）：
  · 归属流程文件版本  —— 用户要求删除
  · 当前版本          —— 用户要求删除（版本只体现在哪几条记录，不再单列）

行为：
  - 插入位置：目标支撑文件所在版本组的末尾（不是表格总末尾）
  - 自动重算 A/B 列纵向合并范围，样式继承上一版本行
  - 日期列写**日期值**（不是字符串），单元格格式 yyyy-mm-dd

用法：
  python3 support_version_append.py 流程支撑文件.xlsx \
      --file "1、BI清单" --owner "殷兵" --date 2026-12-15 --note "补充字段说明" [--dry-run]
"""
import argparse
import copy
import re
import sys
from datetime import date, datetime

from openpyxl import load_workbook

SHEET = "文件说明"
FIRST_ROW = 3

# ---- 列序号（唯一事实源；改模板列序只需改这里）----
C_OWNER_L4 = 1      # 归属L4名称
C_FILE = 2          # 流程支撑文件名称
C_OWNER = 3         # 拟制/修订责任人
C_DATE = 4          # 拟制/修订日期
C_NOTE = 5          # 拟制/修订说明
COL_LAST = C_NOTE

DATE_FMT = "yyyy-mm-dd"


def txt(ws, r, c):
    v = ws.cell(r, c).value
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    return "" if v is None else str(v).strip()


def last_data_row(ws):
    """数据区末行：遇到空行或页签底部即止。"""
    r = FIRST_ROW
    last = FIRST_ROW - 1
    while r <= ws.max_row:
        if any(txt(ws, r, c) for c in (C_FILE, C_OWNER, C_DATE, C_NOTE)):
            last = r
        r += 1
    return last


def read_groups(ws):
    """返回 [(file_name, [row...])]，按原表顺序；A/B 合并列向下填充。"""
    end = last_data_row(ws)
    groups, carry = [], {}
    cur = None
    for r in range(FIRST_ROW, end + 1):
        row = {c: txt(ws, r, c) for c in range(1, COL_LAST + 1)}
        for c in (C_OWNER_L4, C_FILE):
            if row[c]:
                carry[c] = row[c]
            else:
                row[c] = carry.get(c, "")
        fname = row[C_FILE]
        if not fname:
            continue
        if cur and cur[0] == fname:
            cur[1].append(r)
        else:
            cur = (fname, [r])
            groups.append(cur)
    return groups


def _parse_date(s):
    """字符串/日期 -> date；解析不了返回 None。"""
    if isinstance(s, date) and not isinstance(s, datetime):
        return s
    if isinstance(s, datetime):
        return s.date()
    s = (s or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("xlsx")
    ap.add_argument("--file", required=True, help="支撑文件名，如 1、BI清单")
    ap.add_argument("--owner", default="", help="拟制/修订责任人（当前用户）")
    ap.add_argument("--date", default="", help="拟制/修订日期，如 2026-12-15；留空取今天")
    ap.add_argument("--note", default="", help="拟制/修订说明")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    wb = load_workbook(a.xlsx)
    ws = wb[SHEET]
    groups = read_groups(ws)
    target = next((g for g in groups if g[0] == a.file), None)
    if not target:
        print("未找到支撑文件「%s」。现有：%s"
              % (a.file, [g[0] for g in groups]), file=sys.stderr)
        return 2

    rows = target[1]
    d = _parse_date(a.date) or date.today()
    owner = a.owner or txt(ws, rows[-1], C_OWNER)
    note = a.note or txt(ws, rows[-1], C_NOTE)

    insert_at = max(rows) + 1
    plan = {"file": a.file, "insert_row": insert_at,
            "owner": owner, "date": d.isoformat(), "note": note}
    if a.dry_run:
        print("DRY-RUN:", plan)
        return 0

    # 记录合并区并按插入位置重算
    merges = [[m.min_col, m.min_row, m.max_col, m.max_row]
              for m in list(ws.merged_cells.ranges)]
    for m in list(ws.merged_cells.ranges):
        ws.unmerge_cells(str(m))
    ws.insert_rows(insert_at, 1)
    for c0, r0, c1, r1 in merges:
        if r0 >= insert_at:
            ws.merge_cells(start_row=r0 + 1, start_column=c0,
                           end_row=r1 + 1, end_column=c1)
        elif r1 >= insert_at or r1 == insert_at - 1:
            ws.merge_cells(start_row=r0, start_column=c0,
                           end_row=r1 + 1, end_column=c1)
        else:
            ws.merge_cells(start_row=r0, start_column=c0,
                           end_row=r1, end_column=c1)

    # 样式继承：复制上一行
    src, dst = insert_at - 1, insert_at
    for c in range(1, COL_LAST + 1):
        s, dcell = ws.cell(src, c), ws.cell(dst, c)
        if s.has_style:
            dcell._style = copy.copy(s._style)
    ws.row_dimensions[dst].height = ws.row_dimensions[src].height

    from openpyxl.cell.cell import MergedCell

    def setv(col, value):
        c = ws.cell(dst, col)
        if isinstance(c, MergedCell):
            return                      # 合并区内由左上角承载
        c.value = value

    setv(C_DATE, d)
    ws.cell(dst, C_DATE).number_format = DATE_FMT     # 日期格式，不漏成序列号
    setv(C_OWNER, owner)
    setv(C_NOTE, note)
    if not isinstance(ws.cell(dst, C_FILE), MergedCell):
        setv(C_FILE, a.file)

    wb.save(a.xlsx)
    print("已登记:", plan)
    print("提示：A/B 列处于纵向合并区，写入值由合并区左上角单元格承载。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
