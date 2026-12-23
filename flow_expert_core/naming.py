"""Single source for user-confirmed flow deliverable naming rules.

User rule (2026-12-08; 2026-12-22): file names are the process name followed
by the template name (流程文件 / 流程场景清单 / 流程支撑文件), without
duplicating a trailing 流程 on the process name.  Names must be
human-readable (no system copy code, mojibake, control characters or version
numbers in the title).
"""
from __future__ import annotations

import re
import unicodedata

SUFFIX_BY_KIND = {"doc": "流程文件", "support": "流程支撑文件", "scene": "流程场景清单"}
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_MOJIBAKE = ("\ufffd", "锟斤拷", "Ã", "Â", "â€", "ï¿½")
_VERSION = re.compile(r"(?:版本号?|版|V|v)\s*\d+(?:\.\d+)*$")


class InvalidDeliverableName(ValueError):
    pass


def core_flow_name(flow_name: object) -> str:
    s = unicodedata.normalize("NFC", str(flow_name or "")).strip()
    s = s.strip("《》 ")
    changed = True
    while changed:
        changed = False
        for suffix in ("流程文件", "流程"):
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)].rstrip()
                changed = True
    if not s:
        raise InvalidDeliverableName("流程名称为空，无法生成规范文件名")
    return s


def expected_deliverable_names(flow_name: object) -> dict[str, str]:
    core = core_flow_name(flow_name)
    return {kind: f"{core}{suffix}" for kind, suffix in SUFFIX_BY_KIND.items()}


def validate_deliverable_name(kind: str, actual: object, flow_name: object) -> str:
    if kind not in SUFFIX_BY_KIND:
        raise InvalidDeliverableName(f"未知交付类型：{kind}")
    name = unicodedata.normalize("NFC", str(actual or "")).strip()
    expected = expected_deliverable_names(flow_name)[kind]
    if not name:
        raise InvalidDeliverableName(f"{kind} 交付名称为空；应为『{expected}』")
    if any(mark in name for mark in _MOJIBAKE) or _ILLEGAL.search(name):
        raise InvalidDeliverableName(f"{kind} 交付名称含乱码/控制/非法字符：{name!r}；应为『{expected}』")
    if _VERSION.search(name):
        raise InvalidDeliverableName(f"{kind} 文件标题不得带版本号：{name!r}；应为『{expected}』")
    if name != expected:
        raise InvalidDeliverableName(
            f"{kind} 交付名称应为『{expected}』（流程名+模板名），实际为『{name}』；"
            "请按规范命名副本，不得使用系统副本代号或乱码"
        )
    return name


def validate_deliverable_names(actual: dict[str, object], flow_name: object) -> dict[str, str]:
    errors = []
    result: dict[str, str] = {}
    for kind in SUFFIX_BY_KIND:
        try:
            result[kind] = validate_deliverable_name(kind, (actual or {}).get(kind), flow_name)
        except InvalidDeliverableName as exc:
            errors.append(str(exc))
    if errors:
        raise InvalidDeliverableName("；".join(errors))
    return result
