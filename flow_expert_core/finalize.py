"""FinalSnapshot finalization: confirmation gate → resolve active comments →
immutable FinalSnapshot → knowledge record generated ONLY from the snapshot →
freeze marker that blocks ordinary refresh writes.

This implements the D11-05 / PRD 5.4-5.5 requirements that were previously an
``UNSUPPORTED_FINALIZE`` placeholder:

  * finalize is refused (zero online writes) without explicit user /
    business-owner confirmation + evidence; AI self-confirmation is rejected;
  * with a valid confirmation all active review comments are resolved on the
    platform (``is_solved=true``; the platform has no delete API), and the
    readback after the writes must show ``active=0``;
  * a ``FinalSnapshot`` (clean document text + chapter list + template/standard
    version + doc link + tags + comment archive + confirmation record) is
    persisted as an immutable JSON with a SHA-256 over its canonical body;
  * the knowledge record (``FinalKnowledgeRecord``) is built ONLY from the
    FinalSnapshot (原文+链接+模板/规范版本+哈希+标签) and read back/verified;
  * a freeze marker is written; ``OnlineReviewService.sync_comments`` checks
    it (``freeze_dir``) and refuses ordinary refresh writes after sealing —
    changes require a new process version with a new explicit confirmation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .model import canonical_json
from .online_review import FrozenDocumentError, OnlineReviewService
from .review import FinalizeConfirmation, plan_comments

__all__ = [
    "FinalizeService",
    "FinalizeError",
    "build_knowledge_record",
    "verify_snapshot_file",
    "verify_kb_record",
    "FINAL_SNAPSHOT_SCHEMA",
    "FINAL_KB_SCHEMA",
]

FINAL_SNAPSHOT_SCHEMA = "flow.expert.final-snapshot/1.0"
FINAL_KB_SCHEMA = "flow.expert.final-knowledge/1.0"
FINALIZE_RESULT_SCHEMA = "flow.expert.finalize-result/1.0"
DOC_HASH_PREFIX_LEN = 8
CONTENT_HASH_PREFIX_LEN = 12


class FinalizeError(RuntimeError):
    def __init__(self, message: str, *, stage: str = "finalize", reason: str = "FINALIZE_FAILED",
                 hint: str = "检查确认记录、文档与评论状态后重试"):
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint


def _now() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _snapshot_hash(body: Mapping[str, Any]) -> str:
    return _sha256_text(canonical_json(dict(body)))


def _record_hash(body: Mapping[str, Any]) -> str:
    return _sha256_text(canonical_json(dict(body)))


def verify_snapshot_file(path: str | Path) -> dict[str, Any]:
    """Recompute the immutable snapshot hash from the file body."""
    p = Path(path)
    try:
        data = _read_json(p)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}", "path": str(p)}
    if not isinstance(data, dict):
        return {"ok": False, "error": "snapshot_not_object", "path": str(p)}
    stored = str(data.get("snapshot_sha256") or "")
    body = {k: v for k, v in data.items() if k != "snapshot_sha256"}
    actual = _snapshot_hash(body)
    return {
        "ok": bool(stored and stored == actual),
        "snapshot_id": data.get("snapshot_id"),
        "snapshot_sha256": stored,
        "recomputed_sha256": actual,
        "tampered": bool(stored and stored != actual),
        "path": str(p),
    }


def build_knowledge_record(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build the knowledge record ONLY from a FinalSnapshot (R-KB-01 / D11-05).

    The record carries 原文 + 链接 + 模板/规范版本 + 哈希 + 标签 and the source
    snapshot id/hash, so a record can never be minted from an unsealed draft.
    """
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != FINAL_SNAPSHOT_SCHEMA:
        raise FinalizeError("知识库记录只能从 FinalSnapshot 生成", reason="KB_SOURCE_NOT_FINAL_SNAPSHOT")
    sid = str(snapshot.get("snapshot_id") or "")
    shash = str(snapshot.get("snapshot_sha256") or "")
    content = snapshot.get("content") if isinstance(snapshot.get("content"), Mapping) else {}
    if not sid or not shash or not content.get("markdown"):
        raise FinalizeError("FinalSnapshot 缺少 snapshot_id/哈希/原文，拒绝生成知识记录", reason="KB_SOURCE_INCOMPLETE")
    if not snapshot.get("template_version") or not snapshot.get("standard_version"):
        raise FinalizeError("FinalSnapshot 缺少模板/规范版本，拒绝生成知识记录", reason="KB_SOURCE_VERSIONS_MISSING")
    body: dict[str, Any] = {
        "schema": FINAL_KB_SCHEMA,
        "record_id": f"KB-{sid}",
        "source": "FinalSnapshot",
        "snapshot_id": sid,
        "snapshot_sha256": shash,
        "flow_key": snapshot.get("flow_key"),
        "flow_title": snapshot.get("flow_title"),
        "doc_url": snapshot.get("doc_url"),
        "original_text": content.get("markdown"),
        "content_sha256": content.get("content_sha256"),
        "template_version": snapshot.get("template_version"),
        "standard_version": snapshot.get("standard_version"),
        "tags": list(snapshot.get("tags") or []),
        "finalized_at": snapshot.get("finalized_at"),
        "created_from_snapshot_at": snapshot.get("finalized_at"),
    }
    body["record_sha256"] = _record_hash(body)
    return body


