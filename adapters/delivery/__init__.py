# -*- coding: utf-8 -*-
"""交付层：一条流程绑定一个记账渠道（bound channel）。

设计要点（跨平台纯净，MS1）：
    1. **注册表化**：后端通过 register() 自登记，新增后端只加一个文件，不改本文件。
    2. **渠道判定归后端**：程序层不判断"这是哪个平台发起的"；后端自己知道自己是谁。
    3. **一条流程一条注册表条目**：换后端必须显式 rebind 并留痕。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

REGISTRY_NAME = "registry.json"

# name -> backend class（由各后端模块导入时 self-register）
_BACKENDS: dict[str, type] = {}
# 内置后端模块名（首次 get_backend 时惰性导入，避免循环依赖）
# **2026-12-15 用户新口径**：离线版本彻底不需要了，统一标准为在线方式。
# 但「**保留离线能力模块，但暂时不再启用、优化，未来再说**」。
#   → localfs.py 文件保留（不删），但**不在 _BUILTIN 里**，默认不加载。
#   → 默认交付后端恒为在线；available() 只列在用的（在线）。
#   → 不优化、不维护 offline 这条线；要恢复时把它加回 _BUILTIN 即可。
_BUILTIN = ("feishu",)

# 默认交付后端＝在线文档。离线模块仅保留、不启用。
DEFAULT_BACKEND = "feishu"

# 保留但暂不启用的后端（文件还在，默认不加载、不优化）
_DISABLED_BACKENDS = ("localfs",)


def register(name: str, cls: type) -> None:
    """把一个交付后端登记进来（供后端模块在导入时调用）。"""
    _BACKENDS[name.strip().lower()] = cls


def available() -> list[str]:
    """已登记的交付后端名（排序）。"""
    _ensure_builtin()
    return sorted(_BACKENDS)


def _ensure_builtin() -> None:
    if all(n in _BACKENDS for n in _BUILTIN):
        return
    import importlib
    for mod in _BUILTIN:
        if mod in _BACKENDS:
            continue
        try:
            importlib.import_module("." + mod, __package__)
        except Exception:
            # 某个内置后端缺依赖（如 requests）不应让整个交付层不可用
            continue


def registry_path(app: Path) -> Path:
    return Path(app) / "data" / REGISTRY_NAME


def read_registry(app: Path) -> dict:
    p = registry_path(app)
    if not p.exists():
        return {"version": 1, "flows": {}}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("version", 1)
    d.setdefault("flows", {})
    return d


def write_registry(app: Path, data: dict) -> None:
    p = registry_path(app)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def bind(app: Path, flow: str, backend: str, entry: dict, rebind: bool = False) -> dict:
    """一条流程只保留一条注册表条目；换后端需 rebind。"""
    reg = read_registry(app)
    old = reg["flows"].get(flow)
    if old and old.get("backend") != backend and not rebind:
        return {
            "ok": False,
            "error": "流程 %r 已绑定后端 %r；换后端需 rebind=true 并在留痕中说明"
                     % (flow, old.get("backend")),
            "bound_backend": old.get("backend"),
        }
    history = list(old.get("history", [])) if old else []
    if old:
        history.append({
            "at": old.get("updated", ""),
            "backend": old.get("backend", ""),
            "version": old.get("version", ""),
        })
    entry = dict(entry)
    entry["backend"] = backend
    entry["version"] = entry.get("version", "")
    entry["updated"] = _now()
    entry["history"] = history[-20:]
    reg["flows"][flow] = entry
    write_registry(app, reg)
    return {
        "ok": True,
        "mode": "rebound" if (old and old.get("backend") != backend) else ("updated" if old else "created"),
        "flow": flow,
        "backend": backend,
        "registry_count": len(reg["flows"]),
        "entry": entry,
    }


def get_backend(name: str, root: Path, app: Path):
    """按名字取后端实例。

    **参数语义（不可混用）**：
        root = **代码根**：后端从这里找自己的脚本（如 scripts/xxx_sync.py）
        app  = **数据根**：产物、注册表、凭证都落在这里

    在线后端从 root 找脚本、token 落 app/data/ —— 两个参数都必须给对。
    历史缺陷：曾把两个参数都传数据根，在线后端因此永远找不到脚本。

    默认后端**只留在线的**（2026-12-14 按用户指令删除本地文件后端）。
    """
    _ensure_builtin()
    key = (name or DEFAULT_BACKEND).strip().lower()
    cls = _BACKENDS.get(key)
    if cls is None:
        raise ValueError("未知交付后端: %r（可用: %s）"
                         % (name, ", ".join(sorted(_BACKENDS)) or "无"))
    return cls(root=Path(root), app=Path(app))
