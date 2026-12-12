# -*- coding: utf-8 -*-
"""宿主目录解析（唯一事实源）。

本产品**不绑定任何宿主平台**。代码里不许出现具体平台名，也不许假设某个平台的安装布局。
宿主"家目录"（配置 / 凭证所在层）一律由本模块解析，顺序固定：

    1. SKILL_HOME    —— 通用变量（首选；宿主或部署脚本注入）
    2. PLUGIN_DATA   —— Agent Plugins 标准变量（客户端管理的持久可写目录）
    3. DATA_ROOT     —— 本项目历史变量（向后兼容）
    4. 当前用户家目录 —— 最末兜底

所有脚本一律走这里，不再各自读环境变量。换宿主只需在连接器配置里注入 SKILL_HOME，
不需要改任何脚本。
"""
from __future__ import annotations

import os
from pathlib import Path


def skill_home() -> Path:
    """宿主工作区根（配置与凭证所在层）。"""
    for key in ("SKILL_HOME", "PLUGIN_DATA", "DATA_ROOT"):
        v = os.environ.get(key)
        if v:
            return Path(v)
    return Path.home()


def env_candidates() -> list[Path]:
    """凭证文件（.env）候选位置，按优先级从高到低。"""
    out: list[Path] = []
    home = os.environ.get("SKILL_HOME")
    if home:
        out.append(Path(home) / ".env")
    data = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")
    if data:
        out.append(Path(data) / ".env")
    out.append(Path.home() / ".env")
    return out


def host_root() -> Path:
    """宿主工作区根；与 skill_home 同义，语义更明确时使用。"""
    return skill_home()
