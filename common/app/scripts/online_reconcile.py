#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""线上↔本地 差异对账（阶段二 R2，2026-12-17）。

背景：用户会直接在飞书里改（删活动、改上游触发、删 L6 行）。本地数据根若不同步，
      就会「图没改、KCP 引用已删活动、L6 缺编号」——用户实测报的三类问题。
本程序只读：
  · 线上「流程场景清单」表 → 第 2 行表头里的 L5 活动列（如 "001 活动名"）→ 活动编号集合
  · 线上「支撑文件」→ 2、L6清单 → A 列 L5编号 集合
  · 本地 assets/流程文件模版.xlsx「L5活动说明」A 列、assets/流程支撑文件.xlsx「2、L6清单」A 列
输出：{ok, online:{l5,l6}, local:{l5,l6}, diffs:{l5_only_online,l5_only_local,l6_only_online,l6_only_local}, note}
不改任何线上/本地数据（纯对账）。用法：python online_reconcile.py [--json]
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _env() -> dict:
    out = {}
    for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_APP_SECRET2"):
        v = os.environ.get(k)
        if v:
            out[k] = v
    return out


def _creds() -> dict:
    env = _env()
    if env.get("FEISHU_APP_ID") and env.get("FEISHU_APP_SECRET"):
        return env
    try:
        import read_online_doc as R
        d = R._load_env()
        if d:
            return d
    except Exception:
        pass
    return env


def _post(url, body):
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _get(url, tk):
    req = urllib.request.Request("https://open.feishu.cn/open-apis" + url, headers={"Authorization": "Bearer " + tk})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"code": -1, "msg": str(e)[:200]}


def _token(e):
    d = _post("/auth/v3/tenant_access_token/internal", {"app_id": e.get("FEISHU_APP_ID", ""), "app_secret": e.get("FEISHU_APP_SECRET", "")})
    return d.get("tenant_access_token")


def _sheet_id(tk, tok, want):
    r = _get("/sheets/v3/spreadsheets/%s/sheets/query" % tok, tk)
    for s in ((r.get("data") or {}).get("sheets") or []):
        if want in str(s.get("title") or ""):
            return s.get("sheet_id")
    return None


def _values(tk, tok, rng):
    r = _get("/sheets/v2/spreadsheets/%s/values/%s" % (tok, urllib.parse.quote(rng)), tk)
    return (r.get("data") or {}).get("valueRange", {}).get("values") or []


def _codes_l5_labels(cells):
    out = []
    for c in cells:
        if c is None:
            continue
        m = re.match(r"^\s*(\d{3})", str(c))
        if m:
            out.append(m.group(1))
    return out


def online(tk, links):
    f = (links.get("files") or {})
    out = {"l5": [], "l6": []}
    c1 = f.get("流程场景清单", {}).get("token") or ""
    c2 = f.get("流程支撑文件", {}).get("token") or ""
    if c1:
        sid = _sheet_id(tk, c1, "流程场景清单")
        if sid:
            rows = _values(tk, c1, "%s!A1:AZ3" % sid)
            if len(rows) >= 2:
                out["l5"] = _codes_l5_labels(rows[1])
    if c2:
        sid = _sheet_id(tk, c2, "L6")
        if sid:
            rows = _values(tk, c2, "%s!A1:B40" % sid)
            for row in rows[1:]:
                if row and row[0] not in (None, ""):
                    v = str(row[0]).strip()
                    if v:
                        out["l6"].append(v)
    return out


def local(root: Path):
    from openpyxl import load_workbook
    out = {"l5": [], "l6": []}
    w = load_workbook(root / "assets" / "流程文件模版.xlsx", data_only=True)
    s = w["L5活动说明"]
    for r in range(2, s.max_row + 1):
        v = s.cell(r, 1).value
        if v is not None and str(v).strip():
            out["l5"].append(str(v).strip())
    w2 = load_workbook(root / "assets" / "流程支撑文件.xlsx", data_only=True)
    s2 = w2["2、L6清单"]
    for r in range(2, s2.max_row + 1):
        v = s2.cell(r, 1).value
        if v is not None and str(v).strip():
            out["l6"].append(str(v).strip())
    return out


def main(root: Path) -> dict:
    e = _creds()
    tk = _token(e)
    links = json.loads((root / "data" / "links.json").read_text(encoding="utf-8"))
    on = online(tk, links) if tk else {"l5": [], "l6": []}
    lo = local(root)
    s_on5, s_lo5 = set(on["l5"]), set(lo["l5"])
    s_on6, s_lo6 = set(on["l6"]), set(lo["l6"])
    diffs = {
        "l5_only_online": sorted(s_on5 - s_lo5), "l5_only_local": sorted(s_lo5 - s_on5),
        "l6_only_online": sorted(s_on6 - s_lo6), "l6_only_local": sorted(s_lo6 - s_on6),
    }
    same = not any(diffs.values())
    return {"ok": same, "online": {k: sorted(set(v)) for k, v in on.items()}, "local": {k: sorted(set(v)) for k, v in lo.items()},
            "diffs": diffs, "note": "只读对账：线上已被用户改动的部分（only_online/only_local）需由产品侧同步后重新推导图/校验"}


if __name__ == "__main__":
    root = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or os.getcwd())
    try:
        r = main(root)
    except Exception as ex:
        r = {"ok": False, "error": str(ex)[:300]}
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r.get("ok") else 1)
