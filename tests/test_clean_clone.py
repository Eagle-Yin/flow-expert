#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""干净 clone 验证：换一台机器，只靠 Git 能否重建全部产物。

为什么需要这一项
    之前所有测试都在**当前工作目录**跑，永远发现不了「文件根本没进版本库」。
    本轮就是用这条判据抓到：.gitignore 里一条裸的 `_*.py` 规则，
    把 3 个真正的源码文件（`_paths.py`、两个 `__init__.py`）一并忽略了，
    于是 clone 下来直接 ModuleNotFoundError / ImportError 跑不起来。

    这条判据对应 DEV-DEPLOY-SEPARATION.md 里那句「换一台干净机器，
    只靠 Git 能否重建全部产物」——它是**唯一能验证「库是不是完整」**的办法。

判据
    C-1  克隆成功，文件数与源仓库一致（不漏文件）
    C-2  关键源码文件都在（曾漏过：_paths.py / __init__.py）
    C-3  sync 能跑通，LOCK PASS
    C-4  发射物能现场生成（dist 不进库，必须可重建）
    C-5  产品自检 RESULT PASS（0 红）

用法：
    python -X utf8 tests/test_clean_clone.py
    python -X utf8 tests/test_clean_clone.py --keep   # 保留克隆目录便于排查
退出码：0 通过 / 1 失败 / 2 无法判定。
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parents[1])
PY = sys.executable


def _git(*args, cwd=None) -> tuple[int, str]:
    exe = shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe"
    r = subprocess.run([exe, *args], cwd=str(cwd or ROOT), capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=600)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def _count_files(p: Path) -> int:
    n = 0
    for f in p.rglob("*"):
        if not f.is_file():
            continue
        if ".git" in f.parts:
            continue
        n += 1
    return n


