# -*- coding: utf-8 -*-
"""默认交付后端：本地文件系统。

产物：<root>/output/<流程名>流程文件.docx
注册表：<app>/data/registry.json（渠道无关，一条流程一条）
第二次发布同名文件就地覆盖，注册表仍只 1 条。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from . import bind, register


class LocalFS:
    name = "localfs"

    def __init__(self, root: Path, app: Path):
        self.root = Path(root)
        self.app = Path(app)

    def publish(self, docx: str, flow: str, version: str = "", rebind: bool = False) -> dict:
        if not docx:
            return {"ok": False, "error": "localfs 需要已生成的 docx 路径"}
        src = Path(docx)
        if not src.exists():
            return {"ok": False, "error": "docx 不存在: %s" % src}
        # 产物落**数据根**（self.app），不是代码根（self.root）。
        # 历史缺陷：曾用 self.root/output，而 root 是代码根，
        # 于是产物和注册表 URL 都指到了开发仓库里。
        outdir = self.app / "output"
        outdir.mkdir(parents=True, exist_ok=True)
        target = outdir / ("%s流程文件.docx" % flow)
        if src.resolve() != target.resolve():
            shutil.copy2(src, target)
        entry = {
            "doc": str(target),
            "url": target.resolve().as_uri(),
            "version": version,
        }
        res = bind(self.app, flow, self.name, entry, rebind=rebind)
        if res.get("ok"):
            res["doc"] = str(target)
            res["url"] = entry["url"]
        return res


register("localfs", LocalFS)
