# -*- coding: utf-8 -*-
"""Deterministic Feishu document right-side QA evaluation comment.

The pure-tool product never calls a model to write chapter review text.  It can
still publish the deterministic full-document quality verdict (the same static
evaluation returned in the receipt/reply) as one managed right-side comment
that mentions the current real user, and verify it by readback.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

QA_MARKER = "【流程专家质检评价】"
_MACHINE_CODE_RE = re.compile(
    r"评价校验码|校验码\s*[:：]|[0-9a-fA-F]{12,}|\b(?:sha256|md5|hash)\b", re.I)


class DocQualityCommentError(RuntimeError):
    """Raised when the managed QA comment cannot be created or verified."""


def build_doc_quality_comment(evaluation_text: str) -> tuple[str, str]:
    """Build the human-readable comment body plus an internal content hash.

    The returned hash is for backend idempotency/receipts only and is never
    embedded in the user-facing comment text.
    """
    body = " ".join(str(evaluation_text or "").split())
    if not body:
        raise DocQualityCommentError("静态质检评价为空，拒绝写入飞书文档质检评价")
    if _MACHINE_CODE_RE.search(body):
        raise DocQualityCommentError("静态质检评价包含校验码或机器摘要，拒绝写入飞书文档质检评价")
    digest = hashlib.sha256((QA_MARKER + "\n" + body).encode("utf-8")).hexdigest()[:12]
    text = f"{QA_MARKER}\n{body}"
    return text, digest


def _normalize_text(text: Any) -> str:
    return " ".join(str(text or "").split())


def _comment_texts(comment: Any) -> list[str]:
    if isinstance(comment, Mapping):
        texts = comment.get("texts") or []
        if texts:
            return [str(x) for x in texts]
        latest = comment.get("latest_text") or comment.get("first_text") or comment.get("content")
        return [str(latest)] if latest else []
    return [str(x) for x in (getattr(comment, "texts", ()) or ())]


def _comment_solved(comment: Any) -> bool:
    if isinstance(comment, Mapping):
        return bool(comment.get("is_solved"))
    return bool(getattr(comment, "is_solved", False))


def _comment_mentions(comment: Any) -> list[str]:
    if isinstance(comment, Mapping):
        return [str(x) for x in (comment.get("mentions") or [])]
    return [str(x) for x in (getattr(comment, "mentions", ()) or ())]


def _comment_id(comment: Any) -> str:
    if isinstance(comment, Mapping):
        return str(comment.get("comment_id") or "")
    return str(getattr(comment, "comment_id", "") or "")


def ensure_doc_quality_comment(
    gateway: Any,
    doc_token: str,
    evaluation_text: str,
    *,
    mention_open_id: str = "",
) -> dict[str, Any]:
    """Create/verify one right-side deterministic QA comment with @owner.

    Idempotent: an active comment whose human-readable marker + body matches
    the evaluation is reused (the content hash stays backend-only). Changed
    evaluations resolve old managed QA comments after the new one is verified,
    so the document keeps exactly one active QA evaluation.
    """
    if gateway is None or not callable(getattr(gateway, "create_comment", None)):
        raise DocQualityCommentError("评论网关不可用，不能写入飞书文档质检评价")
    if not callable(getattr(gateway, "list_comments", None)):
        raise DocQualityCommentError("评论网关缺少读取能力，无法回读验证质检评价")
    text, digest = build_doc_quality_comment(evaluation_text)
    expected_norm = _normalize_text(text)
    mention = str(mention_open_id or "").strip()
    existing = gateway.list_comments(doc_token)
    active_qa = [c for c in existing if not _comment_solved(c)
                 and any(QA_MARKER in t for t in _comment_texts(c))]
    for c in active_qa:
        if any(_normalize_text(t) == expected_norm for t in _comment_texts(c)):
            mentioned = bool(mention and mention in _comment_mentions(c))
            if mention and not mentioned:
                raise DocQualityCommentError("已有飞书文档质检评价评论未真实@当前用户")
            return {"ok": True, "created": False, "skipped": True, "reason": "same_content_exists",
                    "comment_id": _comment_id(c), "content_hash": digest,
                    "mention_open_id_sha256": hashlib.sha256(mention.encode("utf-8")).hexdigest()[:12] if mention else "",
                    "mention_verified": mentioned if mention else None, "readback_verified": True}
    if not mention:
        raise DocQualityCommentError("无法解析当前真实用户，拒绝创建未@用户的飞书文档质检评价")
    new_id = str(gateway.create_comment(doc_token, text, mention_open_id=mention) or "").strip()
    if not new_id:
        raise DocQualityCommentError("飞书文档质检评价创建未返回评论编号")
    after = gateway.list_comments(doc_token)
    found = next((c for c in after if _comment_id(c) == new_id), None)
    if found is None:
        raise DocQualityCommentError("飞书文档质检评价创建后回读不到评论")
    if _comment_solved(found):
        raise DocQualityCommentError("新建飞书文档质检评价评论回读为已解决状态")
    if not any(_normalize_text(t) == expected_norm for t in _comment_texts(found)):
        raise DocQualityCommentError("飞书文档质检评价评论回读内容不一致")
    if mention not in _comment_mentions(found):
        raise DocQualityCommentError("飞书文档质检评价评论回读未保留真实@当前用户")
    resolved_old: list[str] = []
    resolver = getattr(gateway, "resolve_comment", None)
    if callable(resolver):
        for c in active_qa:
            cid = _comment_id(c)
            if cid and cid != new_id:
                try:
                    resolver(doc_token, cid)
                    resolved_old.append(cid)
                except Exception as exc:  # noqa: BLE001
                    raise DocQualityCommentError(
                        f"旧飞书文档质检评价评论未能解决({cid})：{exc}") from None
    return {"ok": True, "created": True, "skipped": False, "comment_id": new_id,
            "content_hash": digest,
            "mention_open_id_sha256": hashlib.sha256(mention.encode("utf-8")).hexdigest()[:12],
            "mention_verified": True, "readback_verified": True,
            "resolved_previous": resolved_old}
