#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2：一致性校验跑在【在线文档模型】上（online-first）。

在线文档是唯一事实源：
  · KCP 编号 ← 第 2 章表「活动编号」列
  · L5 编号 ← 第 5 章表「编号」列
  · L6 的 L5编号 ← 线上「支撑文件」表（Sheets API，online_reconcile.online）
  · 图活动节点 ← 派生 spec（C3 仍用本地 spec，图是 png 无法读节点）
输出 {ok, checks, issues, ...}；exit 0/1。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _doc():
    root = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or (Path.home() / ".dsh" / "im" / "process-expert-run"))
    try:
        d = json.loads((root / "data" / "registry.json").read_text(encoding="utf-8"))
    except Exception:
        return ""
    _flows = d.get("flows") if isinstance(d, dict) else None
    if isinstance(_flows, dict):
        for v in _flows.values():
            if isinstance(v, dict) and (v.get("doc") or v.get("doc_token")):
                return v.get("doc") or v.get("doc_token")
    return ""


def _codes(model, chapter_sub, header_sub):
    for c in model.get("chapters") or []:
        if chapter_sub in (c.get("title") or ""):
            for t in c.get("tables") or []:
                rows = t.get("rows") or []
                if rows and header_sub in (rows[0][0] if rows[0] else ""):
                    return [str(r[0]).strip() for r in rows[1:] if r and r[0] is not None and str(r[0]).strip()]
    return []


def _spec_ids(root):
    sd = root / "spec"
    cands = sorted(sd.glob("3.2*.json")) if sd.exists() else []
    if not cands:
        return []
    s = json.loads(cands[0].read_text(encoding="utf-8"))
    return sorted({str(n.get("id", "")).split("#")[0] for n in s.get("nodes") or [] if str(n.get("type")) == "act"})


def check():
    import online_doc_model as M
    import online_reconcile as OR
    root = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or (Path.home() / ".dsh" / "im" / "process-expert-run"))
    doc = _doc()
    issues = []
    if not doc:
        return {"ok": False, "error": "no doc token in registry"}
    tk = M.tenant(M._creds())
    model = M.build_model(doc, tk)
    kcp = _codes(model, "关键风险控制点", "活动编号")
    l5 = _codes(model, "L5活动说明", "编号")
    links = json.loads((root / "data" / "links.json").read_text(encoding="utf-8"))
    on = OR.online(tk, links)
    l6 = list(on.get("l6") or [])
    acts = _spec_ids(root)

    bad = sorted(set(kcp) - set(l5))
    if bad:
        issues.append("C1 KCP 引用了不存在的 L5 活动编号: %s" % ",".join(bad))
    l6_missing = sorted(set(l5) - set(l6))
    l6_extra = sorted(set(l6) - set(l5))
    if l6_missing or l6_extra:
        issues.append("C2 L6清单 与 在线 L5 不一致：缺 %s / 多 %s" % (",".join(l6_missing) or "-", ",".join(l6_extra) or "-"))
    f_missing = sorted(set(l5) - set(acts))
    f_extra = sorted(set(acts) - set(l5))
    if f_missing or f_extra:
        issues.append("C3 图活动节点 与 在线 L5 不一致：缺 %s / 多 %s" % (",".join(f_missing) or "-", ",".join(f_extra) or "-"))
    return {"ok": not issues, "checks": {"C1": not bad, "C2": not (l6_missing or l6_extra), "C3": not (f_missing or f_extra)},
            "online_l5": l5, "online_kcp": kcp, "online_l6": sorted(set(l6)), "spec_acts": acts, "issues": issues}


if __name__ == "__main__":
    try:
        r = check()
    except Exception as ex:
        r = {"ok": False, "error": str(ex)[:300]}
    print(json.dumps(r, ensure_ascii=False)[:900])
    sys.exit(0 if r.get("ok") else 1)
