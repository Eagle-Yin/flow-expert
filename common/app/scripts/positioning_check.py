# -*- coding: utf-8 -*-
"""定位闸：流程专家是不是还在「为某一条流程做优化」。

机器可判的五件事：
1. 技能首段有定位卡与开工三问（每轮读得到，才算约束行为）
2. 错题集条目数达下限，且每条带「复现面」列（不是日记，是可复用判据）
3. 引擎与判据里业务词为零
4. 引擎与判据里没有写死的要素列名
5. 技能正文不再把某条流程的列名当规则
"""
import re
import os
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]
# 宿主工作区根：优先标准化变量，回退旧版变量（名字由环境指向），再回退代码根上两级
_LEGACY = os.environ.get("FLOWEXPERT_LEGACY_HOME_ENV", "").strip()
_HOME = Path(os.environ.get("SKILL_HOME")
             or (os.environ.get(_LEGACY) if _LEGACY else None)
             or os.path.dirname(os.path.dirname(PKG)))
_PROFILE = _HOME / "profiles" / "pe" / "skills" / "process" / "flow-doc" / "SKILL.md"
# 包内自包含：脱离宿主时用随包技能（app/skill），装到宿主时仍以技能侧为准
SKILL = _PROFILE if _PROFILE.exists() else (PKG / "skill" / "SKILL.md")
ERRATA = PKG / "docs" / "errata.md"
MIN_ENTRIES = 60

from lexicon import FLOW_WORDS, ref_hits  # 词表单一源：业务词只在这里维护（scripts/lexicon.py）
# 要素列名不再有硬编码单一源：SIG_SCENE["cols"] 只含「序号」「流程场景名称」两个通用列，
# 要素列名与活动列起点一律从模板第 2 行动态识别。守卫改为断言引擎无「硬编码要素列名 + 活动列起点」。


def fail(msg):
    print("POSITION FAIL " + msg)
    return 1


def main():
    if not SKILL.exists():
        return fail("技能文件不存在")
    sk = SKILL.read_text(encoding="utf-8")
    head = "\n".join(sk.splitlines()[:60])
    if "定位卡" not in head:
        return fail("技能前 60 行没有定位卡")
    if "开工三问" not in head:
        return fail("定位卡缺开工三问")

    err = ERRATA.read_text(encoding="utf-8")
    rows = [l for l in err.splitlines() if re.match(r"^\| E\d+", l)]
    if len(rows) < MIN_ENTRIES:
        return fail("错题集条目 %d < 下限 %d" % (len(rows), MIN_ENTRIES))
    bad = [r for r in rows if r.count("|") < 5]
    if bad:
        return fail("错题集有条目缺「复现面」列：%s" % bad[0][:40])

    # 业务词只许住在数据里：scripts/ 全量扫，数据生成脚本首行声明「数据脚本」才豁免——
    # 早先只查两个引擎文件，等于「其余脚本随便写」，判据覆盖面靠记性，一处漏写就整类失效。
    DATA_MARK = "数据脚本"
    ENGINES = {PKG / "scripts" / "sheet_from_template.py", PKG / "scripts" / "sheet_spec.py",
               PKG / "scripts" / "parse_workbook.py"}
    for e in sorted((PKG / "scripts").glob("*.py")):
        if e.name == "lexicon.py":
            continue
        t = e.read_text(encoding="utf-8")
        if DATA_MARK in t[:400]:
            continue
        hits = [w for w in FLOW_WORDS if w in t]
        if hits:
            return fail("%s 出现业务词 %s" % (e.name, hits))
        if e in ENGINES:            # 要素列名必须取模型，只有出稿与判据这两处适用
            # 硬编码要素列名 + 写死活动列起点（SIG_SCENE["act_code_col"] 赋值）是违规；
            # 局部变量 act_code_col（动态识别结果）合法，不判。
            hard = [c for c in ("上游触发业务", "是否跨层级") if c in t]
            if '"act_code_col"' in t:
                hard.append("act_code_col")
            if hard:
                return fail("%s 写死要素列名/活动列起点 %s" % (e.name, hard))

    sk_hits = [w for w in FLOW_WORDS if w in sk]
    if sk_hits:
        return fail("技能正文出现业务词 %s（业务词只允许住在数据文件）" % sk_hits)
    sk_ref = ref_hits(sk)
    if sk_ref:
        return fail("技能正文出现制度名/文件名 %s（引用类业务词只允许住在数据文件）" % sk_ref)

    # 技能引用（references/*.md）同属判据正文，业务词同样只许住在数据文件
    for ref in sorted((SKILL.parent / "references").glob("*.md")):
        rt = ref.read_text(encoding="utf-8")
        rhits = [w for w in FLOW_WORDS if w in rt]
        if rhits:
            return fail("技能引用 %s 出现业务词 %s（业务词只允许住在数据文件）" % (ref.name, rhits))
        rref = ref_hits(rt)
        if rref:
            return fail("技能引用 %s 出现制度名/文件名 %s（引用类业务词只允许住在数据文件）" % (ref.name, rref))

    print("POSITION PASS 错题集 %d 条，引擎/技能引用业务词 0，技能定位卡在位" % len(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
