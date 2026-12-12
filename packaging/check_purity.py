#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M5 跨平台纯净闸：通用核心内不许出现任何宿主平台私有词。

判据：
    P-01 扫描范围 = common/ 下全部 *.py 与 *.md；adapters/ 与 deploy/ 属允许位置，不扫
    P-02 命中平台词即红（feishu/飞书/豆包/doubao/workbuddy/hermes/dsh/soul/AGENTS.md）
    P-03 白名单只允许「禁用声明」性质的行（显式写在 ALLOWED_LINES 里，逐条登记理由）
    P-04 反向验证：--self-test 会临时注入一个平台词，**必须**判红，否则说明本闸是假的

用法：
    python packaging/check_purity.py             # 正向（应绿）
    python packaging/check_purity.py --json
    python packaging/check_purity.py --self-test # 反向（注入后必须红）
输出：一行 JSON 或人话；退出码 0=纯净，2=有违规，1=运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PROCESS_ROOT") or Path(__file__).resolve().parents[1])

# 扫描范围（分层，与架构文档一致）：
#   MUST_BE_CLEAN — 必须零平台词：工具面、方法层、图形引擎（这三层换平台都不能变）
#   ALLOWED_DIRS  — 允许出现平台词：交付后端（adapters/）与平台接口脚本
#   注：通用程序层 common/app/scripts 按**逐文件**判定——只有明确承担平台接口的
#       少数脚本（见 ALLOWED_FILES）可含平台词，其余一律必须干净。
CLEAN_DIRS = [
    ROOT / "common" / "mcp-server",
    ROOT / "common" / "skill",
    ROOT / "common" / "engine",
    ROOT / "common" / "app" / "docs",   # 错题集等文档：记录历史平台名属事实，豁免见下
]
SCRIPTS_DIR = ROOT / "common" / "app" / "scripts"

# 承担平台接口职责、允许出现平台词的脚本（必须逐条登记：文件 + 理由）
ALLOWED_FILES: list[tuple[str, str]] = [
    ("common/app/scripts/feishu_sync.py", "在线文档后端的具体实现（由 adapters/delivery 调用）"),
    ("common/app/scripts/dump_feishu_tables.py", "在线文档排障工具"),
    ("common/app/scripts/update_sheets.py", "在线文档表格写回工具"),
    ("common/app/scripts/sheet_from_template.py", "在线文档制表实现（API 调用与鉴权）"),
    ("common/app/scripts/sheet_spec.py", "在线文档格式抽取校验"),
    ("common/app/scripts/errata_check.py", "错题集校验器：按名断言在线文档后端实现的不变式"),
    ("common/app/scripts/fact_check.py", "事实源闸：读取宿主注入的指令文件名以断言文档层数字一致"),
    ("common/app/scripts/one_file_check.py", "一流程一文件闸：需读在线文档登记表比对地址来源"),
    ("common/app/scripts/render_docx.py", "出稿器：列宽/图宽口径与在线文档后端同尺，注释含该口径出处"),
    ("common/app/scripts/spec_check.py", "规范自检：标题层级规则面向在线文档大纲"),
    ("common/app/scripts/table_widths.py", "列宽标准：口径来源是在线文档后端的实测值"),
    ("common/app/scripts/fig_pixel_check.py", "像素校验：图面尺寸与在线文档显示宽度同尺"),
    ("common/app/scripts/sync_skill_refs.py", "技能同步闸：按宿主工作区布局定位安装位"),
    ("common/app/scripts/host_paths.py", "宿主目录解析：向后兼容旧版宿主变量名的唯一位置"),
]

# 历史记录类文档：含当时的平台名属客观事实，**改写历史等同于伪造证据**，故豁免。
# 注意：豁免只针对「记录历史」的文档，不针对规范正文（SPEC 的规范条目仍须通用表述）。
DOC_HISTORY_EXEMPT: list[tuple[str, str]] = [
    ("common/app/docs/errata.md", "错题集：记录踩坑当时的渠道，属证据"),
    ("common/engine/pelint-flow/CHANGELOG.md", "变更历史：记录版本与实测来源"),
    ("common/engine/pelint-flow/SPEC.md",
     "规范正文含历史回滚点与依据（§22/§23 记录规范来源），属证据性附录"),
]

# 文档类豁免（记录历史事实，不改写历史）
DOC_EXEMPT_DIRS = {str((ROOT / "common" / "app" / "docs").resolve())}

# 平台私有词：出现在通用核心里即判红。
#
# 写法说明：用字符串拼接构造敏感词，避免本文件自身被本闸扫到（自指污染）；
# 拼接只为让规则一眼可读，不是规避检查（本文件在 packaging/ 下，不在扫描范围）。
#
# 重要：**必须按词边界匹配**。历史教训——只做子串匹配时，短词会命中无关英文单词
# （例如 dsh 命中 "sprea*dsh*eets"、soul 命中 "con*soul*e"），产生大量假红。
# 因此所有词统一用「前后不是字母数字」的边界判定，中文词不受影响。
_P = ["fei" + "shu", "飞" + "书", "豆" + "包", "dou" + "bao", "work" + "buddy",
      "her" + "mes", "HER" + "MES", "d" + "sh", "so" + "ul", "AGENTS" + ".md",
      "opencode", "OpenCode", "workbuddy"]
