#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回复形状护栏反向验证：把 shape_check 的每道护栏都打穿一次，必须判红。

用途：证明 reply_render 的 shape_check 不是空壳（门禁体系已删除，本探针保留其验证意图）。原理是**构造反例**而非改源码：
    对每一类缺陷，生成一个「应该有病」的回复文本，用 shape_check 判定；
    若判定为空（绿），说明护栏是假的。

判据（全部必须红）：
    X-1 缺段（无待澄清）
    X-2 标题无链接
    X-3 出现 markdown 表格
    X-4 出现版本号
    X-5 思考过程英文泄漏
    X-6 工程痕迹（脚本名/列宽数组/路径）
    X-7 禁附加语（本地稿/排队发送）
    X-8 「0/0 通过（100%）」——D-1 原始症状
    X-9 分母为 0 却给百分比
    X-10 通过数大于总数

用法：python tests/probes/reverse_delivery.py
输出：一行 JSON 或人话；退出码 0 全红（即护栏有效）/ 2 有漏判 / 1 运行错误。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[2])
sys.path.insert(0, str(ROOT / "common" / "mcp-server"))

GOOD = (
    "《样例流程》流程文件 [打开在线文档](https://example.com/doc)\n"
    "\n"
    "✅ 本次完成／修改\n"
    "• 1、业务定义：人话一句\n"
    "\n"
    "❓ 待澄清／确认\n"
    "• 2、控制点：需澄清：制度未给金额；需确认：是否补权责表\n"
    "\n"
    "规范自检：75/75 通过（100%）🟢 全部符合"
)


def cases() -> dict[str, str]:
    return {
        "X-1 缺段": GOOD.replace("❓ 待澄清／确认", "待澄清事项"),
        "X-2 标题无链接": GOOD.replace("[打开在线文档](https://example.com/doc)", ""),
        "X-3 表格": GOOD + "\n| 章节 | 内容 |\n|---|---|\n| 1 | 人话 |\n",
        "X-4 版本号": GOOD + "\n本次为 V1.4。",
        "X-5 英文泄漏": GOOD + "\nNow I will write the regeneration script for the flow",
        "X-6 工程痕迹": GOOD + "\n由 render_docx.py 按 [1,2,3] 列宽生成",
        "X-7 禁附加语": GOOD + "\n本地稿已备好，已重新排入发送队列",
        "X-8 0/0 给百分比": GOOD.replace("75/75 通过（100%）🟢 全部符合",
                                        "0/0 通过（100%）🔴 待补："),
        "X-9 分母为0给百分比": GOOD.replace("75/75 通过（100%）🟢 全部符合",
                                          "0/0 通过（100%）🔴"),
        "X-10 通过数超总数": GOOD.replace("75/75 通过（100%）",
                                          "80/75 通过（106%）"),
    }


def main() -> int:
    try:
        import reply_render as RR
    except Exception as e:
        print(json.dumps({"ok": False, "error": "无法导入 reply_render: %s" % e},
                         ensure_ascii=False))
        return 1

    base_issues = RR.shape_check(GOOD, {})
    results = {"基线应绿": not base_issues}
    for name, md in cases().items():
        results[name] = bool(RR.shape_check(md, {}))

    missed = [k for k, v in results.items() if not v]
    ok = not missed
    print(json.dumps({
        "ok": ok,
        "verdict": "REVERSE PASS" if ok else "REVERSE FAIL",
        "baseline_green": results["基线应绿"],
        "caught": sum(1 for k, v in results.items() if v and k != "基线应绿"),
        "total": len(cases()),
        "missed": missed,
    }, ensure_ascii=False))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
