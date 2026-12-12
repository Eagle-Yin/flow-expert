# -*- coding: utf-8 -*-
"""把飞书文档里的所有表格按行列精确还原为 TSV，供逐格比对。"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# 工作区根：由 host_paths 统一解析（换宿主不改代码）
from _paths import data_dir
PKG = Path(__file__).resolve().parent.parent
HOME = Path(skill_home())
BASE = "https://open.feishu.cn/open-apis"


def env():
    d = {}
    for line in (HOME / ".env").read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.strip() and not line.lstrip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


_TOK = None


def token():
    """按需取 tenant_access_token（import 本模块时不联网）。"""
    global _TOK
    if _TOK:
        return _TOK
    E = env()
    req = urllib.request.Request(BASE + "/auth/v3/tenant_access_token/internal",
                                 data=json.dumps({"app_id": E["FEISHU_APP_ID"],
                                                  "app_secret": E["FEISHU_APP_SECRET"]}).encode(),
                                 method="POST")
    req.add_header("Content-Type", "application/json; charset=utf-8")
    _TOK = json.load(urllib.request.urlopen(req, timeout=30))["tenant_access_token"]
    return _TOK


def api(path):
    r = urllib.request.Request(BASE + path)
    r.add_header("Authorization", "Bearer " + token())
    try:
        return json.load(urllib.request.urlopen(r, timeout=60))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode(errors="replace"))


def obj_token(wiki_token):
    d = api("/wiki/v2/spaces/get_node?token=" + wiki_token)
    return d["data"]["node"]["obj_token"]


def blocks(doc):
    out, pt = [], ""
    while True:
        q = f"/docx/v1/documents/{doc}/blocks?page_size=500" + (f"&page_token={pt}" if pt else "")
        r = api(q)
        out += r["data"]["items"]
        if not r["data"].get("has_more"):
            return out
        pt = r["data"]["page_token"]


def cell_text(b, byid):
    s = []
    for cid in b.get("children") or []:
        c = byid.get(cid) or {}
        for el in (c.get("text") or {}).get("elements") or []:
            t = (el.get("text_run") or {}).get("content")
            if t:
                s.append(t)
    return "".join(s).replace("\n", " ").strip()


def tables(doc):
    bs = blocks(doc)
    byid = {b["block_id"]: b for b in bs}
    res = []
    for b in bs:
        if b.get("block_type") != 31:
            continue
        p = b["table"]["property"]
        rows, cols = p["row_size"], p["column_size"]
        cells = b["table"]["cells"]
        grid = []
        for r in range(rows):
            grid.append([cell_text(byid.get(cells[r * cols + c], ), byid) if cells[r * cols + c] in byid else ""
                         for c in range(cols)])
        res.append((rows, cols, grid))
    return res


if __name__ == "__main__":
    for name, wt in [("INST", "WbzbwfjzQizP8dkhBCycEOoAnjG"),
                     ("RPT", "EgyRwRaiUiE56HkhiDDcCatbn6d")]:
        doc = obj_token(wt)
        ts = tables(doc)
        print(f"### {name} doc={doc} 表格数={len(ts)}")
        lines = []
        for i, (rows, cols, grid) in enumerate(ts, 1):
            lines.append(f"\n== 表{i}  {rows}行 x {cols}列")
            for r in grid:
                lines.append(" | ".join(r))
        txt = "\n".join(lines)
        out = data_dir("data") / f"tables-{name}.txt"
        out.write_text(txt, encoding="utf-8")
        print(txt[:200])
        print("->", out, len(txt), "字符")