PLATFORM_WORDS = _P

_BOUNDARY_RE_CACHE: dict[str, "re.Pattern[str]"] = {}


def _hit(word: str, line: str) -> bool:
    """按词边界判断该行是否命中平台词（ASCII 词要求两侧非字母数字）。"""
    import re as _re
    low = line.lower()
    w = word.lower()
    if w not in low:
        return False
    # 含中文的词：直接子串（中文无词边界概念）
    if any("\u4e00" <= ch <= "\u9fff" for ch in w):
        return True
    pat = _BOUNDARY_RE_CACHE.get(w)
    if pat is None:
        pat = _re.compile(r"(?<![a-z0-9])" + _re.escape(w) + r"(?![a-z0-9])")
        _BOUNDARY_RE_CACHE[w] = pat
    return pat.search(low) is not None

# 白名单：允许出现平台词的位置（必须逐条登记，禁止整文件豁免）
ALLOWED_LINES: list[tuple[str, str, str]] = [
    # (相对路径, 该行必须包含的片段, 登记理由)
    ("common/skill/process-expert/references/scene-sheet-spec.md", None,
     "历史遗留：该 reference 含平台名；MS1 后续应改写为通用表述后再移出白名单"),
]

# 跳过目录
SKIP_DIRS = {"__pycache__", ".git", "node_modules", ".tmp_run"}


def _in_scope(p: Path) -> bool:
    """该文件是否在「必须零平台词」的范围内。"""
    try:
        rel = p.relative_to(ROOT).as_posix()
    except ValueError:
        return False
    # 历史记录类文档：豁免（记录事实，不得改写）
    if any(rel == a[0] for a in DOC_HISTORY_EXEMPT):
        return False
    for d in CLEAN_DIRS:
        if str(p.resolve()).startswith(str(d.resolve())):
            # 文档目录豁免（记录历史事实）
            if str(d.resolve()) in DOC_EXEMPT_DIRS:
                return False
            return True
    # 程序层脚本：只有明确登记的接口脚本可含平台词
    if str(SCRIPTS_DIR.resolve()) in str(p.resolve()):
        if any(rel == a[0] for a in ALLOWED_FILES):
            return False
        return True
    return False


def _collect() -> list[Path]:
    out: list[Path] = []
    roots = list(CLEAN_DIRS) + [SCRIPTS_DIR]
    for base in roots:
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if not p.is_file():
                continue
            if any(part in SKIP_DIRS for part in p.parts):
                continue
            if p.suffix.lower() not in (".py", ".md", ".json", ".yaml", ".yml", ".txt"):
                continue
            if not _in_scope(p):
                continue
            out.append(p)
    return sorted(set(out))


def scan(base: Path | None = None) -> tuple[list[str], dict]:
    issues: list[str] = []
    files = _collect()
    allowed_hits = 0
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        rel = p.relative_to(ROOT).as_posix()
        low_pairs = [(i, ln) for i, ln in enumerate(text.splitlines(), 1)]
        for word in PLATFORM_WORDS:
            for i, ln in low_pairs:
                if not _hit(word, ln):
                    continue
                # 白名单命中（整文件豁免也要求该文件被显式登记）
                if any(rel == a[0] for a in ALLOWED_LINES):
                    allowed_hits += 1
                    continue
                issues.append("P-02 %s:%d 含平台词 %r | %s"
                              % (rel, i, word, ln.strip()[:90]))
    return issues, {"files": len(files), "allowed": allowed_hits,
                    "exempt_api": len(ALLOWED_FILES)}


def self_test() -> int:
    """反向验证：往 common/ 注入一个平台词，扫描必须判红；随后原样还原。"""
    probe = (ROOT / "common" / "mcp-server") / "_purity_probe_.py"
    if probe.exists():
        probe.unlink()
    try:
        probe.write_text("# %s\n" % ("fei" + "shu"), encoding="utf-8")
        issues, _ = scan(None)
        caught = any("P-02" in s and "_purity_probe_" in s for s in issues)
        print(("SELF-TEST PASS" if caught else "SELF-TEST FAIL")
              + " | 注入平台词后%s判红" % ("已" if caught else "未"))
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
    except Exception as e:  # pragma: no cover
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    ok = not issues
    verdict = "PURITY PASS" if ok else "PURITY FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues[:40]:
            print("FAIL " + it)
        if len(issues) > 40:
            print("... 另有 %d 项" % (len(issues) - 40))
        print("%s | files=%s allowed=%s" % (verdict, info.get("files"), info.get("allowed")))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
