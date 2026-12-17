#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""定版基线（REQ-63 定版冻结；任务执行方案 v2 · P0-1）。

用法：
  python packaging/baseline_snapshot.py snapshot [--name 20261217-1] [--data-root <数据根>]
  python packaging/baseline_snapshot.py diff     [--name 20261217-1] [--data-root <数据根>]
  python packaging/baseline_snapshot.py list
  python packaging/baseline_snapshot.py selftest

产出：<数据根>/data/baseline/<name>/
  manifest.json  —— 可与线上现状逐项比对的「定版状态」（不含时间戳，稳定可比）
  doc_model.json —— 线上文档模型快照（章节/表/列宽/图）
  spec.json      —— spec 快照
  quality_comments.json —— 批注 state 快照
判据：同态两次 snapshot 的 state 一致；diff 全等 → 0 差异（exit 0）；注入变异（如列宽 +1）→ 必报差异（exit 1）。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import sys
import time
import urllib.request
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "common" / "app" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

BASE = "https://open.feishu.cn/open-apis"


def _data_root(arg: str) -> Path:
    return Path(arg or os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")
                or (Path.home() / ".dsh" / "im" / "process-expert-run"))


import os  # noqa: E402


def _creds(root: Path) -> dict:
    d = {}
    p = root / ".env"
    if p.exists():
        for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                d[k.strip()] = v.strip().strip('"').strip("'")
    return d


def _doc_token(root: Path) -> str:
    p = root / "data" / "registry.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        for v in (d.get("flows") or {}).values():
            if isinstance(v, dict) and (v.get("doc_token") or v.get("doc")):
                return v.get("doc_token") or v.get("doc")
    except Exception:
        pass
    return ""


def _sha(p: Path) -> str:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except Exception:
        return ""


def _get(path: str, tk: str):
    req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + tk})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())


def _comments(doc: str, tk: str):
    out, pt = [], ""
    for _ in range(30):
        q = "/drive/v1/files/%s/comments?file_type=docx&page_size=50" % doc
        if pt:
            q += "&page_token=" + urllib.parse.quote(pt)
        j = _get(q, tk)
        dd = j.get("data") or {}
        out += dd.get("items") or []
        if not dd.get("has_more"):
            break
        pt = dd.get("page_token") or ""
    return out


def _xlsx_summary(root: Path) -> dict:
    out = {}
    try:
        from openpyxl import load_workbook
    except Exception:
        return out
    for f in sorted((root / "assets").glob("*.xlsx")):
        if ".bak" in f.name:
            continue
        ent = {"sha256": _sha(f), "sheets": {}}
        try:
            wb = load_workbook(f, data_only=True)
            for sn in wb.sheetnames:
                ws = wb[sn]
                ent["sheets"][sn] = {"rows": ws.max_row, "cols": ws.max_column,
                                     "merges": len(list(ws.merged_cells.ranges))}
        except Exception as e:
            ent["error"] = str(e)[:80]
        out[f.name] = ent
    return out


def _spec_summary(root: Path) -> dict:
    sd = root / "spec"
    cands = sorted(sd.glob("3.2*.json")) if sd.exists() else []
    if not cands:
        return {}
    s = cands[0]
    try:
        j = json.loads(s.read_text(encoding="utf-8"))
    except Exception:
        return {"file": s.name, "sha256": _sha(s)}
    return {"file": s.name, "sha256": _sha(s),
            "nodes": len(j.get("nodes") or []), "edges": len(j.get("edges") or [])}


def _figure_summary(root: Path, spec_file: str = "") -> dict:
    fd = root / "figures"
    stem = Path(spec_file).stem if spec_file else ""
    for p in sorted(fd.glob("3.2-*.png")):
        if stem and not p.name.startswith(stem):
            continue
        return {"file": p.name, "sha256": _sha(p), "bytes": p.stat().st_size}
    return {}


def current_state(root: Path, tk: str, doc: str) -> tuple[dict, dict]:
    """当前线上 + 本地资产状态（参与 diff 的稳定字段）与文档模型原始快照。"""
    import online_doc_model as M
    model = M.build_model(doc, tk)
    heads, tables = [], []
    for c in model.get("chapters") or []:
        heads.append({"title": c.get("title"), "level": c.get("level")})
        for t in c.get("tables") or []:
            rows = t.get("rows") or []
            tables.append({"rows": len(rows), "cols": t.get("cols"),
                           "widths_px": list(t.get("widths_px") or []),
                           "header": "|".join((rows[0] if rows else [])[:6])[:80]})
    cs = _comments(doc, tk)
    active = sorted(str(c.get("comment_id")) for c in cs if not c.get("is_solved"))
    sp = _spec_summary(root)
    state = {
        "doc_token": doc,
        "doc": {"title": model.get("title"), "block_count": model.get("block_count"),
                "headings": heads, "tables": tables, "images": model.get("images")},
        "comments": {"total": len(cs), "active": len(active), "active_ids": active},
        "xlsx": _xlsx_summary(root),
        "spec": sp,
        "figure": _figure_summary(root, sp.get("file", "")),
    }
    return state, model


