"""Deployment-configurable owner-name policy (no tenant/person literals here).

Reserved role/placeholder labels are generic product rules.  Additional
account-specific nicknames belong to deployment configuration, never core.
``FLOW_EXPERT_OWNER_NAME_DENYLIST`` accepts a JSON array or comma/newline list.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from typing import Any


def _nfkc(value: str) -> str:
    return unicodedata.normalize("NFKC", value).replace("’", "'").casefold().strip()


# Generic product roles, placeholders and automation labels.  These are
# product-wide rules (not a customer or person denylist).  Real names that
# merely contain a generic word (for example 用户小王 or 助手小李) are valid.
GENERIC_OWNER_PLACEHOLDER_NAMES = frozenset({
    "用户", "当前用户", "用户本人", "示例用户", "流程专家", "流程助手",
    "助手", "ai助手", "智能助手", "助手ai", "ai", "系统", "系统管理员",
    "机器人", "机器人账号", "ai机器人", "bot", "assistant", "测试用户", "测试",
    "测试人员", "tester", "示例", "demo", "test", "example", "占位", "placeholder",
    "process expert", "unknown", "none", "null", "n/a", "na", "-", "—", "–", "无",
    "未知", "匿名", "待确认", "待补充", "",
})
GENERIC_OWNER_PLACEHOLDER_SUBSTRINGS = ("流程专家", "测试用户", "机器人")
OWNER_AI_TOKEN_RE = re.compile(r"(?<![a-z])ai(?![a-z])", re.IGNORECASE)
OWNER_NAME_MAX_LENGTH = 80


def configured_owner_name_denylist() -> tuple[str, ...]:
    raw = os.environ.get("FLOW_EXPERT_OWNER_NAME_DENYLIST", "").strip()
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
        values = parsed if isinstance(parsed, list) else str(parsed).split(",")
    except (ValueError, TypeError):
        values = raw.replace("\r", "\n").split("\n") if "\n" in raw else raw.split(",")
    return tuple(t for t in (_nfkc(str(v)) for v in values if isinstance(v, str)) if t)


def is_configured_denied_owner_name(name: str) -> bool:
    low = _nfkc(name)
    return any(term in low for term in configured_owner_name_denylist())


def clean_owner_name(value: Any) -> str:
    """Normalise decoration/whitespace without silently repairing a value."""
    if not isinstance(value, str):
        return ""
    text = value.replace("\u200b", "").replace("\ufeff", "").replace("\u3000", " ")
    return re.sub(r"\s+", " ", text).strip()


def is_valid_owner_name(value: Any) -> bool:
    """Single source for both entry and support-file owner validation."""
    name = clean_owner_name(value)
    if not name or len(name) > OWNER_NAME_MAX_LENGTH:
        return False
    # NFKC/case folding applies to the name itself, not only configured terms;
    # otherwise full-width spellings such as ＡＩ助手 bypass generic AI guards.
    low = _nfkc(name)
    if low in GENERIC_OWNER_PLACEHOLDER_NAMES:
        return False
    if any(token in low for token in GENERIC_OWNER_PLACEHOLDER_SUBSTRINGS):
        return False
    if low.startswith("系统管理员"):
        return False
    if OWNER_AI_TOKEN_RE.search(low):
        return False
    if is_configured_denied_owner_name(name):
        return False
    return bool(re.search(r"[A-Za-z\u4e00-\u9fff]", name))
