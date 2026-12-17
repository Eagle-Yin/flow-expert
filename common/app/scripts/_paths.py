# -*- coding: utf-8 -*-
"""路径唯一事实源：把「代码根」与「数据根」拆开，供 scripts 与 plugin 共用。

跨平台原则：流程专家被装进哪个智能体平台，数据就落该平台的工作区；代码（引擎/
判据/技能/模板）只留在安装源，只读。数据落点由 DATA_ROOT 决定，缺省回退到代码根
（向后兼容，单机开发时二者重合）。

布局兼容性（本文件同步自 flow-doc 源，也会进 flow-expert 包）：
    flow-doc 源： scripts/、data/、figures/、rendered/、spec/、assets/ 都在根下。
    flow-expert 包：common/app/scripts/、common/app/data/、common/app/figures/、
                   common/app/rendered/、common/app/spec/、common/app/assets/；
                   library/、output/ 在数据根（仅 common/mcp-server/server.py 与
                   adapters/delivery 使用）。
    两处「脚本所在目录的父目录」（PKG = Path(__file__).resolve().parents[1]）恰好都是
    data/figures/rendered/spec/assets 的公共父目录，因此 data_dir 以 PKG 为默认数据根。

环境变量：
    DATA_ROOT    数据根目录。缺省 = PKG（data/ 等的父目录）。
    PROCESS_ROOT 代码根目录（common/mcp-server/server.py 用，含 common/app/ common/engine/ common/skill/）。

用法（脚本内）：
    from _paths import data_dir
    data_dir("data")     # -> <数据根>/data
    data_dir("figures")  # -> <数据根>/figures
    data_dir("rendered") # -> <数据根>/rendered
    data_dir("spec")     # -> <数据根>/spec      （暂不拆分，跟随代码根）

代码（模板/脚本/资产）仍用 code_root() 或本脚本自身定位，不随 DATA_ROOT 走。
library/ 与 output/ 是数据根级目录，仅 common/mcp-server/server.py 与 adapters/delivery 使用，不在此处定义
（server.py 据 DATA_ROOT 自行拼 data_root()/library、data_root()/output）。
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil

# 默认数据根 = 脚本所在目录的父目录（PKG）。flow-doc 源与 flow-expert 包里，
# data/figures/rendered/spec/assets 的公共父目录都是它。
PKG = Path(__file__).resolve().parent.parent

# 数据根：唯一事实源，环境变量优先，缺省回退 PKG（向后兼容）。
# DATA_ROOT 语义 =「data/ figures/ rendered/ 等的父目录」。跨平台部署时由宿主指到平台工作区。
# 数据根解析顺序（与 Agent Plugins 标准对齐）：
#   1) DATA_ROOT   —— 历史变量（本项目自定义，保持首选以免破坏既有部署）
#   2) PLUGIN_DATA —— 标准变量（客户端管理的持久可写目录，跨插件更新保留）
#   3) 缺省 = PKG（代码根，单机开发时二者重合）
_ENV_ROOT = os.environ.get("DATA_ROOT") or os.environ.get("PLUGIN_DATA")
_DATA_ROOT = Path(_ENV_ROOT) if _ENV_ROOT else PKG


def code_root() -> Path:
    """代码根（含 scripts/ engine/ skill/），只读。"""
    return PKG


def data_root() -> Path:
    """数据根，可独立于代码根（产品/生产分离）。"""
    return _DATA_ROOT


def data_dir(name: str) -> Path:
    """数据子目录的绝对路径（相对数据根）。"""
    name = (name or "").strip("/\\")
    return _DATA_ROOT / name


def assets_dir(ensure: bool = True) -> Path:
    """资产（模板 xlsx）：仓库 common/app/assets 是唯一源；数据根 assets/ 是运行时副本。

    M1（2026-12-17）assets 单份化：数据根副本可删可重建，不再手工维护。
    ensure=True（默认）时：副本缺文件或与仓库源字节不同 → 从仓库复制。
    """
    src = PKG / "assets"
    dst = _DATA_ROOT / "assets"
    if dst == src:
        return src
    if ensure:
        try:
            todo = []
            for f in src.glob("*.xlsx"):
                t = dst / f.name
                if (not t.exists()) or t.read_bytes() != f.read_bytes():
                    todo.append(f)
            if todo:
                dst.mkdir(parents=True, exist_ok=True)
                for f in todo:
                    shutil.copy2(f, dst / f.name)
        except Exception:
            pass
    return dst if dst.exists() else src
