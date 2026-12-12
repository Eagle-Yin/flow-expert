# -*- coding: utf-8 -*-
"""可选交付后端：飞书在线文档。

只在显式选择 backend='feishu' 时加载。凭证来自环境变量
（FEISHU_APP_ID / FEISHU_APP_SECRET 等），不随包分发。
同一流程第二次发布走现役 feishu_sync 的就地更新逻辑（文档链接不变）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from . import bind, register


def _run(script: Path, args: list[str], cwd: Path, extra_env: dict | None = None) -> tuple[int, str, str]:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    if extra_env:
        env.update(extra_env)
    r = subprocess.run(
        [sys.executable, "-X", "utf8", str(script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(cwd), env=env,
    )
    return r.returncode, r.stdout or "", r.stderr or ""


class Feishu:
    name = "feishu"

    def __init__(self, root: Path, app: Path):
        self.root = Path(root)
        self.app = Path(app)

    def publish(self, docx: str, flow: str, version: str = "", rebind: bool = False) -> dict:
        script = self.app / "scripts" / "feishu_sync.py"
        if not script.exists():
            return {"ok": False, "error": "feishu 后端未安装（缺少 scripts/feishu_sync.py）"}
        args = ["--docx", docx, "--flow", flow]
        if version:
            args += ["--version", version]
        # 渠道判定归后端：显式选中本后端即代表「本流程的记账渠道就是这里」，
        # 不需要再看宿主是从哪个入口发起的。
        rc, out, err = _run(script, args, cwd=self.app)
        payload = {}
        for line in reversed((out or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    payload = json.loads(line)
                    break
                except Exception:
                    continue
        if rc != 0 or not payload.get("ok", rc == 0):
            return {
                "ok": False,
                "backend": self.name,
                "exit_code": rc,
                "detail": payload or {"stdout": out[-2000:], "stderr": err[-2000:]},
            }

        # 注册表只记渠道无关元信息 + 飞书 token；真实指针以 feishu_docs.json 为准。
        docs = {}
        dp = self.app / "data" / "feishu_docs.json"
        if dp.exists():
            try:
                docs = json.loads(dp.read_text(encoding="utf-8"))
            except Exception:
                docs = {}
        ent = docs.get(flow) or {}
        entry = {
            "doc_token": ent.get("doc") or ent.get("doc_token") or "",
            "url": ent.get("url") or payload.get("url", ""),
            "version": version or ent.get("version", ""),
        }
        res = bind(self.app, flow, self.name, entry, rebind=rebind)
        if res.get("ok"):
            res["sync"] = payload
        return res


register("feishu", Feishu)
