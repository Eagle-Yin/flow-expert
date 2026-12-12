# -*- coding: utf-8 -*-
"""
在《流程支撑文件》的「文件说明」页追加一条版本记录（保持分组合并结构）
- 插入位置：目标支撑文件所在版本组的末尾（不是表格总末尾）
- 自动重算 A/B/C 列纵向合并范围，样式继承上一版本行
- 版本号默认按 [V主版本] + 两位顺序号自动 +1
用法：
  python3 support_version_append.py 流程支撑文件.xlsx \
      --file "1、BI清单" --owner "殷兵" --date 2026-12-03 --note "补充字段说明" [--version V1.03] [--dry-run]
"""
import argparse, json, re, sys, copy
from pathlib import Path
from openpyxl import load_workbook

from _paths import data_dir
LINKS = json.loads((data_dir("data") / "links.json").read_text(encoding="utf-8"))

SHEET = "文件说明"
FIRST_ROW, LAST_ROW = 3, 8          # 版本表数据区（不含第9行的"文件内容说明"标题）

def txt(ws, r, c):
    v = ws.cell(r, c).value
    return "" if v is None else str(v).strip()

def read_groups(ws):
    """返回 [(file_name, [row...])]，按原表顺序；A/B/C 合并列向下填充"""
    groups, carry = [], {}
    cur = None
    for r in range(FIRST_ROW, LAST_ROW + 1):
        row = [txt(ws, r, c) for c in range(1, 8)]
        for c in (1, 2, 3):
            if row[c-1]:
                carry[c] = row[c-1]
            else:
                row[c-1] = carry.get(c, "")
        if not row[3]:
            continue
        fname = row[2]
        if cur and cur[0] == fname:
            cur[1].append(r)
        else:
            cur = (fname, [r]); groups.append(cur)
    return groups

def next_version(ws, rows):
    vers = [txt(ws, r, 4) for r in rows]
    nums = []
    for v in vers:
        m = re.match(r"^(V[\d.]+?)\.(\d+)$", v) or re.match(r"^(V\d+)\.(\d+)$", v)
        if m:
            nums.append((m.group(1), int(m.group(2))))
    if not nums:
        base = re.match(r"(V\d+)\.", LINKS["files"]["流程支撑文件"]["version"])
        return "%s.01" % (base.group(1) if base else "V1")
    base, mx = nums[0][0], max(n for _, n in nums)
    return f"{base}.{mx + 1:02d}"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("xlsx")
    ap.add_argument("--file", required=True)
    ap.add_argument("--owner", default="")
    ap.add_argument("--date", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--version", default=None)
    ap.add_argument("--doc-version", default=None, help="归属流程文件版本，如 V1.0")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    wb = load_workbook(a.xlsx)
    ws = wb[SHEET]
    groups = read_groups(ws)
    target = next((g for g in groups if g[0] == a.file), None)
    if not target:
        print(f"❌ 未找到支撑文件「{a.file}」。现有：{[g[0] for g in groups]}", file=sys.stderr)
        sys.exit(2)

    rows = target[1]
    new_version = a.version or next_version(ws, rows)
    if any(txt(ws, r, 4) == new_version for r in rows):
        print(f"❌ 版本号 {new_version} 已存在，拒绝重复登记", file=sys.stderr)
        sys.exit(2)

    insert_at = max(rows) + 1
    doc_version = a.doc_version or txt(ws, rows[0], 2)
    plan = {"file": a.file, "insert_row": insert_at, "version": new_version,
            "doc_version": doc_version, "owner": a.owner, "date": a.date, "note": a.note}
    if a.dry_run:
        print("DRY-RUN:", plan)
        return

    # 记录合并区并按插入位置重算
    merges = [[m.min_col, m.min_row, m.max_col, m.max_row] for m in list(ws.merged_cells.ranges)]
    for m in list(ws.merged_cells.ranges):
        ws.unmerge_cells(str(m))
    ws.insert_rows(insert_at, 1)
    for c0, r0, c1, r1 in merges:
        if r0 >= insert_at:                 # 整体位于插入点下方 → 整体下移一行
            ws.merge_cells(start_row=r0 + 1, start_column=c0, end_row=r1 + 1, end_column=c1)
        elif r1 >= insert_at or r1 == insert_at - 1:
            ws.merge_cells(start_row=r0, start_column=c0, end_row=r1 + 1, end_column=c1)
        else:                               # 完全位于插入点上方且不邻接 → 保持
            ws.merge_cells(start_row=r0, start_column=c0, end_row=r1, end_column=c1)

    # 样式继承：复制上一行（同组最后一个版本行）
    src, dst = insert_at - 1, insert_at
    for c in range(1, 8):
        s, d = ws.cell(src, c), ws.cell(dst, c)
        if s.has_style:
            d._style = copy.copy(s._style)
    ws.row_dimensions[dst].height = ws.row_dimensions[src].height

    from openpyxl.cell.cell import MergedCell
    def setv(col, value):
        c = ws.cell(dst, col)
        if isinstance(c, MergedCell):
            return                      # 合并区内由左上角承载，跳过
        c.value = value

    setv(4, new_version)               # 当前版本（唯一必填）
    setv(5, a.owner or txt(ws, src, 5))
    setv(6, a.date)
    setv(7, a.note)
    if not isinstance(ws.cell(dst, 3), MergedCell):
        setv(3, a.file)

    wb.save(a.xlsx)
    print("✅ 已登记:", plan)
    print("提示：A/B 列处于纵向合并区，写入值由合并区左上角单元格承载，属正常现象。")

if __name__ == "__main__":
    main()
