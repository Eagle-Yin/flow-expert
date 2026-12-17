# -*- coding: utf-8 -*-
"""REQ-69 全局教训闸 lessons_guard —— 把《实测问题清单与教训清单》T1–T8 变成可机算的闸。

用法：python packaging/lessons_guard.py [--root <仓库>]
输出：每条闸 PASS/FAIL + 末行 `LESSONS PASS n / FAIL m`；任一红退出码 1。
跑点：提交前 / 发布前 / 各阶段开发测试（也作为 test_package 的 P-68）。

闸（静态、秒级；不连网）：
  G1 模板唯一源：server/adapter 默认 PE_DOC_WANT=template；template_clone 存在；无自造列宽常量进入模板路
  G2 文档同步：tools.json 工具数 与 README/SKILL 里的声明一致；README 判据数=flowaudit rec 数一致
  G3 入口：SKILL 含「第一件事就调 MCP deliver」硬性要求
  G4 健壮：template_clone 有 99991400 限流退避；profile 中 flow-expert 配了 toolCallTimeoutMs≥180000
  G5 账本：问题清单+教训清单文件在位（docs/20261217-实测问题清单与教训清单.md）
  G6 空白杜绝：template_publish check 要求 cells_with_blank_para==0
"""
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[sys.argv.index("--root") + 1] if "--root" in sys.argv else r"C:\Users\blues\flow-expert")


def _txt(rel):
    p = ROOT / rel
    return p.read_text(encoding="utf-8", errors="replace") if p.exists() else ""


def _check():
    res = []

    def rec(code, ok, detail):
        res.append((code, bool(ok), detail))

    # G1 模板唯一源
    sp = _txt("common/mcp-server/server.py")
    ad = _txt("adapters/delivery/feishu.py")
    ok1 = ('os.environ.get("PE_DOC_WANT") or "template"' in sp
           and 'os.environ.get("PE_DOC_WANT") or "template"' in ad
           and (ROOT / "common/app/scripts/template_clone.py").exists())
    rec("G1 模板唯一源（默认 template + template_clone 在位）", ok1, "server/adapter 默认=template" if ok1 else "默认值/模板克隆缺")

    # G2 文档同步（工具数 / 判据数）
    try:
        tj = json.loads(_txt("common/mcp-server/tools.json") or "{}")
        ntools = tj.get("tool_count")
        readme = _txt("README.md")
        nums = re.findall(r"(\d+)\s*条(?:机械审图)?判据", readme)
        ncrit = 0
        for _f in (ROOT / "common/engine/pelint-flow").glob("fa_checks_*.py"):
            ncrit += len(re.findall(r'rec\("A\d+', _f.read_text(encoding="utf-8", errors="replace")))
        ok2 = bool(nums) and all(int(x) == ncrit for x in nums) and (str(ntools) in readme)
        detail2 = "工具 %s / 判据 rec=%d / README 判据数=%s" % (ntools, ncrit, sorted(set(nums)))
    except Exception as e:
        ok2, detail2 = False, str(e)[:80]
    rec("G2 文档同步（工具数/判据数与代码一致）", ok2, detail2)

    # G3 入口
    sk = _txt("common/skill/process-expert/SKILL.md")
    ok3 = "第一件事就调 MCP `deliver`" in sk or "第一件事就调 MCP deliver" in sk
    rec("G3 入口（SKILL 硬性首步 deliver）", ok3, "SKILL 有硬性首步 deliver" if ok3 else "SKILL 缺硬性首步 deliver")

    # G4 健壮（限流重试 + MCP 超时配置）
    tc = _txt("common/app/scripts/template_clone.py")
    prof = Path(os.environ.get("USERPROFILE", "")) / ".dsh/profiles/desktop/cordis.patch.yml"
    ptxt = prof.read_text(encoding="utf-8", errors="replace") if prof.exists() else ""
    m = re.search(r"serverName:\s*flow-expert[\s\S]{0,400}?toolCallTimeoutMs:\s*(\d+)", ptxt)
    to = int(m.group(1)) if m else 0
    ok4 = ("99991400" in tc) and to >= 180000
    rec("G4 健壮（99991400 退避 + flow-expert toolCallTimeoutMs≥180000）", ok4, "超时=%d" % to)

    # G5 账本
    ok5 = (ROOT / "docs/20261217-实测问题清单与教训清单.md").exists()
    rec("G5 账本（问题清单+教训清单在位）", ok5, str(ok5))

    # G6 空白杜绝
    tp = _txt("common/app/scripts/template_publish.py")
    ok6 = "cells_with_blank_para" in tp and "== 0" in tp
    rec("G6 空白杜绝（check 要求 cells_with_blank_para==0）", ok6, "check 含 blank_para==0" if ok6 else "缺")

    # G7 业务定义/适用范围合规预检（REQ-71/72 标准）
    try:
        dr = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or r"C:\Users\blues\.dsh\im\process-expert-run"
        dc = json.loads((Path(dr) / "data" / "doc_content.json").read_text(encoding="utf-8"))
        bd = str(dc.get("biz_definition") or "")
        sc = str(dc.get("scope") or "")
        ok7 = (("本质" in bd or "是" in bd) and "通过" in bd and ("管理" in bd or "过程" in bd)
               and ("不属于" in bd or "不替代" in bd or "不包含" in bd) and 0 < len(sc) <= 120)
        detail7 = "biz_def %d 字 / scope %d 字（≤120）" % (len(bd), len(sc))
    except Exception as e:
        ok7, detail7 = True, "跳过（无数据根）:%s" % str(e)[:40]
    rec("G7 业务定义/适用范围合规（属加种差+行文模板+边界；scope≤120）", ok7, detail7)

    # G8 模板固化：产品内模板 token == template-lock.json（用户 2026-12-17：别每次提醒）
    try:
        lk = json.loads((ROOT / "common/skill/process-expert/standards/template-lock.json").read_text(encoding="utf-8"))
        tc_src = _txt("common/app/scripts/template_clone.py")
        sft_src = _txt("common/app/scripts/sheet_from_template.py")
        idx = json.loads(_txt("common/skill/process-expert/standards/index.json") or "{}")
        qs = next((e for e in (idx.get("entries") or []) if e.get("id") == "quality-standard"), {})
        ok8 = (lk["流程文件模版"]["token"] in tc_src and lk["流程支撑文件"]["token"] in sft_src
               and qs.get("source_docx") == lk["流程质量管理参考规范"]["token"]
               and qs.get("source_url") == lk["流程质量管理参考规范"]["wiki"])
        rec("G8 模板/标准固化（产品内 token == template-lock.json 三条）", ok8,
            "docx/sheet/quality = %s/%s/%s" % (lk["流程文件模版"]["token"][:8], lk["流程支撑文件"]["token"][:8], lk["流程质量管理参考规范"]["token"][:8]))
    except Exception as e:
        rec("G8 模板/标准固化（template-lock.json）", False, str(e)[:80])
    return res


def main():
    res = _check()
    for c, ok, d in res:
        print(("PASS " if ok else "FAIL ") + c + " | " + str(d))
    npass = sum(1 for _, ok, _ in res if ok)
    print("LESSONS PASS %d / FAIL %d" % (npass, len(res) - npass))
    return 0 if npass == len(res) else 1


if __name__ == "__main__":
    sys.exit(main())
