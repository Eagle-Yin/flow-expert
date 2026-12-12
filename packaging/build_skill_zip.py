# -*- coding: utf-8 -*-
"""把 common/skill/process-expert 打成可上传的 zip（豆包工作 / WorkBuddy 技能上传用）。

用法：
    python packaging/build_skill_zip.py            # 产物 dist/process-expert-<ver>.zip
    python packaging/build_skill_zip.py --check    # 只校验 zip 结构，不写文件

zip 结构（上传后解压即得技能目录）：
    process-expert/SKILL.md
    process-expert/references/*.md
"""
from __future__ import annotations

import os
import re
import sys
import zipfile
from pathlib import Path

PKG = Path(os.environ.get("FLOW_EXPERT_HOME") or Path(__file__).resolve().parents[1])
SKILL = PKG / "common" / "skill" / "process-expert"
DIST = PKG / "dist"


def skill_version() -> str:
    """产品版本号，唯一事实源 = CHANGELOG.md 第一条 ## x.y.z。

    历史缺陷：这里曾读 packaging/engine.lock 的第一个 "version"，
    那是**引擎版本**（3.2.0），不是产品版本，于是产出的 zip 名
    与 emitters/emit.py 出的包名对不上（3.1.2 vs 3.1.0），
    用户不知道该传哪个。现在两边统一读 CHANGELOG。
    """
    try:
        text = (PKG / "CHANGELOG.md").read_text(encoding="utf-8")
        m = re.search(r"^##\s*([0-9]+\.[0-9]+\.[0-9]+)", text, re.M)
        return m.group(1) if m else "0"
    except Exception:
        return "0"


def files() -> list[Path]:
    out = []
    for p in sorted(SKILL.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            out.append(p)
    return out


def build() -> Path:
    if not (SKILL / "SKILL.md").exists():
        raise SystemExit("缺少 common/skill/process-expert/SKILL.md")
    DIST.mkdir(parents=True, exist_ok=True)
    target = DIST / ("process-expert-%s.zip" % skill_version())
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files():
            z.write(p, "process-expert/" + str(p.relative_to(SKILL)).replace("\\", "/"))
    return target


def check() -> int:
    targets = sorted(DIST.glob("process-expert-*.zip"))
    if not targets:
        print("ZIP FAIL: dist/ 下没有技能包，先跑 build_skill_zip.py")
        return 1
    target = targets[-1]
    with zipfile.ZipFile(target) as z:
        names = z.namelist()
        bad = [n for n in names if not n.startswith("process-expert/")]
        if "process-expert/SKILL.md" not in names:
            print("ZIP FAIL: 缺 process-expert/SKILL.md")
            return 1
        head = z.read("process-expert/SKILL.md").decode("utf-8", "replace")[:400]
        if not head.startswith("---") or "name:" not in head or "description:" not in head:
            print("ZIP FAIL: SKILL.md 缺 YAML frontmatter（name/description）")
            return 1
        refs = [n for n in names if n.endswith(".md") and "/references/" in n]
        if not refs:
            print("ZIP FAIL: 没有 references/*.md")
            return 1
        if bad:
            print("ZIP FAIL: 存在不在 process-expert/ 下的条目:", bad[:3])
            return 1
    print("ZIP PASS: %s（%d 文件，refs %d，head %d 行）"
          % (target.name, len(names), len(refs), head.count("\n") + 1))
    return 0


def main() -> int:
    if "--check" in sys.argv:
        return check()
    target = build()
    print("ZIP BUILT:", target, "files", len(files()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
