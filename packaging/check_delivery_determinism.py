#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M9 交付确定性闸：回复必须可复现、形状合规、且绝不含假数字。

背景（缺陷 D-1/D-2 的教训）：
    旧实现在「检查跑不起来」时会输出 `规范自检：0/0 通过（100%）🔴`。
    这不是模型幻觉，是**工具自己伪造了一个通过率**——比幻觉更危险，因为排查者会
    认为「100% 就是全过」。本闸把这件事变成可机算的红线。

判据：
    D-01 渲染是纯函数：模块源码里不得出现 open(/subprocess/datetime.now/random
    D-02 同一输入两次渲染，reply_md 逐字节相同（sha256 相等）
    D-03 冻结事实缺失时**必须拒绝渲染**（ok=false），且不得输出任何百分比
    D-04 自检行不得出现「0/0」；分母为 0 时不得给百分比
    D-05 形状自检通过（四段齐全、标题带链接、裸列表、无版本号、无英文句、无工程痕迹、无禁附加语）
    D-06 8 类坏样本必须全部被 shape_check 判红

用法：
    python packaging/check_delivery_determinism.py
    python packaging/check_delivery_determinism.py --self-test
输出：一行 JSON；退出码 0 全绿 / 2 有违规 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
MCP = ROOT / "common" / "mcp-server"


def _checks() -> tuple[list[str], dict]:
    issues: list[str] = []
    info: dict = {}
    sys.path.insert(0, str(MCP))

    # D-01 纯函数：**代码行**不得有副作用调用（注释/文档字符串里提到不算）
    src = (MCP / "reply_render.py").read_text(encoding="utf-8")
    code_lines = []
    in_doc = False
    for ln in src.splitlines():
        s = ln.strip()
        if s.count('"""') == 1:
            in_doc = not in_doc
            continue
        if in_doc or s.startswith("#"):
            continue
        code_lines.append(s)
    code = "\n".join(code_lines)
    banned = {
        "open(": "文件读写在渲染函数外",
        "subprocess": "渲染期不得起子进程",
        "datetime": "渲染期不得取当前时间（破坏可复现）",
        "random": "渲染期不得用随机",
    }
    for token, why in banned.items():
        if token in code:
            issues.append("D-01 渲染模块**代码**出现 %s（%s）" % (token, why))
    info["render_module_bytes"] = len(src)

    try:
        import reply_render as RR
        import server
    except Exception as e:
        return ["D-00 无法导入渲染模块: %s: %s" % (type(e).__name__, e)], info

    # 构造一个「干净」的事实做形状与确定性测试
    facts_ok = {
        "flow": "样例流程",
        "ran_at": "2026-01-01T00:00:00",
        "spec": {"ran": True, "total": 24, "passed": 24, "fails": []},
        "figure": {"ran": True, "pass": 51, "fail": 0},
        "sources": {"spec_check": "spec_check.py", "flowaudit": "flowaudit.py"},
        "registry": {"url": "https://example.com/doc", "version": ""},
    }
    note = {"completed": [{"chapter": "1、业务定义", "content": "人话一句"}],
            "pending": [{"chapter": "2、控制点", "clarify": "制度未给金额",
                         "confirm": "是否补权责表"}]}
    ent = {"url": "https://example.com/doc"}

    # D-02 确定性
    md1 = RR.render(facts_ok, note, ent, "样例流程")
    md2 = RR.render(facts_ok, note, ent, "样例流程")
    h1 = hashlib.sha256(md1.encode("utf-8")).hexdigest()
    h2 = hashlib.sha256(md2.encode("utf-8")).hexdigest()
    if h1 != h2:
        issues.append("D-02 两次渲染不一致（%s vs %s）" % (h1[:12], h2[:12]))
    info["reply_md_sha256"] = h1

    # D-03 未冻结事实 → 拒绝渲染；且不得出现百分比
    facts_notrun = {
        "flow": "样例流程", "ran_at": "2026-01-01T00:00:00",
        "spec": {"ran": False, "total": 0, "passed": 0, "fails": [], "reason": "无产物"},
        "figure": {"ran": False, "pass": None, "fail": None, "reason": "无图形目录"},
        "registry": {"url": "https://example.com/doc"},
    }
    md_nr = RR.render(facts_notrun, note, ent, "样例流程")
    if "%）" in md_nr or re.search(r"\d+/\d+ 通过", md_nr):
        issues.append("D-03 检查未执行时仍输出了通过率：%s"
                      % [l for l in md_nr.splitlines() if "规范自检" in l][:1])
    if "未执行" not in md_nr:
        issues.append("D-03 检查未执行时未明确报「未执行」")
    info["not_run_line"] = [l for l in md_nr.splitlines() if "规范自检" in l][:1]

    # D-04 分母为 0 不得给百分比
    facts_zero = dict(facts_notrun)
    facts_zero["spec"] = {"ran": True, "total": 0, "passed": 0, "fails": []}
    md_z = RR.render(facts_zero, note, ent, "样例流程")
    if re.search(r"0/0 通过（\d+%）", md_z):
        issues.append("D-04 出现「0/0 通过（N%）」——D-1 的原始症状")

    # D-05 形状自检
    sh = RR.shape_check(md1, facts_ok)
    if sh:
        issues.append("D-05 正常回复形状不合格：%s" % "；".join(sh[:3]))
    info["clean_shape_issues"] = sh

    # D-06 8 类坏样本必须全红
    bad_samples = {
        "缺待澄清段": md1.replace("❓ 待澄清／确认", "待澄清"),
        "标题无链接": md1.replace("[打开在线文档](https://example.com/doc)", ""),
        "出现表格": md1 + "\n| a | b |\n|---|---|\n",
        "出现版本号": md1 + "\n版本 V1.4",
        "英文句子泄漏": md1 + "\nNow I will write the regeneration script for you",
        "工程痕迹": md1 + "\n脚本 render_docx.py 跑了 [1,2,3] 列宽",
        "禁附加语": md1 + "\n本地稿已备好，已重新排入发送队列",
        "0/0 给百分比": md1.replace("规范自检：75/75 通过（100%）🟢 全部符合",
                                  "规范自检：0/0 通过（100%）🔴 待补："),
    }
    caught = {}
    for name, md in bad_samples.items():
        iss = RR.shape_check(md, facts_ok)
        caught[name] = bool(iss)
        if not iss:
            issues.append("D-06 坏样本未判红：%s" % name)
    info["bad_samples"] = caught

    return issues, info


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    try:
        issues, info = _checks()
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    ok = not issues
    verdict = "DETERMINISM PASS" if ok else "DETERMINISM FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues:
            print("FAIL " + it)
        if info.get("not_run_line"):
            print("注：未执行时自检行 = %s" % info["not_run_line"][0])
        print("%s | sha=%s 坏样本判红 %d/%d"
              % (verdict, str(info.get("reply_md_sha256"))[:12],
                 sum(1 for v in (info.get("bad_samples") or {}).values() if v),
                 len(info.get("bad_samples") or {})))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