def verify_kb_record(kb_path: str | Path, snapshot_path: str | Path) -> dict[str, Any]:
    """Verify a knowledge record against its FinalSnapshot file."""
    kp, sp = Path(kb_path), Path(snapshot_path)
    try:
        rec = _read_json(kp)
        snap = _read_json(sp)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    if not isinstance(rec, dict) or not isinstance(snap, dict):
        return {"ok": False, "error": "not_object"}
    stored = str(rec.get("record_sha256") or "")
    body = {k: v for k, v in rec.items() if k != "record_sha256"}
    checks = {
        "record_hash_ok": bool(stored and stored == _record_hash(body)),
        "source_is_final_snapshot": rec.get("source") == "FinalSnapshot" and rec.get("schema") == FINAL_KB_SCHEMA,
        "snapshot_id_matches": rec.get("snapshot_id") == snap.get("snapshot_id"),
        "snapshot_hash_matches": rec.get("snapshot_sha256") == snap.get("snapshot_sha256"),
        "content_hash_matches": rec.get("content_sha256") == (snap.get("content") or {}).get("content_sha256"),
        "text_matches": rec.get("original_text") == (snap.get("content") or {}).get("markdown"),
        "versions_present": bool(rec.get("template_version") and rec.get("standard_version")),
        "link_present": bool(rec.get("doc_url")),
        "tags_present": isinstance(rec.get("tags"), list),
    }
    return {"ok": all(checks.values()), "checks": checks, "record_id": rec.get("record_id"),
            "snapshot_id": rec.get("snapshot_id"), "record_sha256": stored, "snapshot_sha256": rec.get("snapshot_sha256")}


