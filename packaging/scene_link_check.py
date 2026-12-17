# -*- coding: utf-8 -*-
"""REQ-77 语义断言：文档 3.1 链接的「流程场景清单」在线表必须属于本流程。

验法：links.json.files.流程场景清单.url 的 token → 读该表第 2 行的活动列 →
必须覆盖本流程 L5 活动说明里的（编号 + 名称）——防「链接在登记表里但指向别的流程」（flow2 曾指到 flow1 AMOK）。
用法: DATA_ROOT=<数据根> python packaging/scene_link_check.py
"""
import io
import json
import os
import sys

sys.path.insert(0, r"C:\Users\blues\flow-expert\common\app\scripts")
import sheet_from_template as sft  # noqa: E402

DR = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or r"C:\Users\blues\.dsh\im\process-expert-run"
from openpyxl import load_workbook  # noqa: E402


def _vals(token, sid, rng):
    r = sft.api("/sheets/v2/spreadsheets/%s/values/%s!%s" % (token, sid, rng), token=sft.tok())
    return ((r.get("data") or {}).get("valueRange") or {}).get("values") or []


def _norm(s):
    return str(s or "").replace("\n", "").replace("/", " ").replace("　", " ").split()


def main():
    links = json.load(io.open(os.path.join(DR, "data", "links.json"), encoding="utf-8"))
    url = (links.get("files") or {}).get("流程场景清单", {}).get("url", "")
    tok = url.rstrip("/").split("/")[-1]
    tabs = sft.tabs(tok)
    sid = sorted(tabs.values(), key=lambda x: x.get("index", 0))[0]["sheet_id"]
    v = _vals(tok, sid, "A1:Z4")
    hdr = " ".join(str(x) for x in (v[1] if len(v) > 1 else []))
    wb = load_workbook(os.path.join(DR, "assets", "流程文件模版.xlsx"))
    ws = wb["L5活动说明"]
    miss = []
    n = 0
    for r in range(2, ws.max_row + 1):
        code = str(ws.cell(row=r, column=1).value or "").strip()
        nm = str(ws.cell(row=r, column=2).value or "").strip()
        if not code:
            continue
        n += 1
        if code not in hdr or nm not in hdr:
            miss.append((code, nm))
    ok = n > 0 and not miss
    print(("PASS " if ok else "FAIL ") + "场景清单属于本流程（活动列覆盖 L5 %d 个） | token=%s miss=%s" % (n, tok[:10], miss[:5]))
    print("SCENE_LINK PASS %d / FAIL %d" % (1 if ok else 0, 0 if ok else 1))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
