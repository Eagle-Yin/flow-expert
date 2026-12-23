"""G0 of ADR-0003: deterministic, traceable source evidence index.

No model calls and no business content synthesis happen in ``build_evidence_index``.
Later staged extractors accept a strictly caller-injected completion callable
(offline tests/embedding only; the pure-tool product plugin/CLI never builds or
wires one) and must cite these evidence ids/pointers; assembly and QualityGuard
remain the sole acceptance path for the final FlowModel.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

SCHEMA = "flow.expert.source-evidence-index/1.0"


class EvidenceIndexError(ValueError):
    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def build_evidence_index(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build a stable evidence index from a verified source snapshot bundle."""
    if not isinstance(snapshot, Mapping):
        raise EvidenceIndexError("来源快照必须是对象", code="EVIDENCE_SNAPSHOT_INVALID")
    sources = snapshot.get("sources")
    if not isinstance(sources, (list, tuple)):
        raise EvidenceIndexError("来源快照缺少sources列表", code="EVIDENCE_SNAPSHOT_INVALID")
    indexed_sources: list[dict[str, Any]] = []
    seen_source_ids: set[str] = set()
    seen_evidence_ids: set[str] = set()
    total_chars = 0
    for src in sources:
        if not isinstance(src, Mapping):
            raise EvidenceIndexError("来源条目必须是对象", code="EVIDENCE_SOURCE_INVALID")
        sid = _text(src.get("source_id"))
        if not sid:
            raise EvidenceIndexError("来源缺少source_id", code="EVIDENCE_SOURCE_INVALID")
        if sid in seen_source_ids:
            raise EvidenceIndexError(f"重复source_id: {sid}", code="EVIDENCE_SOURCE_DUPLICATE")
        seen_source_ids.add(sid)
        blocks = src.get("blocks")
        if not isinstance(blocks, (list, tuple)):
            raise EvidenceIndexError(f"来源 {sid} 缺少blocks", code="EVIDENCE_SOURCE_INVALID")
        items: list[dict[str, Any]] = []
        for block in blocks:
            if not isinstance(block, Mapping):
                raise EvidenceIndexError(f"来源 {sid} 的block必须是对象", code="EVIDENCE_BLOCK_INVALID")
            pointer = _text(block.get("pointer"))
            text = block.get("text")
            if not pointer or not isinstance(text, str) or not text.strip():
                raise EvidenceIndexError(f"来源 {sid} 的block缺pointer或空文本", code="EVIDENCE_BLOCK_INVALID")
            evidence_id = f"{sid}#{pointer}"
            if evidence_id in seen_evidence_ids:
                raise EvidenceIndexError(f"重复证据定位: {evidence_id}", code="EVIDENCE_DUPLICATE")
            seen_evidence_ids.add(evidence_id)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            items.append({
                "evidence_id": evidence_id,
                "source_id": sid,
                "pointer": pointer,
                "text": text,
                "chars": len(text),
                "sha256": digest,
            })
            total_chars += len(text)
        indexed_sources.append({
            "source_id": sid,
            "kind": _text(src.get("kind")),
            "title": _text(src.get("title")),
            "block_count": len(items),
            "blocks": items,
        })
    if not indexed_sources or not seen_evidence_ids:
        raise EvidenceIndexError("来源快照没有可引用的文本证据", code="EVIDENCE_EMPTY")
    core = {
        "schema": SCHEMA,
        "sources": indexed_sources,
        "source_count": len(indexed_sources),
        "block_count": len(seen_evidence_ids),
        "total_chars": total_chars,
    }
    canonical = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {**copy.deepcopy(core), "index_sha256": hashlib.sha256(canonical).hexdigest()}


G1_SCHEMA = "flow.expert.staged-skeleton/1.0"

_G1_REQUIRED_PROCESS = ("name", "definition", "scope")


class StagedGenerationError(ValueError):
    def __init__(self, message: str, *, code: str, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.detail = detail


def _g1_json_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "process": {
                "type": "object",
                "properties": {k: {"type": "string"} for k in
                               ("code", "name", "l4_code", "l4_name", "definition", "scope", "status")},
                "required": list(_G1_REQUIRED_PROCESS),
            },
            "assumptions_pending_confirmation": {"type": "array", "items": {"type": "string"}},
            "evidence_refs": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}}},
        },
        "required": ["process", "assumptions_pending_confirmation", "evidence_refs"],
    }


def build_g1_request(index: Mapping[str, Any]) -> dict[str, Any]:
    """Build tiny skeleton request; evidence ids are the only allowed citations."""
    if not isinstance(index, Mapping) or not isinstance(index.get("sources"), list):
        raise StagedGenerationError("G1需要G0证据索引", code="G1_EVIDENCE_INDEX_INVALID")
    lines: list[str] = []
    count = 0
    for src in index["sources"]:
        for block in src.get("blocks") or []:
            eid = str(block.get("evidence_id") or "")
            if not eid:
                continue
            lines.append(f"[{eid}] {block.get('text','')}")
            count += 1
    if not count:
        raise StagedGenerationError("G1没有可引用证据", code="G1_EVIDENCE_EMPTY")
    system = (
        "你是流程骨架抽取器。只输出一个小JSON对象，字段必须为 process、"
        "assumptions_pending_confirmation、evidence_refs。process只含code/name/l4_code/"
        "l4_name/definition/scope/status字符串；definition必须依据来源写成专业流程定义，"
        "scope说明适用边界；不得编造来源没有的信息，来源缺失写入assumptions_pending_confirmation。"
        "evidence_refs是 字段名 -> [证据id] 映射，只能引用输入中方括号内的真实证据id；"
        "至少为process.definition与process.scope提供证据。不要输出roles/activities等其它阶段内容。"
    )
    return {"system": system, "prompt": "证据清单（只可引用这些id）：\n" + "\n".join(lines),
            "schema": _g1_json_schema(), "index_sha256": index.get("index_sha256")}


def _parse_json_object(text: str) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise StagedGenerationError("G1模型返回为空", code="G1_EMPTY_RESPONSE")
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(text, i)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    raise StagedGenerationError("G1模型返回不是合法JSON对象", code="G1_INVALID_JSON")


def _convert_model_exception(exc: Exception) -> StagedGenerationError:
    if isinstance(exc, StagedGenerationError):
        return exc
    code = str(getattr(exc, "code", "") or "")
    if code.startswith("SOURCE_COMPLETION_"):
        return StagedGenerationError(f"模型调用失败({code}): {str(exc)[:160]}", code=code,
                                     detail=str(getattr(exc, "detail", "") or "")[:300] or None)
    raise exc


def run_staged_batch(call: Any, *, max_attempts: int = 2,
                     on_attempt: Any = None) -> tuple[Any, list[dict[str, Any]]]:
    """Finite retry for one staged batch. Each attempt is fully re-validated."""
    if not callable(call):
        raise StagedGenerationError("批次调用必须可执行", code="STAGED_BATCH_NOT_CALLABLE")
    if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1 or max_attempts > 3:
        raise StagedGenerationError("max_attempts须1..3", code="STAGED_BATCH_ATTEMPTS_INVALID")
    history: list[dict[str, Any]] = []
    for attempt in range(1, max_attempts + 1):
        try:
            result = call()
            history.append({"attempt": attempt, "ok": True, "code": None})
            if callable(on_attempt):
                try: on_attempt(dict(history[-1]))
                except Exception: pass
            return result, history
        except Exception as raw:
            exc = _convert_model_exception(raw)
            history.append({"attempt": attempt, "ok": False, "code": exc.code, "message": str(exc)[:200]})
            if callable(on_attempt):
                try: on_attempt(dict(history[-1]))
                except Exception: pass
            last = exc
    raise StagedGenerationError(f"批次连续{max_attempts}次失败: {last.code}", code=last.code,
                                detail={"attempts": history})


def parse_g1_response(text: str, index: Mapping[str, Any]) -> dict[str, Any]:
    """Validate tiny skeleton response against G0 evidence; never fill gaps."""
    obj = _parse_json_object(text)
    proc = obj.get("process")
    if not isinstance(proc, dict):
        raise StagedGenerationError("G1缺少process对象（不接受裸process顶层）", code="G1_PROCESS_REQUIRED")
    missing = [k for k in _G1_REQUIRED_PROCESS if not isinstance(proc.get(k), str) or not proc[k].strip()]
    if missing:
        raise StagedGenerationError("G1 process缺少必填字段: " + ",".join(missing),
                                    code="G1_PROCESS_INCOMPLETE", detail=missing)
    pending = obj.get("assumptions_pending_confirmation")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending):
        raise StagedGenerationError("G1 assumptions_pending_confirmation必须为非空字符串列表",
                                    code="G1_PENDING_INVALID")
    refs = obj.get("evidence_refs")
    if not isinstance(refs, dict) or not refs:
        raise StagedGenerationError("G1缺少evidence_refs", code="G1_REFS_REQUIRED")
    valid = {str(b.get("evidence_id")) for s in index.get("sources", []) for b in (s.get("blocks") or [])}
    clean_refs: dict[str, list[str]] = {}
    for field, values in refs.items():
        if not isinstance(values, list) or not values or any(not isinstance(v, str) for v in values):
            raise StagedGenerationError(f"G1证据引用{field}必须是非空字符串数组", code="G1_REFS_INVALID")
        values, unknown = _normalize_evidence_refs(values, index)
        if unknown:
            raise StagedGenerationError(f"G1字段{field}引用了不存在的证据", code="G1_EVIDENCE_UNKNOWN",
                                        detail={"field": field, "unknown": unknown[:5]})
        clean_refs[str(field)] = list(dict.fromkeys(values))
    for required in ("process.definition", "process.scope"):
        if required not in clean_refs:
            raise StagedGenerationError(f"G1缺少{required}的来源证据引用", code="G1_EVIDENCE_REQUIRED", detail=required)
    allowed = {"code", "name", "l4_code", "l4_name", "definition", "scope", "status"}
    extra = sorted(set(proc) - allowed)
    if extra:
        raise StagedGenerationError("G1 process含未允许字段", code="G1_UNKNOWN_FIELDS", detail=extra)
    clean_proc = {k: proc.get(k, "") for k in ("code", "name", "l4_code", "l4_name", "definition", "scope", "status")}
    if not str(clean_proc.get("code") or "").strip():
        clean_proc["code"] = "DRAFT-" + str(index.get("index_sha256") or "")[:8]
        pending = list(pending) + ["流程编号为根据来源索引生成的草案结构标识，待业务确认"]
    return {
        "schema": G1_SCHEMA, "index_sha256": index.get("index_sha256"),
        "process": clean_proc,
        "assumptions_pending_confirmation": list(pending), "evidence_refs": clean_refs,
    }


def extract_skeleton(completion_fn: Any, index: Mapping[str, Any]) -> dict[str, Any]:
    """One small model call. Result is only a G1 skeleton, never a full model."""
    if not callable(completion_fn):
        raise StagedGenerationError("G1需要可调用completion_fn", code="G1_COMPLETION_MISSING")
    req = build_g1_request(index)
    raw = completion_fn(req["prompt"], req["system"], req["schema"])
    if isinstance(raw, Mapping):
        raw = json.dumps(raw, ensure_ascii=False)
    return parse_g1_response(raw, index)


G2_ROLES_SCHEMA = "flow.expert.staged-roles/1.0"


def _evidence_ids(index: Mapping[str, Any]) -> set[str]:
    return {str(b.get("evidence_id")) for s in index.get("sources", []) for b in (s.get("blocks") or [])}