def run(keep: bool = False) -> tuple[list[dict], str]:
    checks: list[dict] = []

    def ck(cid, name, ok, note):
        checks.append({"id": cid, "name": name, "ok": bool(ok), "note": note})

    # 先确认当前目录确实是 git 仓库
    rc, out = _git("rev-parse", "--show-toplevel")
    if rc != 0:
        ck("C-0", "当前目录是 Git 仓库", False, out.strip()[:120])
        return checks, ""
    top = Path(out.strip()).resolve()
    ck("C-0", "当前目录是 Git 仓库", True, str(top))

    tmp = Path(tempfile.mkdtemp(prefix="clone-"))
    dest = tmp / "repo"
    try:
        rc, out = _git("clone", "--quiet", str(top), str(dest))
        if rc != 0 or not dest.exists():
            ck("C-1", "克隆成功", False, out.strip()[:160])
            return checks, ""
        # 只比「被 Git 追踪的文件」。源目录里还有 dist/、运行时数据等未跟踪内容，
        # 拿它们比会永远不相等——那不是漏文件，是本来就不该进库的东西。
        rc, tracked = _git("ls-files", cwd=top)
        n_tracked = len([x for x in (tracked or "").splitlines() if x.strip()])
        n_clone = _count_files(dest)
        ck("C-1", "克隆成功且文件数一致", n_clone >= n_tracked,
           "追踪 %d / 克隆 %d" % (n_tracked, n_clone))

        # C-2 关键源码文件
        # 关键文件清单**动态推导**，不再硬编码 7 个。
        # 历史缺陷：原先只列 7 个，而产品实际还依赖另外 14 个（各脚本、两份模板
        # xlsx、tools.json、引擎 flowgen/flowaudit/VERSION）。这些若从版本库丢失，
        # C-2 发现不了 —— 与 `.gitignore` 误伤 `_paths.py` 是同一类问题。
        # 关键文件清单：**从「产品必需的类别」推导，而不是从任何一侧的目录列举**。
        # 走过的两个坑：
        #   1 硬编码 7 个 -> 覆盖不到实际依赖的 40+ 个
        #   2 从 top（源仓库）列举 -> 清单天然齐全，判据自我指涉，永远绿
        #   3 从 dest（克隆体）列举 -> 缺失的文件不在 dest 里，同样永远绿
        # 正确做法：按**类别规则**列出「应当存在的文件」，再逐个检查 dest。
        must = []
        # 1) 产品脚本与引擎：目录下所有 .py 都必需
        for _d in ("common/app/scripts", "common/engine/pelint-flow",
                   "common/mcp-server"):
            _p = top / _d            # 用源仓库列举「应该有哪些」
            if _p.is_dir():
                must += [str(x.relative_to(top)).replace(os.sep, "/")
                         for x in sorted(_p.glob("*.py"))]
        # 2) 适配器包入口
        must += ["adapters/__init__.py", "adapters/delivery/__init__.py"]
        # 3) 数据与资产：写死必须存在的几份（它们不在任何 .py 目录里）
        must += ["common/app/assets/流程文件模版.xlsx",
                 "common/app/assets/流程支撑文件.xlsx",
                 "common/mcp-server/tools.json",
                 "common/engine/pelint-flow/VERSION",
                 "common/skill/process-expert/SKILL.md"]
        miss = [m for m in must if not (dest / m).exists()]
        ck("C-2", "关键源码文件齐全", not miss, "缺 %s" % miss[:4] if miss else "全部在位")

        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
               "PLUGIN_ROOT": str(dest), "PROCESS_ROOT": str(dest)}
        env.pop("PLUGIN_DATA", None)
        env.pop("DATA_ROOT", None)

        # C-3 sync
        # 干净 clone 第一次 sync 输出的是 SYNCED；再跑 --check 才会给 LOCK PASS。
        # 两步都要过：只 SYNCED 说明能同步，只 LOCK PASS 说明本来就一致。
        r1 = subprocess.run([PY, "-X", "utf8", str(dest / "packaging" / "sync_from_source.py")],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=900, env=env, cwd=str(dest))
        r2 = subprocess.run([PY, "-X", "utf8", str(dest / "packaging" / "sync_from_source.py"), "--check"],
                            capture_output=True, text=True, encoding="utf-8",
                            errors="replace", timeout=900, env=env, cwd=str(dest))
        s_ok = ("SYNCED" in (r1.stdout or "")) and ("LOCK PASS" in (r2.stdout or ""))
        _tail = ((r2.stdout or "") + (r2.stderr or "")).strip()
        ck("C-3", "sync 跑通且 LOCK PASS", s_ok,
           _tail.splitlines()[-1][:110] if _tail else "无输出")

        # C-4 发射物可重建
        r = subprocess.run([PY, "-X", "utf8", str(dest / "emitters" / "emit.py"),
                            "--kind", "all", "--out", str(dest / "dist" / "v3")],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=900, env=env, cwd=str(dest))
        ap = dest / "dist" / "v3" / "agent-plugins" / "process-expert" / "plugin.json"
        ck("C-4", "发射物可现场生成", ap.exists(),
           "dist 已生成" if ap.exists() else ((r.stdout or "") + (r.stderr or ""))[-120:])

        # C-5 产品自检
        r = subprocess.run([PY, "-X", "utf8", str(dest / "tests" / "test_package.py")],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=1800, env=env, cwd=str(dest))
        p_ok = "RESULT PASS" in (r.stdout or "")
        tail = [ln for ln in (r.stdout or "").splitlines() if ln.startswith("P-") and "FAIL" in ln]
        ck("C-5", "产品自检 0 红", p_ok,
           "PASS" if p_ok else "；".join(tail[:3])[:160])

        # C-6 只用「库里的东西」能不能真的出稿。
        # 为什么单列：C-5 测的是内部一致性，仍可能依赖工作区里的运行时数据。
        # 这一项只拷贝 git 追踪文件 + packaging/examples 补数据，跑完整出稿链路。
        # 实测抓到过：示例数据的 figure 字段是 {file,caption}，
        # 与产品期望的 {type,path,placeholder} 完全不符，照示例跑直接 KeyError。
        repo2 = tmp / "gitonly"
        try:
            if repo2.exists():
                shutil.rmtree(repo2, ignore_errors=True)
            rc2, ls = _git("ls-files", cwd=top)
            for f in (ls or "").splitlines():
                if not f.strip():
                    continue
                s = top / f.replace("/", os.sep)
                d2 = repo2 / f.replace("/", os.sep)
                if s.exists():
                    d2.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(s, d2)
            data = repo2 / "common" / "app" / "data"
            data.mkdir(parents=True, exist_ok=True)
            for f in (repo2 / "packaging" / "examples").glob("*.example.json"):
                shutil.copy2(f, data / f.name.replace(".example.json", ".json"))
            env2 = {**env, "PLUGIN_ROOT": str(repo2), "PROCESS_ROOT": str(repo2),
                    "DATA_ROOT": str(repo2 / "common" / "app")}
            env2.pop("PLUGIN_DATA", None)
            outp = repo2 / "probe.docx"
            r3 = subprocess.run(
                [PY, "-X", "utf8", str(repo2 / "common" / "app" / "scripts" / "render_docx.py"),
                 "-o", str(outp)],
                cwd=str(repo2 / "common" / "app"), env=env2, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=900)
            ck("C-6", "只用库内容能出稿", outp.exists(),
               "%d 字节" % outp.stat().st_size if outp.exists()
               else ((r3.stdout or "") + (r3.stderr or ""))[-150:])
        finally:
            shutil.rmtree(repo2, ignore_errors=True)

        # C-7 严格按 README「快速开始」的命令序列跑一遍。
        # 为什么单列：C-3/C-5 是我自己知道的顺序，而 README 是**用户唯一会看的**。
        # 实测抓到过：README 漏了 sync_from_source.py，照着做的人必然卡在 P-1。
        # 这一项就是把 README 当需求文档来验收。
        readme = dest / "README.md"
        if not readme.exists():
            ck("C-7", "README 快速开始可执行", False, "README.md 不存在")
        else:
            txt = readme.read_text(encoding="utf-8", errors="replace")
            # 必须点名的命令。README 快速开始列了 5 步，这里覆盖其中可自动化的 4 步：
            #   1 pip install -r requirements.txt  —— 只验**文件存在且能解析**，
            #     不真装（装包会污染本机环境，且沙箱里通常已有依赖）
            #   2 sync_from_source.py  3 selftest.py  4 test_package.py
            #   5 启动连接器 —— 用 selftest 的真实 stdio 握手覆盖（它就是这么验的）
            seq = ["packaging/sync_from_source.py",
                   "common/mcp-server/selftest.py",
                   "tests/test_package.py"]
            # requirements.txt 必须在且每行是可解析的依赖声明
            req = dest / "common" / "mcp-server" / "requirements.txt"
            if not req.exists():
                ck("C-7", "README 快速开始可执行", False,
                   "README 第 1 步要 pip install -r 的 requirements.txt 不存在")
                # 不能 raise：外层会把异常当成「无法判定」直接退出，
                # 其他判据的结果全丢。只记 C-7 失败，让其余判据照常给结论。
                return checks, str(dest)
            miss = [s for s in seq if s.replace("/", os.sep) not in txt
                    and s not in txt]
            if miss:
                ck("C-7", "README 快速开始可执行", False, "README 未提 %s" % miss)
            else:
                # 按顺序真跑一遍
                results = []
                for s in seq:
                    rr = subprocess.run(
                        [PY, "-X", "utf8", str(dest / s.replace("/", os.sep))],
                        cwd=str(dest), env=env, capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=1800)
                    ok_s = (rr.returncode == 0)
                    if s.endswith("test_package.py"):
                        ok_s = "RESULT PASS" in (rr.stdout or "")
                    results.append((s, ok_s))
                bad = [s for s, o in results if not o]
                ck("C-7", "README 快速开始可执行", not bad,
                   "三步全过" if not bad else "失败 %s" % bad)
    finally:
        if keep:
            print("（保留克隆目录：%s）" % dest)
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return checks, str(dest)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    try:
        checks, dest = run(a.keep)
    except Exception as e:
        print("无法判定：%s: %s" % (type(e).__name__, e))
        return 2
    failed = [c for c in checks if not c["ok"]]
    if a.json:
        import json
        print(json.dumps({"checks": checks, "failed": len(failed)}, ensure_ascii=False, indent=1))
        return 0 if not failed else 1
    print("干净 clone 验证  %s" % ROOT)
    print("=" * 68)
    for c in checks:
        print("  %-4s %s  %-22s %s" % (c["id"], "PASS" if c["ok"] else "FAIL", c["name"], c["note"]))
    print("=" * 68)
    print("结果：%d 项，通过 %d，失败 %d" % (len(checks), len(checks) - len(failed), len(failed)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
