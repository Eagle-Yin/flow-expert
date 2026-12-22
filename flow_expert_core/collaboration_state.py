"""Versioned three-stage human-in-the-loop state (quality standards unchanged).

Stages differ only in scope: four-part initial draft, all non-support-file
content, then process support files. Each stage has its own real user
confirmation. Any change invalidates earlier confirmation. This module tracks
scope/confirmation, not final QualityGuard acceptance; final full gate remains
mandatory before freezing.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping

COLLAB_SCHEMA = "flow.expert.collaboration-state/2.0"
S0_INPUTS = "S0_inputs_ready"
S1_DRAFT = "S1_four_parts_for_user_review"
S2_ENRICH = "S2_four_parts_confirmed_awaiting_non_support"
S3_ENRICHED = "S3_non_support_for_user_review"
S4_SUPPORT = "S4_non_support_confirmed_awaiting_support_files"
S5_SUPPORT = "S5_support_files_for_user_review"
S6_CONFIRMED = "S6_final_user_confirmed_awaiting_full_gate"
S7_FROZEN = "S7_frozen"
INITIAL_REQUIRED_PARTS = (
    "business_definition", "scenario_list", "activity_descriptions",
    "flowchart", "qc_evaluation",
)
NEXT_ACTIONS = {
    S0_INPUTS: "基于既有输入生成四部分初稿及按最终规范的范围质检。",
    S1_DRAFT: "请按最终质量与文件规范审阅四部分初稿并调整；明确确认后进入非支撑内容补全。",
    S2_ENRICH: "按您确认的四部分，补全除流程支撑文件外的全部内容并做范围内完整质检。",
    S3_ENRICHED: "请审阅非支撑内容补全版与质检，可继续调整；明确确认后才编写流程支撑文件。",
    S4_SUPPORT: "按最终文件规范编写流程支撑文件，并同步质检评价。",
    S5_SUPPORT: "请审阅支撑文件与整体质检并人机协同调整；明确确认最终版后进入完整终稿门。",
    S6_CONFIRMED: "最终版已确认；仍须全量质量/文件规范验收通过后才允许封板。",
    S7_FROZEN: "当前版本已通过完整验收并冻结归档，任务结束。",
}


class CollaborationStateError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _content_hash(state: Mapping[str, Any]) -> str:
    return _digest({"draft": state.get("draft"), "confirmed_fields": state.get("confirmed_fields", {}),
                    "enriched": state.get("enriched"), "support_files": state.get("support_files")})


def new_collaboration(process_code: str) -> dict[str, Any]:
    if not str(process_code or "").strip():
        raise CollaborationStateError("COLLAB_PROCESS_CODE_REQUIRED", "流程标识不能为空")
    return {
        "schema": COLLAB_SCHEMA, "process_code": str(process_code), "stage": S0_INPUTS,
        "version": 0, "draft": None, "enriched": None, "support_files": None,
        "online_document": None,
        "draft_sha256": None, "confirmed_fields": {}, "confirmation": None,
        "non_support_confirmation": None, "frozen": None, "history": [],
    }


def _require_stage(state: Mapping[str, Any], allowed: tuple[str, ...]) -> None:
    if state.get("stage") not in allowed:
        raise CollaborationStateError(
            "COLLAB_STAGE_INVALID", f"当前阶段{state.get('stage')}不允许此操作，允许:{allowed}")


def bind_online_document(state: Mapping[str, Any], *, document_token: str, template_hash_before: str,
                         template_hash_after: str, copy_proof: str) -> dict[str, Any]:
    """Bind the single template-created online copy before stage 1 draft submission."""
    _require_stage(state, (S0_INPUTS,))
    token, before, after, proof = (str(x or "").strip() for x in
                                   (document_token, template_hash_before, template_hash_after, copy_proof))
    if not token or not proof or not before or before != after:
        raise CollaborationStateError("COLLAB_ONLINE_DOCUMENT_INVALID",
                                      "必须绑定独立在线副本token、副本证明且模板前后哈希一致")
    out = copy.deepcopy(dict(state))
    out["online_document"] = {"document_token": token, "template_hash_before": before,
                              "template_hash_after": after, "copy_proof": proof,
                              "bound_at_version": out["version"]}
    out["history"].append({"version": out["version"], "kind": "online_document_bound"})
    return out


def _confirmed_by(confirmed_by: str, evidence: str) -> tuple[str, str]:
    confirmer = str(confirmed_by or "").strip()
    non_human = {"ai", "a.i.", "assistant", "model", "bot", "system", "机器人", "模型", "流程专家", "自动确认"}
    if not confirmer or confirmer.casefold() in non_human or not str(evidence or "").strip():
        raise CollaborationStateError("COLLAB_CONFIRMATION_REQUIRED", "确认人与确认证据必填，不得由AI自证")
    return confirmer, str(evidence)


def submit_initial_draft(state: Mapping[str, Any], *, parts: Mapping[str, Any], summary: str = "") -> dict[str, Any]:
    _require_stage(state, (S0_INPUTS,))
    if not state.get("online_document"):
        raise CollaborationStateError("COLLAB_ONLINE_DOCUMENT_REQUIRED", "阶段1初稿必须已绑定模板独立在线副本")
    missing = [name for name in INITIAL_REQUIRED_PARTS
               if not isinstance(parts.get(name), (dict, list, str)) or not parts.get(name)]
    if missing:
        raise CollaborationStateError("COLLAB_INITIAL_DRAFT_INCOMPLETE", "初稿缺少：" + ",".join(missing))
    out = copy.deepcopy(dict(state))
    out["draft"] = copy.deepcopy(dict(parts))
    out["draft_sha256"] = _content_hash(out)
    out["version"] += 1
    out["stage"] = S1_DRAFT
    out["history"].append({"version": out["version"], "kind": "four_part_draft", "summary": summary[:400]})
    return out


def confirm_four_parts(state: Mapping[str, Any], *, confirmed_by: str, evidence: str) -> dict[str, Any]:
    _require_stage(state, (S1_DRAFT,))
    if not state.get("online_document"):
        raise CollaborationStateError("COLLAB_ONLINE_DOCUMENT_REQUIRED", "确认四部分前必须已绑定唯一模板独立在线副本")
    who, proof = _confirmed_by(confirmed_by, evidence)
    out = copy.deepcopy(dict(state))
    out["confirmation"] = {"scope": "four_parts", "confirmed_by": who, "evidence": proof,
                           "version": out["version"], "draft_sha256": out.get("draft_sha256")}
    out["stage"] = S2_ENRICH
    out["history"].append({"version": out["version"], "kind": "user_confirmed_four_parts"})
    return out


def _apply_user_update(state: Mapping[str, Any], updates: list[Mapping[str, Any]], summary: str) -> dict[str, Any]:
    _require_stage(state, (S1_DRAFT, S2_ENRICH, S3_ENRICHED, S4_SUPPORT, S5_SUPPORT, S6_CONFIRMED))
    if not isinstance(updates, list) or not updates:
        raise CollaborationStateError("COLLAB_UPDATES_REQUIRED", "至少提供一条用户修改")
    for change in updates:
        if not isinstance(change, Mapping) or not str(change.get("path") or "").strip() or "value" not in change:
            raise CollaborationStateError("COLLAB_UPDATE_INVALID", "每条修改须含path与value")
    out = copy.deepcopy(dict(state))
    out["version"] += 1
    for change in updates:
        out["confirmed_fields"][str(change["path"])] = copy.deepcopy(change["value"])
    out["confirmation"] = None
    out["non_support_confirmation"] = None
    out["frozen"] = None
    out["stage"] = {S2_ENRICH: S1_DRAFT, S4_SUPPORT: S3_ENRICHED,
                    S6_CONFIRMED: S5_SUPPORT}.get(state.get("stage"), state.get("stage"))
    out["history"].append({"version": out["version"], "kind": "user_update",
                           "updates": copy.deepcopy(updates), "summary": summary[:400]})
    return out


def apply_user_update(state: Mapping[str, Any], *, updates: list[Mapping[str, Any]], summary: str = "") -> dict[str, Any]:
    out = _apply_user_update(state, updates, summary)
    out["draft_sha256"] = _content_hash(out)
    return out


def _set_json_pointer(target: Any, pointer: str, value: Any) -> None:
    if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise CollaborationStateError("COLLAB_UPDATE_INVALID", "修改路径必须是JSON Pointer（以/开头）")
    parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer.split("/")[1:]]
    current = target
    for part in parts[:-1]:
        if isinstance(current, list):
            if not part.isdigit() or int(part) >= len(current):
                raise CollaborationStateError("COLLAB_UPDATE_TARGET_MISSING", f"修改路径不存在:{pointer}")
            current = current[int(part)]
        elif isinstance(current, dict):
            if part not in current:
                raise CollaborationStateError("COLLAB_UPDATE_TARGET_MISSING", f"修改路径不存在:{pointer}")
            current = current[part]
        else:
            raise CollaborationStateError("COLLAB_UPDATE_TARGET_MISSING", f"修改路径不可达:{pointer}")
    last = parts[-1] if parts else ""
    if isinstance(current, list):
        if not last.isdigit() or int(last) >= len(current):
            raise CollaborationStateError("COLLAB_UPDATE_TARGET_MISSING", f"修改路径不存在:{pointer}")
        current[int(last)] = copy.deepcopy(value)
    elif isinstance(current, dict):
        if last not in current:
            raise CollaborationStateError("COLLAB_UPDATE_TARGET_MISSING", f"修改字段不存在，禁止新建路径:{pointer}")
        current[last] = copy.deepcopy(value)
    else:
        raise CollaborationStateError("COLLAB_UPDATE_TARGET_MISSING", f"修改路径不可达:{pointer}")


def apply_draft_updates(state: Mapping[str, Any], *, updates: list[Mapping[str, Any]], summary: str = "") -> dict[str, Any]:
    _require_stage(state, (S1_DRAFT, S2_ENRICH, S3_ENRICHED, S4_SUPPORT, S5_SUPPORT, S6_CONFIRMED))
    if not isinstance(updates, list) or not updates:
        raise CollaborationStateError("COLLAB_UPDATES_REQUIRED", "至少提供一条用户修改")
    patched = copy.deepcopy(state.get("draft"))
    if patched is None:
        raise CollaborationStateError("COLLAB_DRAFT_MISSING", "当前状态没有可修改的草案")
    for change in updates:
        if not isinstance(change, Mapping) or not str(change.get("path") or "").strip() or "value" not in change:
            raise CollaborationStateError("COLLAB_UPDATE_INVALID", "每条修改须含path与value")
        _set_json_pointer(patched, str(change["path"]), change["value"])
    out = _apply_user_update(state, updates, summary)
    out["draft"] = patched
    out["stage"] = S1_DRAFT
    out["enriched"] = None
    out["support_files"] = None
    out["draft_sha256"] = _content_hash(out)
    return out


def submit_enrichment(state: Mapping[str, Any], *, enriched: Mapping[str, Any], summary: str = "") -> dict[str, Any]:
    _require_stage(state, (S2_ENRICH,))
    if not isinstance(enriched, Mapping) or not enriched:
        raise CollaborationStateError("COLLAB_ENRICHMENT_REQUIRED", "补全内容不能为空")
    out = copy.deepcopy(dict(state))
    out["enriched"] = copy.deepcopy(dict(enriched))
    out["version"] += 1
    out["stage"] = S3_ENRICHED
    out["non_support_confirmation"] = None
    out["frozen"] = None
    out["draft_sha256"] = _content_hash(out)
    out["history"].append({"version": out["version"], "kind": "non_support_enrichment", "summary": summary[:400]})
    return out


def confirm_non_support(state: Mapping[str, Any], *, confirmed_by: str, evidence: str) -> dict[str, Any]:
    _require_stage(state, (S3_ENRICHED,))
    who, proof = _confirmed_by(confirmed_by, evidence)
    out = copy.deepcopy(dict(state))
    out["non_support_confirmation"] = {"scope": "all_except_support_files", "confirmed_by": who,
                                       "evidence": proof, "version": out["version"],
                                       "draft_sha256": out.get("draft_sha256")}
    out["stage"] = S4_SUPPORT
    out["history"].append({"version": out["version"], "kind": "user_confirmed_non_support"})
    return out


def submit_support_files(state: Mapping[str, Any], *, support_files: Mapping[str, Any], summary: str = "") -> dict[str, Any]:
    _require_stage(state, (S4_SUPPORT,))
    if not isinstance(support_files, Mapping) or not support_files:
        raise CollaborationStateError("COLLAB_SUPPORT_FILES_REQUIRED", "流程支撑文件不能为空")
    out = copy.deepcopy(dict(state))
    out["support_files"] = copy.deepcopy(dict(support_files))
    out["version"] += 1
    out["stage"] = S5_SUPPORT
    out["confirmation"] = None
    out["frozen"] = None
    out["draft_sha256"] = _content_hash(out)
    out["history"].append({"version": out["version"], "kind": "support_files_drafted", "summary": summary[:400]})
    return out


def confirm_final(state: Mapping[str, Any], *, confirmed_by: str, evidence: str) -> dict[str, Any]:
    _require_stage(state, (S5_SUPPORT,))
    who, proof = _confirmed_by(confirmed_by, evidence)
    out = copy.deepcopy(dict(state))
    out["confirmation"] = {"scope": "final_with_support_files", "confirmed_by": who, "evidence": proof,
                           "version": out["version"], "draft_sha256": out.get("draft_sha256")}
    out["stage"] = S6_CONFIRMED
    out["history"].append({"version": out["version"], "kind": "user_confirmed_final"})
    return out


def mark_frozen(state: Mapping[str, Any], *, frozen_snapshot_hash: str) -> dict[str, Any]:
    _require_stage(state, (S6_CONFIRMED,))
    confirmation = state.get("confirmation") or {}
    if (confirmation.get("scope") != "final_with_support_files"
            or confirmation.get("version") != state.get("version")
            or confirmation.get("draft_sha256") != state.get("draft_sha256")
            or not str(frozen_snapshot_hash or "").strip()):
        raise CollaborationStateError("COLLAB_FREEZE_NOT_CONFIRMED", "冻结必须绑定当前最终版本及用户确认哈希")
    # NOTE: caller entrypoints must additionally require the full final quality/file gate.
    out = copy.deepcopy(dict(state))
    out["frozen"] = {"version": out["version"], "draft_sha256": out["draft_sha256"],
                     "snapshot_hash": str(frozen_snapshot_hash)}
    out["stage"] = S7_FROZEN
    out["history"].append({"version": out["version"], "kind": "frozen"})
    return out


def next_action(state: Mapping[str, Any]) -> str:
    return NEXT_ACTIONS.get(str(state.get("stage") or ""), "状态无效，请重新读取流程草稿。")


def save_state(state: Mapping[str, Any], path: str | os.PathLike[str]) -> str:
    if state.get("schema") != COLLAB_SCHEMA or state.get("stage") not in NEXT_ACTIONS:
        raise CollaborationStateError("COLLAB_STATE_INVALID", "拒绝保存无效协同状态")
    _validate_online_binding(state)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return str(target)


def load_state(path: str | os.PathLike[str]) -> dict[str, Any]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CollaborationStateError("COLLAB_STATE_NOT_FOUND", "协同草稿状态不存在") from exc
    except (OSError, ValueError) as exc:
        raise CollaborationStateError("COLLAB_STATE_INVALID", "协同草稿状态无法读取或不是合法JSON") from exc
    if not isinstance(raw, dict) or raw.get("schema") != COLLAB_SCHEMA or raw.get("stage") not in NEXT_ACTIONS:
        raise CollaborationStateError("COLLAB_STATE_INVALID", "文件不是有效的协同状态")
    _validate_online_binding(raw)
    return raw


def _validate_online_binding(state: Mapping[str, Any]) -> None:
    if state.get("stage") == S0_INPUTS:
        return
    doc = state.get("online_document")
    if (not isinstance(doc, Mapping) or not str(doc.get("document_token") or "").strip()
            or not str(doc.get("copy_proof") or "").strip()
            or not str(doc.get("template_hash_before") or "").strip()
            or doc.get("template_hash_before") != doc.get("template_hash_after")):
        raise CollaborationStateError("COLLAB_ONLINE_DOCUMENT_REQUIRED", "非初始状态必须带合法唯一模板副本在线绑定")


__all__ = ["COLLAB_SCHEMA", "INITIAL_REQUIRED_PARTS", "CollaborationStateError",
           "new_collaboration", "bind_online_document", "submit_initial_draft", "confirm_four_parts",
           "apply_user_update", "apply_draft_updates", "submit_enrichment", "confirm_non_support",
           "submit_support_files", "confirm_final", "mark_frozen", "next_action",
           "save_state", "load_state"]
