#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""[DEPRECATED 2026-12-17 M1] 以线上为权威：同步本地 assets 的 L5/L6 编号集合（阶段二 R2，2026-12-17）——online-first 后在线模型直接为准，本脚本退出主链（保留仅供排障对照）。

背景：用户会直接改线上场景清单/L6（删活动、改上游触发…）。本地不同步就会出
      「KCP 引已删活动 / 图没改 / L6 缺编号」。本脚本：
        1) 读线上：场景清单表头 L5 列（编号）、支撑文件 2、L6清单 A 列（L5编号）
        2) 本地：assets/流程文件模版.xlsx → 「L5活动说明」删掉编号不在线上 L5 的整行；
                 「流程场景清单」删掉编号不在线上 L5 的 L5 活动列
                 assets/流程支撑文件.xlsx → 「2、L6清单」删掉 L5编号不在线上 L6 的整行
        3) 先备份原 xlsx（.bak-sync-<时间>）；输出 before/after 编号集合
后续（图/spec 重生成、KCP 修正、重发布）由产品管线完成。
用法：python sync_from_online.py [--dry] [--root <数据根>]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _rows_codes(ws, col=1):
    out = []
    for r in range(2, ws.max_row + 1):
        v = ws.cell(r, col).value
        if v is not None and str(v).strip():
            out.append((r, str(v).strip()))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    root = Path(a.root or os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or "")
    if not root or not root.exists():
        print(json.dumps({"ok": False, "error": "no data root"}, ensure_ascii=False)); sys.exit(1)
    import online_reconcile as OR
    import urllib.request  # noqa

    tk = OR._token(OR._creds())
    links = json.loads((root / "data" / "links.json").read_text(encoding="utf-8"))
    on = OR.online(tk, links)
    on_l5, on_l6 = set(on.get("l5") or []), set(on.get("l6") or [])
    if not on_l5:
        print(json.dumps({"ok": False, "error": "在线 L5 为空，不动本地"}, ensure_ascii=False)); sys.exit(1)

    from openpyxl import load_workbook
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    res = {"ok": True, "online_l5": sorted(on_l5), "online_l6": sorted(on_l6), "dry": a.dry, "deleted": {}}

    p1 = root / "assets" / "流程文件模版.xlsx"
    if not a.dry:
        shutil.copy2(p1, p1.with_name(p1.stem + ".bak-sync-" + stamp + ".xlsx"))
    wb = load_workbook(p1)
    # 1) L5活动说明：删行（编号不在线上 L5）
    ws = wb["L5活动说明"]
    del_rows = [r for r, code in _rows_codes(ws) if code not in on_l5]
    res["deleted"]["l5_rows"] = [ws.cell(r, 1).value for r in del_rows]
    if not a.dry:
        for r in sorted(del_rows, reverse=True):
            ws.delete_rows(r)
    # 2) 流程场景清单：删列（表头行里 3 位编号不在线上 L5）
    ws2 = wb["流程场景清单"]
    del_cols = []
    hdr_row = 2
    for c in range(1, ws2.max_column + 1):
        v = ws2.cell(hdr_row, c).value
        m = re.match(r"^\s*(\d{3})", str(v or ""))
        if m and m.group(1) not in on_l5:
            del_cols.append(c)
    res["deleted"]["scene_cols"] = [str(ws2.cell(hdr_row, c).value)[:24] for c in del_cols]
    if not a.dry and del_cols:
        for c in sorted(del_cols, reverse=True):
            ws2.delete_cols(c)
    if not a.dry:
        wb.save(p1)

    p2 = root / "assets" / "流程支撑文件.xlsx"
    if not a.dry:
        shutil.copy2(p2, p2.with_name(p2.stem + ".bak-sync-" + stamp + ".xlsx"))
    wb2 = load_workbook(p2)
    ws3 = wb2["2、L6清单"]
    del_rows2 = [r for r, code in _rows_codes(ws3) if code not in on_l6]
    res["deleted"]["l6_rows"] = [ws3.cell(r, 1).value for r in del_rows2]
    if not a.dry:
        for r in sorted(del_rows2, reverse=True):
            ws3.delete_rows(r)
        wb2.save(p2)

    print(json.dumps(res, ensure_ascii=False)[:800])


if __name__ == "__main__":
    main()