def _normalize_evidence_refs(refs: list[str], index: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Canonicalize bare pointers only when uniquely owned by one G0 evidence."""
    valid = _evidence_ids(index)
    aliases: dict[str, set[str]] = {}
    for eid in valid:
        if "#" in eid:
            aliases.setdefault(eid.split("#", 1)[1], set()).add(eid)
    out: list[str] = []; unknown: list[str] = []
    for ref in refs:
        if ref in valid:
            out.append(ref)
        elif "#" not in ref and len(aliases.get(ref, ())) == 1:
            out.append(next(iter(aliases[ref])))
        else:
            unknown.append(ref)
    return list(dict.fromkeys(out)), unknown


def _g2_roles_schema() -> dict[str, Any]:
    arr = {"type": "array", "items": {"type": "string"}}
    role = {"type": "object", "properties": {
        "code": {"type": "string"}, "name": {"type": "string"},
        "duties": arr, "positions": arr, "authorization_rules": arr,
        "evidence_refs": arr,
    }, "required": ["code", "name", "duties", "evidence_refs"]}
    return {"type": "object", "properties": {
        "roles": {"type": "array", "items": role},
        "assumptions_pending_confirmation": arr,
    }, "required": ["roles", "assumptions_pending_confirmation"]}


def extract_roles(completion_fn: Any, index: Mapping[str, Any], process_code: str) -> dict[str, Any]:
    """G2-role batch: extract only roles, never activities/scenes."""
    if not callable(completion_fn):
        raise StagedGenerationError("G2 roles需要completion_fn", code="G2_COMPLETION_MISSING")
    if not isinstance(process_code, str) or not process_code.strip():
        raise StagedGenerationError("G2 roles需要流程code", code="G2_PROCESS_CODE_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}"
             for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    if not lines:
        raise StagedGenerationError("G2没有可引用证据", code="G2_EVIDENCE_EMPTY")
    system = (
        "你是流程角色清单抽取器。只从证据抽取roles，输出小JSON："
        "{\"roles\":[{\"code\",\"name\",\"duties\":[],\"positions\":[],\"authorization_rules\":[],\"evidence_refs\":[]}],"
        "\"assumptions_pending_confirmation\":[]}。不得输出其他实体。"
        "code/name必填且唯一；来源无编号时按角色顺序生成R01/R02等结构草案编号并写入待确认。"
        "duties只写来源明确职责，缺失留空并写入待确认，不得编造。"
        "角色粒度硬约束：不得把不同组织主体、不同审批层级、不同专业岗位或不同责任主体合并成一个泛化角色；只合并名称不同但实际组织主体、职责、权限完全相同的同义角色。"
        "每个角色evidence_refs只能引用证据清单[]内真实id，且至少1条。"
    )
    prompt = f"目标流程code: {process_code}\n证据清单（只可引用这些id）：\n" + "\n".join(lines)
    raw = completion_fn(prompt, system, _g2_roles_schema())
    if isinstance(raw, Mapping):
        raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw)
    roles = obj.get("roles")
    pending = obj.get("assumptions_pending_confirmation")
    if not isinstance(roles, list) or not roles:
        raise StagedGenerationError("G2 roles必须非空数组", code="G2_ROLES_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending):
        raise StagedGenerationError("G2待确认假设格式无效", code="G2_PENDING_INVALID")
    valid = _evidence_ids(index)
    out: list[dict[str, Any]] = []
    seen_codes: set[str] = set(); seen_names: set[str] = set()
    from .model import stable_id
    for idx, role in enumerate(roles, start=1):
        if not isinstance(role, dict):
            raise StagedGenerationError("G2角色必须是对象", code="G2_ROLE_INVALID")
        code, name = role.get("code"), role.get("name")
        if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip():
            raise StagedGenerationError(f"G2第{idx}个角色缺code/name", code="G2_ROLE_INCOMPLETE")
        code, name = code.strip(), name.strip()
        if code in seen_codes or name in seen_names:
            raise StagedGenerationError(f"G2角色code/name重复: {code}/{name}", code="G2_ROLE_DUPLICATE")
        seen_codes.add(code); seen_names.add(name)
        lists: dict[str, list[str]] = {}
        for field, required in (("duties", False), ("positions", False), ("authorization_rules", False), ("evidence_refs", True)):
            val = role.get(field) if required else role.get(field, [])
            if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
                raise StagedGenerationError(f"G2角色{code}.{field}必须是非空字符串数组", code="G2_ROLE_FIELD_INVALID")
            if required and not val:
                raise StagedGenerationError(f"G2角色{code}缺evidence_refs", code="G2_EVIDENCE_REQUIRED")
            if field == "evidence_refs":
                val, unknown = _normalize_evidence_refs(val, index)
            else:
                unknown = []
            if unknown:
                raise StagedGenerationError(f"G2角色{code}引用不存在证据", code="G2_EVIDENCE_UNKNOWN", detail=unknown[:5])
            lists[field] = list(dict.fromkeys(val))
        out.append({"id": stable_id(process_code, "role", code), "code": code, "name": name,
                    "duties": lists["duties"], "positions": lists["positions"],
                    "authorization_rules": lists["authorization_rules"],
                    "evidence_refs": lists["evidence_refs"]})
    return {"schema": G2_ROLES_SCHEMA, "index_sha256": index.get("index_sha256"),
            "process_code": process_code, "roles": out,
            "assumptions_pending_confirmation": list(pending)}


G2_ACTIVITIES_SCHEMA = "flow.expert.staged-activities/1.0"
_ACTIVITY_SEGMENTS = ("触发", "动作", "完成标准", "判定条件", "时限")
_L5_MARKER_TAGS = ("开始事件", "上游流程", "触发/调用场景", "下游流程", "结束规则")
_L5_MARKER_RE = re.compile(r"【([^】]*)】")
_L5_MARKER_ALLOWED_BY_COLUMN = {
    "inputs": {"开始事件", "上游流程", "触发/调用场景"},
    "outputs": {"触发/调用场景", "下游流程"},
    "description": {"结束规则"},
}
_L5_MARKER_IO_NOTE = (
    "普通业务对象条目严格采用：对象名称｜类型：表单/单据/记录/数据｜字段：字段1,字段2,...｜说明：用途或待确认；"
    "另允许结构化受控标记作为独立 list item（不得与普通条目混写）："
    "inputs可含【开始事件】<入口事件>（起始/入口活动必须有）、【上游流程】<流程名>与【触发/调用场景】<上游场景>（有上游时成对）；"
    "outputs可含【触发/调用场景】<下游场景>与【下游流程】<流程名>（有下游时成对）；"
    "多个并行下游流程共用同一触发事件时，outputs中只写一条【触发/调用场景】<共享事件>，"
    "并为每个下游流程各写一条独立的【下游流程】<流程名>列表项（全部下游名称都要保留，不得只写一个或合并改名）；"
    "结束规则只能写在description最后独立行【结束规则】<说明>，不得写入outputs/inputs替代；"
    "词表仅允许【开始事件】【上游流程】【触发/调用场景】【下游流程】【结束规则】，禁止【触发事件】等变体；"
    "标记值必须依据证据或真实业务事实，不得编造上游/下游流程名或场景，无法确认的内容写入assumptions_pending_confirmation。"
)


def _activity_segments_ok(desc: Any) -> bool:
    """QualityGuard R-COLLAB-004: each required label must be followed by a colon."""
    import re
    return isinstance(desc, str) and all(re.search(re.escape(label) + r"\s*[:：]", desc) for label in _ACTIVITY_SEGMENTS)


def _g2_activities_schema() -> dict[str, Any]:
    arr = {"type": "array", "items": {"type": "string"}}
    act = {"type": "object", "properties": {
        "code": {"type": "string"}, "name": {"type": "string"}, "seq": {"type": "integer"},
        "description": {
            "type": "string",
            "description": (
                "按规范顺序写五段：触发：…\\n动作：…\\n完成标准：…\\n判定条件：…\\n时限：…；"
                "如本活动为结束节点，description最后独立一行写【结束规则】<说明>，不得写入outputs替代。"
            ),
        }, "role_codes": arr, "role_text": {"type": "string"},
        "inputs": {
            "type": "array", "items": {"type": "string"},
            "description": "非空；普通条目按对象名称｜类型：…｜字段：…｜说明：…；也可含独立标记条目【开始事件】/【上游流程】/【触发/调用场景】。",
        },
        "outputs": {
            "type": "array", "items": {"type": "string"},
            "description": "非空；普通条目按对象名称｜类型：…｜字段：…｜说明：…；也可含独立标记条目【触发/调用场景】/【下游流程】；多个下游共享同一事件时写一条【触发/调用场景】加每个下游各一条独立【下游流程】条目；结束规则不得写在此列。",
        },
        "trigger": {"type": "string"}, "evidence_refs": arr,
    }, "required": ["code", "name", "seq", "description", "role_codes", "inputs", "outputs", "evidence_refs"]}
    return {"type": "object", "properties": {"activities": {"type": "array", "items": act},
                "assumptions_pending_confirmation": arr},
            "required": ["activities", "assumptions_pending_confirmation"]}


def _validate_activity_description_markers(desc: str, code: str) -> None:
    """Validate description markers and keep them as standalone final lines."""
    text = str(desc or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    found: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        matches = list(_L5_MARKER_RE.finditer(line))
        if not matches:
            continue
        if len(matches) > 1 or not line.startswith("【"):
            raise StagedGenerationError(
                f"G2活动{code} description中的标记必须独占一行",
                code="G2_ACTIVITY_MARKER_INVALID", detail=line[:120])
        token = matches[0].group(1).strip()
        if token not in _L5_MARKER_TAGS:
            raise StagedGenerationError(
                f"G2活动{code} description出现非词表标记【{token}】",
                code="G2_ACTIVITY_MARKER_INVALID", detail=line[:120])
        if token not in _L5_MARKER_ALLOWED_BY_COLUMN["description"]:
            raise StagedGenerationError(
                f"G2活动{code} 的【{token}】不得写在description，应放在对应inputs/outputs列",
                code="G2_ACTIVITY_MARKER_INVALID", detail=line[:120])
        rest = line[matches[0].end():].strip()
        if not rest:
            raise StagedGenerationError(
                f"G2活动{code} description的【{token}】缺少成对值",
                code="G2_ACTIVITY_MARKER_INVALID", detail=line[:120])
        found.append((idx, token))
    if not found:
        return
    if len(found) > 1:
        raise StagedGenerationError(
            f"G2活动{code} description的结束规则标记重复",
            code="G2_ACTIVITY_MARKER_INVALID", detail=[t for _, t in found])
    if found[0][0] != len(lines) - 1 or not lines[-1].startswith("【结束规则】"):
        raise StagedGenerationError(
            f"G2活动{code} 的【结束规则】必须位于description最后独立一行",
            code="G2_ACTIVITY_MARKER_INVALID", detail=lines[found[0][0]][:120])


def _is_valid_plain_io_item(item: str) -> bool:
    parts = [p.strip() for p in item.split("｜") if p.strip()]
    typed = any(p.startswith("类型：") and len(p) > 3 for p in parts)
    fielded = any(
        p.startswith("字段：") and any(x.strip() for x in p[3:].replace("，", ",").split(","))
        for p in parts
    )
    return len(parts) >= 3 and typed and fielded and "｜" in item


def _validate_activity_io_items(items: Any, field: str, code: str) -> list[str]:
    """Accept typed object descriptors plus standalone controlled marker items."""
    if not isinstance(items, list) or not items or any(not isinstance(x, str) or not x.strip() for x in items):
        raise StagedGenerationError(f"G2活动{code}.{field}必须非空字符串数组", code="G2_ACTIVITY_FIELD_INVALID")
    allowed = _L5_MARKER_ALLOWED_BY_COLUMN[field]
    out: list[str] = []
    for raw in items:
        item = raw.strip()
        if "【" in item or "】" in item:
            matches = list(_L5_MARKER_RE.finditer(item))
            if len(matches) != 1 or not item.startswith("【"):
                raise StagedGenerationError(
                    f"G2活动{code}.{field}的标记条目必须独占一个list item，格式【标记】值",
                    code="G2_ACTIVITY_MARKER_INVALID", detail=item[:120])
            token = matches[0].group(1).strip()
            if token not in _L5_MARKER_TAGS:
                raise StagedGenerationError(
                    f"G2活动{code}.{field}出现非词表标记【{token}】",
                    code="G2_ACTIVITY_MARKER_INVALID", detail=item[:120])
            if token not in allowed:
                raise StagedGenerationError(
                    f"G2活动{code}.{field}不允许【{token}】标记（位置错误）",
                    code="G2_ACTIVITY_MARKER_INVALID", detail=item[:120])
            value = item[matches[0].end():].strip()
            if not value:
                raise StagedGenerationError(
                    f"G2活动{code}.{field}的【{token}】缺少成对值",
                    code="G2_ACTIVITY_MARKER_INVALID", detail=item[:120])
            out.append(raw)
            continue
        if not _is_valid_plain_io_item(item):
            raise StagedGenerationError(
                f"G2活动{code}.{field}须写明对象名称｜类型：…｜字段：…｜说明：…，或使用受控独立标记条目",
                code="G2_ACTIVITY_IO_INCOMPLETE", detail=item[:120])
        out.append(raw)
    return list(dict.fromkeys(out))


G2_SCENE_SEEDS_SCHEMA = "flow.expert.staged-scene-seeds/1.0"


def map_activities_to_scenes(completion_fn: Any, process_code: str, activities: list[dict[str, Any]],
                             scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """Assign every activity to its applicable scenes; require total coverage both ways."""
    if not callable(completion_fn):
        raise StagedGenerationError("场景映射需要completion_fn", code="G2_COMPLETION_MISSING")
    acodes = [str(a.get("code")) for a in (activities or []) if isinstance(a, dict) and a.get("code")]
    scodes = [str(s.get("code")) for s in (scenes or []) if isinstance(s, dict) and s.get("code")]
    if not acodes or not scodes:
        raise StagedGenerationError("场景映射需要非空活动与场景", code="G2_SCENE_MAP_INPUT_EMPTY")
    schema = {"type": "object", "properties": {"activity_scene_codes": {"type": "array", "items": {"type": "object", "properties": {
        "activity_code": {"type": "string", "enum": acodes},
        "scene_codes": {"type": "array", "items": {"type": "string", "enum": scodes}}},
        "required": ["activity_code", "scene_codes"]}}}, "required": ["activity_scene_codes"]}
    act_lines = [f"{a['code']} {a.get('name','')}｜说明:{str(a.get('description',''))[:160]}" for a in activities if a.get('code')]
    scene_lines = [f"{s['code']} {s.get('name','')}｜适用条件:{s.get('criteria','')}｜触发:{s.get('trigger','')}" for s in scenes if s.get('code')]
    system = ("你是流程活动—场景适用性映射器。依据已生成L5活动说明与场景清单，为每个活动列出其适用的场景code。"
              "输出小JSON：{activity_scene_codes:[{activity_code,scene_codes:[...]}]}。"
              "每个已有活动必须且只能出现一次，scene_codes非空且只可引用已有场景code；每个场景必须至少被一个活动引用。不得输出其他内容。")
    prompt = f"目标流程code: {process_code}\n已有活动:\n" + "\n".join(act_lines) + "\n已有场景:\n" + "\n".join(scene_lines)
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); rows = obj.get("activity_scene_codes")
    if not isinstance(rows, list) or not rows: raise StagedGenerationError("场景映射为空", code="G2_SCENE_MAP_EMPTY")
    mapping: dict[str, list[str]] = {}
    for r in rows:
        if not isinstance(r, dict): raise StagedGenerationError("场景映射条目须对象", code="G2_SCENE_MAP_INVALID")
        ac, sc = r.get("activity_code"), r.get("scene_codes")
        if ac not in acodes or ac in mapping: raise StagedGenerationError("场景映射活动未知/重复", code="G2_ACTIVITY_SCENE_REF_INVALID")
        if not isinstance(sc, list) or not sc or any(x not in scodes for x in sc) or len(set(sc)) != len(sc):
            raise StagedGenerationError("场景映射scene_codes无效", code="G2_ACTIVITY_SCENE_REF_INVALID")
        mapping[ac] = list(sc)
    if any(c not in mapping for c in acodes):
        raise StagedGenerationError("场景映射漏掉活动", code="G2_ACTIVITY_SCENE_REF_INVALID", detail=[c for c in acodes if c not in mapping])
    uncovered = [c for c in scodes if not any(c in v for v in mapping.values())]
    if uncovered:
        raise StagedGenerationError("部分场景未被任何活动覆盖", code="G2_SCENE_UNCOVERED_BY_ACTIVITY", detail=uncovered)
    return {"schema": "flow.expert.staged-scene-map/1.0", "process_code": process_code, "activity_scene_codes": mapping}


def extract_scene_seeds(completion_fn: Any, index: Mapping[str, Any], process_code: str) -> dict[str, Any]:
    """Stage1 wave1: scene list drafted together with definition, before activities."""
    if not callable(completion_fn):
        raise StagedGenerationError("场景种子需要completion_fn", code="G2_COMPLETION_MISSING")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    if not lines:
        raise StagedGenerationError("场景种子没有可引用证据", code="G2_EVIDENCE_EMPTY")
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"scenes": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "name": {"type": "string"}, "seq": {"type": "integer"},
        "criteria": {"type": "string"}, "trigger": {"type": "string"}, "approval_route": {"type": "string"},
        "example": {"type": "string"}, "evidence_refs": arr}}, "assumptions_pending_confirmation": arr}},
        "required": ["scenes", "assumptions_pending_confirmation"]}
    system = ("你是流程场景清单设计器。阶段一波次1与业务定义同步编写流程场景清单初稿，此阶段活动尚未生成，因此不要输出activity_codes/活动引用。"
              "输出小JSON：{scenes:[{code,name,seq整数,criteria,trigger,approval_route,example,evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "code/name唯一按S01递增，seq从1递增；criteria必须是该场景适用条件且非空；trigger/approval_route/example依据来源专业整理，来源不明留空并写待确认；"
              "evidence_refs只引用下方清单真实id且至少1条。")
    prompt = f"目标流程code: {process_code}\n证据清单：\n" + "\n".join(lines)
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("scenes"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("场景清单必须非空", code="G2_SCENES_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("场景待确认格式无效", code="G2_PENDING_INVALID")
    from .model import stable_id
    out = []; seen_codes = set(); seen_names = set()
    for s in items:
        if not isinstance(s, dict): raise StagedGenerationError("场景须对象", code="G2_SCENE_INVALID")
        code, name, seq = s.get("code"), s.get("name"), s.get("seq")
        if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip(): raise StagedGenerationError("场景缺code/name", code="G2_SCENE_INCOMPLETE")
        code, name = code.strip(), name.strip()
        if code in seen_codes or name in seen_names: raise StagedGenerationError("场景code/name重复", code="G2_SCENE_DUPLICATE")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1: raise StagedGenerationError("场景seq无效", code="G2_SCENE_SEQ_INVALID")
        criteria = s.get("criteria")
        if not isinstance(criteria, str) or not criteria.strip(): raise StagedGenerationError("场景criteria必填", code="G2_SCENE_CRITERIA_REQUIRED")
        refs = s.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError("场景证据引用无效", code="G2_EVIDENCE_UNKNOWN")
        refs, unknown = _normalize_evidence_refs(refs, index)
        if unknown or not refs: raise StagedGenerationError("场景证据引用无效", code="G2_EVIDENCE_UNKNOWN")
        seen_codes.add(code); seen_names.add(name); vals = {}
        for f in ("trigger", "approval_route", "example"):
            v = s.get(f, "")
            if not isinstance(v, str): raise StagedGenerationError("场景文本字段须字符串", code="G2_SCENE_FIELD_INVALID")
            vals[f] = v.strip()
        out.append({"id": stable_id(process_code, "scene", code), "code": code, "name": name, "seq": seq,
                    "criteria": criteria.strip(), **vals, "evidence_refs": list(dict.fromkeys(refs))})
    return {"schema": G2_SCENE_SEEDS_SCHEMA, "index_sha256": index.get("index_sha256"), "process_code": process_code,
            "scenes": out, "assumptions_pending_confirmation": list(pending)}


def extract_activities(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                       roles: list[dict[str, Any]], *, scenes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """G2-activity batch; references only already extracted roles."""
    if not callable(completion_fn):
        raise StagedGenerationError("G2 activities需要completion_fn", code="G2_COMPLETION_MISSING")
    if not isinstance(process_code, str) or not process_code.strip():
        raise StagedGenerationError("G2 activities需要流程code", code="G2_PROCESS_CODE_REQUIRED")
    by_code = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    if not by_code:
        raise StagedGenerationError("G2 activities需要已有roles", code="G2_ROLES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}"
             for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    if not lines:
        raise StagedGenerationError("G2没有可引用证据", code="G2_EVIDENCE_EMPTY")
    role_lines = [f"{r['code']}:{r['name']}" for r in by_code.values()]
    system = (
        "你是流程活动清单抽取器。只从证据按业务顺序抽取activities，不输出场景/KCP/PPI等其它实体。"
        "输出小JSON：{activities:[{code,name,seq整数,description,role_codes:[已有角色code],role_text,"
        "inputs:[],outputs:[],trigger,evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
        "code/name唯一，seq从1递增；role_codes只能引用下方已有角色code且非空。"
        "description必须按规范顺序明确包含五个标识段：触发：…、动作：…、完成标准：…、判定条件：…、时限：…，动作段须按作业先后顺序描述具体如何做；"
        "结束活动必须在description最后独立一行写【结束规则】<说明>，不得写在outputs替代；"
        "inputs与outputs必须非空；普通条目必须明确该活动究竟消费/产生什么对象（表单/单据/记录/数据），"
        "严格采用格式：对象名称｜类型：表单/单据/记录/数据｜字段：字段1,字段2,...｜说明：用途或待确认；"
        + _L5_MARKER_IO_NOTE +
        "字段清单必须覆盖承载该活动输入输出的关键字段，为后续BI清单设计提供直接输入，不得只写泛化词；"
        "来源未明确的可专业起草但须在说明或pending标注待确认，不得编造已确认字段；"
        "evidence_refs只能引用证据清单[]内真实id且至少1条。"
    )
    scodes = {str(sc.get("code")): sc for sc in (scenes or []) if isinstance(sc, dict) and sc.get("code")}
    sch = _g2_activities_schema()
    scene_prompt = ""
    if scenes:
        if not scodes: raise StagedGenerationError("已提供场景清单但无有效code", code="G2_SCENES_REQUIRED")
        props = sch["properties"]["activities"]["items"]["properties"]
        props["scene_codes"] = {"type": "array", "items": {"type": "string", "enum": sorted(scodes)}}
        sch["properties"]["activities"]["items"]["required"].append("scene_codes")
        system = system.replace("role_text,inputs:[],outputs:[],trigger,evidence_refs:[]}", "role_text,inputs:[],outputs:[],trigger,scene_codes:[已有场景code],evidence_refs:[]}")
        system += ("必须为每个活动输出scene_codes且非空，只引用已有场景code；每个场景必须至少被一个活动引用；"
                   "活动说明动作步骤须体现该活动在各适用场景中的业务顺序。")
        scene_prompt = "\n已有流程场景清单（scene_codes只可引用这些；每个场景至少被一个活动覆盖）：\n" + "\n".join(f"{c}:{s['name']}｜适用条件:{s.get('criteria','')}" for c, s in scodes.items())
    prompt = (f"目标流程code: {process_code}\n已有角色清单（role_codes只可引用这些）：\n" + "\n".join(role_lines) + scene_prompt
              + "\n证据清单（只可引用这些id）：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, sch)
    if isinstance(raw, Mapping):
        raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw)
    acts, pending = obj.get("activities"), obj.get("assumptions_pending_confirmation")
    if not isinstance(acts, list) or not acts:
        raise StagedGenerationError("G2 activities必须非空数组", code="G2_ACTIVITIES_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending):
        raise StagedGenerationError("G2 activities待确认格式无效", code="G2_PENDING_INVALID")
    valid = _evidence_ids(index)
    from .model import stable_id
    out: list[dict[str, Any]] = []; seen_codes: set[str] = set(); seen_names: set[str] = set(); activity_scene_codes: dict[str, list[str]] = {}
    for idx, a in enumerate(acts, start=1):
        if not isinstance(a, dict):
            raise StagedGenerationError("G2活动必须是对象", code="G2_ACTIVITY_INVALID")
        code, name = a.get("code"), a.get("name")
        if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip():
            raise StagedGenerationError(f"G2第{idx}个活动缺code/name", code="G2_ACTIVITY_INCOMPLETE")
        code, name = code.strip(), name.strip()
        if code in seen_codes or name in seen_names:
            raise StagedGenerationError(f"G2活动code/name重复: {code}/{name}", code="G2_ACTIVITY_DUPLICATE")
        seen_codes.add(code); seen_names.add(name)
        seq = a.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise StagedGenerationError(f"G2活动{code} seq必须正整数", code="G2_ACTIVITY_SEQ_INVALID")
        desc = a.get("description")
        if not _activity_segments_ok(desc):
            raise StagedGenerationError(f"G2活动{code} description缺触发/动作/完成标准/判定条件/时限",
                                        code="G2_ACTIVITY_DESCRIPTION_INCOMPLETE")
        _validate_activity_description_markers(desc, code)
        rcodes = a.get("role_codes")
        if not isinstance(rcodes, list) or not rcodes or any(x not in by_code for x in rcodes):
            raise StagedGenerationError(f"G2活动{code}引用了未知role_codes", code="G2_ROLE_REF_UNKNOWN")
        refs = a.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs):
            raise StagedGenerationError(f"G2活动{code}证据引用缺失或不存在", code="G2_EVIDENCE_UNKNOWN")
        refs, unknown_refs = _normalize_evidence_refs(refs, index)
        if unknown_refs or not refs:
            raise StagedGenerationError(f"G2活动{code}证据引用缺失或不存在", code="G2_EVIDENCE_UNKNOWN")
        vals: dict[str, list[str]] = {}
        for field in ("inputs", "outputs"):
            vals[field] = _validate_activity_io_items(a.get(field), field, code)
        rids = [by_code[x]["id"] for x in rcodes]
        if scenes:
            a_sc = a.get("scene_codes")
            if not isinstance(a_sc, list) or not a_sc or any(x not in scodes for x in a_sc) or len(set(a_sc)) != len(a_sc):
                raise StagedGenerationError(f"G2活动{code}引用未知/重复/缺失scene_codes", code="G2_ACTIVITY_SCENE_REF_INVALID")
            activity_scene_codes[code] = list(a_sc)
        rtext = a.get("role_text")
        if not isinstance(rtext, str) or not rtext.strip():
            rtext = "；".join(by_code[x]["name"] for x in rcodes)
        out.append({"id": stable_id(process_code, "activity", code), "code": code, "name": name,
                    "seq": seq, "description": desc, "role_refs": rids, "role_text": rtext,
                    "inputs": vals["inputs"], "outputs": vals["outputs"],
                    "trigger": a.get("trigger") if isinstance(a.get("trigger"), str) else "",
                    "evidence_refs": list(dict.fromkeys(refs))})
    if scenes:
        uncovered_scenes = [sc for sc in scodes if not any(sc in v for v in activity_scene_codes.values())]
        if uncovered_scenes:
            raise StagedGenerationError("部分场景未被任何活动覆盖", code="G2_SCENE_UNCOVERED_BY_ACTIVITY", detail=uncovered_scenes)
    return {"schema": G2_ACTIVITIES_SCHEMA, "index_sha256": index.get("index_sha256"),
            "process_code": process_code, "activities": out,
            "assumptions_pending_confirmation": list(pending),
            **({"activity_scene_codes": activity_scene_codes} if scenes else {})}


ACTIVITY_SKELETON_SCHEMA = "flow.expert.staged-activity-skeletons/1.0"


def extract_activity_skeletons(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                                roles: list[dict[str, Any]], *, scenes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Small-contract activity skeleton batch; detailed L5 is generated per activity."""
    if not callable(completion_fn): raise StagedGenerationError("活动骨架需要completion_fn", code="G2_COMPLETION_MISSING")
    by_code = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    if not by_code: raise StagedGenerationError("活动骨架需要已有roles", code="G2_ROLES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    if not lines: raise StagedGenerationError("G2没有可引用证据", code="G2_EVIDENCE_EMPTY")
    arr = {"type": "array", "items": {"type": "string"}}
    enum_codes = sorted(by_code)
    role_ref = {"type": "array", "items": {"type": "string", "enum": enum_codes}, "minItems": 1}
    schema = {"type": "object", "properties": {"activities": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "name": {"type": "string"}, "seq": {"type": "integer"},
        "role_codes": role_ref, "evidence_refs": arr}}, "required": ["code", "name", "seq", "role_codes", "evidence_refs"]},
        "assumptions_pending_confirmation": arr}, "required": ["activities", "assumptions_pending_confirmation"]}
    role_lines = [f"{r['code']}:{r['name']}" for r in by_code.values()]
    system = ("你是流程活动骨架抽取器。此步只输出小JSON活动骨架，不输出长描述、inputs/outputs等细节。"
              "输出：{activities:[{code,name,seq整数,role_codes:[已有角色code],evidence_refs:[真实证据id]}],assumptions_pending_confirmation:[]}。"
              "按业务顺序抽取完整且非空的activities；code/name唯一，seq从1递增；每个活动role_codes非空且只可引用已有角色code；每个evidence_refs至少1条真实id。"
              "职责分离硬约束：同一角色不得连续负责2个及以上独立活动（相邻独立活动的role_codes集合不得为同一个单一角色）；多角色协同负责同一活动（role_codes含2个及以上角色，流程图为虚线框）不受此限。不得以‘待确认例外’或编造角色绕过；若同一角色连续执行确为来源事实，应拆分为多角色协同活动或按来源调整。"
              "场景覆盖与复用硬约束：只有责任角色集合、审批/权限层级、组织主体三者都完全相同的跨场景动作，才可复用为同一个活动；只要责任角色、审批层级或组织主体不同（例如不同层级的审批岗、不同组织主体的责任岗，或不同专业职责的专业岗），即使动作名相似也必须保留为独立活动并分配其真实责任角色。"
              "严禁为了压缩活动数把不同角色/层级/组织主体的活动合并为一个（例如把多级审批合并成一个‘逐级审批’活动）；也严禁按场景复制责任角色/层级完全相同的动作。场景清单只用于防遗漏专项机制（如专项方案拟定/沟通/跟踪），不得为每个场景展开相同全链。"
              "活动总数原则上不超过20，但不得低于真实独立业务步骤与职责分离所需；先按真实角色/层级/组织主体拆分，再合并完全相同的动作。"
              "name必须简洁并控制在16个字符以内（供规范流程图显示，详细步骤和长解释写进后续description），不得用缩写丢失核心动作语义。")
    scene_lines = [f"{s.get('code')}:{s.get('name')}｜适用条件:{s.get('criteria','')}" for s in (scenes or []) if isinstance(s, dict)]
    prompt = (f"目标流程code: {process_code}\n已有角色（role_codes只可引用这些）：\n" + "\n".join(role_lines)
              + ("\n流程场景清单（每类专项/独立路径都必须有对应活动，不得遗漏）：\n" + "\n".join(scene_lines) if scene_lines else "")
              + "\n证据清单（只可引用这些id）：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); rows, pending = obj.get("activities"), obj.get("assumptions_pending_confirmation")
    if not isinstance(rows, list) or not rows: raise StagedGenerationError("活动骨架必须非空数组", code="G2_ACTIVITY_SKELETON_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("活动骨架待确认格式无效", code="G2_PENDING_INVALID")
    out = []; seen_codes = set(); seen_names = set()
    for a in rows:
        if not isinstance(a, dict): raise StagedGenerationError("活动骨架条目须对象", code="G2_ACTIVITY_INVALID")
        code, name, seq = a.get("code"), a.get("name"), a.get("seq")
        if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip(): raise StagedGenerationError("活动骨架缺code/name", code="G2_ACTIVITY_INCOMPLETE")
        code, name = code.strip(), name.strip()
        from .activity_codes import InvalidActivityCode, normalize_activity_code
        try:
            code = normalize_activity_code(code)
        except InvalidActivityCode as exc:
            raise StagedGenerationError(str(exc), code="G2_ACTIVITY_CODE_INVALID", detail={"raw_code": code}) from exc
        if len(name) > 16:
            raise StagedGenerationError("活动名称须简洁≤16字符，详细说明放入description", code="G2_ACTIVITY_NAME_TOO_LONG", detail={"code": code, "length": len(name)})
        if code in seen_codes or name in seen_names: raise StagedGenerationError("活动骨架code/name重复", code="G2_ACTIVITY_DUPLICATE")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1: raise StagedGenerationError("活动骨架seq无效", code="G2_ACTIVITY_SEQ_INVALID")
        rcodes = a.get("role_codes")
        if not isinstance(rcodes, list) or not rcodes or any(x not in by_code for x in rcodes): raise StagedGenerationError("活动骨架role_codes未知/为空", code="G2_ROLE_REF_UNKNOWN")
        refs = a.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError("活动骨架证据引用无效", code="G2_EVIDENCE_UNKNOWN")
        refs, unknown = _normalize_evidence_refs(refs, index)
        if unknown or not refs: raise StagedGenerationError("活动骨架证据引用无效", code="G2_EVIDENCE_UNKNOWN")
        seen_codes.add(code); seen_names.add(name)
        out.append({"code": code, "name": name, "seq": seq, "role_codes": list(dict.fromkeys(rcodes)),
                    "role_text": "；".join(by_code[x]["name"] for x in rcodes), "evidence_refs": list(dict.fromkeys(refs))})
    for prev, cur in zip(out, out[1:]):
        if len(set(prev["role_codes"])) == 1 and set(prev["role_codes"]) == set(cur["role_codes"]):
            raise StagedGenerationError("相邻活动责任角色集合相同，违反SOD职责分离", code="G2_ACTIVITY_SOD_CONFLICT",
                                        detail={"prev": prev["code"], "cur": cur["code"], "roles": cur["role_codes"]})
    if len(out) > 20:
        raise StagedGenerationError("活动骨架过多（>20），疑似按场景复制活动；请跨场景复用同一业务动作，仅补充专项特有活动",
                                    code="G2_ACTIVITY_TOO_MANY", detail={"count": len(out)})
    return {"schema": ACTIVITY_SKELETON_SCHEMA, "process_code": process_code, "activities": out, "assumptions_pending_confirmation": list(pending)}


def detail_activity(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                    skeleton: Mapping[str, Any], roles: list[dict[str, Any]], *, feedback: str = "") -> dict[str, Any]:
    """Single-activity full L5 detail with the original strict description/IO contract."""
    if not callable(completion_fn): raise StagedGenerationError("活动细化需要completion_fn", code="G2_COMPLETION_MISSING")
    by_code = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    code, name, seq = str(skeleton.get("code") or ""), str(skeleton.get("name") or ""), skeleton.get("seq")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    enum_codes = sorted(by_code)
    schema = {"type": "object", "properties": {"description": {
            "type": "string",
            "description": (
                "按规范顺序写五段：触发：…\\n动作：…\\n完成标准：…\\n判定条件：…\\n时限：…；"
                "如本活动为结束节点，description最后独立一行写【结束规则】<说明>，不得写入outputs替代。"
            ),
        }, "role_codes": {"type": "array", "items": {"type": "string", "enum": enum_codes}},
        "role_text": {"type": "string"},
        "inputs": {
            "type": "array", "items": {"type": "string"},
            "description": "非空；普通条目按对象名称｜类型：…｜字段：…｜说明：…；也可含独立标记条目【开始事件】/【上游流程】/【触发/调用场景】。",
        },
        "outputs": {
            "type": "array", "items": {"type": "string"},
            "description": "非空；普通条目按对象名称｜类型：…｜字段：…｜说明：…；也可含独立标记条目【触发/调用场景】/【下游流程】；多个下游共享同一事件时写一条【触发/调用场景】加每个下游各一条独立【下游流程】条目；结束规则不得写在此列。",
        }, "trigger": {"type": "string"},
        "evidence_refs": arr, "assumptions_pending_confirmation": arr},
        "required": ["description", "role_codes", "role_text", "inputs", "outputs", "trigger", "evidence_refs", "assumptions_pending_confirmation"]}
    system = ("你是L5活动说明设计师。只细化给定活动，输出JSON：{description,role_codes:[已有角色code],role_text,inputs:[],outputs:[],trigger,evidence_refs:[],assumptions_pending_confirmation:[]}。"
        "description必须按此规范顺序使用带冒号段落标记：触发：…\n动作：…\n完成标准：…\n判定条件：…\n时限：…（必须用中文或英文冒号，不得用【触发】【动作】等方括号形式）；动作段须按作业先后顺序描述具体如何做；"
              "结束活动必须在description最后独立一行写【结束规则】<说明>，不得写入outputs替代；"
              "inputs与outputs必须非空；" + _L5_MARKER_IO_NOTE +
              "字段清单字段设计硬约束：只列直接采集/承载该业务表单对象的简短核心业务字段（每对象3–8个，整个活动inputs+outputs去重后的唯一字段总数不超过12个）；"
              "字段名用简短规范业务名词，不得把制度条款、审批规则解释、派生指标/计算公式、系统日志审计字段或长括号枚举塞进字段名；同一字段跨输入输出复用同名不要重复展开；"
              "严禁为了覆盖制度内容堆砌字段清单；不确定专业起草并在说明/pending标注待确认；role_codes必须与活动骨架的role_codes一致且非空，不得更改职责分配；evidence_refs至少1条真实id。")
    if feedback:
        system += "\n上次校验失败，必须纠正后重出：\n" + feedback
    prompt = (f"目标流程code: {process_code}\n待细化活动骨架：{json.dumps(dict(skeleton),ensure_ascii=False)}\n已有角色：" + "；".join(f"{c}:{r['name']}" for c,r in by_code.items())
              + "\n证据清单（只可引用这些id）：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); desc, pending = obj.get("description"), obj.get("assumptions_pending_confirmation")
    if not _activity_segments_ok(desc): raise StagedGenerationError(f"G2活动{code} description须含规范带冒号段：触发：/动作：/完成标准：/判定条件：/时限：", code="G2_ACTIVITY_DESCRIPTION_INCOMPLETE")
    _validate_activity_description_markers(desc, code)
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("待确认格式无效", code="G2_PENDING_INVALID")
    rcodes = obj.get("role_codes")
    if not isinstance(rcodes, list) or not rcodes or any(x not in by_code for x in rcodes): raise StagedGenerationError(f"G2活动{code}role_codes未知/为空", code="G2_ROLE_REF_UNKNOWN")
    if set(rcodes) != set(skeleton.get("role_codes") or []):
        raise StagedGenerationError(f"G2活动{code}role_codes必须继承骨架职责分配", code="G2_ROLE_REF_UNKNOWN",
                                    detail={"expected": skeleton.get("role_codes"), "got": rcodes})
    refs = obj.get("evidence_refs")
    if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError(f"G2活动{code}证据引用无效", code="G2_EVIDENCE_UNKNOWN")
    refs, unknown = _normalize_evidence_refs(refs, index)
    if unknown or not refs: raise StagedGenerationError(f"G2活动{code}证据引用无效", code="G2_EVIDENCE_UNKNOWN")
    vals = {}
    for field in ("inputs", "outputs"):
        vals[field] = _validate_activity_io_items(obj.get(field), field, code)
    uniq_fields = _l5_io_fields({"inputs": vals["inputs"], "outputs": vals["outputs"]})
    if len(uniq_fields) > 12:
        raise StagedGenerationError("L5活动输入输出字段过多：仅允许直接承载对象的简短核心业务字段，整活动去重≤12",
                                    code="G2_ACTIVITY_IO_OVERLOADED",
                                    detail={"activity": code, "field_count": len(uniq_fields), "fields": uniq_fields[:20]})
    from .model import stable_id
    rtext = obj.get("role_text") if isinstance(obj.get("role_text"), str) and obj.get("role_text").strip() else "；".join(by_code[x]["name"] for x in rcodes)
    return {"activity": {"id": stable_id(process_code, "activity", code), "code": code, "name": name, "seq": seq,
                         "description": desc, "role_refs": [by_code[x]["id"] for x in rcodes], "role_text": rtext,
                         "inputs": vals["inputs"], "outputs": vals["outputs"], "trigger": obj.get("trigger") if isinstance(obj.get("trigger"), str) else "",
                         "evidence_refs": list(dict.fromkeys(refs))}, "assumptions_pending_confirmation": list(pending)}


G2_SCENES_SCHEMA = "flow.expert.staged-scenes/1.0"


def refine_role_responsibilities(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                                 roles: list[dict[str, Any]], activities: list[dict[str, Any]],
                                 scenes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Stage2: role duties/positions/authorization derived from Stage1 scenes+activities."""
    if not callable(completion_fn):
        raise StagedGenerationError("职责深化需要completion_fn", code="G2_COMPLETION_MISSING")
    rmap = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    if not rmap:
        raise StagedGenerationError("职责深化需要已有角色", code="G2_ROLES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"roles": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string", "enum": sorted(rmap)}, "duties": arr, "positions": arr,
        "authorization_rules": arr, "evidence_refs": arr}}, "assumptions_pending_confirmation": arr}},
        "required": ["roles", "assumptions_pending_confirmation"]}
    role_blocks = []
    for code, r in rmap.items():
        rid = r.get("id")
        acts = [f"{a.get('code')} {a.get('name')}" for a in activities if rid in (a.get("role_refs") or [])]
        role_blocks.append(f"{code}:{r.get('name')}｜承担活动:{'；'.join(acts) if acts else '（无直接承担活动，按制度与场景判断）'}")
    act_lines = [f"{a.get('code')} {a.get('name')}｜角色:{a.get('role_text','')}｜说明:{a.get('description','')[:180]}" for a in activities]
    scene_lines = [f"{s.get('code')} {s.get('name')}｜适用条件:{s.get('criteria','')}" for s in (scenes or [])]
    system = ("你是流程角色职责说明设计师。基于阶段一已生成的流程场景清单+L5活动说明，同步为每个已有角色编写职责说明、对应岗位与授权规则。"
              "只输出已有角色code，不新增/改名/删除角色。输出小JSON：{roles:[{code,duties:[],positions:[],authorization_rules:[],evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "每个角色必须且只能出现一次；duties必须非空字符串数组，需覆盖其承担的全部活动职责，不能空泛；positions/authorization_rules依据证据与活动控制要求专业整理，不确定写待确认；"
              "evidence_refs只引用下方真实id且至少1条，不得引用不存在的证据。")
    prompt = (f"目标流程code: {process_code}\n已有角色及承担活动:\n" + "\n".join(role_blocks)
              + "\n已生成L5活动说明:\n" + "\n".join(act_lines) + "\n场景清单:\n" + ("\n".join(scene_lines) if scene_lines else "（无）")
              + "\n制度证据清单：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("roles"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("角色职责深化必须非空", code="G2_ROLE_REFINE_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("待确认格式无效", code="G2_PENDING_INVALID")
    got = {}; out_roles = []
    for r in items:
        if not isinstance(r, dict): raise StagedGenerationError("职责条目须对象", code="G2_ROLE_INVALID")
        code = r.get("code")
        if code not in rmap or code in got: raise StagedGenerationError("角色职责引用未知/重复code", code="G2_ROLE_REF_UNKNOWN")
        lists = {}
        for f in ("duties", "positions", "authorization_rules"):
            v = r.get(f)
            if not isinstance(v, list) or any(not isinstance(x, str) or not x.strip() for x in v): raise StagedGenerationError(f"角色{code}.{f}须字符串数组", code="G2_ROLE_FIELD_INVALID")
            lists[f] = list(dict.fromkeys(v))
        if not lists["duties"]: raise StagedGenerationError(f"角色{code}.duties不得为空", code="G2_ROLE_DUTIES_REQUIRED")
        refs = r.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError("角色职责证据无效", code="G2_EVIDENCE_UNKNOWN")
        refs, unknown = _normalize_evidence_refs(refs, index)
        if unknown or not refs: raise StagedGenerationError("角色职责证据无效", code="G2_EVIDENCE_UNKNOWN")
        got[code] = True; base = dict(rmap[code]); base.update(lists); out_roles.append(base)
    missing = [c for c in rmap if c not in got]
    if missing: raise StagedGenerationError("职责深化漏掉已有角色", code="G2_ROLE_REFINE_UNCOVERED", detail=missing)
    # Preserve original role order.
    ordered = [next(x for x in out_roles if x.get("code") == c) for c in rmap]
    return {"schema": G2_ROLES_SCHEMA, "process_code": process_code, "roles": ordered,
            "assumptions_pending_confirmation": list(pending)}


def _g2_scenes_schema() -> dict[str, Any]:
    arr = {"type": "array", "items": {"type": "string"}}
    sc = {"type": "object", "properties": {
        "code": {"type": "string"}, "name": {"type": "string"}, "seq": {"type": "integer"},
        "trigger": {"type": "string"}, "approval_route": {"type": "string"},
        "criteria": {"type": "string"}, "example": {"type": "string"},
        "activity_codes": arr, "evidence_refs": arr,
    }, "required": ["code", "name", "seq", "trigger", "approval_route", "criteria", "activity_codes", "evidence_refs"]}
    return {"type": "object", "properties": {"scenes": {"type": "array", "items": sc},
                "assumptions_pending_confirmation": arr},
            "required": ["scenes", "assumptions_pending_confirmation"]}


def extract_scenes(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                   activities: list[dict[str, Any]]) -> dict[str, Any]:
    """G2 scene batch + deterministic scene_columns and reverse refs."""
    if not callable(completion_fn):
        raise StagedGenerationError("G2 scenes需要completion_fn", code="G2_COMPLETION_MISSING")
    if not isinstance(process_code, str) or not process_code.strip():
        raise StagedGenerationError("G2 scenes需要流程code", code="G2_PROCESS_CODE_REQUIRED")
    by_code = {str(a.get("code")): a for a in (activities or []) if isinstance(a, dict) and a.get("code")}
    if not by_code:
        raise StagedGenerationError("G2 scenes需要已有activities", code="G2_ACTIVITIES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}"
             for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    if not lines:
        raise StagedGenerationError("G2没有可引用证据", code="G2_EVIDENCE_EMPTY")
    system = (
        "你是流程场景清单抽取器。只从证据抽取scenes，不输出KCP/PPI等其它实体。"
        "输出小JSON：{scenes:[{code,name,seq整数,trigger,approval_route,criteria,example,"
        "activity_codes:[已有活动code],evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
        "code/name唯一，seq从1递增；每个场景activity_codes必须非空且只能引用下方已有活动code（可多选），"
        "按来源业务规则判定适用活动；criteria非空，trigger/approval_route/example来源没有则留空并写待确认，不编造。"
        "所有已有活动（包括制度制定、标准管理等管理类活动）都必须至少被一个场景覆盖。"
        "evidence_refs只能引用证据清单[]真实id且至少1条。"
    )
    prompt = (f"目标流程code: {process_code}\n已有活动清单（activity_codes只可引用这些）：\n"
              + "\n".join(f"{a['code']}:{a['name']}" for a in by_code.values())
              + "\n证据清单（只可引用这些id）：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, _g2_scenes_schema())
    if isinstance(raw, Mapping):
        raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw)
    scenes, pending = obj.get("scenes"), obj.get("assumptions_pending_confirmation")
    if not isinstance(scenes, list) or not scenes:
        raise StagedGenerationError("G2 scenes必须非空数组", code="G2_SCENES_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending):
        raise StagedGenerationError("G2 scenes待确认格式无效", code="G2_PENDING_INVALID")
    valid = _evidence_ids(index)
    from .model import stable_id
    out: list[dict[str, Any]] = []; seen_codes: set[str] = set(); seen_names: set[str] = set()
    reverse: dict[str, list[str]] = {code: [] for code in by_code}
    for idx, s in enumerate(scenes, start=1):
        if not isinstance(s, dict):
            raise StagedGenerationError("G2场景必须是对象", code="G2_SCENE_INVALID")
        code, name = s.get("code"), s.get("name")
        if not isinstance(code, str) or not code.strip() or not isinstance(name, str) or not name.strip():
            raise StagedGenerationError(f"G2第{idx}个场景缺code/name", code="G2_SCENE_INCOMPLETE")
        code, name = code.strip(), name.strip()
        if code in seen_codes or name in seen_names:
            raise StagedGenerationError(f"G2场景code/name重复: {code}/{name}", code="G2_SCENE_DUPLICATE")
        seen_codes.add(code); seen_names.add(name)
        seq = s.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise StagedGenerationError(f"G2场景{code} seq无效", code="G2_SCENE_SEQ_INVALID")
        criteria = s.get("criteria")
        if not isinstance(criteria, str) or not criteria.strip():
            raise StagedGenerationError(f"G2场景{code} criteria必须非空", code="G2_SCENE_CRITERIA_REQUIRED")
        acodes = s.get("activity_codes")
        if not isinstance(acodes, list) or not acodes or any(x not in by_code for x in acodes) or len(set(acodes)) != len(acodes):
            raise StagedGenerationError(f"G2场景{code}引用未知/重复activity_codes", code="G2_ACTIVITY_REF_UNKNOWN")
        refs = s.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs):
            raise StagedGenerationError(f"G2场景{code}证据引用缺失或不存在", code="G2_EVIDENCE_UNKNOWN")
        refs, unknown_refs = _normalize_evidence_refs(refs, index)
        if unknown_refs or not refs:
            raise StagedGenerationError(f"G2场景{code}证据引用缺失或不存在", code="G2_EVIDENCE_UNKNOWN")
        sid = stable_id(process_code, "scene", code)
        refs_ids = [by_code[x]["id"] for x in acodes]
        for x in acodes:
            reverse[x].append(sid)
        vals = {}
        for field in ("trigger", "approval_route", "example"):
            vals[field] = s.get(field) if isinstance(s.get(field), str) else ""
        out.append({"id": sid, "code": code, "name": name, "seq": seq, "criteria": criteria,
                    "trigger": vals["trigger"], "approval_route": vals["approval_route"],
                    "example": vals["example"], "activity_refs": refs_ids,
                    "declared_activity_refs": list(refs_ids), "role_assignments": {},
                    "evidence_refs": list(dict.fromkeys(refs))})
    columns = [{"title": f"{a['code']} {a['name']}", "activity_ref": a["id"]} for a in activities]
    uncovered = [a["code"] for a in activities if not reverse.get(a["code"])]
    if uncovered:
        raise StagedGenerationError("部分活动未被任何场景覆盖", code="G2_SCENE_ACTIVITY_UNCOVERED", detail=uncovered)
    return {"schema": G2_SCENES_SCHEMA, "index_sha256": index.get("index_sha256"),
            "process_code": process_code, "scenes": out, "scene_columns": columns,
            "activity_scene_refs": reverse,
            "assumptions_pending_confirmation": list(pending)}


G3_KCP_SCHEMA = "flow.expert.staged-kcps/1.0"


def extract_kcps(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                 activities: list[dict[str, Any]], roles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """G3 KCP batch: singular control_requirement is authoritative text."""
    if not callable(completion_fn):
        raise StagedGenerationError("G3 KCP需要completion_fn", code="G3_COMPLETION_MISSING")
    acts = {str(a.get("code")): a for a in (activities or []) if isinstance(a, dict) and a.get("code")}
    if not acts:
        raise StagedGenerationError("G3 KCP需要已有activities", code="G3_ACTIVITIES_REQUIRED")
    rmap = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"kcps": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "seq": {"type": "integer"}, "activity_code": {"type": "string"},
        "owner_role_code": {"type": "string"}, "control_requirement": {"type": "string"},
        "risk": {"type": "string"}, "control_objective": {"type": "string"},
        "evidence": arr, "evidence_refs": arr}}, "assumptions_pending_confirmation": arr}},
        "required": ["kcps", "assumptions_pending_confirmation"]}
    system = ("你是流程关键控制点KCP抽取器。只抽kcps，不输出PPI/指标等。输出小JSON："
              "{kcps:[{code,seq整数,activity_code:已有活动code,owner_role_code:已有角色code或空字符串,"
              "control_requirement,risk,control_objective,evidence:[],evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "每个KCP必须引用已有activity_code；control_requirement是核心控制要求，必须完整依据证据，缺失则该活动不生成KCP并写待确认。"
              "risk/control_objective/evidence来源没有则留空，不得编造；evidence_refs只引用清单真实id且至少1条；code唯一按K01递增。")
    prompt = (f"目标流程code: {process_code}\n已有活动: " + ",".join(f"{c}:{a['name']}" for c, a in acts.items())
              + "\n已有角色(owner_role_code可引用或留空): " + ",".join(rmap) + "\n证据清单：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("kcps"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("G3 kcps必须非空", code="G3_KCP_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("G3待确认格式无效", code="G3_PENDING_INVALID")
    valid = _evidence_ids(index); from .model import stable_id
    out = []; seen = set()
    for i, k in enumerate(items, 1):
        if not isinstance(k, dict): raise StagedGenerationError("G3 KCP须对象", code="G3_KCP_INVALID")
        code = k.get("code"); seq = k.get("seq"); ac = k.get("activity_code"); req = k.get("control_requirement")
        if not isinstance(code, str) or not code.strip() or code in seen: raise StagedGenerationError("G3 KCP code缺失或重复", code="G3_KCP_DUPLICATE")
        seen.add(code)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1: raise StagedGenerationError("G3 KCP seq无效", code="G3_KCP_SEQ_INVALID")
        if ac not in acts: raise StagedGenerationError("G3 KCP引用未知activity_code", code="G3_ACTIVITY_REF_UNKNOWN")
        if not isinstance(req, str) or not req.strip(): raise StagedGenerationError("G3 KCP缺control_requirement", code="G3_KCP_REQUIREMENT_REQUIRED")
        orc = k.get("owner_role_code") or ""
        if not isinstance(orc, str) or (orc and orc not in rmap): raise StagedGenerationError("G3 KCP引用未知角色", code="G3_ROLE_REF_UNKNOWN")
        refs = k.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError("G3 KCP证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        refs, unknown_refs = _normalize_evidence_refs(refs, index)
        if unknown_refs or not refs: raise StagedGenerationError("G3 KCP证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        for f in ("risk", "control_objective"):
            if f in k and not isinstance(k[f], str): raise StagedGenerationError("G3 KCP文本字段须字符串", code="G3_KCP_FIELD_INVALID")
        ev = k.get("evidence", [])
        if not isinstance(ev, list) or any(not isinstance(x, str) for x in ev): raise StagedGenerationError("G3 KCP evidence须字符串数组", code="G3_KCP_FIELD_INVALID")
        a = acts[ac]; owner = rmap.get(orc) or {}
        out.append({"id": stable_id(process_code, "kcp", code.strip()), "code": code.strip(), "seq": seq,
                    "activity_ref": a["id"], "activity_name": a["name"], "owner_role_ref": owner.get("id", ""),
                    "owner_role_text": owner.get("name", ""), "control_requirement": req.strip(),
                    "risk": k.get("risk", ""), "control_objective": k.get("control_objective", ""),
                    "evidence": list(dict.fromkeys(ev)), "evidence_refs": list(dict.fromkeys(refs))})
    return {"schema": G3_KCP_SCHEMA, "process_code": process_code, "kcps": out,
            "assumptions_pending_confirmation": list(pending)}


G3_PPI_SCHEMA = "flow.expert.staged-ppis/1.0"


def extract_ppis(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                 activities: list[dict[str, Any]], roles: list[dict[str, Any]] | None = None,
                 *, kcps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """G3 PPI batch. Missing target stays empty and is recorded for confirmation."""
    if not callable(completion_fn):
        raise StagedGenerationError("G3 PPI需要completion_fn", code="G3_COMPLETION_MISSING")
    acts = {str(a.get("code")): a for a in (activities or []) if isinstance(a, dict) and a.get("code")}
    if not acts:
        raise StagedGenerationError("G3 PPI需要已有activities", code="G3_ACTIVITIES_REQUIRED")
    rmap = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"ppis": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "seq": {"type": "integer"}, "name": {"type": "string"},
        "definition": {"type": "string"}, "purpose": {"type": "string"}, "formula": {"type": "string"},
        "target": {"type": "string"}, "unit": {"type": "string"}, "frequency": {"type": "string"},
        "data_source": {"type": "string"}, "metric_type": {"type": "string"}, "dimension": {"type": "string"}, "responsible_role_code": {"type": "string"},
        "activity_code": {"type": "string"}, "evidence_refs": arr}}, "assumptions_pending_confirmation": arr}},
        "required": ["ppis", "assumptions_pending_confirmation"]}
    schema["properties"]["ppis"]["items"]["required"] = ["code", "seq", "name", "definition", "purpose", "formula", "target", "responsible_role_code", "activity_code", "evidence_refs"]
    system = ("你是流程PPI绩效指标抽取器。只抽ppis，不输出KCP/metrics等。输出小JSON："
              "{ppis:[{code,seq整数,name,definition,purpose,formula,target,unit,frequency,data_source,"
              "responsible_role_code:该活动role_refs中的已有角色code,activity_code:已有活动code,metric_type,dimension,evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "每个PPI必须写name/definition/purpose/formula/target：definition/purpose依据来源，formula与target可依据控制目标专业起草但不确定处必须明确标注待确认，不得编造确定数值；"
              "metric_type/unit/frequency/dimension/data_source等来源不明可留空并写待确认；"
              "responsible_role_code必填且必须是该活动责任角色；evidence_refs只引用真实id且至少1条；code唯一P01递增。")
    inv = {r["id"]: c for c, r in rmap.items()}
    eligible = "; ".join(f"{c}:{a['name']}[责任人仅限:{','.join(inv.get(rid,rid) for rid in (a.get('role_refs') or []))}]" for c, a in acts.items())
    aid_to_code = {a["id"]: c for c, a in acts.items()}
    kcp_lines = [f"{k.get('code')}->{aid_to_code.get(k.get('activity_ref',''),'?')}:{k.get('control_requirement','')[:80]}" for k in (kcps or [])]
    kcp_prompt = ("\n已抽取KCP及其活动(每个KCP所在活动至少生成一份PPI；没有足够依据的KCP不得编造PPI，应写待确认):\n" + "\n".join(kcp_lines)) if kcp_lines else ""
    prompt = (f"目标流程code: {process_code}\n已有活动及其可选责任人(PPI的responsible_role_code必须从所引用活动的方括号内角色code中选择):\n" + eligible + kcp_prompt + "\n证据清单：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("ppis"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("G3 ppis必须非空", code="G3_PPI_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("G3待确认格式无效", code="G3_PENDING_INVALID")
    from .model import stable_id
    out=[]; seen=set()
    for k in items:
        if not isinstance(k, dict): raise StagedGenerationError("G3 PPI须对象", code="G3_PPI_INVALID")
        code, seq, name, definition = k.get("code"), k.get("seq"), k.get("name"), k.get("definition")
        if not isinstance(code, str) or not code.strip() or code in seen: raise StagedGenerationError("G3 PPI code缺失或重复", code="G3_PPI_DUPLICATE")
        seen.add(code)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1: raise StagedGenerationError("G3 PPI seq无效", code="G3_PPI_SEQ_INVALID")
        if not isinstance(name, str) or not name.strip() or not isinstance(definition, str) or not definition.strip(): raise StagedGenerationError("G3 PPI缺name/definition", code="G3_PPI_INCOMPLETE")
        ac = k.get("activity_code")
        if ac not in acts: raise StagedGenerationError("G3 PPI引用未知activity_code", code="G3_ACTIVITY_REF_UNKNOWN")
        orc = k.get("responsible_role_code") or ""
        if not isinstance(orc, str) or orc not in rmap: raise StagedGenerationError("G3 PPI责任人必填且须为已有角色", code="G3_ROLE_REF_UNKNOWN")
        if rmap[orc]["id"] not in (acts[ac].get("role_refs") or []): raise StagedGenerationError("G3 PPI责任人不属于该活动role_refs", code="G3_ROLE_NOT_IN_ACTIVITY")
        refs = k.get("evidence_refs")
        if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError("G3 PPI证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        refs, unknown = _normalize_evidence_refs(refs, index)
        if unknown or not refs: raise StagedGenerationError("G3 PPI证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        vals={}
        for f in ("purpose","formula","target","unit","frequency","data_source","metric_type","dimension"):
            v=k.get(f,"")
            if not isinstance(v,str): raise StagedGenerationError(f"G3 PPI字段{f}须字符串", code="G3_PPI_FIELD_INVALID", detail=f)
            if f in ("purpose","formula","target") and not v.strip(): raise StagedGenerationError(f"G3 PPI必填字段{f}缺失", code="G3_PPI_INCOMPLETE", detail=f)
            vals[f]=v.strip()
        owner=rmap.get(orc) or {}; a=acts[ac]
        out.append({"id":stable_id(process_code,"ppi",code.strip()),"code":code.strip(),"seq":seq,"name":name.strip(),"definition":definition.strip(),
                    "purpose":vals["purpose"],"formula":vals["formula"],"target":vals["target"],"metric_type":vals["metric_type"],"dimension":vals["dimension"],"unit":vals["unit"],
                    "frequency":vals["frequency"],"data_source":vals["data_source"],"responsible_role_ref":owner.get("id",""),
                    "responsible_role_text":owner.get("name",""),"activity_ref":a["id"],"activity_name":a["name"],"evidence_refs":refs})
    if kcps:
        covered_acts = {p.get("activity_ref") for p in out}
        uncovered_kcps = [str(k.get("code") or "") for k in kcps if k.get("activity_ref") not in covered_acts]
        if uncovered_kcps:
            raise StagedGenerationError("KCP未获得配套PPI覆盖", code="G3_KCP_PPI_UNCOVERED", detail=uncovered_kcps)
    return {"schema": G3_PPI_SCHEMA, "process_code": process_code, "ppis": out,
            "assumptions_pending_confirmation": list(pending)}


G3_METRICS_SCHEMA = "flow.expert.staged-metrics/1.0"


_PPI_PROJECT_FIELDS = ("name", "definition", "purpose", "formula", "target", "metric_type",
                       "unit", "frequency", "dimension", "data_source")


def derive_metrics_from_ppis(process_code: str, ppis_part: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic PPI-type metric projection; incomplete PPIs fail closed."""
    from .model import stable_id
    ppis = list(ppis_part.get("ppis") or [])
    if not ppis:
        raise StagedGenerationError("PPI确定性投影需要非空PPIs", code="G3_PPI_MISSING_FOR_METRIC")
    out = []; bad = {}
    for p in ppis:
        if not isinstance(p, Mapping):
            raise StagedGenerationError("PPI条目无效", code="G3_PPI_INVALID")
        missing = [f for f in ("name", "definition", "purpose", "formula", "target") if not str(p.get(f) or "").strip()]
        if not str(p.get("responsible_role_ref") or "").strip():
            missing.append("responsible_role_ref")
        if missing:
            bad[str(p.get("code") or "<unknown>")] = missing
            continue
        code = str(p.get("code") or "")
        rec = {"id": stable_id(process_code, "metric", code), "code": code, "seq": int(p.get("seq") or len(out) + 1),
               "kind": "PPI", "source_ppi_ref": p.get("id", ""), "responsible_role_ref": p.get("responsible_role_ref", ""),
               "responsible_role_text": p.get("responsible_role_text", ""), "metric_ref": ""}
        for f in _PPI_PROJECT_FIELDS:
            rec[f] = p.get(f)
        out.append(rec)
    if bad:
        raise StagedGenerationError("PPI必填字段不完整，不能确定性投影为metric", code="G3_PPI_INCOMPLETE_FOR_METRIC", detail=bad)
    return {"schema": G3_METRICS_SCHEMA, "process_code": process_code, "metrics": out,
            "derivation": "deterministic_from_ppis", "assumptions_pending_confirmation": []}


def extract_metrics(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                    ppis: list[dict[str, Any]], roles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """G3 metric batch; optional ppi_code must reference an extracted PPI."""
    if not callable(completion_fn):
        raise StagedGenerationError("G3 metrics需要completion_fn", code="G3_COMPLETION_MISSING")
    pmap = {str(p.get("code")): p for p in (ppis or []) if isinstance(p, dict) and p.get("code")}
    if not pmap:
        raise StagedGenerationError("G3 metrics需要已有PPIs", code="G3_PPIS_REQUIRED")
    rmap = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"metrics": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "seq": {"type": "integer"}, "ppi_code": {"type": "string"},
        "kind": {"type": "string"}, "name": {"type": "string"}, "definition": {"type": "string"},
        "target": {"type": "string"}, "metric_type": {"type": "string"}, "scope": {"type": "string"},
        "frequency": {"type": "string"}, "dimension": {"type": "string"}, "unit": {"type": "string"},
        "maturity": {"type": "string"}, "data_source": {"type": "string"},
        "responsible_role_code": {"type": "string"}, "evidence_refs": arr}}, "assumptions_pending_confirmation": arr}},
        "required": ["metrics", "assumptions_pending_confirmation"]}
    mp = schema["properties"]["metrics"]["items"]["properties"]
    mp["responsible_role_code"]["enum"] = [""] + sorted(rmap)
    mp["ppi_code"]["enum"] = [""] + sorted(pmap)
    system = ("你是流程指标metric抽取器。只抽metrics。输出小JSON：{metrics:[{code,seq整数,ppi_code:已有PPI code或空,"
              "kind,name,definition,target,metric_type,scope,frequency,dimension,unit,maturity,data_source,"
              "responsible_role_code:必须精确取下方已有角色code之一或空字符串，严禁新造角色,evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "code唯一M01递增、seq递增、name/definition必须来自证据否则不生成并写待确认；"
              "target/公式/频率等来源不明留空并写待确认，不编造数值；evidence_refs只引用真实id且至少1条。")
    prompt = (f"目标流程code: {process_code}\n已有PPI(ppi_code可引用或留空): " + ",".join(f"{c}:{p['name']}" for c, p in pmap.items())
              + "\n已有角色: " + ",".join(rmap) + "\n证据清单：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("metrics"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("G3 metrics必须非空", code="G3_METRICS_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("G3待确认格式无效", code="G3_PENDING_INVALID")
    from .model import stable_id
    out=[]; seen=set()
    for m in items:
        if not isinstance(m,dict): raise StagedGenerationError("G3 metric须对象", code="G3_METRIC_INVALID")
        code,seq,name,definition=m.get("code"),m.get("seq"),m.get("name"),m.get("definition")
        if not isinstance(code,str) or not code.strip() or code in seen: raise StagedGenerationError("G3 metric code缺失或重复", code="G3_METRIC_DUPLICATE")
        seen.add(code)
        if not isinstance(seq,int) or isinstance(seq,bool) or seq<1: raise StagedGenerationError("G3 metric seq无效", code="G3_METRIC_SEQ_INVALID")
        if not isinstance(name,str) or not name.strip() or not isinstance(definition,str) or not definition.strip(): raise StagedGenerationError("G3 metric缺name/definition", code="G3_METRIC_INCOMPLETE")
        pc=m.get("ppi_code") or ""
        if not isinstance(pc,str) or (pc and pc not in pmap): raise StagedGenerationError("G3 metric引用未知PPI", code="G3_PPI_REF_UNKNOWN")
        rcode=m.get("responsible_role_code") or ""
        if not isinstance(rcode,str) or (rcode and rcode not in rmap): raise StagedGenerationError("G3 metric引用未知角色", code="G3_ROLE_REF_UNKNOWN")
        refs=m.get("evidence_refs")
        if not isinstance(refs,list) or not refs or any(not isinstance(x,str) for x in refs): raise StagedGenerationError("G3 metric证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        refs,unknown=_normalize_evidence_refs(refs,index)
        if unknown or not refs: raise StagedGenerationError("G3 metric证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        vals={}
        for f in ("kind","target","metric_type","scope","frequency","dimension","unit","maturity","data_source"):
            v=m.get(f,"")
            if not isinstance(v,str): raise StagedGenerationError("G3 metric文本字段须字符串", code="G3_METRIC_FIELD_INVALID")
            vals[f]=v.strip()
        owner=rmap.get(rcode) or {}; p=pmap.get(pc) or {}
        out.append({"id":stable_id(process_code,"metric",code.strip()),"code":code.strip(),"seq":seq,"name":name.strip(),
                    "definition":definition.strip(),"kind":vals["kind"] or "PPI","source_ppi_ref":p.get("id",""),
                    "target":vals["target"],"metric_type":vals["metric_type"],"scope":vals["scope"],
                    "frequency":vals["frequency"],"dimension":vals["dimension"],"unit":vals["unit"],
                    "maturity":vals["maturity"],"data_source":vals["data_source"],
                    "responsible_role_ref":owner.get("id",""),"responsible_role_text":owner.get("name",""),
                    "evidence_refs":refs})
    return {"schema": G3_METRICS_SCHEMA, "process_code": process_code, "metrics": out,
            "assumptions_pending_confirmation": list(pending)}


G3_BR_SCHEMA = "flow.expert.staged-business-rules/1.0"


def extract_business_rules(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                           activities: list[dict[str, Any]], *, kcps: list[dict[str, Any]] | None = None,
                           l6_tasks: list[dict[str, Any]] | None = None, research_context: str = "",
                           feedback: str = "") -> dict[str, Any]:
    """G3 business-rules batch; only references extracted activities."""
    if not callable(completion_fn):
        raise StagedGenerationError("G3 business_rules需要completion_fn", code="G3_COMPLETION_MISSING")
    acts = {str(a.get("code")): a for a in (activities or []) if isinstance(a, dict) and a.get("code")}
    if not acts:
        raise StagedGenerationError("G3 business_rules需要已有activities", code="G3_ACTIVITIES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"business_rules": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "name": {"type": "string"}, "description": {"type": "string"},
        "is_it": {"type": "string"}, "activity_codes": arr, "evidence_refs": arr}}, "assumptions_pending_confirmation": arr}},
        "required": ["business_rules", "assumptions_pending_confirmation"]}
    schema["properties"]["business_rules"]["items"]["properties"]["is_it"]["enum"] = ["是", "否"]
    system = ("你是流程业务规则研究员。以用户制度原文为主要依据，结合活动说明、KCP、L6任务与权威研究上下文，"
              "研究分析并提炼结构化标准化business_rules。只抽business_rules。输出小JSON："
              "{business_rules:[{code,name,description,is_it,activity_codes:[已有活动code],evidence_refs:[]}],"
              "assumptions_pending_confirmation:[]}。code/name唯一按BR01递增；description须是完整、可执行、标准化的规则表述，"
              "优先忠实制度明文，研究上下文只能用于提炼分类/术语/通用控制，不得覆盖制度或把研究建议当已确认事实，不确定处写待确认；"
              "规则聚合硬约束：每条业务规则应是一个可复用的管理制度/控制原则，不是活动操作步骤；同一制度主题/同一控制原则的细分条件必须合并到一条规则中（例如多项资格/条件限制合并为一条‘资格条件限制’类规则，不要每项条件各建一条；资料交接、归档、跟踪复盘等通用过程操作不得各建业务规则），"
              "同义/重复/重叠规则必须去重合并；规则数量原则上8–16条，超过16条必须按主题合并后重出；"
              "is_it是“是否IT实现”，只能输出准确中文单字“是”或“否”；来源无法判断则该规则不生成并写待确认；"
              "activity_codes必须非空且只引用已有活动code；evidence_refs只引用真实id且至少1条。")
    if feedback:
        valid_ids = [b.get("evidence_id") for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
        system += ("\n上次校验失败，必须修正后重出：" + feedback[:400] +
                   "\n只能使用以下真实evidence_id（逐字复制，不得编造）：" + ",".join(str(x) for x in valid_ids[:80]))
    aid_to_name = {a["id"]: f"{c}:{a['name']}" for c, a in acts.items()}
    act_lines = [f"{c}:{a['name']}｜说明:{a.get('description','')[:220]}｜输入:{'/'.join(a.get('inputs') or [])[:160]}｜输出:{'/'.join(a.get('outputs') or [])[:160]}" for c, a in acts.items()]
    kcp_lines = [f"{k.get('code')}｜活动:{aid_to_name.get(k.get('activity_ref',''),'?')}｜控制要求:{k.get('control_requirement','')}" for k in (kcps or [])]
    l6_lines = [f"{t.get('code')}｜活动:{t.get('l5_name','')}｜任务:{t.get('task_name','')}｜步骤:{t.get('task_description','')[:180]}" for t in (l6_tasks or [])]
    prompt = (f"目标流程code: {process_code}\n已有活动(activity_codes只能引用这些)：\n" + "\n".join(act_lines)
              + "\n已有KCP：\n" + ("\n".join(kcp_lines) if kcp_lines else "（无，按制度与活动分析）")
              + "\n已有L6任务：\n" + ("\n".join(l6_lines) if l6_lines else "（无）")
              + ("\n" + research_context if research_context else "\n（未提供研究上下文：仅依据制度/活动/KCP/L6，不得声称已联网研究）")
              + "\n制度证据清单：\n" + "\n".join(lines))
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("business_rules"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("G3 business_rules必须非空", code="G3_BR_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("G3待确认格式无效", code="G3_PENDING_INVALID")
    from .model import stable_id
    out=[]; seen=set()
    for r in items:
        if not isinstance(r,dict): raise StagedGenerationError("G3规则须对象", code="G3_BR_INVALID")
        code,name,desc=r.get("code"),r.get("name"),r.get("description")
        if not isinstance(code,str) or not code.strip() or code in seen: raise StagedGenerationError("G3规则code缺失或重复", code="G3_BR_DUPLICATE")
        seen.add(code)
        if not isinstance(name,str) or not name.strip() or not isinstance(desc,str) or not desc.strip(): raise StagedGenerationError("G3规则缺name/description", code="G3_BR_INCOMPLETE")
        it=r.get("is_it","")
        if not isinstance(it,str) or it.strip() not in ("是", "否"): raise StagedGenerationError("G3规则is_it仅允许是/否", code="G3_BR_FIELD_INVALID")
        ac=r.get("activity_codes")
        if not isinstance(ac,list) or not ac or any(x not in acts for x in ac): raise StagedGenerationError("G3规则引用未知activity_codes", code="G3_ACTIVITY_REF_UNKNOWN")
        refs=r.get("evidence_refs")
        if not isinstance(refs,list) or not refs or any(not isinstance(x,str) for x in refs): raise StagedGenerationError("G3规则证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        refs,unknown=_normalize_evidence_refs(refs,index)
        if unknown or not refs: raise StagedGenerationError("G3规则证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        out.append({"id":stable_id(process_code,"business_rule",code.strip()),"code":code.strip(),"name":name.strip(),
                    "description":desc.strip(),"is_it":it.strip(),"applies_to_activity_refs":[acts[x]["id"] for x in ac],
                    "evidence_refs":refs})
    if len(out) > 16:
        raise StagedGenerationError("业务规则超过16条，疑似按活动步骤/细分条件拆碎；同源同主题合并后重出",
                                    code="G3_BR_TOO_MANY", detail={"count": len(out)})
    return {"schema": G3_BR_SCHEMA, "process_code": process_code, "business_rules": out,
            "assumptions_pending_confirmation": list(pending)}


G3_L6_SCHEMA = "flow.expert.staged-l6-tasks/1.0"


def extract_l6_tasks(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                     activities: list[dict[str, Any]], roles: list[dict[str, Any]], *, feedback: str = "") -> dict[str, Any]:
    """G3 L6 task batch using real GuardPolicy enums online/ai = 是/否."""
    if not callable(completion_fn):
        raise StagedGenerationError("G3 L6需要completion_fn", code="G3_COMPLETION_MISSING")
    acts = {str(a.get("code")): a for a in (activities or []) if isinstance(a, dict) and a.get("code")}
    rmap = {str(r.get("code")): r for r in (roles or []) if isinstance(r, dict) and r.get("code")}
    if not acts or not rmap:
        raise StagedGenerationError("G3 L6需要已有activities与roles", code="G3_REFERENCES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"l6_tasks": {"type": "array", "items": {"type": "object", "properties": {
        "code": {"type": "string"}, "seq": {"type": "integer"}, "activity_code": {"type": "string"},
        "task_name": {"type": "string"}, "task_description": {"type": "string"},
        "responsible_role_code": {"type": "string"}, "notify_role_codes": arr,
        "online": {"type": "string", "enum": ["是", "否"]}, "ai": {"type": "string", "enum": ["是", "否"]},
        "business_scenario": {"type": "string"}, "notify_rule": {"type": "string"},
        "current_issue": {"type": "string"}, "design_suggestion": {"type": "string"},
        "remark": {"type": "string"}, "evidence_refs": arr}},
        "assumptions_pending_confirmation": arr}},
        "required": ["l6_tasks", "assumptions_pending_confirmation"]}
    schema["properties"]["l6_tasks"]["items"]["properties"]["activity_code"]["enum"] = sorted(acts)
    schema["properties"]["l6_tasks"]["items"]["properties"]["responsible_role_code"]["enum"] = sorted(rmap)
    schema["properties"]["l6_tasks"]["items"]["properties"]["notify_role_codes"]["items"]["enum"] = sorted(rmap)
    system = ("你是流程L6任务抽取器。按来源逐活动抽取可执行任务，只抽l6_tasks。输出小JSON："
              "{l6_tasks:[{code,seq整数,activity_code:活动code,task_name,task_description,responsible_role_code:角色code,"
              "notify_role_codes:[角色code],online:\"是\"或\"否\",ai:\"是\"或\"否\",business_scenario,notify_rule,"
              "current_issue,design_suggestion,remark,evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "code按T01递增且唯一、seq递增；每个活动至少一条任务，不得返回空数组或以制度未列出L6为由省略活动；role/activity code必须精确取已有清单。"
              "L6粒度硬约束：每个活动默认只输出1条综合任务，把具体作业步骤/操作顺序完整写在task_description里；仅当来源明确要求多个独立作业任务时才拆分，且每个活动最多3条；禁止把每个子步骤拆成独立L6行。"
              "task_name/task_description应依据活动、控制要求与制度证据专业设计为可执行任务；不确定细节需写待确认，不得编造具体数值或责任人。"
              "online与ai只能“是”或“否”，来源无法明确时按保守专业草案输出并在pending注明待确认；不得输出“有时/待确认/部分”。"
              "current_issue/design_suggestion/remark必须始终输出空字符串，不得填写任何解释或占位词；解释写pending。"
              "其余列来源不明留空并写待确认；evidence_refs只引用真实id且至少1条。")
    inv = {r["id"]: c for c, r in rmap.items()}
    act_lines = [f"{c}:{a['name']}｜责任人仅限:{','.join(inv.get(rid, rid) for rid in (a.get('role_refs') or []))}｜活动说明(必须据此细化步骤与顺序):{a.get('description','')}" for c, a in acts.items()]
    prompt = (f"目标流程code: {process_code}\n已有活动（L6是父活动的作业细化，不得创建活动外任务/角色）：\n" + "\n".join(act_lines)
              + "\n已有角色:\n" + "\n".join(f"{c}:{r['name']}" for c, r in rmap.items()) + "\n证据清单：\n" + "\n".join(lines))
    if feedback:
        system = system + "\n上次校验失败，必须修正后重出：\n" + feedback
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("l6_tasks"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("G3 L6必须非空", code="G3_L6_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("G3待确认格式无效", code="G3_PENDING_INVALID")
    from .model import stable_id
    out=[]; seen=set()
    for t in items:
        if not isinstance(t,dict): raise StagedGenerationError("G3 L6任务须对象", code="G3_L6_INVALID")
        code,seq,tn,td=t.get("code"),t.get("seq"),t.get("task_name"),t.get("task_description")
        if not isinstance(code,str) or not code.strip() or code in seen: raise StagedGenerationError("G3 L6 code缺失或重复", code="G3_L6_DUPLICATE")
        seen.add(code)
        if not isinstance(seq,int) or isinstance(seq,bool) or seq<1: raise StagedGenerationError("G3 L6 seq无效", code="G3_L6_SEQ_INVALID")
        if not isinstance(tn,str) or not tn.strip() or not isinstance(td,str) or not td.strip(): raise StagedGenerationError("G3 L6缺任务名/描述", code="G3_L6_INCOMPLETE")
        ac=t.get("activity_code")
        if ac not in acts: raise StagedGenerationError("G3 L6引用未知活动", code="G3_ACTIVITY_REF_UNKNOWN")
        rc=t.get("responsible_role_code")
        if rc not in rmap: raise StagedGenerationError("G3 L6引用未知负责角色", code="G3_ROLE_REF_UNKNOWN")
        if rmap[rc]["id"] not in (acts[ac].get("role_refs") or []): raise StagedGenerationError("G3 L6责任角色必须继承所属活动的role_refs", code="G3_ROLE_NOT_IN_ACTIVITY")
        nrc=t.get("notify_role_codes",[])
        if not isinstance(nrc,list) or any(x not in rmap for x in nrc): raise StagedGenerationError("G3 L6引用未知通知角色", code="G3_ROLE_REF_UNKNOWN")
        for f in ("online","ai"):
            if t.get(f) not in ("是","否"): raise StagedGenerationError(f"G3 L6.{f}仅允许是/否", code="G3_L6_ENUM_INVALID")
        refs=list(acts[ac].get("evidence_refs") or [])
        refs,unknown=_normalize_evidence_refs(refs,index)
        if unknown or not refs: raise StagedGenerationError("G3 L6无法继承活动证据引用", code="G3_EVIDENCE_UNKNOWN")
        vals={}
        for f in ("business_scenario","notify_rule","current_issue","design_suggestion","remark"):
            v=t.get(f,"")
            if not isinstance(v,str): raise StagedGenerationError("G3 L6文本字段须字符串", code="G3_L6_FIELD_INVALID")
            if f in ("current_issue", "design_suggestion", "remark"):
                if v.strip():
                    note = f"L6 {code.strip()} {f}说明转待确认（policy要求该字段留空）：{v.strip()}"
                    if note not in pending:
                        pending.append(note)
                vals[f] = ""
            else:
                vals[f]=v.strip()
        a=acts[ac]; owner=rmap[rc]
        out.append({"id":stable_id(process_code,"l6",code.strip()),"code":code.strip(),"seq":seq,"l5_ref":a["id"],"l5_name":a["name"],
                    "task_name":tn.strip(),"task_description":td.strip(),"responsible_role_ref":owner["id"],"responsible_role_text":owner["name"],
                    "notify_role_refs":[rmap[x]["id"] for x in dict.fromkeys(nrc)],"notify_role_text":"；".join(rmap[x]["name"] for x in dict.fromkeys(nrc)),
                    "online":t["online"],"ai":t["ai"],**vals,"evidence_refs":refs})
    missing = [a["code"] for a in acts.values() if a["id"] not in {t["l5_ref"] for t in out}]
    if missing:
        raise StagedGenerationError("部分活动没有L6任务覆盖", code="G3_L6_ACTIVITY_UNCOVERED", detail=missing)
    per_act = {}
    for t in out: per_act[t["l5_ref"]] = per_act.get(t["l5_ref"], 0) + 1
    too_many = {a["code"]: per_act[a["id"]] for a in acts.values() if per_act.get(a["id"], 0) > 3}
    if too_many:
        raise StagedGenerationError("L6每活动最多3条综合任务，禁止把子步骤拆成多行", code="G3_L6_TOO_MANY", detail=too_many)
    return {"schema": G3_L6_SCHEMA, "process_code": process_code, "l6_tasks": out,
            "assumptions_pending_confirmation": pending}


def derive_l6_tasks_from_activities(process_code: str, activities: list[dict[str, Any]],
                                    roles: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministic L6 fallback: refine each L5 activity description into a task.

    Inherits responsible role and evidence from the parent activity; never
    invents new evidence or roles. Conservative online/ai draft '否' is marked
    pending confirmation. current_issue/design_suggestion/remark stay empty.
    """
    from .model import stable_id
    rmap = {r.get("id"): r for r in (roles or []) if isinstance(r, dict) and r.get("id")}
    if not activities:
        raise StagedGenerationError("确定性L6需要非空activities", code="G3_L6_ACTIVITIES_REQUIRED")
    out: list[dict[str, Any]] = []
    pending: list[str] = []
    for i, a in enumerate(activities, start=1):
        refs = list(a.get("role_refs") or [])
        if not refs or refs[0] not in rmap:
            raise StagedGenerationError(f"活动{a.get('code')}缺少可用责任角色，无法派生L6", code="G3_ROLE_REF_UNKNOWN")
        owner = rmap[refs[0]]
        code = f"T{i:02d}"
        desc = str(a.get("description") or "").strip() or str(a.get("name") or "").strip()
        evidence = list(a.get("evidence_refs") or [])
        if not evidence:
            raise StagedGenerationError(f"活动{a.get('code')}缺少可继承证据，无法派生L6", code="G3_EVIDENCE_UNKNOWN")
        out.append({"id": stable_id(process_code, "l6", code), "code": code, "seq": i,
                    "l5_ref": a["id"], "l5_name": a.get("name", ""), "task_name": a.get("name", ""),
                    "task_description": desc, "responsible_role_ref": owner["id"],
                    "responsible_role_text": owner.get("name", ""), "notify_role_refs": [],
                    "notify_role_text": "", "online": "否", "ai": "否",
                    "business_scenario": str(a.get("trigger") or ""), "notify_rule": "",
                    "current_issue": "", "design_suggestion": "", "remark": "", "evidence_refs": evidence,
                    "derivation": "activity_driven_deterministic"})
        pending.append(f"L6 {code} 由活动{a.get('code')}确定性细化：online/ai保守草案为否、知会与备注留空，需业务确认。")
    return {"schema": G3_L6_SCHEMA, "process_code": process_code, "l6_tasks": out,
            "assumptions_pending_confirmation": pending, "derivation": "activity_driven_deterministic"}


G3_BI_SCHEMA = "flow.expert.staged-bi-items/1.0"


def _l5_io_fields(act: Mapping[str, Any]) -> list[str]:
    """Unique L5 input/output field names declared in activity IO descriptors."""
    import re
    fields: list[str] = []
    for raw in list(act.get("inputs") or []) + list(act.get("outputs") or []):
        if not isinstance(raw, str):
            continue
        for part in raw.split("｜"):
            part = part.strip()
            if part.startswith("字段："):
                for name in re.split(r"[,，、;；]", part[3:]):
                    name = name.strip()
                    if name and name not in fields:
                        fields.append(name)
    return fields


def extract_bi_items(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                     activities: list[dict[str, Any]], *, feedback: str = "", research_context: str = "") -> dict[str, Any]:
    """G3 BI field batch; editable/required follow real GuardPolicy 是/否."""
    if not callable(completion_fn):
        raise StagedGenerationError("G3 BI需要completion_fn", code="G3_COMPLETION_MISSING")
    acts = {str(a.get("code")): a for a in (activities or []) if isinstance(a, dict) and a.get("code")}
    if not acts:
        raise StagedGenerationError("G3 BI需要已有activities", code="G3_ACTIVITIES_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"bi_items": {"type": "array", "items": {"type": "object", "properties": {
        "activity_code": {"type": "string"}, "page": {"type": "string"},
        "category": {"type": "string", "enum": ["业务逻辑字段", "分类逻辑字段"]},
        "field_name": {"type": "string"}, "field_desc": {"type": "string"}, "field_format": {"type": "string"},
        "editable": {"type": "string", "enum": ["是", "否"]}, "edit_method": {"type": "string"},
        "required": {"type": "string", "enum": ["是", "否"]}, "source_type": {"type": "string"},
        "source": {"type": "string"}, "remark": {"type": "string"}, "evidence_refs": arr}},
        "assumptions_pending_confirmation": arr}},
        "required": ["bi_items", "assumptions_pending_confirmation"]}
    schema["properties"]["bi_items"]["items"]["properties"]["activity_code"]["enum"] = sorted(acts)
    system = ("你是流程BI字段清单抽取器。只抽bi_items，不输出其它实体。输出小JSON："
              "{bi_items:[{activity_code:已有活动code,page,category,field_name,field_desc,field_format,"
              "editable:\"是\"或\"否\",edit_method,required:\"是\"或\"否\",source_type:\"新增\"或\"引用\"或空,"
              "source,remark,evidence_refs:[]}],assumptions_pending_confirmation:[]}。"
              "BI字段是用于流程运行监控、业务判断、审批控制的关键业务字段，不是把L5输入输出的每个表单列机械复刻。"
              "每个活动只设计1–4个关键BI字段（绝大多数活动默认1–2个，优先1个综合判断/结果字段；确有两个以上相互独立的关键控制/判断点才增加，最多4个，不得为凑数每活动都写满3–4个），必须基于该活动L5输入输出、证据和研究专业提炼；field_name应是业务判断/结果/关键信息语义，不得只罗列普通流水字段或照抄全部表单列；"
              "field_desc应专业解释该字段的业务含义/填写口径；editable/required只能精确输出“是”或“否”，"
              "来源无法判断时可按专业草案输出是/否并在pending注明待确认；source_type只允许新增/引用或空；"
              "其它内容来源不明留空并写待确认；不得以制度未逐字段列明为由返回空数组。"
              "category只能精确输出业务逻辑字段或分类逻辑字段二者之一，禁止输出基本信息/其它信息/业务逻辑字段-xxx等其它类别；"
              "字段设计应结合权威研究/行业最佳实践与本地知识/模板标准进行汇总分析；"
              "字段格式、编辑方式、是否必填/可编辑可选择专业草案值但必须在pending注明草案待确认；"
              "field_desc/field_name应使用专业业务语言，避免仅重复活动名；evidence_refs只引用真实id且至少1条。")
    act_blocks: list[str] = []
    for c, a in acts.items():
        fields = _l5_io_fields(a)
        if not fields:
            raise StagedGenerationError(f"活动{c}缺少L5输入输出字段清单，无法设计BI", code="G3_BI_L5_IO_FIELDS_REQUIRED", detail=c)
        act_blocks.append(f"{c}:{a['name']}\n  输入输出描述: IN={' || '.join(a.get('inputs') or [])} || OUT={' || '.join(a.get('outputs') or [])}"
                          f"\n  L5表单参考列(仅作素材，不要逐列复刻；BI应提炼1–4个关键业务字段): {','.join(fields)}")
    prompt = (f"目标流程code: {process_code}\n已有活动及L5输入输出字段合同:\n" + "\n".join(act_blocks)
              + "\n证据清单：\n" + "\n".join(lines))
    if research_context:
        system = system + "\n" + research_context + "\n必须把研究上下文中采用的专业字段设计/分类方法用于BI字段与category设计；采用结论保留来源编号，冲突或不确定写待确认。"
    if feedback:
        system = system + "\n上次校验失败，必须修正后重出：\n" + feedback
    raw = completion_fn(prompt, system, schema)
    if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
    obj = _parse_json_object(raw); items, pending = obj.get("bi_items"), obj.get("assumptions_pending_confirmation")
    if not isinstance(items, list) or not items: raise StagedGenerationError("G3 BI必须非空", code="G3_BI_EMPTY")
    if not isinstance(pending, list) or any(not isinstance(x, str) or not x.strip() for x in pending): raise StagedGenerationError("G3待确认格式无效", code="G3_PENDING_INVALID")
    from .model import stable_id
    out=[]; seen=set(); seen_fields=set()
    for i,b in enumerate(items,1):
        if not isinstance(b,dict): raise StagedGenerationError("G3 BI字段须对象", code="G3_BI_INVALID")
        ac=b.get("activity_code")
        if ac not in acts: raise StagedGenerationError("G3 BI引用未知活动", code="G3_ACTIVITY_REF_UNKNOWN")
        fn,fd=b.get("field_name"),b.get("field_desc")
        if not isinstance(fn,str) or not fn.strip() or not isinstance(fd,str) or not fd.strip(): raise StagedGenerationError("G3 BI缺字段名/描述", code="G3_BI_INCOMPLETE")
        for f in ("editable","required"):
            if b.get(f) not in ("是","否"): raise StagedGenerationError(f"G3 BI.{f}仅允许是/否", code="G3_BI_ENUM_INVALID")
        st=b.get("source_type","")
        if not isinstance(st,str) or st.strip() not in ("","新增","引用"): raise StagedGenerationError("G3 BI source_type仅允许新增/引用或空", code="G3_BI_FIELD_INVALID")
        refs=b.get("evidence_refs")
        if not isinstance(refs,list) or not refs or any(not isinstance(x,str) for x in refs): raise StagedGenerationError("G3 BI证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        refs,unknown=_normalize_evidence_refs(refs,index)
        if unknown or not refs: raise StagedGenerationError("G3 BI证据引用无效", code="G3_EVIDENCE_UNKNOWN")
        vals={}
        for f in ("page","category","field_format","edit_method","source","remark"):
            v=b.get(f,"")
            if not isinstance(v,str): raise StagedGenerationError("G3 BI文本字段须字符串", code="G3_BI_FIELD_INVALID")
            vals[f]=v.strip()
        if vals["category"] not in ("业务逻辑字段", "分类逻辑字段"):
            raise StagedGenerationError("G3 BI category只能是业务逻辑字段或分类逻辑字段", code="G3_BI_FIELD_INVALID",
                                        detail={"activity": ac, "field": fn.strip(), "category": vals["category"]})
        key=f"{ac}|{vals['page']}|{vals['category']}|{fn.strip()}"
        if key in seen or (ac, fn.strip()) in seen_fields: raise StagedGenerationError("G3 BI字段重复", code="G3_BI_DUPLICATE")
        seen.add(key); seen_fields.add((ac, fn.strip())); a=acts[ac]
        out.append({"id":stable_id(process_code,"bi",str(i)),"seq":i,"l5_ref":a["id"],"l5_name":a["name"],
                    "field_name":fn.strip(),"field_desc":fd.strip(),"editable":b["editable"],"required":b["required"],
                    "source_type":st.strip(),**vals,"evidence_refs":refs})
    covered_acts = {b.get("l5_ref") for b in out}
    missing_acts = [a["code"] for a in acts.values() if a["id"] not in covered_acts]
    if missing_acts:
        raise StagedGenerationError("部分活动没有BI字段覆盖", code="G3_BI_ACTIVITY_UNCOVERED", detail=missing_acts)
    counts = {}
    for b in out:
        counts[b["l5_ref"]] = counts.get(b["l5_ref"], 0) + 1
    too_many = {a["code"]: counts.get(a["id"], 0) for a in acts.values() if counts.get(a["id"], 0) > 4}
    if too_many:
        raise StagedGenerationError("BI每活动最多4个关键业务字段，禁止逐列复刻表单造成过密", code="G3_BI_TOO_MANY", detail=too_many)
    return {"schema": G3_BI_SCHEMA, "process_code": process_code, "bi_items": out,
            "assumptions_pending_confirmation": list(pending)}


def extract_bi_items_fieldwise(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                               act: Mapping[str, Any], *, research_context: str = "",
                               max_attempts: int = 2) -> dict[str, Any]:
    """Fallback for empty whole-activity BI: generate one compact contract per L5 field."""
    if not callable(completion_fn): raise StagedGenerationError("BI字段回退需要completion_fn", code="G3_COMPLETION_MISSING")
    fields = _l5_io_fields(act)[:4]
    if not fields: raise StagedGenerationError("活动缺L5输入输出字段清单", code="G3_BI_L5_IO_FIELDS_REQUIRED")
    lines = [f"[{b.get('evidence_id')}] {b.get('text','')}" for s in index.get("sources", []) for b in (s.get("blocks") or []) if b.get("evidence_id")]
    arr = {"type": "array", "items": {"type": "string"}}
    item_props = {"field_name": {"type": "string", "enum": fields}, "page": {"type": "string"},
        "category": {"type": "string", "enum": ["业务逻辑字段", "分类逻辑字段"]}, "field_desc": {"type": "string"},
        "field_format": {"type": "string"}, "editable": {"type": "string", "enum": ["是", "否"]},
        "edit_method": {"type": "string"}, "required": {"type": "string", "enum": ["是", "否"]},
        "source_type": {"type": "string", "enum": ["", "新增", "引用"]}, "source": {"type": "string"},
        "remark": {"type": "string"}, "evidence_refs": arr}
    schema = {"type": "object", "properties": {"bi_item": {"type": "object", "properties": item_props,
        "required": list(item_props)}, "assumptions_pending_confirmation": arr},
        "required": ["bi_item", "assumptions_pending_confirmation"]}
    system = ("你是流程BI单字段设计器。只针对给定活动的一个指定字段输出小JSON："
              "{bi_item:{field_name(必须逐字等于指定字段),page,category(只能是业务逻辑字段或分类逻辑字段),field_desc,field_format,"
              "editable只能为是或否,edit_method,required只能为是或否,source_type只能为空/新增/引用,source,remark,evidence_refs:[]},assumptions_pending_confirmation:[]}。"
              "field_desc必须专业说明该字段业务含义和填写口径；不得返回空对象/空数组；evidence_refs至少1条真实id；"
              "evidence_refs只引用下方清单真实id；字段来自给定活动L5输入输出字段合同，不得改名/新增。")
    if research_context: system += "\n" + research_context + "\n研究仅作字段设计/分类参考，冲突或不确定写remark或pending待确认。"
    out=[]; pending=[]; seen=set()
    from .model import stable_id
    for i, fn in enumerate(fields, 1):
        raw_item = None; last = None
        prompt = (f"目标流程code: {process_code}\n活动：{act.get('code')} {act.get('name')}\n"
                  f"活动说明：{act.get('description','')}\n输入：{' || '.join(act.get('inputs') or [])}\n输出：{' || '.join(act.get('outputs') or [])}\n"
                  f"当前必须设计且仅设计的字段：{fn}\n证据清单：\n" + "\n".join(lines))
        for attempt in range(1, max_attempts + 1):
            try:
                raw = completion_fn(prompt, system, schema)
                if isinstance(raw, Mapping): raw = json.dumps(raw, ensure_ascii=False)
                obj = _parse_json_object(raw); b = obj.get("bi_item")
                if not isinstance(b, dict) or not b: raise StagedGenerationError("BI单字段返回空", code="G3_BI_EMPTY")
                if b.get("field_name") != fn: raise StagedGenerationError("BI单字段名不符", code="G3_BI_FIELD_NOT_IN_L5_IO", detail={"expected": fn, "got": b.get("field_name")})
                if not isinstance(b.get("field_desc"), str) or not b["field_desc"].strip(): raise StagedGenerationError("BI缺field_desc", code="G3_BI_INCOMPLETE")
                if b.get("editable") not in ("是", "否") or b.get("required") not in ("是", "否"): raise StagedGenerationError("BI枚举无效", code="G3_BI_ENUM_INVALID")
                if b.get("source_type", "") not in ("", "新增", "引用"): raise StagedGenerationError("BI source_type无效", code="G3_BI_FIELD_INVALID")
                refs = b.get("evidence_refs")
                if not isinstance(refs, list) or not refs or any(not isinstance(x, str) for x in refs): raise StagedGenerationError("BI证据无效", code="G3_EVIDENCE_UNKNOWN")
                refs, unknown = _normalize_evidence_refs(refs, index)
                if unknown or not refs: raise StagedGenerationError("BI证据无效", code="G3_EVIDENCE_UNKNOWN")
                lists = {}
                for f in ("page", "category", "field_format", "edit_method", "source", "remark"):
                    v = b.get(f, "")
                    if not isinstance(v, str): raise StagedGenerationError("BI文本字段须字符串", code="G3_BI_FIELD_INVALID")
                    lists[f] = v.strip()
                if lists["category"] not in ("业务逻辑字段", "分类逻辑字段"):
                    raise StagedGenerationError("BI category须业务逻辑字段/分类逻辑字段", code="G3_BI_FIELD_INVALID")
                raw_item = {"id": stable_id(process_code, "bi", str(i)), "seq": i, "l5_ref": act["id"], "l5_name": act["name"],
                            "field_name": fn, "field_desc": b["field_desc"].strip(), "editable": b["editable"], "required": b["required"],
                            "source_type": b.get("source_type", ""), **lists, "evidence_refs": refs}
                pend = obj.get("assumptions_pending_confirmation")
                if isinstance(pend, list):
                    pending.extend(x for x in pend if isinstance(x, str) and x.strip() and x not in pending)
                break
            except Exception as raw_exc:
                last = _convert_model_exception(raw_exc)
                if str(getattr(last, "code", "")).startswith("SOURCE_COMPLETION_") and attempt >= max_attempts:
                    raise last from None
                if not str(getattr(last, "code", "")).startswith("SOURCE_COMPLETION_") and attempt >= max_attempts:
                    raise last from None
        if raw_item is None: raise last or StagedGenerationError("BI字段回退失败", code="G3_BI_EMPTY")
        key = (raw_item["l5_ref"], fn)
        if key in seen: raise StagedGenerationError("BI字段重复", code="G3_BI_DUPLICATE")
        seen.add(key); out.append(raw_item)
    return {"schema": G3_BI_SCHEMA, "process_code": process_code, "bi_items": out,
            "assumptions_pending_confirmation": list(dict.fromkeys(pending)), "derivation": "fieldwise_fallback"}


def extract_bi_items_per_activity(completion_fn: Any, index: Mapping[str, Any], process_code: str,
                                  activities: list[dict[str, Any]], *, max_attempts: int = 2,
                                  research_context: str = "") -> dict[str, Any]:
    """Fallback when whole-BI batch is empty/unstable: bounded retry per activity."""
    from .model import stable_id
    if not activities:
        raise StagedGenerationError("逐活动BI需要非空activities", code="G3_BI_ACTIVITIES_REQUIRED")
    merged: list[dict[str, Any]] = []
    pending: list[str] = []
    histories: dict[str, list[dict[str, Any]]] = {}
    seq = 0
    for act in activities:
        code = str(act.get("code") or "")
        hist = []; got = None; feedback = ""
        for attempt in range(1, max_attempts + 1):
            try:
                got = extract_bi_items(completion_fn, index, process_code, [act], feedback=feedback,
                                       research_context=research_context)
                hist.append({"attempt": attempt, "ok": True, "code": None, "feedback": feedback[:300]})
                break
            except StagedGenerationError as exc:
                hist.append({"attempt": attempt, "ok": False, "code": exc.code, "message": str(exc)[:200]})
                feedback = (f"上次活动{code}的BI返回错误{exc.code}: {str(exc)[:140]}。必须为该活动至少输出1个专业BI字段；"
                            "不得返回空数组；字段名/描述依据活动证据专业设计，不确定内容写待确认。")
        histories[code] = hist
        if got is None:
            raise StagedGenerationError(f"逐活动BI批次{code}失败: {hist[-1]['code']}", code=str(hist[-1]["code"]),
                                        detail={"activity": code, "attempts": hist})
        for b in got.get("bi_items") or []:
            seq += 1
            b["seq"] = seq
            b["id"] = stable_id(process_code, "bi", str(seq))
            merged.append(b)
        for x in got.get("assumptions_pending_confirmation") or []:
            if x not in pending:
                pending.append(x)
    return {"schema": G3_BI_SCHEMA, "process_code": process_code, "bi_items": merged,
            "assumptions_pending_confirmation": pending, "derivation": "per_activity_fallback",
            "per_activity_attempts": histories}


def derive_flow_graph(process_code: str, activities: list[dict[str, Any]],
                      scenes: list[dict[str, Any]] | None = None, *,
                      roles: list[dict[str, Any]] | None = None,
                      kcps: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Compatibility wrapper around the single activity-order + I/O derivation.

    ``scenes`` is accepted for old callers but is intentionally NOT used as an
    edge chain: scenarios describe scope/trigger/approval, not linear arrows.
    """
    from .model import FlowGraphDerivationError, derive_activity_flow_graph
    try:
        return derive_activity_flow_graph(process_code, activities, roles=roles, kcps=kcps)
    except FlowGraphDerivationError as exc:
        raise StagedGenerationError(str(exc), code=exc.code) from None


G4_CANDIDATE_SCHEMA = "flow.expert.staged-assembled-candidate/1.0"


def assemble_staged_candidate(*, skeleton: Mapping[str, Any], roles_part: Mapping[str, Any],
                              activities_part: Mapping[str, Any], scenes_part: Mapping[str, Any],
                              kcps_part: Mapping[str, Any], ppis_part: Mapping[str, Any],
                              metrics_part: Mapping[str, Any], l6_part: Mapping[str, Any],
                              bi_part: Mapping[str, Any], br_part: Mapping[str, Any],
                              flow_part: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """G4 deterministic assembly into the single FlowModel contract.

    Only structural reverse-links are derived (same activity / PPI source).
    No business text is invented; absent L6/BI remain absent and are reported.
    """
    import copy as _copy
    from .model import MODEL_SCHEMA
    roles = _clean(_copy.deepcopy(list(roles_part.get("roles") or [])), "role")
    activities = _clean(_copy.deepcopy(list(activities_part.get("activities") or [])), "activity")
    scenes = _clean(_copy.deepcopy(list(scenes_part.get("scenes") or [])), "scene")
    kcps = _clean(_copy.deepcopy(list(kcps_part.get("kcps") or [])), "kcp")
    ppis = _clean(_copy.deepcopy(list(ppis_part.get("ppis") or [])), "ppi")
    metrics = _clean(_copy.deepcopy(list(metrics_part.get("metrics") or [])), "metric")
    l6 = _clean(_copy.deepcopy(list(l6_part.get("l6_tasks") or [])), "l6_task")
    bi = _clean(_copy.deepcopy(list(bi_part.get("bi_items") or [])), "bi_item")
    br = _clean(_copy.deepcopy(list(br_part.get("business_rules") or [])), "business_rule")
    reverse = scenes_part.get("activity_scene_refs") or {}
    for a in activities:
        a["scenario_refs"] = list(reverse.get(a.get("code"), []))
    p_by_act: dict[str, list[dict[str, Any]]] = {}
    for p in ppis:
        p_by_act.setdefault(p.get("activity_ref", ""), []).append(p)
    for k in kcps:
        matched = p_by_act.get(k.get("activity_ref", ""), [])
        k["ppi_refs"] = [p["id"] for p in matched]
    for p in ppis:
        p["kcp_refs"] = [k["id"] for k in kcps if k.get("activity_ref") == p.get("activity_ref")]
    metric_by_ppi: dict[str, list[str]] = {}
    for m in metrics:
        if m.get("source_ppi_ref"):
            metric_by_ppi.setdefault(m["source_ppi_ref"], []).append(m["id"])
    for p in ppis:
        mids = metric_by_ppi.get(p["id"], [])
        p["metric_ref"] = mids[0] if mids else ""
    for t in l6:
        act = next((a for a in activities if a.get("id") == t.get("l5_ref")), None)
        t["scenario_refs"] = list(act.get("scenario_refs") or []) if act else []
    for r in br:
        applies = list(r.get("applies_to_activity_refs") or [])
        owner_act = applies[0] if applies else ""
        owner_l6 = next((t.get("id", "") for t in l6 if t.get("l5_ref") == owner_act), "")
        # Ownership is derived only from already extracted refs; never invent L6.
        r["owning_l5_ref"] = owner_act
        r["owning_l6_ref"] = owner_l6
    pending: list[str] = []
    for part in (skeleton, roles_part, activities_part, scenes_part, kcps_part, ppis_part,
                 metrics_part, l6_part, bi_part, br_part):
        for x in part.get("assumptions_pending_confirmation") or []:
            if isinstance(x, str) and x.strip() and x not in pending:
                pending.append(x)
    proc = _copy.deepcopy(dict(skeleton.get("process") or {}))
    # Preserve explicit external-interface/flowchart extras supplied by the
    # caller; never invent interfaces when none were confirmed.
    extras_out: dict[str, Any] = {}
    for container in (skeleton, skeleton.get("flowchart"), flow_part):
        if not isinstance(container, Mapping):
            continue
        cex = container.get("extras")
        if isinstance(cex, Mapping):
            fcex = cex.get("flowchart") if isinstance(cex.get("flowchart"), Mapping) else None
            for key, val in cex.items():
                if key == "flowchart" and fcex is not None:
                    continue
                extras_out.setdefault(key, _copy.deepcopy(val))
            if fcex is not None and isinstance(fcex.get("extras"), Mapping):
                for key, val in fcex["extras"].items():
                    extras_out.setdefault(key, _copy.deepcopy(val))
        chart = container if container is not skeleton else None
        if isinstance(chart, Mapping):
            cchart_ex = chart.get("extras") if isinstance(chart.get("extras"), Mapping) else {}
            for source in (chart, cchart_ex):
                if source.get("diagram_confirmed_interfaces") is not None:
                    extras_out.setdefault(
                        "diagram_confirmed_interfaces",
                        _copy.deepcopy(source["diagram_confirmed_interfaces"]),
                    )
        if container is skeleton:
            if skeleton.get("diagram_confirmed_interfaces") is not None:
                extras_out.setdefault(
                    "diagram_confirmed_interfaces",
                    _copy.deepcopy(skeleton["diagram_confirmed_interfaces"]),
                )
    proc_extras = proc.get("extras")
    if isinstance(proc_extras, Mapping) and proc_extras.get("diagram_confirmed_interfaces") is not None:
        extras_out.setdefault(
            "diagram_confirmed_interfaces",
            _copy.deepcopy(proc_extras["diagram_confirmed_interfaces"]),
        )
    if proc.get("diagram_confirmed_interfaces") is not None:
        extras_out.setdefault(
            "diagram_confirmed_interfaces",
            _copy.deepcopy(proc["diagram_confirmed_interfaces"]),
        )
        proc.setdefault("extras", {})["diagram_confirmed_interfaces"] = _copy.deepcopy(
            proc.pop("diagram_confirmed_interfaces")
        )
    candidate = {
        "schema_version": MODEL_SCHEMA, "process": proc, "roles": roles, "activities": activities,
        "scenes": scenes, "scene_columns": _copy.deepcopy(list(scenes_part.get("scene_columns") or [])),
        "kcps": kcps, "ppis": ppis, "metrics": metrics, "l6_tasks": l6, "bi_items": bi,
        "business_rules": br, "flow_nodes": list((flow_part or {}).get("nodes") or []),
        "flow_edges": list((flow_part or {}).get("edges") or []),
        "assumptions_pending_confirmation": pending, "scenario_elements": {}, "extras": extras_out,
        "meta": {},
    }
    return {"schema": G4_CANDIDATE_SCHEMA, "candidate": candidate, "staged_only": True,
            "gate_run": False, "applied": False, "delivered": False}


def _clean(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    for r in rows:
        r.pop("evidence_refs", None)
    return rows


def evaluate_staged_candidate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    """G5: run the one authoritative QualityGuard, never weaken it."""
    from .model import FlowModel
    from .quality_guard import QualityGuard
    from .policy import GuardPolicy
    model = FlowModel.from_dict(dict(candidate))
    report = QualityGuard(GuardPolicy.load_default()).check(model)
    violations = [v.to_dict() for v in list(report.violations)]
    summary: dict[str, dict[str, Any]] = {}
    for v in violations:
        rid = str(v.get("rule_id") or "<unknown>")
        slot = summary.setdefault(rid, {"count": 0, "by_entity": {}, "by_field": {}})
        slot["count"] += 1
        entity = str(v.get("entity_type") or "<unknown>")
        field = str(v.get("field") or "<unknown>")
        slot["by_entity"][entity] = slot["by_entity"].get(entity, 0) + 1
        slot["by_field"][field] = slot["by_field"].get(field, 0) + 1
    return {"ok": bool(report.ok and not report.count), "violation_count": report.count,
            "summary": summary,
            "violations": violations[:200]}


def run_staged_pipeline(completion_fn: Any, index: Mapping[str, Any], *, max_attempts: int = 2,
                        research_by_purpose: Mapping[str, str] | None = None) -> dict[str, Any]:
    """ADR-0003 orchestration: G1→G3→G4→G5, deterministic PPI-type metrics only.

    Any failed required batch raises StagedGenerationError; no partial candidate
    is returned as usable. No I/O and no writes happen here.
    """
    attempts: dict[str, Any] = {}
    research_by_purpose = dict(research_by_purpose or {})
    bi_research = str(research_by_purpose.get("bi_fields") or "")
    br_research = str(research_by_purpose.get("business_rules") or "")
    def batch(name: str, fn: Any) -> Any:
        try:
            out, hist = run_staged_batch(fn, max_attempts=max_attempts)
            attempts[name] = hist
            return out
        except StagedGenerationError as exc:
            attempts[name] = exc.detail.get("attempts") if isinstance(exc.detail, Mapping) else [{"code": exc.code}]
            raise StagedGenerationError(f"分阶段批次{name}失败: {exc.code}", code=exc.code,
                                        detail={"batch": name, "attempts": attempts}) from None
    sk = batch("g1", lambda: extract_skeleton(completion_fn, index))
    pc = sk["process"]["code"]
    ro = batch("roles", lambda: extract_roles(completion_fn, index, pc))
    ac = batch("activities", lambda: extract_activities(completion_fn, index, pc, ro["roles"]))
    sc = batch("scenes", lambda: extract_scenes(completion_fn, index, pc, ac["activities"]))
    kp = batch("kcps", lambda: extract_kcps(completion_fn, index, pc, ac["activities"], ro["roles"]))
    pp = batch("ppis", lambda: extract_ppis(completion_fn, index, pc, ac["activities"], ro["roles"], kcps=kp["kcps"]))
    # Policy invariant: every PPI must be paired to a real KCP. Do not invent
    # KCPs; retain only PPIs whose activity already owns a KCP and report the
    # dropped unanchored proposals for confirmation/improvement.
    kcp_activity_ids = {str(k.get("activity_ref") or "") for k in kp["kcps"]}
    kept_ppis = [p for p in pp["ppis"] if str(p.get("activity_ref") or "") in kcp_activity_ids]
    dropped_ppis = [str(p.get("code") or "") for p in pp["ppis"] if p not in kept_ppis]
    if not kept_ppis:
        raise StagedGenerationError("PPI均未锚定到真实KCP，不得生成孤岛指标", code="G3_PPI_WITHOUT_KCP")
    pp = {**pp, "ppis": kept_ppis,
          "assumptions_pending_confirmation": list(pp.get("assumptions_pending_confirmation") or [])
          + ([f"未锚定到真实KCP的PPI草案未纳入：{','.join(dropped_ppis)}"] if dropped_ppis else []),
          "dropped_unlinked_ppi_codes": dropped_ppis}
    me = batch("metrics_projection", lambda: derive_metrics_from_ppis(pc, pp))
    l6_hist: list[dict[str, Any]] = []
    l6: Any = None
    feedback = ""
    for attempt in range(1, max_attempts + 1):
        try:
            l6 = extract_l6_tasks(completion_fn, index, pc, ac["activities"], ro["roles"], feedback=feedback)
            l6_hist.append({"attempt": attempt, "ok": True, "code": None, "feedback": feedback[:300]})
            break
        except StagedGenerationError as exc:
            l6_hist.append({"attempt": attempt, "ok": False, "code": exc.code,
                            "message": str(exc)[:200], "detail": exc.detail})
            if exc.code == "G3_L6_ACTIVITY_UNCOVERED":
                feedback = ("上次返回缺少以下活动的L6任务覆盖：" + ",".join(str(x) for x in (exc.detail or []))
                            + "。本次必须为每个活动至少设计1条专业L6任务，不得省略。")
            elif exc.code == "G3_L6_EMPTY":
                feedback = "上次返回空数组。本次必须为每个活动至少设计1条专业L6任务，不得返回空数组。"
            else:
                feedback = f"上次错误{exc.code}: {str(exc)[:160]}。必须修正并满足此前全部schema/引用/枚举要求。"
    attempts["l6_tasks"] = l6_hist
    if l6 is None:
        try:
            l6 = derive_l6_tasks_from_activities(pc, ac["activities"], ro["roles"])
            attempts["l6_tasks_deterministic_fallback"] = {"used": True, "tasks": len(l6["l6_tasks"])}
        except StagedGenerationError as exc:
            last = l6_hist[-1]
            raise StagedGenerationError(f"分阶段批次l6_tasks失败: {last['code']}；确定性兜底失败: {exc.code}",
                                        code=exc.code, detail={"batch": "l6_tasks", "attempts": attempts}) from None
    br = batch("business_rules", lambda: extract_business_rules(completion_fn, index, pc, ac["activities"],
                kcps=kp["kcps"], l6_tasks=l6["l6_tasks"], research_context=br_research))
    bi_hist: list[dict[str, Any]] = []
    bi: Any = None
    feedback = ""
    for attempt in range(1, max_attempts + 1):
        try:
            bi = extract_bi_items(completion_fn, index, pc, ac["activities"], feedback=feedback,
                                  research_context=bi_research)
            bi_hist.append({"attempt": attempt, "ok": True, "code": None, "feedback": feedback[:300]})
            break
        except StagedGenerationError as exc:
            bi_hist.append({"attempt": attempt, "ok": False, "code": exc.code,
                            "message": str(exc)[:200], "detail": exc.detail})
            if exc.code == "G3_BI_ACTIVITY_UNCOVERED":
                feedback = ("上次返回缺少以下活动的BI字段覆盖：" + ",".join(str(x) for x in (exc.detail or []))
                            + "。本次必须为每个已有活动至少设计1个专业BI字段，不得省略任何活动。")
            elif exc.code == "G3_BI_EMPTY":
                feedback = "上次返回空数组。本次必须为每个已有活动至少设计1个专业BI字段，不得返回空数组。"
            else:
                feedback = f"上次错误{exc.code}: {str(exc)[:160]}。必须修正并满足此前全部schema/引用要求。"
    attempts["bi_items"] = bi_hist
    if bi is None:
        try:
            bi = extract_bi_items_per_activity(completion_fn, index, pc, ac["activities"], max_attempts=max_attempts,
                                               research_context=bi_research)
            attempts["bi_items_per_activity"] = {k: len(v) for k, v in bi["per_activity_attempts"].items()}
        except StagedGenerationError as exc:
            last = bi_hist[-1]
            raise StagedGenerationError(f"分阶段批次bi_items失败: {last['code']}；逐活动回退失败: {exc.code}",
                                        code=exc.code, detail={"batch": "bi_items", "attempts": attempts,
                                                              "fallback": exc.detail}) from None
    candidate = assemble_staged_candidate(skeleton=sk, roles_part=ro, activities_part=ac, scenes_part=sc,
                                           kcps_part=kp, ppis_part=pp, metrics_part=me, l6_part=l6,
                                           bi_part=bi, br_part=br)
    evaluation = evaluate_staged_candidate(candidate["candidate"])
    return {"schema": "flow.expert.staged-pipeline-result/1.0", "ok": evaluation["ok"],
            "process_code": pc, "attempts": attempts, "candidate": candidate,
            "evaluation": evaluation, "staged_only": True, "applied": False, "delivered": False,
            "research_context_provided": {"bi_fields": bool(bi_research), "business_rules": bool(br_research)}}


__all__ = [
    "SCHEMA", "G1_SCHEMA", "EvidenceIndexError", "StagedGenerationError",
    "build_evidence_index", "build_g1_request", "parse_g1_response", "extract_skeleton",
    "run_staged_batch",
    "G2_ROLES_SCHEMA", "extract_roles",
    "G2_SCENE_SEEDS_SCHEMA", "extract_scene_seeds",
    "map_activities_to_scenes",
    "extract_activity_skeletons", "detail_activity",
    "extract_bi_items_fieldwise",
    "refine_role_responsibilities",
    "G2_ACTIVITIES_SCHEMA", "extract_activities",
    "G2_SCENES_SCHEMA", "extract_scenes",
    "G3_KCP_SCHEMA", "extract_kcps",
    "G3_PPI_SCHEMA", "extract_ppis",
    "G3_METRICS_SCHEMA", "extract_metrics",
    "derive_metrics_from_ppis",
    "G3_BR_SCHEMA", "extract_business_rules",
    "G3_L6_SCHEMA", "extract_l6_tasks",
    "derive_l6_tasks_from_activities",
    "G3_BI_SCHEMA", "extract_bi_items",
    "extract_bi_items_per_activity",
    "G4_CANDIDATE_SCHEMA", "assemble_staged_candidate", "evaluate_staged_candidate",
    "derive_flow_graph",
    "run_staged_pipeline",
]
