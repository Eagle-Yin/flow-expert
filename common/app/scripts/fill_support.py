# -*- coding: utf-8 -*-
"""只更新「流程支撑文件」四个页签：把源表 assets/流程支撑文件.xlsx 的内容逐格写进线上表。

为什么单独一条：build_support() 建表时会先 blank 掉 BI清单/L6清单/业务规则，只回写文件说明与
L5 编号名称，所以新建的支撑文件里 BI 与业务规则是空的；内容必须由源表整表覆盖一次。
只写值不动样式（样式来自 wiki 模板复制），写完用 cmp_support.py 逐格回读。
"""
import importlib.util
import json
import pathlib

from _paths import data_dir
PKG = pathlib.Path(__file__).resolve().parents[1]


def main():
    """入口（import 时不联网）。"""
    _s = importlib.util.spec_from_file_location("us", PKG / "scripts" / "update_sheets.py")
    us = importlib.util.module_from_spec(_s)
    _s.loader.exec_module(us)

    tok = us.token()
    U = json.loads((data_dir("data") / "upload_result.json").read_text(encoding="utf-8"))
    st = U["流程支撑文件"]["token"]
    book = PKG / "assets" / "流程支撑文件.xlsx"
    q = us.api("GET", "/sheets/v3/spreadsheets/%s/sheets/query" % st, tok)
    ids = {s["title"]: s["sheet_id"] for s in q["data"]["sheets"]}

    vr = []
    for n in ["文件说明", "1、BI清单", "2、L6清单", "3、业务规则"]:
        rows = us.rows_of(book, n)
        nc = max(len(r) for r in rows)
        vr.append({"range": "%s!A1:%s%d" % (ids[n], us.col(nc), len(rows)), "values": rows})
        print(n, len(rows), "x", nc)
    r = us.api("POST", "/sheets/v2/spreadsheets/%s/values_batch_update" % st, tok,
               data=json.dumps({"valueRanges": vr}).encode())
    print("code", r.get("code"), (r.get("msg") or "")[:60])


if __name__ == "__main__":
    main()
