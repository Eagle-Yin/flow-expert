# -*- coding: utf-8 -*-
"""唯一事实源 → 跨平台包 的单向同步器。

铁律：现役 flow-doc / pelint-flow 是唯一事实源，本包不手写第二份判据。
本脚本把源码同步进包，并写 engine.lock（版本 + 每个文件 sha256）。

用法：
    python packaging/sync_from_source.py            # 同步
    python packaging/sync_from_source.py --check    # 只校验，漂移 exit 1

环境变量（可选）：
    FLOW_DOC_SRC    现役 flow-doc 根目录
    PELINT_SRC      现役 pelint-flow 根目录
    FLOW_EXPERT_HOME 本包根目录（默认脚本上一级）
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

PKG = Path(os.environ.get("FLOW_EXPERT_HOME") or Path(__file__).resolve().parents[1])
FLOW_DOC_SRC = Path(
    os.environ.get("FLOW_DOC_SRC")
    or (PKG / "common" / "app")     # 2026-12-17 M1：repo 即唯一源（不再从 hermes 镜像）
)
# 图引擎的唯一源位置（这是**唯一源本身**，不是旧布局残留）：
# 引擎目前不在 flow-doc 下，而在 hermes/tools/pelint-flow。同步把它拷进
# common/engine/pelint-flow。可用 PELINT_SRC 覆盖。
PELINT_SRC = Path(
    os.environ.get("PELINT_SRC")
    or Path.home() / "AppData" / "Local" / "hermes" / "tools" / "pelint-flow"
)

APP = PKG / "common" / "app"
ENGINE = PKG / "common" / "engine" / "pelint-flow"
SKILL_SRC = PKG / "common" / "skill" / "process-expert"
SKILL_DST = APP / "skill"
LOCK = PKG / "packaging" / "engine.lock"

def _cp(src, dst):
    """copy2；源与目标同一文件时跳过（repo 即源后 copy 变成自拷贝）。"""
    try:
        if Path(src).resolve() == Path(dst).resolve():
            return
    except Exception:
        pass
    shutil.copy2(src, dst)


APP_SCRIPTS_SKIP = {"__pycache__"}
APP_DATA_EXAMPLES = {
    "doc_content.example.json",
    "links.example.json",
    "feishu_docs.example.json",
    "template_sheets.example.json",
    "publish_note.example.json",
    "hitl_state.example.json",
}
ENGINE_EXTRA_SKIP = {
    "__pycache__", ".git", "out", "probe", "samples", "requirements.txt",
    "ARCHIVED-COPIES.md", "REFACTOR-LOG.md",
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_file(name: str) -> bool:
    return not (
        name in APP_SCRIPTS_SKIP
        or ".bak" in name
        or name.endswith(".pyc")
        or name.startswith("~$")
    )


def copy_tree(src: Path, dst: Path, keep=None) -> None:
    keep = keep or (lambda p: True)
    if not src.exists():
        print("SKIP 源不存在:", src)
        return
    for p in sorted(src.rglob("*")):
        if p.is_dir():
            continue
        rel = p.relative_to(src)
        if any(part in ("__pycache__", ".git") for part in rel.parts):
            continue
        if not keep(p.name):
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)


def copy_engine() -> None:
    if not PELINT_SRC.exists():
        raise SystemExit("pelint-flow 源不存在: %s" % PELINT_SRC)
    ENGINE.mkdir(parents=True, exist_ok=True)
    for p in sorted(PELINT_SRC.iterdir()):
        if p.is_dir():
            continue
        if p.name in ENGINE_EXTRA_SKIP or not clean_file(p.name):
            continue
        shutil.copy2(p, ENGINE / p.name)


def copy_app() -> None:
    if not FLOW_DOC_SRC.exists():
        raise SystemExit("flow-doc 源不存在: %s" % FLOW_DOC_SRC)
    (APP / "scripts").mkdir(parents=True, exist_ok=True)
    (APP / "spec").mkdir(parents=True, exist_ok=True)
    (APP / "assets").mkdir(parents=True, exist_ok=True)
    (APP / "docs").mkdir(parents=True, exist_ok=True)
    (APP / "data").mkdir(parents=True, exist_ok=True)

    # 引擎与判据：全部 .py（数据脚本首行自带「数据脚本」豁免标记）
    #
    # 镜像语义：源里**删除**的脚本，目标里也必须删除。只增不删会让已淘汰的风险件
    # 长期驻留（例如渠道闸门被上移到交付后端后，旧文件仍在包内继续被扫到）。
    want = {p.name for p in (FLOW_DOC_SRC / "scripts").glob("*.py") if clean_file(p.name)}
    for p in sorted((FLOW_DOC_SRC / "scripts").glob("*.py")):
        if p.name in want:
            _cp(p, APP / "scripts" / p.name)
    mirrors_removed = []
    for q in sorted((APP / "scripts").glob("*.py")):
        if q.name not in want and q.name != "_paths.py":
            try:
                q.unlink()
                mirrors_removed.append(q.name)
            except OSError:
                pass
    if mirrors_removed:
        print("MIRROR REMOVED:", ", ".join(mirrors_removed))

    # 合成沙箱样本 + 真实流程 spec（3.2-<流程名>.json 是引擎渲染输入，随事实源同步，
    # 否则副本 spec 漂移会导致 _refresh_figure 用旧 spec 重渲出旧图——2026-12-10 实测根因）
    for p in sorted((FLOW_DOC_SRC / "spec").glob("*.json")):
        if clean_file(p.name) and not p.name.startswith("_"):
            _cp(p, APP / "spec" / p.name)

    # 规范图：flow-doc/figures/ 下的 3.2-<L4>.png（真实生产图，不含 .bak 与 _old/）
    src_fig = FLOW_DOC_SRC / "figures"
    if src_fig.exists():
        (APP / "figures").mkdir(parents=True, exist_ok=True)
        for p in sorted(src_fig.glob("3.2-*.png")):
            if ".bak" in p.name:
                continue
            _cp(p, APP / "figures" / p.name)

    # 模板（真实流程数据不随包）
    for p in sorted((FLOW_DOC_SRC / "assets").glob("*.xlsx")):
        if clean_file(p.name):
            _cp(p, APP / "assets" / p.name)

    # 错题集：机器断言的输入
    errata = FLOW_DOC_SRC / "docs" / "errata.md"
    if errata.exists():
        _cp(errata, APP / "docs" / "errata.md")

    # 数据只放 example：真实数据另存目录，不随包；已存在的安装态数据不许覆盖
    for name in APP_DATA_EXAMPLES:
        src = PKG / "packaging" / "examples" / name
        dst = APP / "data" / name.replace(".example", "")
        if src.exists() and not dst.exists():
            shutil.copy2(src, dst)


def copy_skill() -> None:
    if not SKILL_SRC.exists():
        print("SKIP 技能目录尚未生成:", SKILL_SRC)
        return
    if SKILL_DST.exists():
        shutil.rmtree(SKILL_DST)
    SKILL_DST.mkdir(parents=True, exist_ok=True)
    copy_tree(SKILL_SRC, SKILL_DST)


def file_map(root: Path) -> dict:
    out = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            out[str(p.relative_to(root)).replace("\\", "/")] = sha256(p)
    return out


def app_file_map() -> dict:
    # 安装态业务数据(data/ 全部)不进锁：它们是使用者的数据，不是包装产物。
    # spec/ 下所有 *.json（sandbox 样本 + 真实流程 spec）都进锁——真实 spec 是引擎渲染输入，
    # 属包装产物，漂移会导致出稿用旧 spec 重渲旧图（2026-12-10 实测根因）。
    # .bak 备份不进锁：spec_kcp/spec_roles 出稿自动生成的 *.bak-* 是回滚点，非包装产物。
    # cache_*.xlsx 不进锁：sheet_spec 场景清单校验从飞书在线表导出的运行时快照（与
    # flow-doc .gitignore 的 cache_*.xlsx 对齐），发布时会被刷新，非包装产物（2026-12-10 实测）。
    # 另外三处运行时产物也不进锁（2026-12-12 实测）：P-3/P-14 这类会真的
    # 跑脚本的判据，跑完就把 output/ 里的 .build 临时件、figures/ 里重渲的图
    # 刷新一遍，锁于是「漂移」——那是运行结果，不是包装产物在变。
    #   output/    出稿临时件与成品
    #   rendered/  自检渲染产物
    #   figures/   引擎重渲的图（每次出稿都会变）
    _RUNTIME_DIRS = ("data/", "output/", "rendered/", "figures/")
    return {
        k: v
        for k, v in file_map(APP).items()
        if not k.startswith(_RUNTIME_DIRS)
        and ".bak" not in k
        and not k.startswith("cache_")
    }


def version_of(engine: Path) -> str:
    try:
        return (engine / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def has_a45(engine: Path) -> bool:
    b = engine / "fa_checks_b.py"
    return b.exists() and "A45" in b.read_text(encoding="utf-8", errors="replace")


def build_lock() -> dict:
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        # 只登记**来源标识**，不写本机绝对路径（否则换机器就漂移，
        # 且违反「产品配置里不许出现本机路径」——见 DEV-DEPLOY-SEPARATION.md）
        "sources": {"flow_doc": "flow-doc", "pelint_flow": "pelint-flow"},
        "engine": {
            "version": version_of(ENGINE),
            "has_a45": has_a45(ENGINE),
            "files": file_map(ENGINE),
        },
        "app": {"files": app_file_map()},
        "skill": {"files": file_map(SKILL_SRC)},
    }


def diff_maps(a: dict, b: dict) -> list:
    problems = []
    for k, v in a.items():
        if k not in b:
            problems.append("缺失 " + k)
        elif b[k] != v:
            problems.append("变更 " + k)
    for k in b:
        if k not in a:
            problems.append("多出 " + k)
    return problems


def _check() -> int:
    problems = []
    if not LOCK.exists():
        print("LOCK FAIL: 缺少 %s，先跑同步" % LOCK)
        return 1
    old = json.loads(LOCK.read_text(encoding="utf-8"))
    eng = {"version": version_of(ENGINE), "has_a45": has_a45(ENGINE), "files": file_map(ENGINE)}
    app = {"files": app_file_map()}
    skill = {"files": file_map(SKILL_SRC)}

    problems += ["engine:" + x for x in diff_maps(eng, old.get("engine", {}))]
    problems += ["app:" + x for x in diff_maps(app, old.get("app", {}))]
    problems += ["skill:" + x for x in diff_maps(skill, old.get("skill", {}))]

    if not eng["version"]:
        problems.append("engine:VERSION 为空")
    if not eng["has_a45"]:
        problems.append("engine:fa_checks_b 缺少 A45")

    if problems:
        for p in problems[:40]:
            print("DRIFT:", p)
        print("LOCK FAIL: %d 项漂移（先跑 sync_from_source.py）" % len(problems))
        return 1
    print("LOCK PASS: engine %s / A45 在位 / app %d 文件 / skill %d 文件" % (
        eng["version"], len(app["files"]), len(skill["files"])))
    return 0


def main() -> int:
    if "--check" in sys.argv:
        return _check()
    copy_engine()
    copy_app()
    copy_skill()
    lock = build_lock()
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("SYNCED engine=%s app=%d skill=%d -> %s" % (
        lock["engine"]["version"], len(lock["app"]["files"]),
        len(lock["skill"]["files"]), PKG))
    return 0


if __name__ == "__main__":
    sys.exit(main())
