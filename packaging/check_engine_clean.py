#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M7 引擎洁净闸：engine/ 内只许出现引擎自身的文件，不许有数据、临时件、缓存。

判据（任一违反即红）：
    E-01 目录内出现非白名单目录（白名单只有 __pycache__）
    E-02 文件不在扩展白名单内（*.py / SPEC.md / README.md / CHANGELOG.md / VERSION / LICENSE / .gitignore）
    E-03 出现下划线/点开头的临时件（_*.py、*.bak、*.tmp、*.old）
    E-04 出现流程数据特征文件名（*流程*.json、3.2-*.png 等真实数据）
    E-05 引擎目录内文件总字节数超阈值（默认 8 MiB，防大文件混入）

用法：
    python packaging/check_engine_clean.py [--engine <dir>] [--json]
输出：一行 JSON；退出码 0 = 洁净，2 = 有违规，1 = 运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(os.environ.get("PROCESS_ROOT") or Path(__file__).resolve().parents[1])
DEFAULT_ENGINE = ROOT / "common" / "engine" / "pelint-flow"

FILE_ALLOW = {"SPEC.md", "README.md", "CHANGELOG.md", "VERSION", "LICENSE", ".gitignore",
              "SKILL.md"}
DIR_ALLOW = {"__pycache__"}
TEMP_PAT = re.compile(r"(^_|\.bak|\.tmp$|\.old$|~$|\.orig$)", re.I)
DATA_PAT = re.compile(r"(流程|flow.*\.json$|^\d+\.\d+-.*\.png$)", re.I)
SIZE_LIMIT = 8 * 1024 * 1024


def check(engine: Path) -> tuple[list[str], dict]:
    issues: list[str] = []
    total = 0
    files = 0
    if not engine.exists():
        return ["E-00 引擎目录不存在: %s" % engine], {}

    for p in sorted(engine.rglob("*")):
        if p.is_dir():
            if p.name in DIR_ALLOW:
                continue
            if p.parent == engine:
                issues.append("E-01 非白名单目录: %s/" % p.name)
            continue
        if "__pycache__" in p.parts:
            continue
        name = p.name
        files += 1
        try:
            total += p.stat().st_size
        except OSError:
            pass
        rel = p.relative_to(engine).as_posix()

        # 嵌套目录内的文件一律违规（引擎应是扁平模块）
        if p.parent != engine:
            issues.append("E-01 嵌套目录内文件: %s" % rel)
            continue
        if TEMP_PAT.search(name):
            issues.append("E-03 临时件驻留: %s" % rel)
            continue
        if DATA_PAT.search(name):
            issues.append("E-04 数据文件混入引擎: %s" % rel)
            continue
        if name.endswith(".py"):
            continue
        if name not in FILE_ALLOW:
            issues.append("E-02 非法文件: %s" % rel)

    if total > SIZE_LIMIT:
        issues.append("E-05 引擎目录 %.1f MiB 超阈值 %.0f MiB"
                      % (total / 1048576, SIZE_LIMIT / 1048576))

    return issues, {"files": files, "bytes": total, "engine": str(engine)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", default=str(DEFAULT_ENGINE))
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    try:
        issues, info = check(Path(a.engine))
    except Exception as e:  # pragma: no cover
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    ok = not issues
    line = "ENGINE CLEAN" if ok else "ENGINE DIRTY"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": line, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues:
            print("FAIL " + it)
        print("%s | files=%s bytes=%s engine=%s"
              % (line, info.get("files"), info.get("bytes"), info.get("engine")))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
