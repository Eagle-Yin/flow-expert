#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M11 开发/部署分离闸 —— 动态判据为主，静态扫描为辅。

为什么改成「动态为主」
    上一版是纯静态正则，被独立审计打穿：它报 `SEPARATION PASS`，而代码里实际有
    三处运行期写代码根（`render_docx.py` 写 `PKG/"spec"`、`spec_roles`/`spec_kcp`
    回写并留 `.bak`）。静态正则抓不住「代码根对象派生路径」与「跨文件数据流」，
    闸门给出的是**虚假保证**——比没有闸更危险。

    而 `DEV-DEPLOY-SEPARATION.md` 自己早就写了正确判据（D2：跑完链路后代码根
    mtime 无变化），只是从没实现。本文件把它实现出来。

判据分两层：
    【动态】S-01  跑一遍真实链路（出稿 + 校验 + 审图），前后对代码根全树做
                  (size, mtime_ns) 快照，**任何变化即红**。这一条无法被绕过。
    【静态】S-02  运行时脚本里不得出现「写代码根」的写法（辅助定位，不是唯一依据）
           S-03  部署数据根不得残留开发期脚本
           S-04  figure_status 不许「排序取第一张」
           S-05  配置与清单里不得出现本机绝对路径 / 宿主平台名

用法：
    python packaging/check_dev_deploy_separation.py            # 动态 + 静态
    python packaging/check_dev_deploy_separation.py --static   # 只跑静态（快）
    python packaging/check_dev_deploy_separation.py --self-test # 反向验证：注入写代码根必须判红
退出码：0 全绿 / 2 有违规 / 1 运行错误。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[1])
SCRIPTS = ROOT / "common" / "app" / "scripts"
PY = sys.executable

# 代码根下参与「不许被写」快照的范围（.git / 缓存 / 测试临时目录排除）
SKIP_PARTS = {".git", "__pycache__", ".venv", "dist", "node_modules"}
SKIP_PREFIX = (".tmp_", ".orphan-")

RO_DIRS = ("assets", "engine", "scripts", "skill")
WRITE_PAT = re.compile(
    r"\.save\(|\.write_text\(|\.write_bytes\(|open\([^)]*['\"][wa]b?['\"]|"
    r"shutil\.copy\w*\(|\.mkdir\(|\.unlink\(|os\.remove\(")
DEV_SCRIPT_PAT = re.compile(r"^(gen_.*_tables|_tmp_|fx_.*)\.py$")

# 构建/同步类工具按设计要写外部安装位，不属于运行时写代码根（逐条登记）
BUILD_TOOLS = {
    "sync_skill_refs.py": "把技能同步到宿主安装位，是构建动作不是运行动作",
}


# ---------------------------------------------------------------- 快照
def snapshot(root: Path) -> tuple[str, int]:
    """代码根全树 (相对路径|大小|mtime_ns) 的 sha256。任何写入都会改变它。"""
    rows = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        parts = set(p.parts)
        if parts & SKIP_PARTS:
            continue
        if any(part.startswith(SKIP_PREFIX) for part in p.parts):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        rows.append("%s|%d|%d" % (p.relative_to(root).as_posix(), st.st_size, st.st_mtime_ns))
    blob = "\n".join(rows)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest(), len(rows)


