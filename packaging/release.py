#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M1 收敛：一条命令完成 仓库(唯一源) → dist → 安装位。

原来要手动三步：
    python packaging/sync_from_source.py
    python emitters/emit.py --kind all --out dist/v3
    python packaging/deploy_dsh.py apply
现在：python packaging/release.py [--apply]  （默认三步全跑；--apply 才写安装位）
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]


def run(cmd):
    print("$", " ".join(str(c) for c in cmd))
    r = subprocess.run([sys.executable, "-X", "utf8"] + [str(c) for c in cmd], cwd=str(PKG))
    return r.returncode


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="同时 deploy 到 DSH 安装位")
    ap.add_argument("--no-sync", action="store_true")
    a = ap.parse_args()
    steps = []
    if not a.no_sync:
        steps.append(("sync", [PKG / "packaging" / "sync_from_source.py"]))
    steps.append(("emit", [PKG / "emitters" / "emit.py", "--kind", "all", "--out", PKG / "dist" / "v3"]))
    if a.apply:
        steps.append(("deploy", [PKG / "packaging" / "deploy_dsh.py", "apply"]))
    for name, cmd in steps:
        rc = run(cmd)
        print("== %s rc=%d" % (name, rc))
        if rc != 0:
            print("RELEASE FAIL at", name)
            sys.exit(rc)
    print("RELEASE OK (%s)" % ", ".join(n for n, _ in steps))


if __name__ == "__main__":
    main()
