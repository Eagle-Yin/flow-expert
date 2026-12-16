#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动推送（固定程序，**不调用任何模型**）。

用户 2026-12-16 指示：不手动反复 push；都测试通过了再推；以后由自动程序做，频率不用高（半小时一次），
定版时调用一次；不要在线模型重复干这种事。

用法：
  python auto_push.py            # 定时任务调用（每 30 分钟）：有本地领先提交就推，失败记日志不抛异常
  python auto_push.py --status   # 只看状态（不推）
  python auto_push.py --release  # 定版时调用：立即推一次（main + tags）

设计：
  · 只在 `git rev-list origin/main..HEAD` 有提交时才推（没东西就不动 = 安静）
  · `git push origin main` + `git push origin --tags`（tags 单独推，失败不影响 main 的结果）
  · 网络失败重试 3 次（15/30 秒退避）；失败只写日志（exit 0，不给计划任务报错）
  · 日志：%LOCALAPPDATA%/flow-expert-auto-push.log（不在仓库里，不弄脏工作区）
"""
from __future__ import annotations

import datetime
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(r"C:\Users\blues\flow-expert")
LOG = Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / "flow-expert-auto-push.log"


def _log(msg: str) -> None:
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line)


def _git(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout)


def status() -> dict:
    ahead = behind = -1
    try:
        out = _git("rev-list", "--count", "origin/main..HEAD").stdout.strip()
        ahead = int(out or "0")
        out2 = _git("rev-list", "--count", "HEAD..origin/main").stdout.strip()
        behind = int(out2 or "0")
    except Exception as e:
        _log("status error: %s" % e)
    head = _git("rev-parse", "--short", "HEAD").stdout.strip()
    tag = _git("describe", "--tags", "--abbrev=0").stdout.strip()
    dirty = bool(_git("status", "--porcelain").stdout.strip())
    return {"ahead": ahead, "behind": behind, "head": head, "tag": tag, "dirty": dirty}


def push(retries: int = 3) -> bool:
    for i in range(retries):
        r = _git("push", "origin", "main", timeout=180)
        if r.returncode == 0:
            _log("PUSH main OK: %s" % ((r.stdout or r.stderr or "").strip().splitlines()[-1:] or [""]))
            r2 = _git("push", "origin", "--tags", timeout=180)
            _log("PUSH tags %s" % ("OK" if r2.returncode == 0 else "FAIL: " + (r2.stderr or "")[-120:].replace("\n", " ")))
            return True
        err = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
        _log("push attempt %d/%d FAIL: %s" % (i + 1, retries, err[0][:160]))
        if i < retries - 1:
            time.sleep(15 * (i + 1))
    return False


def main() -> int:
    args = set(sys.argv[1:])
    if "--status" in args:
        print(status())
        return 0
    if "--release" in args:
        _log("RELEASE push requested")
        return 0 if push() else 0  # 失败只记日志
    st = status()
    if st["ahead"] <= 0:
        print("nothing to push (ahead=%s tag=%s)" % (st["ahead"], st["tag"]))
        return 0
    _log("auto push: ahead=%s head=%s tag=%s dirty=%s" % (st["ahead"], st["head"], st["tag"], st["dirty"]))
    push()
    return 0


if __name__ == "__main__":
    sys.exit(main())
