# -*- coding: utf-8 -*-
"""事实源一致性闸（第五道门禁）：文档层手写「判据数/版本号」与实态一致。

教训 L1（2026-12-09）：判据总数/版本号这类机器可推导的数字，在文档里手写死必漂移，
一次排查出四处（引擎 45→49、spec_check 18→19、fig_spec 九条→11、VERSION 3.1.0→3.1.4），
而四道门禁全绿却漏过——因为它们都不守「文档层数字」。

本闸把「手动 grep」升级为「机器断言」：文档里的判据数/版本号只许写实态值，
写死旧数字即 FAIL 并给出正确值。判据总数不写死在这里——一律动态推（见各 _N 函数）。
"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import re
import os
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]
_HOME = Path(skill_home())
PELINT = _HOME / "tools" / "pelint-flow"

# 文档层要扫描的文件（只扫会手写判据数/版本号的文档，不扫数据文件与历史快照）
DOC_FILES = [
    PKG / "README.md",
    PKG / "AGENTS.md",
    PKG / "docs" / "qa.md",
    PKG / "docs" / "test-scripts.md",
    PKG / "docs" / "architecture-review.md",
    PKG / "docs" / "phase2-design.md",
    PKG / "skill" / "SKILL.md",
    PKG / "skill" / "references" / "flow-figure-mapping.md",
]


def _engine_checks() -> int:
    """引擎判据总数：fa_checks_*.py 三文件合并去重 A 编号计数（A01..A49 → 49）。"""
    codes = set()
    for f in ["fa_checks_a.py", "fa_checks_b.py", "fa_checks_c.py"]:
        p = PELINT / f
        if p.exists():
            codes.update(re.findall(r"A\d{2}", p.read_text(encoding="utf-8", errors="replace")))
    return len(codes)


def _engine_version() -> str:
    v = PELINT / "VERSION"
    return v.read_text(encoding="utf-8").strip() if v.exists() else ""


def _spec_check_n() -> int:
    """spec_check 判据总数：行首缩进的 add( 调用语句计数（同 errata_check E25 口径）。"""
    sc = (PKG / "scripts" / "spec_check.py").read_text(encoding="utf-8")
    return len(re.findall(r"^\s+add\(", sc, re.M))


def _fig_spec_n() -> int:
    """fig_spec 判据总数：注释编号 # N 的最高值。"""
    fs = (PKG / "scripts" / "fig_spec.py").read_text(encoding="utf-8")
    nums = [int(x) for x in re.findall(r"#\s*(\d+)\s+", fs)]
    return max(nums) if nums else 0


def fail(msg):
    print("FACT FAIL " + msg)
    return 1


def main():
    eng = _engine_checks()
    ver = _engine_version()
    scn = _spec_check_n()
    fsn = _fig_spec_n()
    if not eng or not ver or not scn or not fsn:
        return fail("实态推不出（引擎 %s / 版本 %r / spec_check %s / fig_spec %s）" % (eng, ver, scn, fsn))

    bad = 0
    for f in DOC_FILES:
        if not f.exists():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        rel = str(f.relative_to(PKG)).replace("\\", "/")
        # 1) 引擎判据数：文档里写死的 N 条/判据 若 != eng（历史快照带「当时/历史/快照/→/~~删除线~~」语境自动豁免）
        for m in re.finditer(r"(?:判据|审计)\s*(\d+)\s*条|PASS\s+(\d+)\s*/", text):
            val = int(m.group(1) or m.group(2))
            if val != eng:
                # 与规则 4 同口径：历史快照语境（当时/历史/快照/→/~~删除线~~）不视为漂移
                ctx = text[max(0, m.start() - 40):m.end() + 15]
                if "当时" in ctx or "历史" in ctx or "快照" in ctx or "→" in ctx or "->" in ctx or "~~" in ctx:
                    continue
                bad += 1
                print("FACT FAIL %s: 引擎判据数写死 %d，实态 %d" % (rel, val, eng))
        # 2) spec_check 判据数：文档写死「spec_check ... N 条」若 != scn
        for m in re.finditer(r"spec_check[^0-9]{0,20}(\d+)\s*条", text):
            val = int(m.group(1))
            if val != scn:
                bad += 1
                print("FACT FAIL %s: spec_check 写死 %d 条，实态 %d" % (rel, val, scn))
        # 3) fig_spec 对账条数：写「九条/十条/…/N 条」若 != fsn
        for m in re.finditer(r"对账\s*([一二三四五六七八九十]+|\d+)\s*条", text):
            cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
                  "八": 8, "九": 9, "十": 10}
            token = m.group(1)
            val = int(token) if token.isdigit() else cn.get(token, 0)
            if val and val != fsn:
                bad += 1
                print("FACT FAIL %s: fig_spec 对账写「%s条」，实态 %d" % (rel, token, fsn))
        # 4) 版本号：文档写死 3.1.N（N<当前 minor）视为漂移（历史快照带「当时/V2.x/→」词除外）
        for m in re.finditer(r"VERSION\s*(?:=|：|:)?\s*3\.1\.(\d)", text):
            minor = int(m.group(1))
            cur_minor = int(ver.split(".")[-1]) if ver.count(".") >= 2 else 0
            if minor != cur_minor:
                # 允许「历史/当时/快照」语境、「3.1.0→3.1.4」变更描述、删除线 ~~已关闭~~ 历史
                ctx = text[max(0, m.start() - 25):m.end() + 12]
                if "当时" in ctx or "历史" in ctx or "快照" in ctx or "→" in ctx or "->" in ctx or "~~" in ctx:
                    continue
                bad += 1
                print("FACT FAIL %s: VERSION 写死 3.1.%d，实态 %s" % (rel, minor, ver))

    if bad:
        print("FACT FAIL 共 %d 处文档层数字漂移（引擎 %d 判据 / VERSION %s / spec_check %d / fig_spec %d）"
              % (bad, eng, ver, scn, fsn))
        return 1
    print("FACT PASS 引擎 %d 判据 / VERSION %s / spec_check %d / fig_spec %d，文档层零漂移"
          % (eng, ver, scn, fsn))
    return 0


if __name__ == "__main__":
    sys.exit(main())
