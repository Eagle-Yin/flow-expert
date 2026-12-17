# -*- coding: utf-8 -*-
"""[DEPRECATED 2026-12-17 M1] 把本地两张 xlsx 的最新内容覆盖写入已建好的飞书在线表格（不新建、链接不变）。

已废弃：online-first 后数据根 xlsx 不再是权威（在线文档/在线表为准），
一次性覆盖脚本退出主链，保留仅供排障对照；新能力走 deliver / doc_publish。
"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import io, json, os, urllib.error, urllib.request
from pathlib import Path
import openpyxl

from _paths import data_dir
PKG = Path(__file__).resolve().parent.parent
HOME = Path(skill_home())
BASE = "https://open.feishu.cn/open-apis"

def env():
    """凭证查找：宿主工作区 .env 优先（由 host_paths 解析）。"""
    d = {}
    cands = env_candidates()
    for path in cands:
        if not path.exists():
            continue
        for line in io.open(path, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                d.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return d

def token():
    e = env()
    r = urllib.request.Request(BASE + "/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": e["FEISHU_APP_ID"], "app_secret": e["FEISHU_APP_SECRET"]}).encode(), method="POST")
    r.add_header("Content-Type", "application/json; charset=utf-8")
    return json.load(urllib.request.urlopen(r, timeout=30))["tenant_access_token"]

def api(method, path, tok, **kw):
    r = urllib.request.Request(BASE + path, method=method, **kw)
    r.add_header("Authorization", "Bearer " + tok)
    r.add_header("Content-Type", "application/json; charset=utf-8")
    try:
        return json.load(urllib.request.urlopen(r, timeout=90))
    except urllib.error.HTTPError as e:
        try: return json.loads(e.read().decode(errors="replace"))
        except Exception: return {"code": e.code, "msg": "http error"}

def col(n):
    return chr(64 + n) if n <= 26 else "A" + chr(64 + n - 26)

def rows_of(book, sheet):
    wb = openpyxl.load_workbook(book, data_only=True); ws = wb[sheet]; out = []
    for r in ws.iter_rows(values_only=True):
        if all(c is None or str(c).strip() == "" for c in r): continue
        out.append(["" if c is None else (c.strftime("%Y-%m-%d") if hasattr(c, "strftime") else str(c).strip()) for c in r])
    return out

if __name__ == "__main__":
    import sys as _s, os as _o
    _s.path.insert(0, _o.path.dirname(_o.path.abspath(__file__)))
    tok = token()
    _lj = json.loads((data_dir("data") / "links.json").read_text(encoding="utf-8"))
    U = _lj.get("files") or _lj
    A = (data_dir("assets") / "流程文件模版.xlsx") if (data_dir("assets") / "流程文件模版.xlsx").exists() else (PKG / "assets" / "流程文件模版.xlsx")
    B = (data_dir("assets") / "流程支撑文件.xlsx") if (data_dir("assets") / "流程支撑文件.xlsx").exists() else (PKG / "assets" / "流程支撑文件.xlsx")
    jobs = [(U["流程场景清单"]["token"], A, ["流程场景清单", "流程角色职责", "L5活动说明", "流程绩效指标"]),
            (U["流程支撑文件"]["token"], B, ["文件说明", "1、BI清单", "2、L6清单", "3、业务规则"])]
    for st, book, names in jobs:
        q = api("GET", "/sheets/v3/spreadsheets/%s/sheets/query" % st, tok)
        ids = {s["title"]: s["sheet_id"] for s in q["data"]["sheets"]}
        print(st, "子表", len(ids))
        for n in names:
            if n not in ids: continue
            rows = rows_of(book, n); ncol = max(len(r) for r in rows)
            vr = {"range": "%s!A1:%s%d" % (ids[n], col(ncol), len(rows)), "values": rows}
            r = api("POST", "/sheets/v2/spreadsheets/%s/values_batch_update" % st, tok,
                    data=json.dumps({"valueRanges": [vr]}).encode())
            print("  ", n, len(rows), "x", ncol, "code", r.get("code"), (r.get("msg") or "")[:50])
