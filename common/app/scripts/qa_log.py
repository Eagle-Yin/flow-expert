#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用户问题清单：记录与检索（流程专家）。

设计见 `docs/QA复用机制.md`。一条记录六字段：
  id / asked / context / answer / lesson / tags

存储：`<数据根>/data/qa_log.jsonl`（追加式，一行一条，永不改写历史）。

子命令：
  add      追加一条
  search   按关键词检索（开工前用）
  list     列出最近 N 条
  pending  检查「本轮用户提了问题但日志没记」的提示
  stats    按 tag 统计（喂给 distill）
  selftest 自检（判据 QA-LOG-1 用）

用法：
  python qa_log.py add --asked "文件说明日期显示成数字" \
      --context "支撑文件模板·文件说明·D列" \
      --answer "写 date 值 + number_format=yyyy-mm-dd" \
      --lesson "Excel 日期列必须同时给 date 值和格式" --tags excel,日期,格式
  python qa_log.py search 日期
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

FIELDS = ("id", "asked", "context", "answer", "lesson", "tags")


def _data_root() -> Path:
    """数据根：与产品其它脚本同口径（DATA_ROOT / PLUGIN_DATA）。"""
    for k in ("DATA_ROOT", "PLUGIN_DATA"):
        v = os.environ.get(k)
        if v:
            return Path(v)
    return Path.home() / ".dsh" / "im" / "process-expert-run"


def log_path() -> Path:
    return _data_root() / "data" / "qa_log.jsonl"


def _read_all() -> list:
    p = log_path()
    if not p.exists():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def _next_id(rows) -> str:
    mx = 0
    for r in rows:
        m = re.match(r"QA-(\d+)$", str(r.get("id") or ""))
        if m:
            mx = max(mx, int(m.group(1)))
    return "QA-%04d" % (mx + 1)


def cmd_add(a) -> int:
    rows = _read_all()
    tags = [t.strip() for t in (a.tags or "").split(",") if t.strip()]
    rec = {
        "id": _next_id(rows),
        "asked": (a.asked or "").strip(),
        "context": (a.context or "").strip(),
        "answer": (a.answer or "").strip(),
        "lesson": (a.lesson or "").strip(),
        "tags": tags,
        "at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    missing = [f for f in ("asked", "lesson") if not rec.get(f)]
    if missing:
        print("FAIL 必填字段为空：%s" % missing, file=sys.stderr)
        return 2
    p = log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print("%s 已记录" % rec["id"])
    return 0


def cmd_search(a) -> int:
    rows = _read_all()
    kw = (a.keyword or "").strip()
    if not kw:
        print("用法：qa_log.py search <关键词>", file=sys.stderr)
        return 2
    hits = []
    for r in rows:
        blob = " ".join(str(r.get(k) or "") for k in
                        ("asked", "context", "answer", "lesson")) + " " + \
               " ".join(r.get("tags") or [])
        if kw in blob:
            hits.append(r)
    if not hits:
        print("未命中「%s」（共 %d 条记录）。查不到不等于没坑——这是新坑，记得收工补记。"
              % (kw, len(rows)))
        return 0
    print("命中 %d 条「%s」：" % (len(hits), kw))
    for r in hits:
        print("  %s [%s] %s" % (r.get("id"), ",".join(r.get("tags") or []),
                                r.get("asked")))
        print("       教训：%s" % (r.get("lesson") or ""))
    return 0


def cmd_list(a) -> int:
    rows = _read_all()
    n = int(a.n or 20)
    for r in rows[-n:]:
        print("  %s %s [%s] %s" % (r.get("id"), r.get("at", ""),
                                  ",".join(r.get("tags") or []), r.get("asked")))
    print("  共 %d 条" % len(rows))
    return 0


def cmd_stats(a) -> int:
    rows = _read_all()
    from collections import Counter
    c = Counter()
    for r in rows:
        for t in (r.get("tags") or []):
            c[t] += 1
    print("共 %d 条记录" % len(rows))
    for t, n in c.most_common():
        print("  %-16s %d" % (t, n))
    return 0


def cmd_pending(a) -> int:
    """提示检查：今天还没记任何条目就提醒补记。"""
    rows = _read_all()
    today = datetime.now().strftime("%Y-%m-%d")
    todays = [r for r in rows if str(r.get("at") or "").startswith(today)]
    if not todays:
        print("提醒：今天(%s)还没有任何记录。如果本轮用户提过问题或要求，请补记："
              % today)
        print("  qa_log.py add --asked ... --lesson ... --tags ...")
    else:
        print("今天已记 %d 条" % len(todays))
    return 0


def cmd_selftest(a) -> int:
    """自检：字段完整性 + 存储可读写。"""
    rows = _read_all()
    bad = []
    for r in rows:
        miss = [f for f in FIELDS if f not in r]
        if miss:
            bad.append("%s 缺字段 %s" % (r.get("id", "?"), miss))
    p = log_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        probe = p.parent / ".qa_probe"
        probe.write_text("x", encoding="utf-8")
        probe.unlink()
        writable = True
    except Exception:
        writable = False
    if bad:
        print("FAIL 记录字段不全：%s" % bad[:3])
        return 1
    if not writable:
        print("FAIL 数据根不可写：%s" % p.parent)
        return 1
    print("SELFTEST PASS 共 %d 条记录，字段齐全，数据根可写" % len(rows))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    a1 = sub.add_parser("add"); a1.set_defaults(fn=cmd_add)
    a1.add_argument("--asked", required=True); a1.add_argument("--context", default="")
    a1.add_argument("--answer", default=""); a1.add_argument("--lesson", required=True)
    a1.add_argument("--tags", default="")

    a2 = sub.add_parser("search"); a2.set_defaults(fn=cmd_search)
    a2.add_argument("keyword")

    a3 = sub.add_parser("list"); a3.set_defaults(fn=cmd_list)
    a3.add_argument("--n", default=20)

    a4 = sub.add_parser("stats"); a4.set_defaults(fn=cmd_stats)
    a5 = sub.add_parser("pending"); a5.set_defaults(fn=cmd_pending)
    a6 = sub.add_parser("selftest"); a6.set_defaults(fn=cmd_selftest)

    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
