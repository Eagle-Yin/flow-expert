#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次跑完五套测试，只用**退出码**判定，不靠 shell 解析中文输出。

为什么需要：2026-12-13 至少两次因为 PowerShell 把中文输出拼进命令而报错
（`Set-Location : 找不到路径「结果：8 项，通过 8，失败 0」`），
导致我以为验收失败、白白多跑好几轮。

本脚本把「跑与判定」都收进 Python：
  · 每套用 subprocess 跑，只看 returncode
  · 结果写进一份 JSON，供人或其他脚本读取
  · 终端只打印极简 ASCII 摘要（避免任何编码问题）

用法：python tests/run_all.py [--json path]
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# 同一飞书应用下发消息的两条测试会撞 230020 限流，**必须串行**。
# 其余套件互不干扰，可并行。run_all 本身是顺序执行的（for 循环），
# 这里用 SERIAL 标记说明「哪几条不能并行跑」，供并行外壳读取。
SERIAL = {"feishu_doc", "reply_render"}

SUITES = [
    ("package",    "tests/test_package.py"),
    ("real_world", "tests/test_real_world.py"),
    ("tools_all",  "tests/test_tools_all.py"),
    ("feishu_doc", "tests/probe_feishu_doc.py"),
    ("reply_render", "tests/probe_reply_render.py"),
    ("clean_clone", "tests/test_clean_clone.py"),
]


def main() -> int:
    env = {**os.environ}
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                "PLUGIN_ROOT": str(ROOT), "PROCESS_ROOT": str(ROOT)})
    env.pop("PLUGIN_DATA", None)
    env.pop("DATA_ROOT", None)

    results = []
    for name, rel in SUITES:
        f = ROOT / rel
        if name in SERIAL:
            import time as _t2
            _t2.sleep(2.0)      # 给飞书 API 一个冷却窗口
        if not f.exists():
            results.append({"suite": name, "rc": 127, "note": "missing %s" % rel})
            continue
        try:
            r = subprocess.run([sys.executable, "-X", "utf8", str(f)],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=3600, env=env)
            rc = r.returncode
            tail = (r.stdout or "").strip().splitlines()
            results.append({"suite": name, "rc": rc,
                            "last": tail[-1] if tail else ""})
        except subprocess.TimeoutExpired:
            results.append({"suite": name, "rc": 124, "note": "timeout"})
        except Exception as e:
            results.append({"suite": name, "rc": 125, "note": str(e)[:120]})

    # 终端只印 ASCII，彻底避开编码问题
    for r in results:
        flag = "OK  " if r["rc"] == 0 else "FAIL"
        print("[%s] %-12s rc=%d" % (flag, r["suite"], r["rc"]))
    bad = [r for r in results if r["rc"] != 0]
    print("SUMMARY %d/%d passed" % (len(results) - len(bad), len(results)))

    out = Path(sys.argv[sys.argv.index("--json") + 1]) if "--json" in sys.argv else None
    if out:
        out.write_text(json.dumps({"results": results, "all_ok": not bad},
                                  ensure_ascii=False, indent=1), encoding="utf-8")

    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())

