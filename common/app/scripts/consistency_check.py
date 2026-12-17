#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一致性校验（阶段二 R2，2026-12-17 用户实测问题后新增）。

用户实测的三类「整体性/系统性破坏」：
  ① KCP 章节出现了 L5 活动里不存在的编号（例：019）
  ② 场景清单/活动说明已删 018 并改上游触发，但流程图（spec）没改
  ③ L6 清单只覆盖了部分 L5 活动（例：15 个、缺 016/017）
本脚本按**规则**检查（不看某一版数据）：
  C1 KCP 的 code 必须全部出现在 L5 活动编号集合里
  C2 L6 清单的 L5编号 集合 == L5 活动编号集合（缺/多都报）
  C3 流程图活动节点 id 集合 == L5 活动编号集合（缺/多都报）
  C4 制度支撑章节不做校验、不提示（本脚本不检查 institution_files）

用法：
  python consistency_check.py [--root <数据根>] [--json]
返回 JSON：{ok, checks:{C1,C2,C3}, l5_codes, issues:[...]}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

try:
    from openpyxl import load_workbook
except Exception:  # pragma: no cover
    load_workbook = None


def _root(arg: str) -> Path:
    if arg:
        return Path(arg)
    for k in ("PLUGIN_DATA", "DATA_ROOT", "SKILL_HOME"):
        v = os.environ.get(k)
        if v:
            return Path(v)
    return Path.cwd()


def _asset(root: Path, name: str) -> Path:
    """资产文件：数据根运行时副本优先；副本缺失（可删重建）→ 回退仓库唯一源 / 自动重建。"""
    p = root / "assets" / name
    if p.exists():
        return p
    try:
        from _paths import assets_dir
        q = assets_dir() / name
        if q.exists():
            return q
    except Exception:
        pass
    return p


def _l5_codes(root: Path) -> list[str]:
    p = _asset(root, "流程文件模版.xlsx")
    w = load_workbook(p, data_only=True)
    s = w["L5活动说明"]
    out = []
    for r in range(2, s.max_row + 1):
        v = s.cell(r, 1).value
        if v is not None and str(v).strip():
            out.append(str(v).strip())
    return out


def _l6_codes(root: Path) -> list[str]:
    p = _asset(root, "流程支撑文件.xlsx")
    w = load_workbook(p, data_only=True)
    s = w["2、L6清单"]
    out = []
    for r in range(2, s.max_row + 1):
        v = s.cell(r, 1).value
        if v is not None and str(v).strip():
            out.append(str(v).strip())
    return out


def _kcp_codes(root: Path) -> list[str]:
    d = json.loads((root / "data" / "doc_content.json").read_text(encoding="utf-8"))
    out = []
    for k in d.get("risk_controls") or []:
        c = k.get("code")
        if c is not None and str(c).strip():
            out.append(str(c).strip())
    return out


def _spec_act_ids(root: Path) -> list[str]:
    sd = root / "spec"
    cands = sorted(sd.glob("3.2*.json")) if sd.exists() else []
    if not cands:
        return []
    s = json.loads(cands[0].read_text(encoding="utf-8"))
    out = []
    for n in s.get("nodes") or []:
        if str(n.get("type") or "") == "act" and n.get("id") is not None:
            out.append(str(n["id"]).split("#")[0])
    return out


def check(root: Path) -> dict:
    issues = []
    l5 = _l5_codes(root)
    l5set = set(l5)
    kcp = _kcp_codes(root)
    l6 = _l6_codes(root)
    acts = _spec_act_ids(root)

    bad_kcp = sorted(set(kcp) - l5set)
    if bad_kcp:
        issues.append("C1 KCP 引用了不存在的 L5 活动编号: %s" % ",".join(bad_kcp))

    l6_missing = sorted(l5set - set(l6))
    l6_extra = sorted(set(l6) - l5set)
    if l6_missing or l6_extra:
        issues.append("C2 L6清单 L5编号 与 L5活动 不一致：缺 %s / 多 %s" % (",".join(l6_missing) or "-", ",".join(l6_extra) or "-"))

    fig_missing = sorted(l5set - set(acts))
    fig_extra = sorted(set(acts) - l5set)
    if fig_missing or fig_extra:
        issues.append("C3 流程图活动节点 与 L5活动 不一致：缺 %s / 多 %s" % (",".join(fig_missing) or "-", ",".join(fig_extra) or "-"))

    return {"ok": not issues, "checks": {"C1": not bad_kcp, "C2": not (l6_missing or l6_extra), "C3": not (fig_missing or fig_extra)},
            "l5_codes": l5, "kcp_codes": kcp, "l6_codes": sorted(set(l6)), "figure_act_ids": sorted(set(acts)), "issues": issues}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = check(_root(a.root))
    print(json.dumps(r, ensure_ascii=False))
    sys.exit(0 if r["ok"] else 1)