class FinalizeService:
    """Real finalize: confirmation gate + resolve + FinalSnapshot + KB + freeze."""

    def __init__(
        self,
        service: OnlineReviewService,
        *,
        snapshot_dir: str | Path,
        kb_dir: str | Path | None = None,
        flow_key: str = "",
        template_version: str = "",
        standard_version: str = "",
        tags: Sequence[str] = (),
        freeze_dir: str | Path | None = None,
        clock: Callable[[], str] | None = None,
    ):
        self.service = service
        self.snapshot_dir = Path(snapshot_dir)
        self.kb_dir = Path(kb_dir) if kb_dir is not None else self.snapshot_dir / "kb"
        self.flow_key = str(flow_key or "").strip()
        self.template_version = str(template_version or "").strip()
        self.standard_version = str(standard_version or "").strip()
        self.tags = [str(t) for t in tags]
        self.freeze_dir = Path(freeze_dir) if freeze_dir is not None else self.snapshot_dir / "freeze"
        self._wall_clock = clock or _now

    def _now(self) -> str:
        return str(self._wall_clock())

    def _marker_path(self, doc_token: str) -> Path:
        key = hashlib.sha256(doc_token.encode("utf-8")).hexdigest()[:16]
        return self.freeze_dir / f"{key}.json"

    def freeze_status(self) -> dict[str, Any] | None:
        p = self._marker_path(self.service.doc_token)
        if not p.is_file():
            return None
        try:
            data = _read_json(p)
        except Exception:  # noqa: BLE001
            raise FinalizeError("封板标记无法解析", reason="FREEZE_MARKER_INVALID") from None
        if isinstance(data, dict) and data.get("doc_token") == self.service.doc_token:
            return data
        return None

    def guard_refresh(self) -> None:
        marker = self.freeze_status()
        if marker is not None:
            raise FrozenDocumentError(
                f"文档已封板（snapshot={marker.get('snapshot_id')}），普通刷新不得改写",
                stage="freeze", reason="FINAL_SNAPSHOT_FROZEN",
                hint="该文档已封板并冻结 FinalSnapshot；普通刷新零写入。修改需新版本流程并经用户确认后重新封板。",
            )

    @staticmethod
    def _blocked(code: str, hint: str, *, blockers: list[str] | None = None, gate: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {
            "schema": FINALIZE_RESULT_SCHEMA, "ok": False, "status": "blocked", "stage": "finalize",
            "error_code": code, "reason": code, "hint": hint,
            "blockers": list(blockers or []), "gate": dict(gate or {}),
            "online_writes": 0, "write_calls": 0, "applied": False, "delivered": False,
            "confirmation_valid": False, "confirmation_recorded": False,
            "resolved_count": 0, "active_comments_after": None, "active_before": None,
            "snapshot_id": None, "snapshot_hash": None, "snapshot_verified": False,
            "kb_record_id": None, "kb_readback_verified": False,
        }

    def finalize(
        self,
        confirmation: FinalizeConfirmation | Mapping[str, Any] | None = None,
        *,
        confirm_evidence: str = "",
        sections: Sequence[Any] | None = None,
        template_version: str | None = None,
        standard_version: str | None = None,
        tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        # ---- 1) confirmation gate (no online write before it passes) -------
        raw_evidence = str(confirm_evidence or "")
        if isinstance(confirmation, Mapping):
            conf_map: dict[str, Any] = dict(confirmation)
            raw_evidence = raw_evidence or str(conf_map.get("confirm_evidence") or conf_map.get("evidence") or "")
        elif isinstance(confirmation, FinalizeConfirmation):
            conf_map = {
                "confirmed": bool(confirmation.confirmed),
                "confirmed_by": confirmation.confirmed_by,
                "role": confirmation.role,
                "confirmed_at": confirmation.confirmed_at,
            }
        elif confirmation is None:
            conf_map = {}
        else:
            return self._blocked("CONFIRMATION_INVALID", "确认对象必须是 FinalizeConfirmation 或映射；零在线写入")
        gate_plan = plan_comments([], (), conf_map or None, finalize=True)
        gate = gate_plan.to_dict()
        blockers = list(gate.get("blockers") or [])
        if not conf_map or conf_map.get("confirmed") is not True:
            return self._blocked(
                "USER_CONFIRMATION_REQUIRED",
                "封板必须由用户/业务负责人显式确认（confirmed=true + confirmed_by + confirm_evidence）；当前未确认，零在线写入",
                blockers=blockers or ["user_confirmation_required"], gate=gate)
        if "ai_cannot_finalize" in blockers:
            return self._blocked("AI_CANNOT_FINALIZE",
                                 "AI/助手不能替用户封板；必须由真实用户或业务负责人确认。零在线写入", blockers=blockers, gate=gate)
        if not gate_plan.can_finalize:
            role = str(conf_map.get("role") or "").strip()
            by = str(conf_map.get("confirmed_by") or "").strip()
            if role not in ("user", "business_owner", "用户", "业务定稿人", "定稿人", "business owner") or not by:
                return self._blocked("CONFIRMATION_INVALID",
                                     "确认角色仅允许 user 或 business_owner 且 confirmed_by 非空；零在线写入",
                                     blockers=blockers, gate=gate)
            return self._blocked("CONFIRMATION_BLOCKED", "人工确认闸未通过；零在线写入", blockers=blockers, gate=gate)
        if not raw_evidence.strip():
            return self._blocked("CONFIRMATION_EVIDENCE_REQUIRED",
                                 "缺少 confirm_evidence（用户确认原文/工单/消息号）；确认不完整，零在线写入",
                                 blockers=blockers + ["confirm_evidence_required"], gate=gate)
        conf = dict(gate_plan.confirmation or {})
        conf["evidence"] = raw_evidence.strip()

        # ---- 2) already sealed → idempotent, no writes ---------------------
        marker = self.freeze_status()
        if marker is not None:
            snap_path = Path(str(marker.get("snapshot_path") or ""))
            snap = _read_json(snap_path) if snap_path.is_file() else {}
            kb_path = Path(str(marker.get("kb_path") or ""))
            kb = _read_json(kb_path) if kb_path.is_file() else {}
            return {
                "schema": FINALIZE_RESULT_SCHEMA, "ok": True, "status": "already_finalized",
                "stage": "finalize", "idempotent": True, "online_writes": 0, "write_calls": 0,
                "applied": False, "delivered": False, "confirmation_valid": True,
                "confirmation_recorded": True, "resolved_count": 0,
                "active_before": (snap.get("comments") or {}).get("active_before"),
                "active_comments_after": (snap.get("comments") or {}).get("active_after"),
                "snapshot_id": snap.get("snapshot_id") or marker.get("snapshot_id"),
                "snapshot_hash": snap.get("snapshot_sha256") or marker.get("snapshot_sha256"),
                "snapshot_path": str(snap_path), "snapshot_verified": verify_snapshot_file(snap_path).get("ok") if snap_path.is_file() else False,
                "kb_record_id": kb.get("record_id"), "kb_path": str(kb_path),
                "kb_readback_verified": verify_kb_record(kb_path, snap_path).get("ok") if kb_path.is_file() and snap_path.is_file() else False,
                "freeze_marker": str(self._marker_path(self.service.doc_token)),
                "note": "已封板；本次未执行任何在线写入，返回既有 FinalSnapshot/KB 指针",
            }

        # ---- 3) read current document for the clean snapshot ----------------
        doc = self.service.read_document()
        secs = list(sections) if sections is not None else list(doc.get("sections") or [])
        if not secs:
            return self._blocked("NO_SECTIONS", "文档未提取到章节，无法生成 FinalSnapshot；零在线写入")
        doc_meta = dict(doc.get("meta") or {})
        flow_title = str(self.service.flow_title or doc_meta.get("title") or "")

        # ---- 4) real resolve on the platform (validated confirmation only) ---
        sync = self.service.finalize(conf, sections=secs)
        resolved = [e for e in (sync.executed or []) if e.get("action") == "resolve" and e.get("status") == "resolved"]
        online_writes = len(resolved)
        active_after = sync.readback.get("active_count")
        if sync.status != "ok" or active_after != 0:
            return {
                "schema": FINALIZE_RESULT_SCHEMA, "ok": False, "status": "partial",
                "stage": "finalize_resolve", "error_code": "FINALIZE_RESOLVE_INCOMPLETE",
                "reason": "FINALIZE_RESOLVE_INCOMPLETE",
                "hint": "封板未能清零全部 active 批注；未生成 FinalSnapshot/知识记录，查看 needs_review/executed 后重试",
                "online_writes": online_writes, "write_calls": online_writes, "applied": False,
                "delivered": False, "confirmation_valid": True, "confirmation_recorded": True,
                "confirmation": conf, "resolved_count": len(resolved),
                "active_before": len(resolved), "active_comments_after": active_after,
                "needs_review": list(sync.needs_review or []),
                "executed": [e for e in (sync.executed or []) if e.get("action") == "resolve"],
                "snapshot_id": None, "snapshot_hash": None, "snapshot_verified": False,
                "kb_record_id": None, "kb_readback_verified": False,
            }

        # ---- 5) build immutable FinalSnapshot -------------------------------
        tv = str(template_version if template_version is not None else self.template_version)
        sv = str(standard_version if standard_version is not None else self.standard_version)
        tg = [str(t) for t in (tags if tags is not None else self.tags)]
        chapters = [
            {"order": getattr(s, "order", i), "chapter_key": getattr(s, "chapter_key", ""),
             "title": getattr(s, "title", ""), "text": getattr(s, "text", ""),
             "content_sha256": _sha256_text(getattr(s, "text", ""))}
            for i, s in enumerate(secs)
        ]
        markdown = "\n\n".join(f"## {c['title']}\n{c['text']}" for c in chapters)
        content_sha = _sha256_text(markdown)
        finalized_at = self._now()
        resolved_ids = [str(e.get("comment_id")) for e in resolved]
        state_threads = []
        for t in (sync.threads or []):
            try:
                state_threads.append(t.to_dict())
            except Exception:  # noqa: BLE001
                continue
        body: dict[str, Any] = {
            "schema": FINAL_SNAPSHOT_SCHEMA,
            "snapshot_version": 1,
            "flow_key": self.flow_key,
            "flow_title": flow_title,
            "doc_token": self.service.doc_token,
            "doc_url": self.service.doc_url,
            "doc_meta": {k: doc_meta.get(k) for k in ("title", "revision_id", "document_id") if k in doc_meta},
            "template_version": tv,
            "standard_version": sv,
            "tags": tg,
            "finalized_at": finalized_at,
            "finalized_by": "flow_expert_core.finalize.FinalizeService",
            "confirmation": conf,
            "content": {
                "markdown": markdown,
                "content_sha256": content_sha,
                "chapter_count": len(chapters),
                "chapters": chapters,
            },
            "comments": {
                "active_before": len(resolved),
                "active_after": int(active_after),
                "resolved_count": len(resolved),
                "resolved_comment_ids": resolved_ids,
                "archive_note": "平台无删除/追评 API 时以 is_solved=true 归档；active=0 即清洁版",
                "threads": state_threads,
                "executed": [e for e in (sync.executed or []) if e.get("action") == "resolve"],
            },
        }
        doc_digest_prefix = hashlib.sha256(self.service.doc_token.encode("utf-8")).hexdigest()[:DOC_HASH_PREFIX_LEN]
        content_prefix = content_sha[:CONTENT_HASH_PREFIX_LEN]
        snapshot_id = "-".join(("FS", self.flow_key or "flow", doc_digest_prefix, content_prefix))
        body["snapshot_id"] = snapshot_id
        snap_hash = _snapshot_hash(body)
        snapshot = {**body, "snapshot_sha256": snap_hash}
        snapshots_dir = self.snapshot_dir / "snapshots"
        snap_path = snapshots_dir / f"{snapshot_id}.json"
        if snap_path.is_file():
            existing = _read_json(snap_path)
            if isinstance(existing, dict) and existing.get("snapshot_sha256") == snap_hash:
                snapshot = existing
            else:
                return {
                    "schema": FINALIZE_RESULT_SCHEMA, "ok": False, "status": "failed",
                    "stage": "finalize_snapshot", "error_code": "SNAPSHOT_IMMUTABLE_CONFLICT",
                    "reason": "SNAPSHOT_IMMUTABLE_CONFLICT", "hint": "同一 snapshot_id 已存在不同内容；拒绝覆盖不可变快照",
                    "online_writes": online_writes, "write_calls": online_writes,
                    "resolved_count": len(resolved), "active_comments_after": int(active_after),
                    "snapshot_id": snapshot_id, "snapshot_hash": None, "snapshot_verified": False,
                    "kb_record_id": None, "kb_readback_verified": False,
                }
        _atomic_write_json(snap_path, snapshot)
        snap_check = verify_snapshot_file(snap_path)
        index_path = self.snapshot_dir / "index.json"
        index = _read_json(index_path) if index_path.is_file() else {"schema": "flow.expert.final-snapshot-index/1.0", "snapshots": []}
        entries = [e for e in (index.get("snapshots") or []) if e.get("snapshot_id") != snapshot_id]
        entries.append({
            "snapshot_id": snapshot_id, "snapshot_sha256": snap_hash,
            "flow_key": self.flow_key, "flow_title": flow_title,
            "doc_token": self.service.doc_token, "doc_url": self.service.doc_url,
            "template_version": tv, "standard_version": sv,
            "content_sha256": content_sha, "finalized_at": finalized_at,
            "confirmation": conf, "path": str(snap_path),
        })
        index["snapshots"] = entries
        index["updated_at"] = finalized_at
        _atomic_write_json(index_path, index)
        _atomic_write_json(self.snapshot_dir / "latest.json", {
            "snapshot_id": snapshot_id, "snapshot_sha256": snap_hash,
            "snapshot_path": str(snap_path), "flow_key": self.flow_key, "updated_at": finalized_at,
        })

        # ---- 6) knowledge record ONLY from the FinalSnapshot ---------------
        kb_record = build_knowledge_record(snapshot)
        kb_record_path = self.kb_dir / "records" / f"{kb_record['record_id']}.json"
        _atomic_write_json(kb_record_path, kb_record)
        kb_index_path = self.kb_dir / "kb_index.json"
        kb_index = _read_json(kb_index_path) if kb_index_path.is_file() else {"schema": "flow.expert.final-kb-index/1.0", "records": []}
        recs = [r for r in (kb_index.get("records") or []) if r.get("record_id") != kb_record["record_id"]]
        recs.append({
            "record_id": kb_record["record_id"], "snapshot_id": snapshot_id,
            "snapshot_sha256": snap_hash, "record_sha256": kb_record["record_sha256"],
            "flow_title": flow_title, "doc_url": self.service.doc_url, "path": str(kb_record_path),
            "template_version": tv, "standard_version": sv, "tags": tg, "finalized_at": finalized_at,
        })
        kb_index["records"] = recs
        kb_index["updated_at"] = finalized_at
        _atomic_write_json(kb_index_path, kb_index)
        kb_readback = verify_kb_record(kb_record_path, snap_path)
        kb_rb = _read_json(kb_record_path) if kb_record_path.is_file() else {}

        # ---- 7) freeze marker blocks ordinary refresh -----------------------
        _atomic_write_json(self._marker_path(self.service.doc_token), {
            "schema": "flow.expert.final-freeze/1.0",
            "doc_token": self.service.doc_token, "doc_url": self.service.doc_url,
            "flow_key": self.flow_key, "flow_title": flow_title,
            "snapshot_id": snapshot_id, "snapshot_sha256": snap_hash,
            "snapshot_path": str(snap_path), "kb_path": str(kb_record_path),
            "kb_record_id": kb_record["record_id"], "sealed_at": finalized_at,
            "status": "sealed",
        })

        return {
            "schema": FINALIZE_RESULT_SCHEMA, "ok": True, "status": "finalized", "stage": "finalize",
            "online_writes": online_writes, "write_calls": online_writes, "applied": True, "delivered": False,
            "confirmation_valid": True, "confirmation_recorded": True, "confirmation": conf,
            "resolved_count": len(resolved), "resolved_comment_ids": resolved_ids,
            "active_before": len(resolved), "active_comments_after": int(active_after),
            "readback_active": int(active_after), "readback_verification": sync.readback.get("verification"),
            "snapshot_id": snapshot_id, "snapshot_hash": snap_hash, "snapshot_path": str(snap_path),
            "snapshot_verified": bool(snap_check.get("ok")), "snapshot_check": snap_check,
            "snapshot_index_path": str(index_path),
            "template_version": tv, "standard_version": sv, "tags": tg,
            "kb_record_id": kb_record["record_id"], "kb_path": str(kb_record_path),
            "kb_readback_verified": bool(kb_readback.get("ok")), "kb_readback": kb_readback,
            "kb_record_source": kb_rb.get("source"), "freeze_marker": str(self._marker_path(self.service.doc_token)),
            "finalized_at": finalized_at,
        }
