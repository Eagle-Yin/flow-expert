#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M11 开发/部署分离闸：产品运行时不许写代码根。

为什么必须有一道专门的闸（本项目真实踩坑）：
    产品里残留了一个一次性数据脚本，它把流程数据写进 `assets/*.xlsx`（代码根）。
    模型照着它做，就会在部署态申请提权、报告「沙箱不让我写源表」——
    这被误判成环境问题，实际是**产品设计错误**。见 DEV-DEPLOY-SEPARATION.md。

判据：
    S-01 程序层脚本不得对代码根下的 assets/ engine/ scripts/ skill/ 做写操作
         （save / write_text / open(...,'w') / mkdir / copy 到这些目录）
    S-02 程序层脚本不得出现「把数据写进模板」的模式（wb.save(TPL) 之类）
    S-03 部署目录不得残留开发期脚本（gen_*_tables.py / _tools/ / fx_*.py）
    S-04 产品代码与配置零宿主平台名（与 M5 交叉，这里只查 scripts 的运行期写入面）

用法：
    python packaging/check_dev_deploy_separation.py
    python packaging/check_dev_deploy_separation.py --json
    python packaging/check_dev_deploy_separation.py --self-test   # 反向验证
退出码：0 全绿 / 2 有违规 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
SCRIPTS = ROOT / "common" / "app" / "scripts"

# 代码根下**只读**的子目录（运行期不可写）
READONLY_DIRS = ("assets", "engine", "scripts", "skill")

# 写操作特征
WRITE_PAT = re.compile(
    r"\.save\(|\.write_text\(|\.write_bytes\(|open\([^)]*['\"][wa]b?['\"]|"
    r"shutil\.copy\w*\(|\.mkdir\(|\.unlink\(|os\.remove\(")
# 指向只读目录的路径特征
RO_DIR_PAT = re.compile(r"assets|engine|scripts|skill|TPL_\w*|SUP_\w*|ASSET")

# 构建/同步类工具：按设计就要往外部安装位写，不属于「运行期写代码根」。
# 逐条登记理由，禁止整目录豁免。
BUILD_TOOLS: dict[str, str] = {
    "sync_skill_refs.py": "把技能同步到宿主安装位，是构建动作不是运行动作",
}

# 开发期脚本特征（不许留在部署目录）
DEV_SCRIPT_PAT = re.compile(r"^(gen_.*_tables|_tmp_|fx_.*)\.py$")


def _iter_scripts() -> list[Path]:
    if not SCRIPTS.exists():
        return []
    return sorted(p for p in SCRIPTS.glob("*.py")
                  if "__pycache__" not in p.parts)


def _readonly_consts(text: str) -> set[str]:
    """找出被赋值为只读目录路径的模块级常量名（如 TPL = .../assets/...）。

    为什么需要这一步：真实踩坑里，写操作写成 `wb.save(TPL)`——这一行**不含**
    「assets」字样，只看单行会漏检。必须先把「哪个变量指向只读目录」解析出来。
    """
    names: set[str] = set()
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("#"):
            continue
        m = re.match(r"([A-Za-z_][\w]*)\s*=\s*(.+)$", s)
        if not m:
            continue
        name, rhs = m.group(1), m.group(2)
        if RO_DIR_PAT.search(rhs):
            names.add(name)
    return names


def _line_is_write_to_readonly(ln: str, readonly_consts: set[str] | None = None) -> bool:
    """该行是否是「写只读目录」。

    两种形态都要抓：
      ① 直接写：`opens(路径含 assets)`、`x.save(PKG/'assets'/...)`
      ② 间接写：`wb.save(TPL)`，而 TPL 在上面被赋值为 assets 下的路径
    """
    s = ln.strip()
    if s.startswith("#"):
        return False
    if not WRITE_PAT.search(s):
        return False
    if RO_DIR_PAT.search(s):
        return True
    for name in (readonly_consts or set()):
        if re.search(r"\b%s\b" % re.escape(name), s):
            return True
    return False


def scan_deploy_dirs() -> tuple[list[str], dict]:
    """检查部署数据根里有没有开发期残留。"""
    issues: list[str] = []
    data_root = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")
    info = {"data_root": data_root or "(未设置，跳过)"}
    if not data_root:
        return issues, info
    d = Path(data_root)
    if not d.exists():
        issues.append("S-03 部署数据根不存在: %s" % d)
        return issues, info
    suspicious = []
    for p in d.iterdir():
        if p.is_file() and DEV_SCRIPT_PAT.match(p.name):
            suspicious.append(p.name + "（开发期脚本）")
        if p.is_dir() and p.name in ("_tools", "_dump", "_work"):
            suspicious.append(p.name + "/（开发期目录）")
    if suspicious:
        issues.append("S-03 部署目录残留开发期内容: %s" % "、".join(suspicious))
    info["deploy_entries"] = sorted(p.name for p in d.iterdir())
    return issues, info


def scan() -> tuple[list[str], dict]:
    issues: list[str] = []
    files = _iter_scripts()
    info = {"scripts_scanned": len(files)}

    skipped = []
    for p in files:
        if p.name in BUILD_TOOLS:
            skipped.append(p.name)
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        rel = p.relative_to(ROOT).as_posix()
        consts = _readonly_consts(text)
        for i, ln in enumerate(text.splitlines(), 1):
            if _line_is_write_to_readonly(ln, consts):
                kind = "S-02" if re.search(r"wb\.save\((TPL|SUP)", ln) else "S-01"
                issues.append("%s %s:%d 运行时写只读目录 | %s"
                              % (kind, rel, i, ln.strip()[:100]))

    # S-05 防回归：figure_status 必须按流程名匹配，不许「排序取第一张」
    srv = ROOT / "common" / "mcp-server" / "server.py"
    if srv.exists():
        st = srv.read_text(encoding="utf-8", errors="replace")
        i = st.find("def figure_status")
        if i >= 0:
            body = st[i:i + 2500]
            if "figs[0]" in body or "files[0]" in body:
                issues.append("S-05 figure_status 仍在「排序取第一张」——"
                              "同目录多条流程时会插错图，必须按流程名匹配")

    d_issues, d_info = scan_deploy_dirs()
    issues += d_issues
    info.update(d_info)
    info["build_tools_skipped"] = skipped
    return issues, info


def self_test() -> int:
    """反向验证：往一个临时脚本注入「写 assets」的写法，扫描必须判红。"""
    if not SCRIPTS.exists():
        print("SELF-TEST SKIP | 没有 scripts 目录")
        return 2
    probe = SCRIPTS / "_separation_probe_.py"
    try:
        probe.write_text(
            "# -*- coding: utf-8 -*-\n"
            "from pathlib import Path\n"
            "TPL = Path(__file__).parent.parent / 'assets' / 'x.xlsx'\n"
            "wb = None\n"
            "wb.save(TPL)\n",
            encoding="utf-8")
        iss, _ = scan()
        caught = any("_separation_probe_" in s for s in iss)
        print(("SELF-TEST PASS" if caught else "SELF-TEST FAIL")
              + " | 注入「写 assets」后%s判红" % ("已" if caught else "未"))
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
    verdict = "SEPARATION PASS" if ok else "SEPARATION FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues[:30]:
            print("FAIL " + it)
        print("%s | 扫描脚本 %s 个；部署根=%s"
              % (verdict, info.get("scripts_scanned"), info.get("data_root")))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
