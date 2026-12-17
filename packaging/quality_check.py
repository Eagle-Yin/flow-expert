# -*- coding: utf-8 -*-
"""质量规则库 quality-rules.json 的机算部分（auto 规则；草稿在 workspace）。

用法：DATA_ROOT=<数据根> python quality_check.py
读：data/doc_content.json、assets/流程文件模版.xlsx（角色职责 / 绩效指标 / L5活动说明）
"""
import io
import json
import os
import sys

from openpyxl import load_workbook

DR = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or r"C:\Users\blues\.dsh\im\process-expert-run"
res = []


def rec(rid, ok, detail):
    res.append((rid, bool(ok), str(detail)[:140]))


dc = json.load(io.open(os.path.join(DR, "data", "doc_content.json"), encoding="utf-8"))
wb = load_workbook(os.path.join(DR, "assets", "流程文件模版.xlsx"))

# Q-SJ-01 角色职责三件套
ws = wb["流程角色职责"]
bad = []
for r in range(2, ws.max_row + 1):
    vals = [ws.cell(row=r, column=c).value for c in (2, 3, 4, 5)]
    if not vals[0]:
        continue
    if not (str(vals[1] or "").strip() and str(vals[2] or "").strip() and str(vals[3] or "").strip()):
        bad.append(vals[0])
rec("Q-SJ-01 角色职责含职责+岗位+授权规则", not bad, "bad=%s" % bad[:5])

# Q-SJ-12 KCP 1-3 且每个 KCP 至少 1 个 PPI
rc = dc.get("risk_controls") or []
ok12 = 1 <= len(rc) <= 3 and all((x.get("kpi") or []) for x in rc)
rec("Q-SJ-12 KCP 1–3 个且各配 ≥1 PPI", ok12, "n=%d" % len(rc))

# Q-SJ-13 PPI：≥1 个且每个有定义/目的/计算公式
ws = wb["流程绩效指标"]
badk = []
n = 0
for r in range(2, ws.max_row + 1):
    nm = str(ws.cell(row=r, column=2).value or "").strip()
    if not nm:
        continue
    n += 1
    df = str(ws.cell(row=r, column=3).value or "").strip()
    fm = str(ws.cell(row=r, column=8).value or "").strip()
    if not (df and fm):
        badk.append(nm)
rec("Q-SJ-13 PPI ≥1 且每个有定义+计算公式", n >= 1 and not badk, "n=%d bad=%s" % (n, badk[:4]))

# Q-SJ-05 8 要素：文档 7 段由 readback 验；这里验 L5活动说明 5 表配套 + KCP/PPI 表
ws = wb["L5活动说明"]
l5 = sum(1 for r in range(2, ws.max_row + 1) if str(ws.cell(row=r, column=1).value or "").strip())
rec("Q-SJ-05 8 要素齐（L5 活动表/KCP/PPI/角色 已读为实）", l5 > 0 and len(rc) > 0 and n > 0, "L5=%d KCP=%d PPI=%d" % (l5, len(rc), n))

# Q-SJ-11 支撑文件（template_diff 才是硬闸；此处只报存在）
ok11 = os.path.exists(os.path.join(DR, "assets", "流程支撑文件.xlsx"))
rec("Q-SJ-11 支撑文件存在（细项见 template_diff）", ok11, str(ok11))

for rid, ok, d in res:
    print(("PASS " if ok else "FAIL ") + rid + " | " + d)
np = sum(1 for _, ok, _ in res if ok)
print("QUALITY_CHECK PASS %d / FAIL %d" % (np, len(res) - np))
sys.exit(0 if np == len(res) else 1)
