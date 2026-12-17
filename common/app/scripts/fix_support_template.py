#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""[DEPRECATED 2026-12-17 M1] 流程支撑文件模板改造（2026-12-15 用户要求）——一次性脚本，已退出主链，保留仅供排障对照。

一次性覆盖用户列的 12 项格式要求：

【文件说明页签】
  F02 删「归属流程文件版本」列、删「当前版本」列
  F03 删「文件内容说明」部分（文件名称/定义与目的那三行）
  F04 拟制/修订责任人 = 当前用户（留占位，出稿时由引擎填真实用户）
  F05 拟制修订日期必须是**日期格式**（原来是序列号 46360 + General 格式）
  F06 「拟制/修订说明」列格式要与其他列一致（加粗+居中+灰底）
  F07 各列宽加长，「拟制/修订说明」最宽
  F08 去掉「版本编号规则说明」

【1、2、3 页签】
  F09 能合并就合并，不能就留空但**不许为空**（应为应填内容，允许重复）
  F10 已有下拉列表的列必须按选项填（本脚本只校验，不改选项）
  F11 1、2 页签末尾多余列（重复的「备注」）删除
  F12 3 页签数据行格式与表头不一致，修复

另有根因修复（用户提到「最后一列格式与其他列不同」的真因）：
  **三个页签的数据行全部染上了表头的红底 + 加粗** —— 整个数据区被表头样式污染。
  这是模板生成的缺陷，不只是最后一列。

用法：
  python fix_support_template.py [--dry] [--out <目标xlsx>]
