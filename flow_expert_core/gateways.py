"""Pure deterministic JSON extraction/repair and JSON-Schema helpers.

The Flow Expert core is a pure-tool package: this module performs only
offline JSON formatting/validation on caller-supplied data.  It contains no
model port, model protocol, transport, model selection or credential
handling.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

def validate_json_schema(instance: Any, schema: Mapping[str, Any], path: str = "$") -> list[str]:
    """Validate a JSON value against the small JSON-Schema subset used here.

    Supports object type/required/properties/additionalProperties, array/items,
    string minLength/maxLength/pattern, enum, integer/number/boolean/null and
    oneOf/anyOf.  Returns deterministic human-readable error strings.
    """
    errors: list[str] = []
    if not isinstance(schema, Mapping):
        return [f"{path}: schema 必须为对象"]
    if "oneOf" in schema:
        ok = any(not validate_json_schema(instance, sub, path) for sub in schema["oneOf"] if isinstance(sub, Mapping))
        if not ok:
            errors.append(f"{path}: 不满足 oneOf 任一分支")
        return errors
    if "anyOf" in schema:
        ok = any(not validate_json_schema(instance, sub, path) for sub in schema["anyOf"] if isinstance(sub, Mapping))
        if not ok:
            errors.append(f"{path}: 不满足 anyOf 任一分支")
        return errors

    t = schema.get("type")
    if isinstance(t, list):
        def _matches(tt: str) -> bool:
            return not validate_json_schema(instance, {**schema, "type": tt}, path)

        if not any(_matches(tt) for tt in t):
            errors.append(f"{path}: 类型应为 {'/'.join(map(str, t))}")
            return errors
        return errors
    if t == "object":
        if not isinstance(instance, Mapping):
            return [f"{path}: 类型应为 object"]
        req = schema.get("required") or []
        for key in req:
            if key not in instance:
                errors.append(f"{path}.{key}: 缺少必填字段")
        props = schema.get("properties") or {}
        if schema.get("additionalProperties") is False:
            for key in instance:
                if key not in props:
                    errors.append(f"{path}.{key}: 不允许的额外字段")
        for key, sub in props.items():
            if key in instance and isinstance(sub, Mapping):
                errors.extend(validate_json_schema(instance[key], sub, f"{path}.{key}"))
        return errors
    if t == "array":
        if not isinstance(instance, list):
            return [f"{path}: 类型应为 array"]
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for idx, item in enumerate(instance):
                errors.extend(validate_json_schema(item, item_schema, f"{path}[{idx}]"))
        return errors
    if t == "string":
        if not isinstance(instance, str):
            return [f"{path}: 类型应为 string"]
        if "minLength" in schema and len(instance) < int(schema["minLength"]):
            errors.append(f"{path}: 字符串长度 {len(instance)} 小于 minLength {schema['minLength']}")
        if "maxLength" in schema and len(instance) > int(schema["maxLength"]):
            errors.append(f"{path}: 字符串长度 {len(instance)} 大于 maxLength {schema['maxLength']}")
        pat = schema.get("pattern")
        if pat and not re.search(pat, instance):
            errors.append(f"{path}: 字符串不匹配 pattern {pat!r}")
    elif t == "integer":
        if isinstance(instance, bool) or not isinstance(instance, int):
            return [f"{path}: 类型应为 integer"]
    elif t == "number":
        if isinstance(instance, bool) or not isinstance(instance, (int, float)):
            return [f"{path}: 类型应为 number"]
    elif t == "boolean":
        if not isinstance(instance, bool):
            return [f"{path}: 类型应为 boolean"]
    elif t == "null":
        if instance is not None:
            return [f"{path}: 类型应为 null"]
    # unknown/missing type: fall through to enum checks only
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: 取值 {instance!r} 不在枚举 {list(schema['enum'])} 内")
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: 取值必须等于 {schema['const']!r}")
    return errors


def strip_thinking(content: str) -> str:
    """Remove complete/unclosed ``<think>`` blocks and stray think tags.

    Closed thinking blocks are removed completely.  An unclosed ``<think>`` tag
    only loses the tag itself (the remainder is kept so JSON inside a truncated
    thinking trace can still be recovered by the candidate extractor).
    """
    text = content or ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    text = re.sub(r"</?think>", "", text, flags=re.I)
    return text.replace("\ufeff", "").strip()


_FENCE_RE = re.compile(r"```[ \t]*(?:json|JSON)?[ \t]*\r?\n?(.*?)```", re.S)
_VALID_SIMPLE_ESCAPES = frozenset('"\\/bfnrt')
_HEX4_RE = re.compile(r"^[0-9a-fA-F]{4}$")


def _brace_spans(text: str) -> list[str]:
    """Return brace-balanced ``{...}`` spans (string-aware; nested included)."""
    spans: list[str] = []
    n = len(text)
    for start in range(n):
        if text[start] != "{":
            continue
        depth = 0
        in_str = False
        esc = False
        for idx in range(start, n):
            ch = text[idx]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        spans.append(text[start:idx + 1])
                        break
        else:
            # Unclosed object from this start (truncated output): keep the tail
            # as a candidate; safe repair may close it and schema still decides.
            if start == text.find("{"):
                spans.append(text[start:])
    return spans


def _json_candidates(text: str) -> list[str]:
    """Collect deduplicated JSON object candidates from model content."""
    raw: list[str] = []
    raw.append(text)
    for m in _FENCE_RE.finditer(text):
        inner = m.group(1).strip()
        if inner:
            raw.append(inner)
            # prose may wrap the fence; also collect the brace slices inside
            raw.extend(_brace_spans(inner))
    raw.extend(_brace_spans(text))
    first, last = text.find("{"), text.rfind("}")
    if first != -1 and last > first:
        raw.append(text[first:last + 1])
    seen: set[str] = set()
    out: list[str] = []
    for cand in raw:
        cand = cand.strip()
        if cand and cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def repair_json_text(text: str) -> tuple[str, list[str]]:
    """Format-only, deterministic JSON repair for common text-output defects.

    Never invents fields or values.  Repairs: unescaped ASCII double quotes
    inside string values, invalid backslash
    escapes, raw control characters inside strings, trailing commas before
    ``}``/``]``, and unterminated trailing string/braces caused by truncation.
    Whether the repaired object is acceptable is *always* decided afterwards by
    ``validate_json_schema`` in the caller.
    """
    out: list[str] = []
    repairs: list[str] = []
    stack: list[list[str]] = []  # [kind, state] kind=object|array
    in_str = False
    i = 0
    n = len(text)

    def _last_sig() -> str:
        for ch in reversed(out):
            if ch not in " \t\r\n":
                return ch
        return ""

    def _note(name: str) -> None:
        if name not in repairs:
            repairs.append(name)

    while i < n:
        c = text[i]
        if in_str:
            if c == "\\":
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt and nxt in _VALID_SIMPLE_ESCAPES:
                    out.append(text[i:i + 2])
                    i += 2
                    continue
                if nxt == "u" and i + 6 <= n and _HEX4_RE.match(text[i + 2:i + 6]):
                    out.append(text[i:i + 6])
                    i += 6
                    continue
                # dangling backslash or invalid escape (e.g. \s): escape the
                # backslash itself; the following char is processed normally.
                out.append("\\\\")
                _note("escaped_invalid_backslash")
                i += 1
                continue
            if c == '"':
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                nxt = text[j] if j < n else ""
                is_key = bool(stack and stack[-1][0] == "object" and stack[-1][1] == "key")
                if is_key:
                    closes = nxt == "" or nxt in ":,}"
                else:
                    closes = nxt == "" or nxt in ",}]"
                if closes:
                    out.append('"')
                    in_str = False
                    if is_key and stack:
                        stack[-1][1] = "colon"
                    i += 1
                    continue
                # An unescaped quote inside a string value (e.g. 中"草案"标注):
                # escape it and keep collecting the current string.
                out.append('\\"')
                _note("escaped_inner_quote")
                i += 1
                continue
            if c == "\n":
                out.append("\\n"); _note("escaped_control_char"); i += 1; continue
            if c == "\r":
                out.append("\\r"); _note("escaped_control_char"); i += 1; continue
            if c == "\t":
                out.append("\\t"); _note("escaped_control_char"); i += 1; continue
            if ord(c) < 0x20:
                out.append(f"\\u{ord(c):04x}"); _note("escaped_control_char"); i += 1; continue
            out.append(c)
            i += 1
            continue
        # outside a string
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "{":
            stack.append(["object", "key"])
            out.append(c)
            i += 1
            continue
        if c == "[":
            stack.append(["array", "value"])
            out.append(c)
            i += 1
            continue
        if c == ":":
            if stack:
                stack[-1][1] = "value"
            out.append(c)
            i += 1
            continue
        if c == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                _note("removed_trailing_comma")
                i += 1
                continue
            if stack:
                stack[-1][1] = "key" if stack[-1][0] == "object" else "value"
            out.append(c)
            i += 1
            continue
        if c in "}]":
            if stack and ((c == "}" and stack[-1][0] == "object") or (c == "]" and stack[-1][0] == "array")):
                stack.pop()
            out.append(c)
            i += 1
            continue
        out.append(c)
        i += 1
    if in_str:
        out.append('"')
        _note("closed_unterminated_string")
    while stack:
        top = stack.pop()
        out.append("}" if top[0] == "object" else "]")
        _note("closed_unbalanced_braces")
    return "".join(out), repairs


def extract_json_object_with_repairs(
    content: str,
    schema: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None, list[str]]:
    """Extract a JSON object, applying format-only repair when needed.

    Returns ``(obj, error_message, repairs)``.  When ``schema`` is supplied the
    first candidate that parses *and* validates wins; if none validates, the
    first parsed object is returned so the caller can report a schema error
    (never silently converted into a rating).
    """
    text = strip_thinking(content)
    if not text:
        return None, "模型返回空内容", []
    candidates = _json_candidates(text)
    if not candidates:
        return None, "输出不是合法 JSON 对象", []
    first_parsed: tuple[dict[str, Any], list[str]] | None = None
    last_err = "输出不是合法 JSON 对象"
    raw_error: str | None = None
    for cand in candidates:
        parsed: dict[str, Any] | None = None
        repairs: list[str] = []
        try:
            obj = json.loads(cand)
        except Exception as exc:
            raw_error = raw_error or f"JSON 解析失败：{str(exc)[:160]}"
            repaired, rep = repair_json_text(cand)
            if rep and repaired != cand:
                try:
                    obj = json.loads(repaired)
                    repairs = rep
                except Exception as exc2:
                    last_err = f"JSON 解析失败：{str(exc2)[:160]}"
                    continue
            else:
                last_err = raw_error
                continue
        if not isinstance(obj, dict):
            last_err = "JSON 顶层必须为对象"
            continue
        parsed = obj
        if first_parsed is None:
            first_parsed = (parsed, repairs)
        if schema is None or not validate_json_schema(parsed, schema):
            return parsed, None, repairs
    if first_parsed is not None:
        return first_parsed[0], None, first_parsed[1]
    return None, raw_error or last_err, []


def extract_json_object(content: str, schema: Mapping[str, Any] | None = None) -> tuple[dict[str, Any] | None, str | None]:
    """Parse a JSON object from text content; return (obj, error_message)."""
    obj, err, _repairs = extract_json_object_with_repairs(content, schema)
    return obj, err
