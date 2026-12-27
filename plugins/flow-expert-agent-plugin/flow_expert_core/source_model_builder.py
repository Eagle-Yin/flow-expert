"""Injectable LLM-backed ``model_builder`` factory for source-driven authoring.

FB-0007 phase 8: a pure, in-memory bridge between a verified source snapshot
(as produced by :mod:`flow_expert_core.source_intake`) and a FlowModel draft
consumed by :func:`flow_expert_core.draft_gate.seal_draft`.

The caller injects ``completion_fn(prompt, system, schema) -> str | dict``.
This module never performs network requests, never reads/writes files and
never constructs a client: the injected callable owns all I/O.  ``schema`` is
a JSON-schema-like description of :class:`flow_expert_core.model.FlowModel`
derived from the dataclass itself, so the builder is not bound to any flow
name, template, role or data root.

Contract
--------
* Input: a source snapshot mapping with a non-empty ``sources`` list.  Each
  source item contributes ``source_id`` / ``kind`` / ``title`` and its
  readable ``blocks`` (``pointer`` + ``text``); raw tokens, URLs, hashes and
  unrelated metadata are never placed in the prompt.
* Prompt hygiene: dynamic values are scrubbed before they reach the prompt or
  an error message.  URLs are replaced, credential-like key/value pairs and
  bearer tokens are masked, and values from sensitive snapshot fields (for
  example ``token`` or ``url`` query parameters) are removed.
* Output: a JSON object (plain text, Markdown-fenced text, or an already
  parsed ``dict`` returned by the injected callable).  It must be a ``dict``
  carrying every top-level :class:`FlowModel` field with the expected JSON
  shape, and it must construct successfully through
  ``FlowModel.from_dict``.  Validation never fills defaults back into the
  returned mapping: missing fields or wrong shapes fail loudly instead of
  fabricating or completing content.
* ``assumptions_pending_confirmation`` is preserved verbatim.  When the input
  snapshot itself carries pending assumptions, they are retained ahead of the
  model's entries (exact duplicates are not repeated) so the list is never
  cleared.
* Failures raise :class:`SourceModelBuilderError` with a machine-readable
  ``code``; no partially validated draft is ever returned.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import fields, is_dataclass
from typing import Any, Callable, Iterable, Mapping, get_args, get_origin, get_type_hints

from .model import MODEL_SCHEMA, FlowModel

SOURCE_MODEL_BUILDER_SCHEMA = "flow.expert.source-model-builder/1.0"

# ---------------------------------------------------------------------------
# Explicit machine-readable error codes (never silently degrade)
# ---------------------------------------------------------------------------

MODEL_BUILDER_CONFIG_INVALID = "MODEL_BUILDER_CONFIG_INVALID"
MODEL_BUILDER_COMPLETION_NOT_CALLABLE = "MODEL_BUILDER_COMPLETION_NOT_CALLABLE"
MODEL_BUILDER_SNAPSHOT_INVALID = "MODEL_BUILDER_SNAPSHOT_INVALID"
MODEL_BUILDER_SNAPSHOT_EMPTY = "MODEL_BUILDER_SNAPSHOT_EMPTY"
MODEL_BUILDER_COMPLETION_FAILED = "MODEL_BUILDER_COMPLETION_FAILED"
MODEL_BUILDER_RESPONSE_INVALID = "MODEL_BUILDER_RESPONSE_INVALID"
MODEL_BUILDER_EMPTY_RESPONSE = "MODEL_BUILDER_EMPTY_RESPONSE"
MODEL_BUILDER_INVALID_JSON = "MODEL_BUILDER_INVALID_JSON"
MODEL_BUILDER_NOT_OBJECT = "MODEL_BUILDER_NOT_OBJECT"
MODEL_BUILDER_MISSING_FIELD = "MODEL_BUILDER_MISSING_FIELD"
MODEL_BUILDER_FIELD_TYPE_INVALID = "MODEL_BUILDER_FIELD_TYPE_INVALID"
MODEL_BUILDER_VALIDATION_FAILED = "MODEL_BUILDER_VALIDATION_FAILED"

# A FlowModel dict carries every canonical top-level field of FlowModel.  The
# tuple is derived from the dataclass so it stays process-agnostic.
REQUIRED_MODEL_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(FlowModel))

CompletionFn = Callable[[str, str, dict[str, Any]], Any]


class SourceModelBuilderError(Exception):
    """Typed failure carrying a machine-readable code and optional detail."""

    code = "SOURCE_MODEL_BUILDER_ERROR"

    def __init__(self, message: str, *, code: str | None = None,
                 detail: str | None = None):
        super().__init__(message)
        if code:
            self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "message": str(self),
        }
        if self.detail:
            out["detail"] = self.detail
        return out


# ---------------------------------------------------------------------------
# FlowModel schema derived from the canonical dataclasses
# ---------------------------------------------------------------------------


def _schema_for_type(tp: Any) -> dict[str, Any]:
    origin = get_origin(tp)
    if origin in (list, tuple, set, frozenset):
        args = get_args(tp)
        return {"type": "array", "items": _schema_for_type(args[0]) if args else {}}
    if origin is dict or tp is dict:
        return {"type": "object"}
    if tp is str:
        return {"type": "string"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if isinstance(tp, type) and is_dataclass(tp):
        return _schema_for_dataclass(tp)
    return {}


def _schema_for_dataclass(cls: type, *, require_all: bool = False) -> dict[str, Any]:
    hints = get_type_hints(cls)
    properties: dict[str, Any] = {}
    for field_info in fields(cls):
        properties[field_info.name] = _schema_for_type(hints.get(field_info.name, Any))
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if require_all:
        schema["title"] = cls.__name__
        schema["required"] = [field_info.name for field_info in fields(cls)]
        schema["additionalProperties"] = True
    return schema


def build_flow_model_schema() -> dict[str, Any]:
    """Return a JSON-schema-like description derived from ``FlowModel``."""
    return _schema_for_dataclass(FlowModel, require_all=True)


def _expected_kind(tp: Any) -> str:
    origin = get_origin(tp)
    if origin in (list, tuple, set, frozenset):
        return "list"
    if origin is dict or tp is dict:
        return "dict"
    if tp is str:
        return "str"
    if isinstance(tp, type) and is_dataclass(tp):
        return "dict"
    return "any"


def _expected_field_kinds() -> dict[str, str]:
    hints = get_type_hints(FlowModel)
    return {f.name: _expected_kind(hints.get(f.name, Any)) for f in fields(FlowModel)}


_EXPECTED_FIELD_KINDS: dict[str, str] = _expected_field_kinds()
_PENDING_FIELD = "assumptions_pending_confirmation"


# ---------------------------------------------------------------------------
# Prompt redaction helpers
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s'\"<>（）【】，。；、]+")
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._\-]{8,})")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)(\b[A-Za-z0-9_\-]*(?:token|secret|password|passwd|api[_-]?key|apikey|"
    r"credential|private[_-]?key)[A-Za-z0-9_\-]*\s*[:=]\s*[\"']?)"
    r"([^\s&\"'<>，。；;]+)"
)
_SENSITIVE_KEYS = frozenset({
    "token", "raw_token", "access_token", "refresh_token", "tenant_access_token",
    "user_access_token", "app_secret", "app_id", "client_secret", "api_key",
    "apikey", "password", "passwd", "secret", "authorization", "private_key",
    "credential", "credentials",
})


def _looks_sensitive_key(key: Any) -> bool:
    if not isinstance(key, str) or not key:
        return False
    low = key.strip().lower()
    if low.endswith(("_masked", "_sha256", "_hash", "_digest", "_id")) or low.startswith("masked_"):
        return False
    if low in _SENSITIVE_KEYS:
        return True
    if low in ("url", "uri", "link", "token_masked", "source_id", "kind", "title",
               "pointer", "block_id", "text", "blocks", "sources", "meta", "extras"):
        return False
    return any(marker in low for marker in (
        "token", "secret", "password", "passwd", "api_key", "apikey", "private_key"))


def _normalize_secrets(values: Iterable[Any] | None) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes)):
        values = (values,)
    out: list[str] = []
    try:
        for value in values:
            if isinstance(value, bytes):
                value = value.decode("utf-8", "replace")
            if isinstance(value, str) and value.strip():
                out.append(value)
                if value.strip() != value:
                    out.append(value.strip())
    except TypeError:
        return ()
    return tuple(dict.fromkeys(out))


def _add_secret(secrets: set[str], value: Any) -> None:
    if not isinstance(value, str):
        return
    stripped = value.strip()
    if len(stripped) >= 2:
        secrets.add(stripped)
    if value != stripped and len(value) >= 2:
        secrets.add(value)


def _add_url_secrets(secrets: set[str], value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        return
    _add_secret(secrets, value)
    text = value.strip()
    for sep in ("?", "#"):
        if sep not in text:
            continue
        tail = text.split(sep, 1)[1]
        for part in tail.split("&"):
            if "=" in part:
                _, inner = part.split("=", 1)
                if len(inner.strip()) >= 4:
                    _add_secret(secrets, inner)
            elif len(part.strip()) >= 4:
                _add_secret(secrets, part)
    body = text.split("://", 1)[1] if "://" in text else text
    for sep in ("?", "#"):
        body = body.split(sep, 1)[0]
    for segment in body.split("/")[1:]:
        if len(segment.strip()) >= 6:
            _add_secret(secrets, segment)


def _collect_secrets(node: Any, secrets: set[str], *, depth: int = 0,
                     seen: set[int] | None = None) -> None:
    """Collect credential values, URLs and URL parts from a snapshot (read-only)."""
    if seen is None:
        seen = set()
    if depth > 8 or node is None:
        return
    if isinstance(node, str):
        for match in _URL_RE.finditer(node):
            _add_url_secrets(secrets, match.group(0))
        return
    if isinstance(node, (int, float, bool, bytes)):
        return
    oid = id(node)
    if oid in seen:
        return
    seen.add(oid)
    if isinstance(node, Mapping):
        for key, value in node.items():
            if _looks_sensitive_key(key) and isinstance(value, str):
                _add_secret(secrets, value)
            if isinstance(key, str) and key.strip().lower() in ("url", "uri", "link"):
                _add_url_secrets(secrets, value)
            _collect_secrets(value, secrets, depth=depth + 1, seen=seen)
    elif isinstance(node, (list, tuple)):
        for item in node:
            _collect_secrets(item, secrets, depth=depth + 1, seen=seen)


def _scrub_text(value: Any, secrets: Iterable[str]) -> str:
    out = "" if value is None else str(value)
    out = _URL_RE.sub("[redacted-url]", out)
    ordered = sorted(
        {s for s in secrets if isinstance(s, str) and len(s) >= 2},
        key=lambda s: (-len(s), s),
    )
    for secret in ordered:
        if secret in out:
            out = out.replace(secret, "[redacted]")
    out = _BEARER_RE.sub(lambda m: m.group(1) + " [redacted]", out)
    out = _SENSITIVE_KV_RE.sub(lambda m: m.group(1) + "[redacted]", out)
    return out


# ---------------------------------------------------------------------------
# Snapshot extraction (read-only, defensive copies)
# ---------------------------------------------------------------------------


def _extract_snapshot(snapshot: Any) -> tuple[list[dict[str, Any]], list[Any], int]:
    """Extract safe prompt material from a source snapshot without mutating it."""
    if not isinstance(snapshot, Mapping):
        raise SourceModelBuilderError(
            "来源快照必须是对象，无法生成 FlowModel 请求",
            code=MODEL_BUILDER_SNAPSHOT_INVALID,
            detail=f"got {type(snapshot).__name__}")
    raw_sources = snapshot.get("sources")
    if not isinstance(raw_sources, (list, tuple)):
        raise SourceModelBuilderError(
            "来源快照缺少 sources 列表，无法生成 FlowModel 请求",
            code=MODEL_BUILDER_SNAPSHOT_INVALID)
    if not raw_sources:
        raise SourceModelBuilderError(
            "来源快照为空：至少需要一个可读来源块",
            code=MODEL_BUILDER_SNAPSHOT_EMPTY)

    sources_out: list[dict[str, Any]] = []
    block_total = 0
    for idx, item in enumerate(raw_sources, start=1):
        if not isinstance(item, Mapping):
            raise SourceModelBuilderError(
                f"第 {idx} 个来源项不是对象，无法生成 FlowModel 请求",
                code=MODEL_BUILDER_SNAPSHOT_INVALID,
                detail=f"index={idx} got={type(item).__name__}")
        raw_sid = item.get("source_id")
        source_id = str(raw_sid).strip() if raw_sid not in (None, "") else f"source-{idx}"
        kind = str(item.get("kind") or "").strip()
        raw_title = item.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        blocks_out: list[dict[str, str]] = []
        raw_blocks = item.get("blocks")
        if raw_blocks is not None:
            if not isinstance(raw_blocks, (list, tuple)):
                raise SourceModelBuilderError(
                    f"来源 {source_id} 的 blocks 必须是列表",
                    code=MODEL_BUILDER_SNAPSHOT_INVALID)
            for block_idx, block in enumerate(raw_blocks, start=1):
                if not isinstance(block, Mapping):
                    raise SourceModelBuilderError(
                        f"来源 {source_id} 第 {block_idx} 个内容块不是对象",
                        code=MODEL_BUILDER_SNAPSHOT_INVALID)
                text = block.get("text")
                if text is None:
                    continue
                if not isinstance(text, str):
                    raise SourceModelBuilderError(
                        f"来源 {source_id} 第 {block_idx} 个内容块 text 不是字符串",
                        code=MODEL_BUILDER_SNAPSHOT_INVALID)
                if not text.strip():
                    continue
                raw_pointer = block.get("pointer") or block.get("block_id") or f"block:{block_idx}"
                pointer = str(raw_pointer).strip() or f"block:{block_idx}"
                blocks_out.append({"pointer": pointer, "text": text})
        elif isinstance(item.get("text"), str) and item["text"].strip():
            blocks_out.append({"pointer": "text", "text": item["text"]})
        if blocks_out:
            sources_out.append({
                "source_id": source_id,
                "kind": kind,
                "title": title,
                "blocks": blocks_out,
            })
            block_total += len(blocks_out)

    if not sources_out:
        raise SourceModelBuilderError(
            "来源快照没有可读文本块，拒绝生成空 FlowModel 请求",
            code=MODEL_BUILDER_SNAPSHOT_EMPTY)

    raw_pending = snapshot.get(_PENDING_FIELD)
    if raw_pending is None:
        pending_out: list[Any] = []
    elif isinstance(raw_pending, (list, tuple)):
        pending_out = [copy.deepcopy(item) for item in raw_pending]
    else:
        raise SourceModelBuilderError(
            f"来源快照的 {_PENDING_FIELD} 必须是列表",
            code=MODEL_BUILDER_SNAPSHOT_INVALID,
            detail=f"got {type(raw_pending).__name__}")
    return sources_out, pending_out, block_total


def _default_system_prompt() -> str:
    required = "、".join(REQUIRED_MODEL_FIELDS)
    return (
        "你是流程建模助手。只依据用户提供的来源快照内容抽取并生成一个 FlowModel JSON 对象。\n"
        "硬性要求：\n"
        "1. 只输出一个 JSON 对象，不要输出解释文字或 Markdown 代码围栏。\n"
        f"2. 输出必须包含全部顶层必填字段：{required}。\n"
        "2.1 输出最外层是完整FlowModel，不是单独的process对象；第一层键必须是上述顶层字段，"
        "严禁只输出 code/name/l4_code/l4_name/definition 等process内部字段。\n"
        "3. 不得编造来源中不存在的内容、角色、活动、指标或数值；来源未提供的内容留空，"
        "无法确认的推断、假设或缺失信息必须逐条写入 assumptions_pending_confirmation（字符串列表），"
        "保持待确认状态，不得声明已定稿或已确认。\n"
        "4. 必须保留调用方提供的全部待确认假设，不得清空 assumptions_pending_confirmation。\n"
        f"5. schema_version 使用 {MODEL_SCHEMA}；各字段结构以传入的 JSON Schema 为准。"
        "6. 每个活动的 description 必须明确包含四个标识段：触发、动作、判定条件、完成标准，"
        "分别依据来源写清何时触发、谁做什么、判定/分支条件、何种结果算完成；来源缺失处须写入待确认假设，不得杜撰。\n"
        "7. 每个活动必须有非空且不重复、互不重叠的 inputs 与 outputs；代码/名称/对象引用必须唯一且指向已存在对象。"
        "活动与场景的相互引用、支撑表/任务对活动、角色、场景的引用必须完整一致；"
        "空的引用或可选字段留空，不得用占位词填充。具体业务名称、角色、编号及规则均从来源抽取，不使用预设模板。"
        "\n8. 不得只输出流程名称、定义或角色骨架。只要来源提供了流程步骤、场景、业务规则、KCP/PPI/指标、L6任务或流程节点，就必须完整抽取到对应字段；"
        "待确认假设只用于记录来源确实缺失或冲突的细节，不能用来代替可识别的活动、场景与规则。"
        "\n9. roles、activities、scenes、kcps、ppis、metrics、l6_tasks、business_rules 中每个对象的 code 与 name 都必须显式填写、非空且在同类中唯一；"
        "其中 activities 的 code（活动编号）必须统一使用 01–99 的两位数字（如 01、02，不使用 A01/T-A01/001 前缀写法），并与流程图/文档/支撑表/场景清单完全一致；"
        "其他对象来源未给系统编号时，按对象类型生成稳定且无冲突的结构标识（如 R01/K01/P01/T01），并在待确认假设中注明编号为草案建议；"
        "所有 *_ref / 关联数组字段必须填写目标对象实际存在的 id 字段（不是名称、不是猜测编号），活动与场景双向引用及支撑表引用保持一致。"
        "\n10. scene_columns 中每个活动列必须设 activity_ref 为对应活动的 id，title 精确为『<活动code> <活动name>』（一个半角空格分隔，不加编号符号或其他文字）。"
        "每个活动至少生成一条 l6_tasks，其 l5_ref 必须匹配该活动的 id，l5_name 必须等于该活动 name，responsible_role_ref 与 notify_role_refs 必须是既有角色的 id，scenario_refs 必须是既有场景的 id；"
        "无法从来源确定的 L6 可选内容留空，不得填写占位词或为了凑数编造任务。"
        "\n11. KCP、PPI、metrics 必须成组关联：每个 KCP 的 ppi_refs 至少关联一个实际 PPI；每个 PPI 的 kcp_refs 必须关联实际 KCP 并保持双向一致；"
        "每个 metrics 指标必须是其来源 PPI 的同源投影，name、definition、formula、purpose、data_source 等适用字段必须与来源 PPI 一致，formula 和 data_source 非空（来源确缺时记待确认，不得编造）。"
        "\n12. 同一角色不得连续负责2个及以上独立活动（相邻独立活动的 responsibility 角色不得相同）；多角色协同负责同一活动（role_refs 多个角色、流程图画虚线框）不受此限。不得以“待确认例外”把同角色连续独立活动写入草案；若来源事实确需同角色连续，必须在模型中引入多角色协同活动或按来源拆分/调整。"
        "l6_tasks 的 l5_name 必须与该活动 name 完全一致，不得简写或改写。"
    )


# ---------------------------------------------------------------------------
# Response parsing and validation
# ---------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```[ \t]*([A-Za-z0-9_+\-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)


def _parse_response_text(text: str) -> Any:
    """Parse plain or fenced JSON strictly (no repair, no content fabrication)."""
    stripped = text.strip().lstrip("\ufeff").strip()
    if not stripped:
        raise SourceModelBuilderError(
            "LLM 返回空响应，未生成 FlowModel 草案",
            code=MODEL_BUILDER_EMPTY_RESPONSE)
    fences = list(_FENCE_RE.finditer(stripped))
    candidates: list[str] = []
    for match in fences:
        info = (match.group(1) or "").strip().lower()
        if info in ("", "json"):
            candidates.append(match.group(2).strip())
    if not candidates:
        if "```" in stripped:
            raise SourceModelBuilderError(
                "LLM 响应的代码围栏不是受支持的 JSON 围栏格式",
                code=MODEL_BUILDER_INVALID_JSON)
        candidates.append(stripped)
    last_error: Exception | None = None
    for candidate in candidates:
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except Exception as exc:  # noqa: BLE001 - mapped to typed failure
            last_error = exc
    # Some models prepend a short explanation
    # before the JSON object. Accept only a complete, decoder-valid object
    # (still subject to the full FlowModel schema/QualityGuard below); never
    # repair truncated JSON or fabricate missing fields.
    decoder = json.JSONDecoder()
    first_obj: dict[str, Any] | None = None
    for idx, ch in enumerate(stripped):
        if ch != "{":
            continue
        try:
            obj, _end = decoder.raw_decode(stripped, idx)
            if isinstance(obj, dict):
                if first_obj is None:
                    first_obj = obj
                # Explanations may quote a process fragment before the final
                # complete FlowModel. Prefer the object with every required
                # top-level field; never synthesize missing fields.
                if all(k in obj for k in REQUIRED_MODEL_FIELDS):
                    return obj
        except Exception:  # noqa: BLE001 - try later brace-starts, fail closed
            continue
    if first_obj is not None:
        return first_obj
    detail = ""
    if isinstance(last_error, json.JSONDecodeError):
        detail = f"JSONDecodeError line={last_error.lineno} column={last_error.colno}"
    elif last_error is not None:
        detail = type(last_error).__name__
    raise SourceModelBuilderError(
        "LLM 响应不是合法 JSON，未生成 FlowModel 草案",
        code=MODEL_BUILDER_INVALID_JSON,
        detail=detail or None)


def _validate_candidate(candidate: Any) -> dict[str, Any]:
    if not isinstance(candidate, dict):
        raise SourceModelBuilderError(
            "LLM 返回的 FlowModel 必须是 JSON 对象（dict）",
            code=MODEL_BUILDER_NOT_OBJECT,
            detail=f"got {type(candidate).__name__}")
    missing = [name for name in REQUIRED_MODEL_FIELDS if name not in candidate]
    if missing:
        got_keys = ",".join(str(k)[:60] for k in list(candidate)[:20]) or "<empty>"
        raise SourceModelBuilderError(
            "LLM 返回的 FlowModel 缺少必填顶层字段: " + ", ".join(missing),
            code=MODEL_BUILDER_MISSING_FIELD,
            detail="fields=" + ",".join(missing) + "; got_keys=" + got_keys)

    type_errors: list[str] = []
    for name in REQUIRED_MODEL_FIELDS:
        value = candidate[name]
        expected = _EXPECTED_FIELD_KINDS.get(name, "any")
        if expected == "str":
            if not isinstance(value, str):
                type_errors.append(f"{name}: expected str got {type(value).__name__}")
        elif expected == "dict":
            if not isinstance(value, dict):
                type_errors.append(f"{name}: expected dict got {type(value).__name__}")
        elif expected == "list":
            if not isinstance(value, list):
                type_errors.append(f"{name}: expected list got {type(value).__name__}")
                continue
            if name != _PENDING_FIELD:
                for item_idx, item in enumerate(value):
                    if not isinstance(item, dict):
                        type_errors.append(
                            f"{name}[{item_idx}]: expected dict got {type(item).__name__}")
                        if len(type_errors) >= 8:
                            break
                if len(type_errors) >= 8:
                    break
    if type_errors:
        raise SourceModelBuilderError(
            "LLM 返回的 FlowModel 字段类型不符合模型结构",
            code=MODEL_BUILDER_FIELD_TYPE_INVALID,
            detail="; ".join(type_errors[:8]))

    try:
        validated = FlowModel.from_dict(copy.deepcopy(candidate))
    except Exception as exc:  # noqa: BLE001 - mapped to typed failure
        raise SourceModelBuilderError(
            "FlowModel.from_dict 校验失败，未生成可用草案",
            code=MODEL_BUILDER_VALIDATION_FAILED,
            detail=type(exc).__name__) from exc
    if not isinstance(validated, FlowModel):
        raise SourceModelBuilderError(
            "FlowModel.from_dict 未返回 FlowModel 实例",
            code=MODEL_BUILDER_VALIDATION_FAILED)
    try:
        json.dumps(candidate, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001
        raise SourceModelBuilderError(
            "FlowModel 草案无法序列化为 JSON",
            code=MODEL_BUILDER_VALIDATION_FAILED,
            detail=type(exc).__name__) from exc
    return validated


def _merge_pending_assumptions(model_pending: list[Any],
                                input_pending: list[Any]) -> list[Any]:
    """Keep input pending assumptions ahead of model entries; never clear."""
    merged: list[Any] = [copy.deepcopy(item) for item in input_pending]
    for item in model_pending:
        if item not in merged:
            merged.append(copy.deepcopy(item))
    return merged


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


class SourceModelBuilder:
    """Callable ``model_builder(snapshot) -> dict`` with an injected LLM hook."""

    def __init__(self, completion_fn: CompletionFn, *, system_prompt: str | None = None,
                 schema: Mapping[str, Any] | None = None,
                 extra_secrets: Iterable[str] = (), max_attempts: int = 1) -> None:
        if not callable(completion_fn):
            raise SourceModelBuilderError(
                "completion_fn 必须可调用：接收 (prompt, system, schema) 并返回文本或 JSON 对象",
                code=MODEL_BUILDER_COMPLETION_NOT_CALLABLE)
        if system_prompt is not None and not isinstance(system_prompt, str):
            raise SourceModelBuilderError(
                "system_prompt 必须是字符串或 None",
                code=MODEL_BUILDER_CONFIG_INVALID)
        if schema is not None and not isinstance(schema, Mapping):
            raise SourceModelBuilderError(
                "schema 必须是对象映射或 None",
                code=MODEL_BUILDER_CONFIG_INVALID)
        self._completion_fn = completion_fn
        self._system_prompt = system_prompt if system_prompt is not None else _default_system_prompt()
        self._schema: dict[str, Any] = copy.deepcopy(dict(schema)) if schema is not None else build_flow_model_schema()
        self._extra_secrets = _normalize_secrets(extra_secrets)
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or not (1 <= max_attempts <= 3):
            raise SourceModelBuilderError(
                "max_attempts 必须是 1..3 的整数", code=MODEL_BUILDER_CONFIG_INVALID)
        self._max_attempts = max_attempts

    @property
    def schema(self) -> dict[str, Any]:
        return copy.deepcopy(self._schema)

    def _collect_all_secrets(self, snapshot: Mapping[str, Any]) -> set[str]:
        secrets: set[str] = set(self._extra_secrets)
        _collect_secrets(snapshot, secrets)
        return secrets

    def build_request(self, snapshot: Mapping[str, Any], feedback: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Build the redacted ``prompt`` / ``system`` / ``schema`` request."""
        sources, input_pending, block_total = _extract_snapshot(snapshot)
        secrets = self._collect_all_secrets(snapshot)
        lines: list[str] = [
            f"请根据以下 {len(sources)} 个来源快照生成 FlowModel JSON 草案；只输出一个 JSON 对象。",
            "必须包含全部顶层必填字段：" + "、".join(REQUIRED_MODEL_FIELDS) + "。",
            "再次强调：最外层必须是完整FlowModel JSON对象，不要只返回process字段对象。",
            "不得补造来源中不存在的内容；无法确认的推断或假设逐条写入 "
            f"{_PENDING_FIELD} 并保持待确认。",
        ]
        if input_pending:
            lines.append("调用方提供的待确认假设（必须原样保留，不得清空）：")
            pending_json = json.dumps(input_pending, ensure_ascii=False, sort_keys=True)
            lines.append(_scrub_text(pending_json, secrets))
        if feedback:
            safe_feedback = {
                k: feedback.get(k) for k in
                ("attempt", "max_attempts", "previous_ok", "code", "error_codes", "rule_ids", "violation_count", "messages")
                if feedback.get(k) not in (None, [], {})
            }
            if isinstance(feedback.get("violations"), list):
                safe_feedback["violations"] = feedback["violations"][:15]
            lines.append("")
            lines.append("上一轮输出未通过校验。请依据以下脱敏反馈修正并重新输出完整JSON对象；"
                         "仍须从来源取证，不杜撰、不清空待确认假设、不省略任何顶层必填字段：")
            lines.append(_scrub_text(json.dumps(safe_feedback, ensure_ascii=False)[:6000], secrets))
        for idx, source in enumerate(sources, start=1):
            lines.append("")
            lines.append(f"=== 来源 {idx} ===")
            lines.append("source_id: " + _scrub_text(source["source_id"], secrets))
            lines.append("kind: " + _scrub_text(source["kind"], secrets))
            lines.append("title: " + _scrub_text(source["title"], secrets))
            for block in source["blocks"]:
                lines.append(
                    "[" + _scrub_text(block["pointer"], secrets) + "] "
                    + _scrub_text(block["text"], secrets))
        return {
            "prompt": "\n".join(lines),
            "system": self._system_prompt,
            "schema": copy.deepcopy(self._schema),
            "source_count": len(sources),
            "block_count": block_total,
        }

    def __call__(self, snapshot: Mapping[str, Any], feedback: Mapping[str, Any] | None = None) -> dict[str, Any]:
        secrets = self._collect_all_secrets(snapshot)
        _sources, input_pending, _blocks = _extract_snapshot(snapshot)
        last_error: SourceModelBuilderError | None = None
        external_feedback = dict(feedback) if isinstance(feedback, Mapping) else None
        for attempt in range(1, self._max_attempts + 1):
            try:
                return self._attempt_once(snapshot, secrets, input_pending, external_feedback)
            except SourceModelBuilderError as exc:
                last_error = exc
                if attempt >= self._max_attempts:
                    raise
                external_feedback = {"attempt": attempt + 1, "max_attempts": self._max_attempts,
                                     "code": getattr(exc, "code", ""), "messages": [str(exc)[:240]]}
        if last_error is not None:
            raise last_error
        raise SourceModelBuilderError("LLM 草案未生成", code="MODEL_BUILDER_FAILED")

    def _attempt_once(self, snapshot: Mapping[str, Any], secrets: set[str],
                      input_pending: list[Any], feedback: Mapping[str, Any] | None) -> dict[str, Any]:
        request = self.build_request(snapshot, feedback)
        try:
            response = self._completion_fn(
                request["prompt"], request["system"], copy.deepcopy(request["schema"]))
        except Exception as exc:  # noqa: BLE001 - mapped to typed, redacted failure
            detail = _scrub_text(f"{type(exc).__name__}: {str(exc)[:200]}", secrets)
            raise SourceModelBuilderError(
                "LLM 补全调用失败，未生成 FlowModel 草案",
                code=MODEL_BUILDER_COMPLETION_FAILED,
                detail=detail) from None

        if isinstance(response, dict):
            try:
                candidate: Any = copy.deepcopy(response)
            except Exception as exc:  # noqa: BLE001
                raise SourceModelBuilderError(
                    "LLM 返回的 JSON 对象无法复制，未生成 FlowModel 草案",
                    code=MODEL_BUILDER_RESPONSE_INVALID,
                    detail=type(exc).__name__) from exc
        elif isinstance(response, str):
            try:
                candidate = _parse_response_text(response)
            except SourceModelBuilderError as exc:
                if exc.detail:
                    exc.detail = _scrub_text(exc.detail, secrets)
                raise
        else:
            raise SourceModelBuilderError(
                "completion_fn 必须返回文本或 JSON 对象，未生成 FlowModel 草案",
                code=MODEL_BUILDER_RESPONSE_INVALID,
                detail=f"got {type(response).__name__}")

        _validate_candidate(candidate)
        missing_core = [name for name in ("activities", "scenes") if not candidate.get(name)]
        if missing_core:
            raise SourceModelBuilderError(
                "LLM 草案缺少最低限度的业务对象，不能作为流程草案",
                code="MODEL_BUILDER_INCOMPLETE_DRAFT",
                detail="empty=" + ",".join(missing_core))
        result = copy.deepcopy(candidate)
        model_pending = list(result.get(_PENDING_FIELD) or [])
        result[_PENDING_FIELD] = _merge_pending_assumptions(model_pending, input_pending)
        return result