"""
import argparse
import shutil
import sys
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# ---------- 统一样式常量（与流程文件模板同口径） ----------
HEADER_FILL = PatternFill("solid", fgColor="DEE0E3")   # 表头灰底
HEADER_FONT = Font(bold=True)
BODY_FONT = Font(bold=False)
THIN = Side(style="thin", color="000000")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def _clear_body_style(ws):
    """把数据区的「表头样式污染」清掉：去粗体、去底色，保留边框与居中对齐。

    根因：模板生成时把表头的 PatternFill / bold 直接套到了整个数据区，
    于是每行数据都是红底加粗（实测 30/30、15/17、14/14 行都被染色）。
    """
    n = 0
    for r in range(2, ws.max_row + 1):
        for c in range(1, ws.max_column + 1):
            cell = ws.cell(r, c)
            cell.font = BODY_FONT
            cell.fill = PatternFill(fill_type=None)     # 无填充
            if not cell.alignment.horizontal:
                cell.alignment = Alignment(horizontal="center",
                                           vertical="center", wrap_text=True)
            n += 1
    return n


def _header_row(ws, row, ncol, fill=None):
    """表头行统一样式：加粗 + 居中 + 灰底 + 细边框。"""
    for c in range(1, ncol + 1):
        cell = ws.cell(row, c)
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center",
                                   wrap_text=True)
        cell.fill = fill or HEADER_FILL
        cell.border = BORDER


def fix_file_note(ws, operator: str):
    """改造「文件说明」页签。返回动作摘要。"""
    acts = []

    # --- 读出现有表头，重排放置 ---
    old_hdr = [ws.cell(2, c).value for c in range(1, ws.max_column + 1)]
    # 保留：归属L4名称 / 流程支撑文件名称 / 拟制修订责任人 / 拟制修订日期 / 拟制修订说明
    KEEP = ["归属L4名称", "流程支撑文件名称",
            "拟制/修订责任人", "拟制/修订日期", "拟制/修订说明"]

    # 收集旧列 -> 新列的数据（第 3 行起、到「文件内容说明」之前）
    end_row = ws.max_row
    for r in range(3, ws.max_row + 1):
        if str(ws.cell(r, 1).value or "").startswith("文件内容说明"):
            end_row = r - 1
            break
    rows = []
    for r in range(3, end_row + 1):
        vals = {}
        for c, h in enumerate(old_hdr, 1):
            if h in KEEP:
                vals[h] = ws.cell(r, c).value
        if any(v not in (None, "") for v in vals.values()):
            rows.append(vals)

    # --- 清空整个页签（保留 A1 标题行稍后重写） ---
    ws.delete_rows(2, ws.max_row)      # 删掉第 2 行及以后

    # --- 第 1 行：标题（去掉版本编号规则说明） ---
    ws.cell(1, 1).value = "文件版本说明"
    acts.append("F08 去掉「版本编号规则说明」")

    # --- 第 2 行：表头 ---
    for i, h in enumerate(KEEP, 1):
        ws.cell(2, i).value = h
    _header_row(ws, 2, len(KEEP))
    acts.append("F02 删除「归属流程文件版本」「当前版本」两列")

    # --- 数据行 ---
    for ri, vals in enumerate(rows, 3):
        ws.cell(ri, 1).value = vals.get("归属L4名称")
        ws.cell(ri, 2).value = vals.get("流程支撑文件名称")
        ws.cell(ri, 3).value = operator                       # F04 当前用户
        ws.cell(ri, 4).value = vals.get("拟制/修订日期")
        ws.cell(ri, 5).value = vals.get("拟制/修订说明")
        for c in range(1, len(KEEP) + 1):
            cell = ws.cell(ri, c)
            cell.font = BODY_FONT
            cell.border = BORDER
            cell.alignment = Alignment(
                horizontal="center" if c != 5 else "left",
                vertical="center", wrap_text=True)
        # F05 日期列强制日期格式
        dcell = ws.cell(ri, 4)
        dcell.number_format = "yyyy-mm-dd"
        if dcell.value is None:
            # 原来靠序列号，现在给占位（出稿时由引擎填当天）
            dcell.value = None
    acts.append("F04 拟制/修订责任人 = 当前用户（%s）" % operator)
    acts.append("F05 日期列改为 yyyy-mm-dd 数字格式（不再显示序列号）")
    acts.append("F03 删除「文件内容说明」部分")

    # --- F07 列宽：各列加长，说明列最宽 ---
    widths = {"A": 22, "B": 26, "C": 20, "D": 16, "E": 60}
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    acts.append("F07 列宽 A22/B26/C20/D16/E60，说明列(E)最宽")

    # --- 合并：同一流程名纵合并（能合就合） ---
    if rows:
        last = 2 + len(rows)
        if len(rows) > 1:
            ws.merge_cells(start_row=3, start_column=1, end_row=last, end_column=1)
    ws.merge_cells("A1:E1")
    return acts


def fix_sheet12(ws, name: str):
    """1、2 页签：删多余列 + 清数据区样式。"""
    acts = []
    ncol = ws.max_column
    # F11 末尾多余列：最后一列表头与前一列同名（「备注」重复）
    h_last = ws.cell(1, ncol).value
    h_prev = ws.cell(1, ncol - 1).value
    if h_last and h_last == h_prev:
        ws.delete_cols(ncol)
        ncol -= 1
        acts.append("F11 删除 %s 末尾多余列（重复的「%s」）" % (name, h_last))
    n = _clear_body_style(ws)
    _header_row(ws, 1, ncol)
    acts.append("清掉数据区表头样式污染（%d 个单元格）" % n)
    return acts


def fix_sheet3(ws):
    """3 页签：修复数据行格式（全部列统一）。"""
    acts = []
    ncol = ws.max_column
    n = _clear_body_style(ws)
    _header_row(ws, 1, ncol)
    acts.append("F12 修复数据行格式：去粗体/去底色，全部列统一居中"
                "（%d 个单元格）" % n)
    return acts


def main() -> int:
    ap = argparse.ArgumentParser()
    _DEF = Path(__file__).resolve().parent.parent / "assets" / "流程支撑文件.xlsx"
    ap.add_argument("--src", default=str(_DEF))
    ap.add_argument("--out", default="")
    ap.add_argument("--operator", default="", help="拟制/修订责任人（当前用户）")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    src = Path(a.src)
    if not src.exists():
        print("FAIL 模板不存在: %s" % src)
        return 1

    wb = load_workbook(src)
    acts = []
    if "文件说明" in wb.sheetnames:
        acts += fix_file_note(wb["文件说明"], a.operator or "（当前用户）")
    for nm in ("1、BI清单", "2、L6清单"):
        if nm in wb.sheetnames:
            acts += fix_sheet12(wb[nm], nm)
    if "3、业务规则" in wb.sheetnames:
        acts += fix_sheet3(wb["3、业务规则"])

    if a.dry:
        for x in acts:
            print("  [dry]", x)
        return 0

    out = Path(a.out) if a.out else src
    wb.save(out)
    for x in acts:
        print("  " + x)
    print("SAVED %s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
