#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁汇总：一条命令跑完 M1–M10，输出汇总表与退出码。

用法：
    python packaging/run_gates.py              # 全部跑，任一红退出 1
    python packaging/run_gates.py --json       # 机器可读
    python packaging/run_gates.py --only M5,M9 # 只跑指定门禁
    python packaging/run_gates.py --reverse     # 额外跑反向自检（M5/M10/M9）

设计要点：
    - **单一入口**：CI、发版、Claude 交接都只认这一条命令；
    - **每个门禁独立超时与独立判红**，一个红不影响其余跑完（要看到全貌）；
    - **不许跳过**：`--only` 只用于本地调试，发版必须不带。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
PY = sys.executable
ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
       "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)}
# 数据根：优先宿主显式注入（PLUGIN_DATA / DATA_ROOT）。
# 缺省必须回退到 **common/app**（脚本层 data/ 的父目录），不能回退到仓库根：
# 仓库根下没有 data/ 子目录，会让 spec_check / errata_check 找不到 doc_content.json
# 与 hitl_state.json，导致 M2 在汇总跑时必红（单独跑却绿）——这是一次真实踩坑。
DEFAULT_DATA = (os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")
                or str(ROOT / "common" / "app"))
ENV.setdefault("DATA_ROOT", DEFAULT_DATA)

# 门禁清单：(编号, 名称, 命令参数, 期望出现的标记, 超时秒)
GATES = [
    ("M1", "连接器自检", ["common/mcp-server/selftest.py"], "ok", 300),
    ("M2", "全量验收 P-1…P-8", ["tests/test_package.py"], "RESULT PASS", 900),
    ("M3", "唯一源锁", ["packaging/sync_from_source.py", "--check"], "LOCK PASS", 300),
    ("M4", "工具面门禁", ["packaging/gen_tools_manifest.py", "--check"], "SURFACE PASS", 300),
    ("M5", "跨平台纯净闸", ["packaging/check_purity.py"], "PURITY PASS", 300),
    ("M6", "数字单一源闸", ["packaging/check_magic_numbers.py"], "NUMBERS PASS", 300),
    ("M7", "引擎洁净闸", ["packaging/check_engine_clean.py"], "ENGINE CLEAN", 300),
    ("M8", "装配契约 V1–V8", ["adapters/assembly/verify.py", "--platform", "connector",
                            "--plugin-root", str(ROOT), "--data-root", ENV["DATA_ROOT"]],
     "ASSEMBLY PASS", 600),
    ("M9", "交付确定性闸", ["packaging/check_delivery_determinism.py"], "DETERMINISM PASS", 300),
    ("M10", "标准一致性闸", ["packaging/check_spec_conformance.py",
                            "--artifact", str(ROOT / "dist" / "v3")], "CONFORMANCE PASS", 300),
    ("M11", "开发/部署分离闸", ["packaging/check_dev_deploy_separation.py"],
     "SEPARATION PASS", 300),
    ("M12", "自建流程通用性闸", ["packaging/check_synthetic_flow.py"],
     "SYNTHETIC PASS", 600),
]

# 反向自检（注入故障必须判红）
REVERSE = [
    ("R5", "M5 反向", ["packaging/check_purity.py", "--self-test"], "SELF-TEST PASS", 300),
    ("R9", "M9 反向", ["tests/probes/reverse_delivery.py"], "REVERSE PASS", 300),
    ("R10", "M10 反向", ["packaging/check_spec_conformance.py",
                        "--artifact", str(ROOT / "dist" / "v3"), "--self-test"],
     "SELF-TEST PASS", 300),
    ("R11", "M11 反向", ["packaging/check_dev_deploy_separation.py", "--self-test"],
     "SELF-TEST PASS", 300),
]


def run_one(gid: str, name: str, args: list[str], mark: str, timeout: int) -> dict:
    script = ROOT / args[0]
    if not script.exists():
        return {"id": gid, "name": name, "ok": False, "rc": None,
                "note": "脚本不存在: %s" % args[0], "seconds": 0.0}
    t0 = time.time()
    try:
        r = subprocess.run([PY, "-X", "utf8", *[str(a) for a in args]],
                           cwd=str(ROOT), env=ENV, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        out = (r.stdout or "") + (r.stderr or "")
        rc = r.returncode
    except subprocess.TimeoutExpired:
        return {"id": gid, "name": name, "ok": False, "rc": "timeout",
                "note": "超时 %ss" % timeout, "seconds": time.time() - t0}
    secs = time.time() - t0
    tail = [ln for ln in out.strip().splitlines() if ln.strip()]
    last = tail[-1] if tail else ""
    ok = rc == 0 and mark in out
    return {"id": gid, "name": name, "ok": ok, "rc": rc,
            "note": last[:160], "seconds": round(secs, 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--reverse", action="store_true")
    a = ap.parse_args()

    gates = GATES
    if a.only:
        want = {s.strip().upper() for s in a.only.split(",") if s.strip()}
        gates = [g for g in GATES if g[0].upper() in want]

    results = []
    for gid, name, args, mark, to in gates:
        results.append(run_one(gid, name, args, mark, to))
    if a.reverse:
        for gid, name, args, mark, to in REVERSE:
            r = run_one(gid, name, args, mark, to)
            if not r["ok"] and r["note"].startswith("脚本不存在"):
                r["ok"] = None  # 未实现的检查标为 n/a，不判红
                r["note"] = "n/a（未实现）"
            results.append(r)

    hard = [r for r in results if r["ok"] is not None]
    failed = [r for r in hard if not r["ok"]]
    ok = not failed

    if a.json:
        print(json.dumps({"ok": ok, "root": str(ROOT),
                          "passed": sum(1 for r in hard if r["ok"]),
                          "total": len(hard), "gates": results}, ensure_ascii=False))
    else:
        print("FLOW-EXPERT GATES  root=%s" % ROOT)
        for r in results:
            status = "PASS" if r["ok"] is True else ("n/a " if r["ok"] is None else "FAIL")
            print("%s %-5s %-18s %5.1fs | %s" % (status, r["id"], r["name"],
                                                 r["seconds"], r["note"]))
        print("%s %d/%d"
              % ("GATES PASS" if ok else "GATES FAIL",
                 sum(1 for r in hard if r["ok"]), len(hard)))
        if failed:
            print("红项：" + "、".join("%s(%s)" % (r["id"], r["name"]) for r in failed))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
