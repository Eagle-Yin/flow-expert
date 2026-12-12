# -*- coding: utf-8 -*-
"""只读比对：线上「流程支撑文件」四个页签 vs 源表 assets/流程支撑文件.xlsx。不写任何东西。"""
import importlib.util
import json
import pathlib
import openpyxl

from _paths import data_dir
PKG = pathlib.Path(__file__).resolve().parents[1]
_s = importlib.util.spec_from_file_location("us", PKG / "scripts" / "update_sheets.py")
us = importlib.util.module_from_spec(_s)
_s.loader.exec_module(us)

tok = us.token()
U = json.loads((data_dir("data") / "upload_result.json").read_text(encoding="utf-8"))
st = U["流程支撑文件"]["token"]
q = us.api("GET", "/sheets/v3/spreadsheets/%s/sheets/query" % st, tok)
ids = {s["title"]: s["sheet_id"] for s in q["data"]["sheets"]}
book = PKG / "assets" / "流程支撑文件.xlsx"
wb = openpyxl.load_workbook(book, data_only=True)


def norm(rows):
    out = []
    for r in rows:
        if all(c is None or str(c).strip() == "" for c in r):
            continue
        out.append(["" if c is None else (c.strftime("%Y-%m-%d") if hasattr(c, "strftime") else str(c).strip()) for c in r])
    return out


res = {}
for n in ["文件说明", "1、BI清单", "2、L6清单", "3、业务规则"]:
    src = norm(wb[n].iter_rows(values_only=True))
    nc = max(len(r) for r in src)
    rg = "%s!A1:%s%d" % (ids[n], us.col(nc), len(src))
    r = us.api("GET", "/sheets/v2/spreadsheets/%s/values/%s" % (st, rg), tok)
    live = norm(r.get("data", {}).get("valueRange", {}).get("values", []))
    diff = [i + 1 for i in range(min(len(live), len(src)))
            if [str(x).rstrip() for x in live[i]] != [str(x) for x in src[i]]]
    res[n] = {"src": len(src), "live": len(live), "ndiff": len(diff), "rows": diff[:5]}
print(json.dumps(res, ensure_ascii=False))