def build_model_builder(completion_fn: CompletionFn, *, system_prompt: str | None = None,
                        schema: Mapping[str, Any] | None = None,
                        extra_secrets: Iterable[str] = (), max_attempts: int = 1) -> SourceModelBuilder:
    """Create a generic injectable ``model_builder(snapshot) -> FlowModel dict``."""
    return SourceModelBuilder(
        completion_fn,
        system_prompt=system_prompt,
        schema=schema,
        extra_secrets=extra_secrets,
        max_attempts=max_attempts,
    )


# Convenience alias with the module's full name; same factory implementation.
build_source_model_builder = build_model_builder


__all__ = [
    "SOURCE_MODEL_BUILDER_SCHEMA",
    "REQUIRED_MODEL_FIELDS",
    "MODEL_BUILDER_CONFIG_INVALID",
    "MODEL_BUILDER_COMPLETION_NOT_CALLABLE",
    "MODEL_BUILDER_SNAPSHOT_INVALID",
    "MODEL_BUILDER_SNAPSHOT_EMPTY",
    "MODEL_BUILDER_COMPLETION_FAILED",
    "MODEL_BUILDER_RESPONSE_INVALID",
    "MODEL_BUILDER_EMPTY_RESPONSE",
    "MODEL_BUILDER_INVALID_JSON",
    "MODEL_BUILDER_NOT_OBJECT",
    "MODEL_BUILDER_MISSING_FIELD",
    "MODEL_BUILDER_FIELD_TYPE_INVALID",
    "MODEL_BUILDER_VALIDATION_FAILED",
    "CompletionFn",
    "SourceModelBuilderError",
    "SourceModelBuilder",
    "build_flow_model_schema",
    "build_model_builder",
    "build_source_model_builder",
]