def _diff(a, b, path="") -> list:
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append({"path": path + "/" + k, "baseline": None, "current": b[k]})
            elif k not in b:
                out.append({"path": path + "/" + k, "baseline": a[k], "current": None})
            else:
                out.extend(_diff(a[k], b[k], path + "/" + k))
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append({"path": path + "/len", "baseline": len(a), "current": len(b)})
        for i in range(min(len(a), len(b))):
            out.extend(_diff(a[i], b[i], path + "/%d" % i))
    else:
        if a != b:
            out.append({"path": path, "baseline": a, "current": b})
    return out


def _bdir(root: Path, name: str) -> Path:
    return root / "data" / "baseline" / name


def cmd_snapshot(root: Path, name: str) -> int:
    import online_doc_model as M
    tk = M.tenant(_creds(root))
    doc = _doc_token(root)
    if not tk or not doc:
        print(json.dumps({"ok": False, "error": "无 token 或 doc"}, ensure_ascii=False)); return 2
    state, model = current_state(root, tk, doc)
    bd = _bdir(root, name)
    bd.mkdir(parents=True, exist_ok=True)
    man = {"version": 1, "name": name, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "state": state}
    (bd / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    (bd / "doc_model.json").write_text(json.dumps(model, ensure_ascii=False, indent=1), encoding="utf-8")
    spf = (state.get("spec") or {}).get("file") or ""
    pairs = [(root / "data" / "quality_comments.json", "quality_comments.json")]
    if spf:
        pairs.insert(0, (root / "spec" / spf, "spec.json"))
    for src, dst in pairs:
        try:
            if src.exists():
                shutil.copy2(src, bd / dst)
        except Exception:
            pass
    print(json.dumps({"ok": True, "name": name, "dir": str(bd), "doc_token": doc,
                      "tables": [(t["rows"], t["cols"], t["widths_px"]) for t in state["doc"]["tables"]],
                      "comments_active": state["comments"]["active"]}, ensure_ascii=False))
    return 0


def cmd_diff(root: Path, name: str) -> int:
    import online_doc_model as M
    bd = _bdir(root, name)
    mp = bd / "manifest.json"
    if not mp.exists():
        print(json.dumps({"ok": False, "error": "baseline 不存在: %s" % mp}, ensure_ascii=False)); return 2
    base = json.loads(mp.read_text(encoding="utf-8")).get("state") or {}
    tk = M.tenant(_creds(root))
    doc = _doc_token(root)
    if not (tk and doc):
        print(json.dumps({"ok": False, "error": "无 token 或 doc"}, ensure_ascii=False)); return 2
    cur, _model = current_state(root, tk, doc)
    diffs = _diff(base, cur)
    print(json.dumps({"ok": not diffs, "name": name, "diff_count": len(diffs),
                      "diffs": diffs[:40]}, ensure_ascii=False))
    return 0 if not diffs else 1


def cmd_list(root: Path) -> int:
    bd = root / "data" / "baseline"
    items = []
    if bd.exists():
        for d in sorted(bd.iterdir()):
            mp = d / "manifest.json"
            if mp.exists():
                try:
                    m = json.loads(mp.read_text(encoding="utf-8"))
                    items.append({"name": d.name, "created_at": m.get("created_at"),
                                  "doc_token": (m.get("state") or {}).get("doc_token")})
                except Exception:
                    pass
    print(json.dumps({"ok": True, "baselines": items}, ensure_ascii=False))
    return 0


def cmd_selftest() -> int:
    """离线自证：同态 diff=0；对基线注入变异（列宽+1 / 删批注）→ 必报差异。"""
    base = {"doc_token": "d", "doc": {"tables": [{"rows": 3, "cols": 4, "widths_px": [60, 60, 580, 107]}],
                                       "headings": [{"title": "1、x", "level": 1}]},
            "comments": {"total": 7, "active": 7, "active_ids": ["a", "b"]}}
    cur = json.loads(json.dumps(base))
    if _diff(base, cur):
        print("SELFTEST FAIL 同态应有 0 差异"); return 1
    cur["doc"]["tables"][0]["widths_px"][0] = 61
    d1 = _diff(base, cur)
    if not any("widths_px" in x["path"] for x in d1):
        print("SELFTEST FAIL 列宽变异未报红"); return 1
    cur = json.loads(json.dumps(base)); cur["comments"]["active"] = 6
    if not _diff(base, cur):
        print("SELFTEST FAIL 批注数变异未报红"); return 1
    print("SELFTEST PASS (同态 0 差异；列宽+1 / 批注-1 必红)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["snapshot", "diff", "list", "selftest"])
    ap.add_argument("--name", default="20261217-1")
    ap.add_argument("--data-root", default="")
    a = ap.parse_args()
    if a.cmd == "selftest":
        return cmd_selftest()
    root = _data_root(a.data_root)
    if a.cmd == "snapshot":
        return cmd_snapshot(root, a.name)
    if a.cmd == "diff":
        return cmd_diff(root, a.name)
    return cmd_list(root)


if __name__ == "__main__":
    sys.exit(main())