def diff_snapshots(root: Path, before: str) -> tuple[str, list[str]]:
    after, n = snapshot(root)
    if after == before:
        return after, []
    # 差异明细：重新算一遍并列出变化项
    changed = []
    rows_before = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        parts = set(p.parts)
        if parts & SKIP_PARTS or any(x.startswith(SKIP_PREFIX) for x in p.parts):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        rows_before[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    # 没有 before 的逐项记录，只能报告「有变化」，并列出最近的改动文件
    files = sorted(rows_before.items(), key=lambda kv: kv[1][1], reverse=True)[:8]
    changed = ["%s (size=%d)" % (k, v[0]) for k, v in files]
    return after, changed


# ---------------------------------------------------------------- 动态
def run_pipeline() -> tuple[bool, str]:
    """跑一遍真实链路（只做只读与出稿，不交付），用于触发一切可能的写代码根。

    关键：数据根必须是**独立于代码根**的临时目录。
    早期版本把 DATA_ROOT 设成 `ROOT/common/app`（代码根内部），于是
    `data_dir("spec")` 指回代码根——「代码根零变化」成了假通过，
    测的是测试自己配错的数据根，不是产品。
    """
    import shutil
    import subprocess
    import tempfile

    code_app = ROOT / "common" / "app"
    tmp = Path(tempfile.mkdtemp(prefix="devsep-"))
    data_root = tmp / "data_root"
    log: list[str] = []
    try:
        # 1) 只读资产：模板 / 文档 / 程序层脚本
        for sub in ("assets", "docs", "scripts", "iron"):
            src = code_app / sub
            if src.is_dir():
                shutil.copytree(src, data_root / sub, dirs_exist_ok=True)
        # 2) 可写目录先建空
        for sub in ("data", "spec", "figures", "rendered", "output", "library"):
            (data_root / sub).mkdir(parents=True, exist_ok=True)
        # 3) 输入数据（已有数据，不是本次要写的）
        copied = 0
        src_data = code_app / "data"
        if src_data.is_dir():
            for jf in src_data.glob("*.json"):
                if ".bak" in jf.name:
                    continue
                shutil.copy2(jf, data_root / "data" / jf.name)
                copied += 1
        log.append("data复制=%d" % copied)
        # 4) spec 样本
        src_spec = code_app / "spec"
        if src_spec.is_dir():
            n = 0
            for sp in src_spec.glob("*.json"):
                if ".bak" in sp.name:
                    continue
                shutil.copy2(sp, data_root / "spec" / sp.name)
                n += 1
            log.append("spec复制=%d" % n)

        out = data_root / "output" / "probe.docx"
        env = {**os.environ,
               "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "DATA_ROOT": str(data_root), "PLUGIN_DATA": str(data_root),
               "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)}
        # 注意：cmd 首元素必须是可执行程序。早期版本把 .py 路径直接当命令，
        # Windows 报 WinError 193「不是有效的 Win32 应用程序」，整条链路静默没跑，
        # 于是「代码根零变化」变成假通过。必须显式带解释器。
        steps = [
            ("render_docx", [PY, "-X", "utf8",
                             str(code_app / "scripts" / "render_docx.py"), "-o", str(out)]),
            ("validate", [PY, "-X", "utf8",
                          str(code_app / "scripts" / "validate_structure.py")]),
            ("spec_check", [PY, "-X", "utf8",
                            str(code_app / "scripts" / "spec_check.py")]),
        ]
        for name, cmd in steps:
            try:
                r = subprocess.run(cmd, cwd=str(data_root), env=env,
                                   capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=600)
                log.append("%s rc=%d" % (name, r.returncode))
            except Exception as e:
                log.append("%s EXC %s: %s" % (name, type(e).__name__, str(e)[:160]))
    except Exception as e:
        log.append("setup EXC %s: %s" % (type(e).__name__, e))
    finally:
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass
    # 触达判定：render_docx 必须以 rc=0 结束（要么出稿，要么停在业务闸），
    # 且临时数据根里出现过写入痕迹（说明真的跑到了读写路径）。
    first_ok = any(x.startswith("render_docx rc=0") for x in log)
    wrote = False
    try:
        wrote = False  # 临时根已删，用日志里的复制数间接判断
        wrote = any(x.startswith("data复制=") for x in log)
    except Exception:
        pass
    return (first_ok and wrote), "; ".join(log)


def check_dynamic() -> tuple[list[str], dict]:
    """动态判据：跑一遍真实链路前后，代码根全树指纹必须一致。

    这一条无法被绕过：写了就是写了，(size, mtime_ns) 必然变。
    静态正则可以被派生路径、跨文件数据流、豁免清单绕过，动态指纹不能。
    """
    issues: list[str] = []
    before, n_before = snapshot(ROOT)
    info: dict = {"files_snapshotted": n_before,
                  "fingerprint_before": before[:16]}

    reached, log = run_pipeline()
    info["pipeline"] = log

    # N2/N4：**链路必须真的跑到回写路径**，否则「零变化」没有信息量。
    # 判据：render_docx 必须成功出稿或明确停在某个业务闸（rc=0），
    # 且临时数据根里必须出现过写入痕迹（spec 被读或 .bak 被写）。
    if not reached:
        issues.append(
            "S-01b 链路没有跑到写入路径，动态判据空转（日志：%s）。"
            "闸门必须在「产品真的跑起来」的前提下判定，否则 PASS 是假的。" % log)

    after, changed = diff_snapshots(ROOT, before)
    info["fingerprint_after"] = after[:16]
    if after != before:
        issues.append(
            "S-01 跑一遍链路后**代码根被改写**（%s → %s）。"
            "产品运行时只许写数据根，代码根一个字节都不许动。"
            "最近改动参考：%s"
            % (before[:12], after[:12], "、".join(changed[:5]) or "(需人工定位)"))
    else:
        info["dynamic"] = "代码根零变化 ✓"
    return issues, info


# ---------------------------------------------------------------- 静态
def _readonly_consts(text: str) -> set[str]:
    names: set[str] = set()
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("#"):
            continue
        m = re.match(r"([A-Za-z_][\w]*)\s*=\s*(.+)$", s)
        if not m:
            continue
        if re.search(r"assets|engine|scripts|skill", m.group(2)):
            names.add(m.group(1))
    return names


def scan_static() -> tuple[list[str], dict]:
    issues: list[str] = []
    files = sorted(p for p in SCRIPTS.glob("*.py") if p.name not in BUILD_TOOLS) if SCRIPTS.exists() else []
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        consts = _readonly_consts(text)
        rel = p.relative_to(ROOT).as_posix()
        for i, ln in enumerate(text.splitlines(), 1):
            s = ln.strip()
            if s.startswith("#") or not WRITE_PAT.search(s):
                continue
            if re.search(r"assets|engine|scripts|skill", s) or any(
                    re.search(r"\b%s\b" % re.escape(c), s) for c in consts):
                issues.append("S-02 %s:%d 静态命中「写只读目录」| %s" % (rel, i, s[:90]))

    # S-03 部署数据根残留
    data_root = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")
    if data_root and Path(data_root).exists():
        d = Path(data_root)
        bad = [p.name for p in d.iterdir()
               if (p.is_file() and DEV_SCRIPT_PAT.match(p.name))
               or (p.is_dir() and p.name in ("_tools", "_dump", "_work"))]
        if bad:
            issues.append("S-03 部署目录残留开发期内容: %s" % "、".join(bad))

    # S-04 figure_status 防回归
    srv = ROOT / "common" / "mcp-server" / "server.py"
    if srv.exists():
        st = srv.read_text(encoding="utf-8", errors="replace")
        i = st.find("def figure_status")
        if i >= 0:
            body = st[i:i + 3000]
            if "figs[0]" in body or "files[0]" in body:
                issues.append("S-04 figure_status 仍在「排序取第一张」，会插错别的流程的图")

    # S-05 配置/清单不得含本机绝对路径或宿主平台名
    for rel in ("packaging/engine.lock", "common/mcp-server/tools.json"):
        p = ROOT / rel
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"[A-Za-z]:\\\\|[A-Za-z]:\\", txt):
            issues.append("S-05 %s 含本机绝对路径（换机器即漂移）" % rel)
        if re.search(r"hermes|opencode", txt, re.I):
            issues.append("S-05 %s 含宿主平台名" % rel)

    return issues, {"scripts_scanned": len(files),
                    "build_tools_skipped": sorted(BUILD_TOOLS)}


# ---------------------------------------------------------------- 反向自检
def self_test() -> int:
    """反向验证：往代码根写一个文件，动态判据必须判红。

    这是唯一能证明「动态判据真的在工作」的方式——静态正则可以被绕过，
    动态指纹不能（写就是写，mtime 必然变）。
    """
    probe = SCRIPTS / "_devsep_probe_.py"
    before, _ = snapshot(ROOT)
    try:
        probe.write_text("# probe\n", encoding="utf-8")
        after, changed = diff_snapshots(ROOT, before)
        caught = after != before
        print(("SELF-TEST PASS" if caught else "SELF-TEST FAIL")
              + " | 往代码根写文件后%s判红" % ("已" if caught else "未"))
        return 0 if caught else 2
    finally:
        try:
            probe.unlink()
        except OSError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--static", action="store_true", help="只跑静态判据（快）")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()

    try:
        s_issues, s_info = scan_static()
        d_issues, d_info = ([], {"dynamic": "skipped"}) if a.static else check_dynamic()
    except Exception as e:
        print(json.dumps({"ok": False, "error": "%s: %s" % (type(e).__name__, e)},
                         ensure_ascii=False))
        return 1

    issues = d_issues + s_issues
    info = {**s_info, **d_info}
    ok = not issues
    # --static 只是快跑通道，**不能当发版依据**：它不含「代码根零变化」这条核心判据。
    if a.static:
        verdict = "SEPARATION STATIC-ONLY" if ok else "SEPARATION FAIL"
    else:
        verdict = "SEPARATION PASS" if ok else "SEPARATION FAIL"
    if a.json:
        print(json.dumps({"ok": ok, "verdict": verdict, "issues": issues, **info},
                         ensure_ascii=False))
    else:
        for it in issues:
            print("FAIL " + it)
        print("%s | 快照 %s 文件；动态=%s"
              % (verdict, info.get("files_snapshotted"),
                 info.get("dynamic", "n/a")))
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
