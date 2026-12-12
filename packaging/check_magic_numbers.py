#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M6 数字单一源闸：机器可推导的数字不许在文案里写死。

背景（缺陷 D-4）：工具描述里写「跑 49 条图形判据」，而实际是 51 条——
**模型看到的是错的**。同类的还有「24/24 全绿」实为 22/24。
这类数字本可推导，却被手写进文案，于是必然漂移。

判据：
    N-01 工具描述（server.py 的 @mcp.tool docstring）不得含写死的判据/工具条数
    N-02 tools.json 的 description 同样不得含
    N-03 技能正文（SKILL.md）中出现的判据条数必须与 flowaudit 实跑一致
    N-04 产品文档中出现的「N 条判据」必须与实际一致
    N-05 反向验证：故意注入一个错误条数，必须判红

做法：先从**运行时事实源**推导真值（flowaudit 的判据数、selftest 的工具数），
再拿真值去比对文案里的出现。真值取不到就判红（不允许「推导失败就跳过」）。

用法：
    python packaging/check_magic_numbers.py
    python packaging/check_magic_numbers.py --self-test
输出：一行 JSON；退出码 0 全绿 / 2 有违规 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
PY = sys.executable
ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

# 需要核对「N 条判据」的文案文件（相对路径）
DOC_FILES = [
    "common/skill/process-expert/SKILL.md",
    "README.md",
]
# 工具描述来源（模型可见，最危险）
TOOL_SOURCES = [
    "common/mcp-server/server.py",
    "common/mcp-server/tools.json",
]


def true_judge_count() -> int | None:
    """从引擎实跑推导判据条数（唯一事实源）。"""
    engine = ROOT / "common" / "engine" / "pelint-flow"
    total = 0
    for f in sorted(engine.glob("fa_checks_*.py")):
        total += len(re.findall(r'rec\(\s*"(A\d\d)', f.read_text(encoding="utf-8")))
    return total or None


def true_tool_count() -> int | None:
    srv = ROOT / "common" / "mcp-server" / "server.py"
    try:
        txt = srv.read_text(encoding="utf-8")
    except Exception:
        return None
    n = len(re.findall(r"@mcp\.tool\(\)", txt))
    return n or None


def scan() -> tuple[list[str], dict]:
    issues: list[str] = []
    info: dict = {}
    jc = true_judge_count()
    tc = true_tool_count()
    info["true_judge_count"] = jc
    info["true_tool_count"] = tc

    if jc is None:
        return ["N-00 无法从引擎推导判据条数（fa_checks_*.py 缺失或无 rec 调用）"], info
    if tc is None:
        issues.append("N-00 无法从 server.py 推导工具数")

    # N-01/N-02 工具描述不得写死条数
    for rel in TOOL_SOURCES:
        p = ROOT / rel
        if not p.exists():
            issues.append("N-01 缺少 %s" % rel)
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"(?:跑|共|计)?\s*(\d+)\s*条(?:图形)?判据", txt):
            issues.append("N-01 %s 写死了判据条数 %s（应从实跑推导；真值 %s）"
                          % (rel, m.group(1), jc))
        # 工具数：只认「N 个工具」这种明确的整面表述；「跑 5 条」「6 条」不算
        for m in re.finditer(r"(\d+)\s*个(?:工具|MCP 工具)", txt):
            if tc is not None and int(m.group(1)) != tc:
                issues.append("N-02 %s 写「%d 个工具」，真值 %d"
                              % (rel, int(m.group(1)), tc))

    # N-03/N-04 文档里的「N 条判据」必须等于真值
    for rel in DOC_FILES:
        p = ROOT / rel
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"(\d+)\s*条(?:图形)?判据", txt):
            v = int(m.group(1))
            if v != jc:
                issues.append("N-03 %s 写「%d 条判据」，真值 %d" % (rel, v, jc))
        # 工具数：只查形如「16 个工具」「工具面（16 个」
        for m in re.finditer(r"工具面（(\d+)\s*个|(\d+)\s*个工具", txt):
            v = int(m.group(1) or m.group(2))
            if tc is not None and v != tc:
                issues.append("N-04 %s 写「%d 个工具」，真值 %d" % (rel, v, tc))

    return issues, info


def self_test() -> int:
    """反向验证：注入一个错误条数，扫描必须判红。"""
    probe = ROOT / "common" / "skill" / "process-expert" / "_numbers_probe_.md"
    try:
        probe.write_text("本引擎共 999 条判据。\n", encoding="utf-8")
        # 临时把它加入核对清单
        global DOC_FILES
        saved = list(DOC_FILES)
        DOC_FILES = saved + ["common/skill/process-expert/_numbers_probe_.md"]
        iss, _ = scan()
        caught = any("999 条判据" in s for s in iss)
        DOC_FILES = saved
        print(("SELF-TEST PASS" if caught else "SELF-TEST FAIL")
              + " | 注入错误条数后%s判红" % ("已" if caught else "未"))
        return 0 if caught else 2
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()

    try:
        issues, info = scan()
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    ok = not issues
    verdict = "NUMBERS PASS" if ok else "NUMBERS FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues[:20]:
            print("FAIL " + it)
        print("%s | 判据真值=%s 工具真值=%s"
              % (verdict, info.get("true_judge_count"), info.get("true_tool_count")))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
