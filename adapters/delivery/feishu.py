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

    def _script(self) -> Path:
        """定位 feishu_sync.py。

        历史缺陷：曾写死 self.app/"scripts"/"feishu_sync.py"，而 doc_publish
        传进来的 app 是**数据根**——脚本实际在**代码根** common/app/scripts/。
        结果飞书后端永远报「未安装」，从未真正跑过。
        现在依次探测：代码根 → 数据根副本。
        """
        cands = [
            self.root / "common" / "app" / "scripts" / "feishu_sync.py",
            self.app / "scripts" / "feishu_sync.py",
        ]
        for c in cands:
            if c.exists():
                return c
        return cands[0]

    def _data(self) -> Path:
        """数据根下的 data/（feishu_docs.json 在这里）。"""
        d = self.app / "data"
        if d.exists():
            return d
        return self.app

    def publish(self, docx: str, flow: str, version: str = "", rebind: bool = False) -> dict:
        # REQ-68 模板克隆主链（2026-12-17 用户定）：发布 = copy wiki《流程文件模版》→ 只填内容。
        # PE_DOC_WANT=template（默认）且未给 docx → 走 template_publish.py；=model 才回到旧 feishu_sync 路。
        _mode = (os.environ.get("PE_DOC_WANT") or "template").strip().lower()
        if not docx and _mode == "template":
            ts = self.root / "common" / "app" / "scripts" / "template_publish.py"
            if ts.exists():
                targs = ["--flow", flow] + (["--version", version] if version else [])
                rc2, out2, err2 = _run(ts, targs, cwd=ts.parent.parent)
                payload2 = {}
                for line in reversed((out2 or "").strip().splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        try:
                            payload2 = json.loads(line)
                            break
                        except Exception:
                            continue
                if rc2 == 0 and payload2.get("ok"):
                    payload2["backend"] = self.name
                    return payload2
                return {"ok": False, "backend": self.name, "stage": "template",
                        "error": "模板克隆发布失败：" + ((payload2.get("error") or err2 or out2 or "")[:300])}
        script = self._script()
        if not script.exists():
            return {"ok": False,
                    "error": "feishu 后端未安装（找不到 feishu_sync.py：%s）" % script}
        # docx 为空 = M3.2 在线直出（PE_DOC_WANT=model）：不传 --docx，
        # feishu_sync 直接读在线模型 + 数据模型产出 want（不再 render_docx）。
        args = (["--docx", docx] if docx else []) + ["--flow", flow]
        if version:
            args += ["--version", version]
        # 渠道判定归后端：显式选中本后端即代表「本流程的记账渠道就是这里」，
        # 不需要再看宿主是从哪个入口发起的。
        rc, out, err = _run(script, args, cwd=script.parent.parent)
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
        dp = self._data() / "feishu_docs.json"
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
