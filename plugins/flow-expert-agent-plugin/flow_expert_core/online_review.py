"""Online review closed loop — real document blocks → per-chapter QA → idempotent
online comments → readback → ReplyBuilder facts (R-QA-001..004 / R-REPLY-001..007 /
R-GOV-001).

This module is the online *orchestration* layer on top of the offline, already
tested primitives in :mod:`flow_expert_core.review` and :mod:`flow_expert_core.reply`:

* :class:`OnlineReviewService` reads the real docx blocks (``reader.get_doc_meta`` /
  ``reader.list_doc_blocks`` — :class:`FeishuOnlineAdapter` in production, fake in
  tests), extracts level-1 chapters dynamically via ``extract_sections`` (no chapter
  names / counts hardcoded), exposes deterministic rule facts through the offline
  ``ReviewService`` and executes readback/comment-plan/reply/finalize operations.
  The core is a pure-tool package: there is no model port and no model call; any
  chapter review content is supplied by the caller/host platform.
* :class:`FeishuCommentGateway` wraps the Feishu Drive comment APIs through the
  existing ``FeishuClient`` (tenant token cache / retries / redaction). Observed
  platform semantics (2026-12-18, verified on a new temporary copy):
  - ``POST   /drive/v1/files/{doc}/comments?file_type=docx`` creates a whole-doc
    comment;
  - ``GET    /drive/v1/files/{doc}/comments?file_type=docx&page_size=...`` lists
    comments (solved comments are still listed with ``is_solved=true``);
  - ``PATCH  /drive/v1/files/{doc}/comments/{comment_id}?file_type=docx`` with
    ``{"is_solved": true}`` resolves a comment (this is the only "cleanup" the
    platform offers; comment text cannot be edited and there is no delete);
  - ``POST   .../comments/{comment_id}/replies`` may be disabled by tenant policy
    (observed API code 1069302 "The comment section does not allow replies").
    The service therefore implements an ``update`` as a *reply (追评)* on the same
    thread when the gateway supports it, and otherwise falls back to a real
    *replace*: create a new active comment with the new review, then resolve the
    old one. Either way each chapter keeps at most one active comment.
* Comment idempotency: the readback list from the platform is the source of truth
  for active/resolved state; a local JSON state file (``threads.json``) holds the
  review metadata (chapter / rating / content_hash / comment_id / status / times /
  replies). ``plan_comments`` decides create / update / cleanup / skip; the service
  executes the plan and **reads the platform list back again** to verify per-chapter
  active counts and content hashes. Comments that are not managed review comments
  (not created by us / not matching the ``【章节】质检评价：`` format of a current
  chapter) are reported as ``foreign_comments`` and never touched.
* Reply: :meth:`OnlineReviewService.build_reply` computes ``qa`` facts from the
  real comment readback (``qa_facts``) plus caller-supplied delivery facts
  (completed / pending — never invented here), and renders/validates the fixed
  three-section reply through ``ReplyBuilder`` / ``validate_reply``. Nothing is
  delivered by this module (no Feishu/WeCom message is sent).
* Finalize gate: :meth:`OnlineReviewService.finalize` delegates to
  ``plan_comments(finalize=True, confirmation=...)``; without an explicit
  user / business-owner ``FinalizeConfirmation`` nothing is resolved and
  ``can_finalize`` stays false. AI self-confirmation is rejected by the offline
  gate (``ai_cannot_finalize``). This module does not persist a "sealed" flag.
"""
from __future__ import annotations

import copy
import hashlib
import inspect
import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from .feishu_online import (
    FeishuClient,
    FeishuOnlineAdapter,
    FeishuOnlineError,
    config_from_env,
)
from .model import canonical_json
from .reply import (
    ReplyBuilder,
    ReplyFacts,
    ReplyPolicy,
    filter_excluded_facts,
    validate_reply,
)
from .review import (
    ChapterReview,
    CommentPlan,
    CommentThread,
    FinalizeConfirmation,
    ReviewPlanError,
    ReviewRun,
    ReviewService,
    RuleLayerResult,
    REVIEW_SCOPE_CONSTRAINT,
    STRUCTURED_SECTIONS,
    Section,
    SectionExtractConfig,
    _review_from_mapping,
    chapter_content_hash,
    extract_sections,
    plan_comments,
    qa_facts,
)

__all__ = [
    "OnlineReviewError",
    "CommentGatewayError",
    "CommentCapabilityError",
    "PlatformComment",
    "platform_comment_from_feishu",
    "FeishuCommentGateway",
    "ThreadRecord",
    "OnlineReviewRun",
    "OnlineSyncResult",
    "OnlineReplyResult",
    "OnlineReviewService",
    "reconcile_threads",
    "FrozenDocumentError",
    "resolve_mention_open_id",
]

# Kept for import compatibility only; URLs come from doc_render.platform_url
# (explicit configured URL or FLOW_EXPERT_PLATFORM_URL_BASE), never a fixed tenant.
DEFAULT_DOC_URL_TEMPLATE = ""
from .doc_render import platform_url as _platform_url
THREADS_SCHEMA = "flow.expert.online-review.threads/1.0"
RUN_SCHEMA = "flow.expert.online-review.run/1.0"
SYNC_SCHEMA = "flow.expert.online-review.sync/1.0"
READBACK_SCHEMA = "flow.expert.online-review.readback/1.0"
REPLY_SCHEMA = "flow.expert.online-review.reply/1.0"
MANAGED_PREFIX_RE = re.compile(r"^【(?P<title>[^】\n]+)】质检评价：", re.S)
REPLY_UNSUPPORTED_CODE = 1069302

class OnlineReviewError(RuntimeError):
    """Base error for online review orchestration."""


class CommentGatewayError(OnlineReviewError):
    """A platform comment call failed (create/list/resolve/reply)."""


class CommentCapabilityError(CommentGatewayError):
    """A requested comment capability is not available on the platform/tenant."""


class FrozenDocumentError(OnlineReviewError):
    """Raised when an ordinary refresh/review write targets a sealed document."""

    def __init__(self, message: str = "流程已封板，普通刷新不得改写；修改需新版本流程并经用户确认",
                 *, stage: str = "freeze", reason: str = "FINAL_SNAPSHOT_FROZEN",
                 hint: str = "该文档已生成 FinalSnapshot 并封板；普通刷新零写入。修改请走新版本流程并重新取得用户确认。"):
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _ts_to_iso(value: Any) -> str:
    """Feishu returns unix seconds for comment times; keep ISO strings as-is."""
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value)).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return str(value)
    s = str(value).strip()
    if s.isdigit():
        try:
            return datetime.fromtimestamp(int(s)).astimezone().isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return s
    return s


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


def _write_json_atomic(path: str | Path, payload: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(p)


# ===========================================================================
# 1. Platform comments + Feishu comment gateway
# ===========================================================================

@dataclass(frozen=True)
class PlatformComment:
    """Normalized view of one Feishu whole-doc comment thread."""

    comment_id: str
    is_solved: bool = False
    texts: tuple[str, ...] = ()
    reply_ids: tuple[str, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    is_whole: bool = True
    mentions: tuple[str, ...] = ()

    @property
    def first_text(self) -> str:
        return self.texts[0] if self.texts else ""

    @property
    def latest_text(self) -> str:
        return self.texts[-1] if self.texts else ""

    @property
    def status(self) -> str:
        return "resolved" if self.is_solved else "active"

    @property
    def mention_count(self) -> int:
        return len(self.mentions)

    def to_evidence(self) -> dict[str, Any]:
        return {
            "comment_id": self.comment_id,
            "is_solved": self.is_solved,
            "status": self.status,
            "is_whole": self.is_whole,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "reply_ids": list(self.reply_ids),
            "texts": list(self.texts),
            "mention_count": len(self.mentions),
            "mention_user_sha256": [hashlib.sha256(m.encode("utf-8")).hexdigest()[:12] for m in self.mentions],
        }


def _reply_text(reply: Mapping[str, Any]) -> str:
    content = reply.get("content")
    if not isinstance(content, Mapping):
        return ""
    elements = content.get("elements")
    if not isinstance(elements, (list, tuple)):
        return ""
    parts: list[str] = []
    for el in elements:
        if not isinstance(el, Mapping):
            continue
        tr = el.get("text_run")
        if isinstance(tr, Mapping) and isinstance(tr.get("text"), str):
            parts.append(tr["text"])
        elif isinstance(el.get("text"), str):
            parts.append(el["text"])
    return "".join(parts)


def platform_comment_from_feishu(item: Mapping[str, Any]) -> PlatformComment:
    """Normalize a raw Feishu comment item (``reply_list.replies[].content``)."""
    cid = str(item.get("comment_id") or "").strip()
    if not cid:
        raise CommentGatewayError("飞书评论缺少 comment_id")
    reply_list = item.get("reply_list")
    replies = reply_list.get("replies") if isinstance(reply_list, Mapping) else None
    texts: list[str] = []
    reply_ids: list[str] = []
    mentions: list[str] = []
    if isinstance(replies, (list, tuple)):
        for rep in replies:
            if not isinstance(rep, Mapping):
                continue
            texts.append(_reply_text(rep))
            reply_ids.append(str(rep.get("reply_id") or ""))
            content = rep.get("content")
            elements = content.get("elements") if isinstance(content, Mapping) else None
            if isinstance(elements, (list, tuple)):
                for el in elements:
                    if not isinstance(el, Mapping):
                        continue
                    person = el.get("person")
                    uid = ""
                    if isinstance(person, Mapping):
                        uid = str(person.get("user_id") or person.get("open_id") or "")
                    if not uid and str(el.get("type") or "") == "person":
                        uid = str(el.get("user_id") or el.get("open_id") or "")
                    if uid and uid not in mentions:
                        mentions.append(uid)
    return PlatformComment(
        comment_id=cid,
        is_solved=bool(item.get("is_solved")),
        texts=tuple(texts),
        reply_ids=tuple(reply_ids),
        created_at=_ts_to_iso(item.get("create_time")),
        updated_at=_ts_to_iso(item.get("update_time")),
        is_whole=bool(item.get("is_whole", True)),
        mentions=tuple(mentions),
    )


class FeishuCommentGateway:
    """Real Feishu Drive comment gateway built on the existing ``FeishuClient``.

    ``client_or_adapter`` may be a :class:`FeishuClient` or anything exposing a
    ``.client`` attribute (``FeishuOnlineAdapter``). Credentials/token handling,
    retries and redaction stay in ``FeishuClient``; this gateway never reads or
    logs secrets.
    """

    # Observed on the 2026-12-18 test tenant: replies are disabled by comment
    # settings (API code 1069302); comment text cannot be edited; no delete API.
    CAPABILITIES = {
        "create": True,
        "list": True,
        "resolve": True,
        "reply": None,       # None = not yet probed; False after capability error
        "edit_text": False,
        "delete": False,
        "mention": None,     # person element @user support (probed on first real use)
    }

    def __init__(self, client_or_adapter: Any, *, page_size: int = 100, max_pages: int = 50):
        self.client = getattr(client_or_adapter, "client", client_or_adapter)
        if not hasattr(self.client, "api_data") or not hasattr(self.client, "call"):
            raise OnlineReviewError("FeishuCommentGateway 需要 FeishuClient（或带 .client 的适配器）")
        self.page_size = int(page_size)
        self.max_pages = int(max_pages)

    # -- reads ---------------------------------------------------------------
    def list_comments(self, doc_token: str) -> list[PlatformComment]:
        items: list[dict[str, Any]] = []
        page_token = ""
        for _ in range(self.max_pages):
            params: dict[str, Any] = {"file_type": "docx", "page_size": self.page_size}
            if page_token:
                params["page_token"] = page_token
            try:
                data = self.client.api_data(
                    "GET", f"/drive/v1/files/{_q(doc_token)}/comments", params=params,
                    what="list doc comments",
                )
            except FeishuOnlineError as exc:
                raise CommentGatewayError(f"读取在线评论失败：{exc}") from None
            page = data.get("items") or []
            if not isinstance(page, list):
                raise CommentGatewayError("读取在线评论失败：data.items 不是列表")
            items.extend(x for x in page if isinstance(x, Mapping))
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token") or "")
            if not page_token:
                raise CommentGatewayError("读取在线评论分页不完整：has_more=true 但没有 page_token")
        else:
            raise CommentGatewayError(f"读取在线评论分页超过 {self.max_pages} 页")
        out: list[PlatformComment] = []
        seen: set[str] = set()
        for it in items:
            pc = platform_comment_from_feishu(it)
            if pc.comment_id in seen:
                continue
            seen.add(pc.comment_id)
            out.append(pc)
        return out

    # -- writes --------------------------------------------------------------
    @staticmethod
    def _comment_elements(text: str, mention_open_id: str | None = None) -> list[dict[str, Any]]:
        """Feishu reply content elements: optional person (@mention) + text_run.

        Official shape (Drive v1 comments): ``{"type":"person","person":{"user_id":"ou_..."}}``
        with query ``user_id_type=open_id`` (default open_id).  Text extraction
        ignores the person element, so comment text/hash stays the review text.
        """
        els: list[dict[str, Any]] = []
        if mention_open_id:
            els.append({"type": "person", "person": {"user_id": str(mention_open_id)}})
        els.append({"type": "text_run", "text_run": {"text": text}})
        return els

    def create_comment(self, doc_token: str, text: str, *, mention_open_id: str | None = None) -> str:
        if not isinstance(text, str) or not text.strip():
            raise CommentGatewayError("评论文本为空，拒绝创建")
        body = {
            "reply_list": {
                "replies": [{
                    "content": {"elements": self._comment_elements(text, mention_open_id)},
                }]
            }
        }
        params: dict[str, Any] = {"file_type": "docx"}
        if mention_open_id:
            params["user_id_type"] = "open_id"
        try:
            payload = self.client.call(
                "POST", f"/drive/v1/files/{_q(doc_token)}/comments",
                params=params, body=body, what="create doc comment",
            )
        except FeishuOnlineError as exc:
            if mention_open_id:
                code = getattr(exc, "api_code", None)
                msg = str(exc)
                if code in (REPLY_UNSUPPORTED_CODE, 1069307) or "user" in msg.lower() or "at" in msg.lower():
                    self.CAPABILITIES["mention"] = False
                raise CommentGatewayError(
                    f"创建在线评论失败（含@mention person 元素，API {code}）：{msg[:200]}") from None
            raise CommentGatewayError(f"创建在线评论失败：{exc}") from None
        data = payload.get("data") if isinstance(payload, Mapping) else None
        cid = str((data or {}).get("comment_id") or "").strip() if isinstance(data, Mapping) else ""
        if not cid:
            raise CommentGatewayError("创建在线评论失败：响应缺少 data.comment_id")
        if mention_open_id:
            self.CAPABILITIES["mention"] = True
        return cid

    def resolve_comment(self, doc_token: str, comment_id: str) -> None:
        if not comment_id:
            raise CommentGatewayError("resolve 缺少 comment_id")
        try:
            self.client.call(
                "PATCH", f"/drive/v1/files/{_q(doc_token)}/comments/{_q(comment_id)}",
                params={"file_type": "docx"}, body={"is_solved": True}, what="resolve doc comment",
            )
        except FeishuOnlineError as exc:
            raise CommentGatewayError(f"解决在线评论失败({comment_id})：{exc}") from None

    def reply_comment(self, doc_token: str, comment_id: str, text: str, *,
                      mention_open_id: str | None = None) -> str:
        """Append a follow-up reply (追评) to an existing comment thread.

        Raises :class:`CommentCapabilityError` when the tenant disables replies.
        """
        if not comment_id:
            raise CommentCapabilityError("追评缺少 comment_id")
        if not isinstance(text, str) or not text.strip():
            raise CommentGatewayError("追评文本为空，拒绝创建")
        body = {"content": {"elements": self._comment_elements(text, mention_open_id)}}
        params: dict[str, Any] = {"file_type": "docx"}
        if mention_open_id:
            params["user_id_type"] = "open_id"
        try:
            payload = self.client.call(
                "POST", f"/drive/v1/files/{_q(doc_token)}/comments/{_q(comment_id)}/replies",
                params=params, body=body, what="reply doc comment",
            )
        except FeishuOnlineError as exc:
            code = getattr(exc, "api_code", None)
            msg = str(exc)
            if code == REPLY_UNSUPPORTED_CODE or "does not allow replies" in msg.lower():
                self.CAPABILITIES["reply"] = False
                raise CommentCapabilityError(f"飞书评论回复不可用（API {code}）：{msg[:200]}") from None
            if mention_open_id and (code == 1069307 or "user" in msg.lower()):
                self.CAPABILITIES["mention"] = False
                raise CommentGatewayError(f"创建追评失败（含@mention person 元素，API {code}）：{msg[:200]}") from None
            raise CommentGatewayError(f"创建追评失败({comment_id})：{msg[:200]}") from None
        data = payload.get("data") if isinstance(payload, Mapping) else None
        rid = ""
        if isinstance(data, Mapping):
            rid = str(data.get("reply_id") or ((data.get("reply") or {}).get("reply_id") if isinstance(data.get("reply"), Mapping) else "") or "")
        self.CAPABILITIES["reply"] = True
        if mention_open_id:
            self.CAPABILITIES["mention"] = True
        return rid


def resolve_mention_open_id(client_or_adapter: Any, doc_token: str, preferred: str = "") -> dict[str, Any]:
    """Resolve the owner open_id to @mention, from runtime config + permission readback.

    Never hardcodes an open_id and never writes the raw id to evidence: callers
    expose only ``sha256(open_id)[:12]`` / counts.  ``preferred`` comes from
    runtime request/config or the credential env (FEISHU_OWNER_OPEN_ID); the
    permission members readback verifies the user is a collaborator.  When no
    preference is given and several openid members exist, we refuse to guess.
    """
    client = getattr(client_or_adapter, "client", client_or_adapter)
    members: list[dict[str, str]] = []
    errors: list[str] = []
    if client is not None and hasattr(client, "api_data"):
        try:
            data = client.api_data(
                "GET", f"/drive/v1/permissions/{_q(doc_token)}/members",
                params={"type": "docx"}, what="list doc permission members",
            )
            for it in (data.get("items") or []):
                if isinstance(it, Mapping) and str(it.get("member_type") or "") == "openid" and it.get("member_id"):
                    members.append({"id": str(it["member_id"]), "perm": str(it.get("perm") or "")})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
    open_ids = [m["id"] for m in members]
    pref = str(preferred or "").strip()
    if pref:
        chosen = pref
        source = "config+permission_readback" if pref in open_ids else "config(not_verified_in_members)"
    elif len(open_ids) == 1:
        chosen = open_ids[0]
        source = "permission_readback_single_member"
    elif len(open_ids) > 1:
        chosen = ""
        source = "ambiguous_members_need_explicit_choice"
    else:
        chosen = ""
        source = "unresolved"
    return {
        "open_id": chosen,
        "source": source,
        "permission_member_verified": bool(chosen and chosen in open_ids),
        "permission_member_count": len(open_ids),
        "permission_open_ids": open_ids,
        "errors": errors,
    }


# ===========================================================================
# 3. Local thread state + reconciliation
# ===========================================================================

@dataclass
class ThreadRecord:
    """One managed review-comment thread (persisted in threads.json)."""

    comment_id: str
    chapter: str
    chapter_title: str = ""
    status: str = "active"          # active | resolved | missing
    rating: str | None = None
    content_hash: str = ""
    chapter_content_hash: str = ""
    created_at: str = ""
    updated_at: str = ""
    resolved_at: str = ""
    resolved_reason: str = ""
    last_text: str = ""
    last_text_hash: str = ""
    reply_ids: list[str] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)
    source: str = "online_review"
    needs_review: str = ""
    missing_on_platform: bool = False
    platform_status: str = ""
    readback_verified: bool = True
    mention_sha256: str = ""
    mention_verified: bool = True
    comment_format: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "comment_id": self.comment_id,
            "chapter": self.chapter,
            "chapter_title": self.chapter_title or self.chapter,
            "status": self.status,
            "rating": self.rating,
            "content_hash": self.content_hash,
            "chapter_content_hash": self.chapter_content_hash,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "resolved_at": self.resolved_at,
            "resolved_reason": self.resolved_reason,
            "last_text": self.last_text,
            "last_text_hash": self.last_text_hash,
            "reply_ids": list(self.reply_ids),
            "history": copy.deepcopy(self.history),
            "source": self.source,
            "needs_review": self.needs_review,
            "missing_on_platform": self.missing_on_platform,
            "platform_status": self.platform_status,
            "readback_verified": self.readback_verified,
            "mention_sha256": self.mention_sha256,
            "mention_verified": self.mention_verified,
            "comment_format": self.comment_format,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ThreadRecord":
        cid = str(data.get("comment_id") or "").strip()
        chapter = str(data.get("chapter") or data.get("chapter_title") or "").strip()
        if not cid or not chapter:
            raise OnlineReviewError("threads 状态损坏：缺少 comment_id 或 chapter")
        return cls(
            comment_id=cid,
            chapter=chapter,
            chapter_title=str(data.get("chapter_title") or chapter),
            status=str(data.get("status") or "active"),
            rating=(str(data["rating"]) if data.get("rating") is not None else None),
            content_hash=str(data.get("content_hash") or ""),
            chapter_content_hash=str(data.get("chapter_content_hash") or ""),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            resolved_at=str(data.get("resolved_at") or ""),
            resolved_reason=str(data.get("resolved_reason") or ""),
            last_text=str(data.get("last_text") or ""),
            last_text_hash=str(data.get("last_text_hash") or ""),
            reply_ids=[str(x) for x in (data.get("reply_ids") or [])],
            history=list(data.get("history") or []),
            source=str(data.get("source") or "online_review"),
            needs_review=str(data.get("needs_review") or ""),
            missing_on_platform=bool(data.get("missing_on_platform")),
            platform_status=str(data.get("platform_status") or ""),
            readback_verified=bool(data.get("readback_verified", True)),
            mention_sha256=str(data.get("mention_sha256") or ""),
            mention_verified=bool(data.get("mention_verified", True)),
            comment_format=str(data.get("comment_format") or ""),
        )

    def to_plan_thread(self) -> dict[str, Any]:
        """Shape expected by ``review.plan_comments`` / ``qa_facts``."""
        return {
            "comment_id": self.comment_id,
            "chapter": self.chapter,
            "chapter_title": self.chapter_title or self.chapter,
            "status": "active" if self.status == "active" else "resolved",
            "rating": self.rating,
            "content_hash": self.content_hash,
            "created_at": self.created_at,
        }


def _section_lookup(sections: Sequence[Section]) -> tuple[dict[str, Section], dict[str, Section]]:
    by_key = {s.chapter_key: s for s in sections}
    by_title = {s.title.strip(): s for s in sections}
    return by_key, by_title


def _match_chapter(record_chapter: str, record_title: str, sections: Sequence[Section]) -> Section | None:
    by_key, by_title = _section_lookup(sections)
    c = record_chapter.strip()
    t = (record_title or record_chapter).strip()
    for cand in (c, t):
        if cand in by_key:
            return by_key[cand]
    for cand in (c, t):
        for title, sec in by_title.items():
            if cand == title or cand.strip(" ：:、。") == title.strip(" ：:、。"):
                return sec
    return None


def reconcile_threads(
    state_threads: Sequence[ThreadRecord],
    platform_comments: Sequence[PlatformComment],
    sections: Sequence[Section],
) -> tuple[list[ThreadRecord], list[PlatformComment], list[ThreadRecord]]:
    """Merge local state metadata with the platform comment list (truth for status).

    Returns ``(managed, foreign, missing_state)``:

    * ``managed`` — one record per platform comment that is a managed review comment
      (known to local state, or matching the managed ``【章节】质检评价：`` prefix of
      a current chapter). ``status`` comes from the platform ``is_solved`` flag.
    * ``foreign`` — platform comments not managed by us (never resolved/touched).
    * ``missing_state`` — local state threads no longer present in the platform list
      (never counted as active).
    """
    by_id = {t.comment_id: t for t in state_threads}
    managed: list[ThreadRecord] = []
    foreign: list[PlatformComment] = []
    seen: set[str] = set()
    for pc in platform_comments:
        if pc.comment_id in seen:
            continue
        seen.add(pc.comment_id)
        status = pc.status
        latest_hash = _sha256_text(pc.latest_text)
        st = by_id.get(pc.comment_id)
        if st is not None:
            rec = copy.deepcopy(st)
            sec = _match_chapter(rec.chapter, rec.chapter_title, sections)
            if sec is not None:
                rec.chapter = sec.chapter_key
                rec.chapter_title = sec.title
            rec.platform_status = status
            rec.missing_on_platform = False
            # Platform is the source of truth for active/resolved. A state thread that
            # was resolved and later stays resolved is consistent; if the platform says
            # active while state says resolved, reconciliation surfaces that mismatch via
            # verification (platform_status vs state status is checked before overwrite).
            rec.status = "active" if status == "active" else "resolved"
            if not rec.last_text_hash:
                rec.last_text = pc.latest_text
                rec.last_text_hash = latest_hash
            if not rec.created_at:
                rec.created_at = pc.created_at
            if not rec.updated_at:
                rec.updated_at = pc.updated_at
            for rid in pc.reply_ids:
                if rid and rid not in rec.reply_ids:
                    rec.reply_ids.append(rid)
            managed.append(rec)
            continue
        m = MANAGED_PREFIX_RE.match(pc.first_text.strip())
        sec = None
        title_from_text = ""
        if m:
            title_from_text = m.group("title").strip()
            by_key, by_title = _section_lookup(sections)
            sec = by_title.get(title_from_text) or next(
                (s for t, s in by_title.items() if t.strip(" ：:、。") == title_from_text.strip(" ：:、。")), None
            )
        if sec is None:
            foreign.append(pc)
            continue
        # Orphan managed comment (local state lost): adopt it without pretending to
        # know its rating/hash — plan_comments will refresh it instead of duplicating.
        managed.append(ThreadRecord(
            comment_id=pc.comment_id,
            chapter=sec.chapter_key,
            chapter_title=sec.title,
            status="active" if status == "active" else "resolved",
            rating=None,
            content_hash="",
            created_at=pc.created_at,
            updated_at=pc.updated_at,
            last_text=pc.latest_text,
            last_text_hash=latest_hash,
            reply_ids=[r for r in pc.reply_ids if r],
            source="online_review_adopted",
            platform_status=status,
        ))
    missing: list[ThreadRecord] = []
    for t in state_threads:
        if t.comment_id in seen:
            continue
        rec = copy.deepcopy(t)
        rec.missing_on_platform = True
        rec.platform_status = "missing"
        rec.needs_review = "comment_missing_on_platform"
        missing.append(rec)
    return managed, foreign, missing


# ===========================================================================
# 4. Result containers
# ===========================================================================

@dataclass
class OnlineReviewRun:
    doc_token: str
    doc_url: str
    doc_meta: dict[str, Any]
    sections: tuple[Section, ...]
    review_run: ReviewRun
    timing: dict[str, Any]
    rule_layer: dict[str, Any] | None = None
    generated_at: str = ""

    @property
    def reviews(self) -> tuple[ChapterReview, ...]:
        return self.review_run.reviews

    @property
    def ok(self) -> bool:
        return self.review_run.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RUN_SCHEMA,
            "generated_at": self.generated_at,
            "doc_token": self.doc_token,
            "doc_url": self.doc_url,
            "doc_meta": self.doc_meta,
            "section_count": len(self.sections),
            "sections": [s.to_dict() for s in self.sections],
            "review_run": self.review_run.to_dict(),
            "rule_layer": self.rule_layer,
            "timing": self.timing,
            "counts": {
                "sections": len(self.sections),
                "reviews_ok": sum(1 for r in self.reviews if r.ok),
                "reviews_failed": sum(1 for r in self.reviews if not r.ok),
            },
        }


@dataclass
class OnlineSyncResult:
    plan: CommentPlan
    executed: list[dict[str, Any]]
    readback: dict[str, Any]
    threads: list[ThreadRecord]
    qa: dict[str, Any]
    needs_review: list[str]
    status: str
    blockers: list[str] = field(default_factory=list)
    finalize: bool = False
    applied: bool = True
    synced_at: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def active_count(self) -> int:
        return int(self.readback.get("active_count", 0))

    @property
    def can_finalize(self) -> bool:
        return bool(self.plan.can_finalize)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SYNC_SCHEMA,
            "synced_at": self.synced_at,
            "finalize": self.finalize,
            "applied": self.applied,
            "status": self.status,
            "blockers": list(self.blockers),
            "ok": self.ok,
            "active_count": self.active_count,
            "can_finalize": self.can_finalize,
            "plan": self.plan.to_dict(),
            "executed": copy.deepcopy(self.executed),
            "readback": copy.deepcopy(self.readback),
            "threads": [t.to_dict() for t in self.threads],
            "qa": copy.deepcopy(self.qa),
            "needs_review": list(self.needs_review),
        }


@dataclass
class OnlineReplyResult:
    facts: ReplyFacts
    result: Any                     # ReplyBuildResult
    issues: list[dict[str, Any]]
    qa: dict[str, Any]
    delivered: bool = False
    delivery_channel: str = "none"
    delivery_note: str = "未投递：本模块只生成并校验本地回复，不发送飞书/企微消息"
    generated_at: str = ""

    @property
    def ok(self) -> bool:
        return bool(getattr(self.result, "ok", False)) and not self.issues

    @property
    def text(self) -> str | None:
        return getattr(self.result, "text", None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": REPLY_SCHEMA,
            "generated_at": self.generated_at,
            "delivered": self.delivered,
            "delivery_channel": self.delivery_channel,
            "delivery_note": self.delivery_note,
            "ok": self.ok,
            "reply_md": self.text,
            "facts": self.facts.to_dict(),
            "result": self.result.to_dict(),
            "validate_issues": list(self.issues),
            "qa": copy.deepcopy(self.qa),
        }


# ===========================================================================
# 5. OnlineReviewService
# ===========================================================================

class OnlineReviewService:
    """Real online document → per-chapter QA → online comments → reply closed loop."""

    def __init__(
        self,
        doc_token: str,
        *,
        doc_url: str = "",
        flow_title: str = "",
        reader: Any | None = None,
        comments: Any | None = None,
        state_path: str | Path | None = None,
        reply_builder: ReplyBuilder | None = None,
        reply_policy: ReplyPolicy | None = None,
        extract_config: SectionExtractConfig | Mapping[str, Any] | None = None,
        review_kwargs: Mapping[str, Any] | None = None,
        clock: Callable[[], str] | None = None,
        freeze_dir: str | Path | None = None,
        mention_open_id: str = "",
    ):
        if not isinstance(doc_token, str) or not doc_token.strip():
            raise OnlineReviewError("doc_token 不能为空")
        self.doc_token = doc_token.strip()
        self.doc_url = _platform_url("doc", self.doc_token, doc_url)
        self.flow_title = str(flow_title or "").strip()
        self.reader = reader if reader is not None else FeishuOnlineAdapter()
        self._wall_clock = clock or _now_iso
        rk = dict(review_kwargs or {})
        # Only deterministic ReviewService options are accepted; there is no
        # model prompt/gateway option in the pure-tool core.
        self.review_service = ReviewService(**{
            k: v for k, v in rk.items() if k in ("policy", "standard_version")
        })
        self.comments = comments
        self.state_path = Path(state_path) if state_path is not None else None
        self._memory_state: dict[str, Any] | None = None
        self.reply_builder = reply_builder or ReplyBuilder(reply_policy)
        self.extract_config = extract_config
        self.freeze_dir = Path(freeze_dir) if freeze_dir is not None else None
        self.mention_open_id = str(mention_open_id or "").strip()
        self.mention_sha256 = (
            hashlib.sha256(self.mention_open_id.encode("utf-8")).hexdigest()[:12]
            if self.mention_open_id else ""
        )
        self._last_meta: dict[str, Any] = {}
        self._last_blocks: list[dict[str, Any]] = []

    # -- clock ---------------------------------------------------------------
    def _now(self) -> str:
        return str(self._wall_clock())

    def _require_comments(self) -> Any:
        if self.comments is None:
            raise OnlineReviewError("未配置评论适配器（comments）；在线写评论/回读必须提供 FeishuCommentGateway 或测试假适配器")
        return self.comments

    # -- freeze guard (FinalSnapshot) ---------------------------------------
    def freeze_marker_path(self) -> Path | None:
        if self.freeze_dir is None:
            return None
        key = hashlib.sha256(self.doc_token.encode("utf-8")).hexdigest()[:16]
        return self.freeze_dir / f"{key}.json"

    def freeze_status(self) -> dict[str, Any] | None:
        """Return the freeze marker for this doc if it has been finalized."""
        p = self.freeze_marker_path()
        if p is None or not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            raise FrozenDocumentError("封板标记无法解析，拒绝普通刷新写入") from None
        if isinstance(data, Mapping) and str(data.get("doc_token") or "") == self.doc_token:
            return dict(data)
        return None

    def _assert_not_frozen(self) -> None:
        marker = self.freeze_status()
        if marker is not None:
            raise FrozenDocumentError(
                f"文档已封板（snapshot={marker.get('snapshot_id')}），普通刷新不得改写",
                stage="freeze", reason="FINAL_SNAPSHOT_FROZEN",
                hint="该文档已封板并冻结 FinalSnapshot；普通刷新零写入。修改需新版本流程并经用户确认后重新封板。",
            )

    # -- @mention support (UAT-R09) -----------------------------------------
    def _gw_supports_mention(self, fn: Any) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        if "mention_open_id" in params:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    def _gw_create(self, gw: Any, text: str) -> tuple[str, bool]:
        """Create a comment; pass mention_open_id when configured & supported."""
        if self.mention_open_id and self._gw_supports_mention(gw.create_comment):
            return gw.create_comment(self.doc_token, text, mention_open_id=self.mention_open_id), True
        return gw.create_comment(self.doc_token, text), False

    def _gw_reply(self, gw: Any, comment_id: str, text: str) -> tuple[str, bool]:
        if self.mention_open_id and self._gw_supports_mention(gw.reply_comment):
            return gw.reply_comment(self.doc_token, comment_id, text, mention_open_id=self.mention_open_id), True
        return gw.reply_comment(self.doc_token, comment_id, text), False

    def _mention_summary(self, platform: Sequence[PlatformComment],
                         managed: Sequence[ThreadRecord]) -> dict[str, Any]:
        by_pc = {p.comment_id: p for p in platform}
        active = [t for t in managed if t.status == "active" and not t.missing_on_platform]
        missing: list[str] = []
        for t in active:
            pc = by_pc.get(t.comment_id)
            ok = bool(self.mention_open_id and pc is not None and self.mention_open_id in (pc.mentions or ()))
            t.mention_verified = ok if self.mention_open_id else True
            t.mention_sha256 = self.mention_sha256 if ok else ""
            if self.mention_open_id and not ok:
                missing.append(t.comment_id)
        return {
            "expected": bool(self.mention_open_id),
            "expected_sha256": self.mention_sha256,
            "platform_support": (getattr(getattr(self, "comments", None), "CAPABILITIES", {}) or {}).get("mention")
            if isinstance(getattr(getattr(self, "comments", None), "CAPABILITIES", None), Mapping) else None,
            "active_count": len(active),
            "verified_count": sum(1 for t in active if t.mention_verified) if self.mention_open_id else len(active),
            "missing_comment_ids": missing,
            "ok": (not self.mention_open_id) or not missing,
        }

    # -- document read -------------------------------------------------------
    def read_document(self) -> dict[str, Any]:
        meta = self.reader.get_doc_meta(self.doc_token)
        blocks = self.reader.list_doc_blocks(self.doc_token)
        if not isinstance(meta, Mapping):
            raise OnlineReviewError("reader.get_doc_meta 必须返回对象")
        if not isinstance(blocks, (list, tuple)):
            raise OnlineReviewError("reader.list_doc_blocks 必须返回块列表")
        sections = extract_sections(list(blocks), self.extract_config)
        self._last_meta = dict(meta)
        self._last_blocks = list(blocks)
        return {"meta": dict(meta), "blocks": list(blocks), "sections": sections}

    def extract_sections(self) -> list[Section]:
        """Extract current level-1 chapters from real doc blocks (dynamic)."""
        return self.read_document()["sections"]

    # -- local state ---------------------------------------------------------
    def _load_state(self) -> dict[str, Any]:
        if self.state_path is None:
            if self._memory_state is None:
                self._memory_state = {"schema": THREADS_SCHEMA, "doc_token": self.doc_token, "doc_url": self.doc_url, "threads": []}
            return copy.deepcopy(self._memory_state)
        if not self.state_path.exists():
            return {"schema": THREADS_SCHEMA, "doc_token": self.doc_token, "doc_url": self.doc_url, "threads": []}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise OnlineReviewError(f"threads 状态文件无法解析：{self.state_path}（{type(exc).__name__}）") from None
        if not isinstance(raw, Mapping):
            raise OnlineReviewError(f"threads 状态文件格式错误：{self.state_path}")
        tok = str(raw.get("doc_token") or "")
        if tok and tok != self.doc_token:
            raise OnlineReviewError(
                f"threads 状态属于另一文档（state doc_token={tok}，当前={self.doc_token}）；拒绝混用状态"
            )
        threads = raw.get("threads") or []
        if not isinstance(threads, list):
            raise OnlineReviewError("threads 状态文件 threads 必须为列表")
        return {"schema": THREADS_SCHEMA, "doc_token": self.doc_token, "doc_url": self.doc_url, "threads": list(threads)}

    def _state_threads(self) -> list[ThreadRecord]:
        state = self._load_state()
        return [ThreadRecord.from_dict(t) for t in state.get("threads", [])]

    def _save_state(self, threads: Sequence[ThreadRecord], *, updated_at: str | None = None) -> dict[str, Any]:
        payload = {
            "schema": THREADS_SCHEMA,
            "doc_token": self.doc_token,
            "doc_url": self.doc_url,
            "updated_at": updated_at or self._now(),
            "quality_basis": copy.deepcopy(getattr(self.review_service, "quality_basis", {}) or {}),
            "mention": {"expected": bool(self.mention_open_id), "expected_sha256": self.mention_sha256},
            "threads": [t.to_dict() for t in threads],
        }
        if self.state_path is None:
            self._memory_state = copy.deepcopy(payload)
        else:
            _write_json_atomic(self.state_path, payload)
        return payload

    # -- readback / reconcile ------------------------------------------------
    def _readback_platform(self) -> list[PlatformComment]:
        gw = self._require_comments()
        items = gw.list_comments(self.doc_token)
        if not isinstance(items, (list, tuple)):
            raise CommentGatewayError("评论适配器 list_comments 必须返回列表")
        out: list[PlatformComment] = []
        seen: set[str] = set()
        for it in items:
            if isinstance(it, PlatformComment):
                pc = it
            elif isinstance(it, Mapping):
                pc = platform_comment_from_feishu(it)
            else:
                raise CommentGatewayError(f"无法识别的评论条目类型：{type(it).__name__}")
            if pc.comment_id in seen:
                continue
            seen.add(pc.comment_id)
            out.append(pc)
        return out

    def readback(self, sections: Sequence[Section] | None = None, *, reviews: Sequence[ChapterReview] = ()) -> dict[str, Any]:
        """Read the platform comment list and reconcile it with local state (no writes)."""
        secs = list(sections if sections is not None else self.extract_sections())
        platform = self._readback_platform()
        state = self._state_threads()
        managed, foreign, missing = reconcile_threads(state, platform, secs)
        readback = self._build_readback(secs, reviews, managed, foreign, missing, platform)
        readback["threads"] = [t.to_dict() for t in managed] + [t.to_dict() for t in missing]
        return readback

    def _build_readback(
        self,
        sections: Sequence[Section],
        reviews: Sequence[ChapterReview],
        managed: Sequence[ThreadRecord],
        foreign: Sequence[PlatformComment],
        missing: Sequence[ThreadRecord],
        platform: Sequence[PlatformComment],
        *,
        finalize: bool = False,
    ) -> dict[str, Any]:
        by_key = {r.chapter_key: r for r in reviews}
        by_title = {r.chapter.strip(): r for r in reviews}
        present = [t for t in managed if not t.missing_on_platform]
        platform_by_id = {p.comment_id: p for p in platform}
        issues: list[str] = []
        chapter_rows: list[dict[str, Any]] = []
        content_mismatch: list[str] = []
        duplicate_chapters: dict[str, int] = {}
        active_total = 0
        covered = 0
        for s in sections:
            actives = [
                t for t in present
                if t.status == "active" and (t.chapter == s.chapter_key or t.chapter == s.title or (t.chapter_title or "").strip() == s.title.strip())
            ]
            rv = by_key.get(s.chapter_key) or by_title.get(s.title.strip())
            row: dict[str, Any] = {
                "chapter_key": s.chapter_key,
                "chapter_title": s.title,
                "active_comment_ids": [t.comment_id for t in actives],
                "active_count": len(actives),
                "ratings": [t.rating for t in actives],
                "content_hashes": [t.content_hash for t in actives],
                "review_status": (rv.status if rv is not None else "not_reviewed"),
                "review_rating": (rv.rating if rv is not None else None),
                "expected_content_hash": (rv.content_hash if (rv is not None and rv.ok) else None),
            }
            checks: list[bool] = []
            for t in actives:
                pc = platform_by_id.get(t.comment_id)
                latest = pc.latest_text if pc is not None else ""
                latest_hash = _sha256_text(latest)
                text_ok = bool(t.last_text_hash) and t.last_text_hash == latest_hash
                checks.append(text_ok)
                row.setdefault("threads", []).append({
                    "comment_id": t.comment_id,
                    "rating": t.rating,
                    "content_hash": t.content_hash,
                    "last_text_hash": t.last_text_hash,
                    "platform_latest_text_hash": latest_hash,
                    "content_verified": text_ok,
                    "mention_verified": bool(self.mention_open_id and pc is not None and self.mention_open_id in (pc.mentions or ())) if self.mention_open_id else None,
                    "mention_sha256": self.mention_sha256 if (self.mention_open_id and pc is not None and self.mention_open_id in (pc.mentions or ())) else "",
                    "source": t.source,
                    "comment_format": t.comment_format,
                })
            row["content_verified"] = (all(checks) if checks else None)
            if finalize:
                if actives:
                    row["status"] = "active_remaining"
                    issues.append(f"{s.title}: finalize 后仍有 {len(actives)} 条 active 批注")
                else:
                    row["status"] = "archived"
                chapter_rows.append(row)
                active_total += len(actives)
                continue
            if rv is not None and not rv.ok:
                row["status"] = "review_failed_kept_active" if actives else "review_failed"
                issues.append(f"{s.title}: 本轮质检失败（{rv.error_kind or 'error'}: {rv.error or 'unknown'}）")
            elif not actives:
                row["status"] = "missing"
                issues.append(f"{s.title}: 无 active 批注")
                if rv is None:
                    issues.append(f"{s.title}: 本轮未对该章质检")
            elif len(actives) > 1:
                row["status"] = "duplicate"
                duplicate_chapters[s.title] = len(actives) - 1
                issues.append(f"{s.title}: active 批注重复 {len(actives)} 条")
            elif not all(checks):
                row["status"] = "content_mismatch"
                content_mismatch.append(s.title)
                issues.append(f"{s.title}: 回读评论内容与状态记录不一致")
            elif rv is not None and actives[0].content_hash != (rv.content_hash or ""):
                row["status"] = "content_hash_mismatch"
                content_mismatch.append(s.title)
                issues.append(f"{s.title}: 回读批注 content_hash 与本轮质检结果不一致")
            else:
                row["status"] = "ok"
            active_total += len(actives)
            if actives:
                covered += 1
            chapter_rows.append(row)
        # managed active threads whose chapter is not in current sections
        known_keys = {s.chapter_key for s in sections}
        known_titles = {s.title.strip() for s in sections}
        extras: list[dict[str, Any]] = []
        for t in present:
            if t.status != "active":
                continue
            if t.chapter in known_keys or t.chapter in known_titles or (t.chapter_title or "").strip() in known_titles:
                continue
            extras.append({"comment_id": t.comment_id, "chapter": t.chapter, "chapter_title": t.chapter_title})
            issues.append(f"存在不属于当前章节的 active 批注：{t.comment_id}（{t.chapter_title or t.chapter}）")
        for t in missing:
            issues.append(f"本地状态批注 {t.comment_id} 已不在平台评论列表中")
        mention = self._mention_summary(platform, list(managed))
        if self.mention_open_id and mention["missing_comment_ids"]:
            for cid in mention["missing_comment_ids"]:
                issues.append(f"批注 {cid} 缺少@当前用户（mention）")
        resolved_count = sum(1 for t in present if t.status == "resolved")
        readback: dict[str, Any] = {
            "schema": READBACK_SCHEMA,
            "doc_token": self.doc_token,
            "doc_url": self.doc_url,
            "readback_at": self._now(),
            "finalize": bool(finalize),
            "platform_comment_count": len(platform),
            "managed_comment_count": len(present),
            "foreign_comment_count": len(foreign),
            "active_count": active_total,
            "resolved_count": resolved_count,
            "covered_count": covered,
            "total_chapters": len(sections),
            "duplicate_active_count": sum(duplicate_chapters.values()),
            "duplicate_chapters": duplicate_chapters,
            "content_mismatch_chapters": content_mismatch,
            "chapters": chapter_rows,
            "unexpected_active": extras,
            "missing_state_threads": [
                {"comment_id": t.comment_id, "chapter": t.chapter, "chapter_title": t.chapter_title, "state_status": t.status}
                for t in missing
            ],
            "mention": mention,
            "verification": {"ok": not issues, "issues": issues},
            "foreign_comments": [
                {"comment_id": p.comment_id, "is_solved": p.is_solved, "text_preview": p.first_text[:80]}
                for p in foreign
            ],
            "platform_comments": [p.to_evidence() for p in platform],
            "managed_threads": [
                {
                    "comment_id": t.comment_id,
                    "chapter": t.chapter,
                    "chapter_title": t.chapter_title,
                    "status": t.status,
                    "rating": t.rating,
                    "content_hash": t.content_hash,
                    "last_text_hash": t.last_text_hash,
                    "source": t.source,
                    "platform_status": t.platform_status,
                    "created_at": t.created_at,
                    "resolved_at": t.resolved_at,
                    "resolved_reason": t.resolved_reason,
                    "mention_verified": t.mention_verified,
                    "mention_sha256": t.mention_sha256,
                    "comment_format": t.comment_format,
                }
                for t in present
            ],
        }
        return readback

    @staticmethod
    def _qa_threads(managed: Sequence[ThreadRecord]) -> list[dict[str, Any]]:
        return [
            {
                "comment_id": t.comment_id,
                "chapter": t.chapter,
                "chapter_title": t.chapter_title or t.chapter,
                "status": "active" if t.status == "active" else "resolved",
                "rating": t.rating,
                "content_hash": t.content_hash,
                "created_at": t.created_at,
            }
            for t in managed
            if not t.missing_on_platform and t.status in ("active", "resolved")
        ]

    def _compute_qa(self, sections: Sequence[Section], reviews: Sequence[ChapterReview], managed: Sequence[ThreadRecord]) -> dict[str, Any]:
        return qa_facts(
            list(reviews),
            self._qa_threads(managed),
            delivery={"chapters": [s.to_dict() for s in sections], "total_chapters": len(sections)},
        )

    # -- sync ----------------------------------------------------------------
    def sync_comments(
        self,
        reviews: Any = (),
        *,
        sections: Sequence[Section] | None = None,
        resolve_absent: bool = False,
        apply: bool = True,
    ) -> OnlineSyncResult:
        """Execute the idempotent comment plan online and verify by readback.

        ``reviews`` is a ``ReviewRun`` / sequence of ``ChapterReview``. Per chapter:
        create (no active), update (rating/content changed; reply when supported,
        else create-new + resolve-old), cleanup (extra active → resolve), skip
        (unchanged / failed review keeps existing). Never exceeds one active comment
        per chapter. All create/update/resolve failures are recorded in
        ``needs_review`` — never reported as resolved.
        """
        self._assert_not_frozen()
        if hasattr(reviews, "reviews"):
            review_list: list[ChapterReview] = list(reviews.reviews)  # type: ignore[union-attr]
        else:
            review_list = list(reviews)
        secs = list(sections if sections is not None else self.extract_sections())
        gw = self._require_comments()
        now = self._now()
        platform = self._readback_platform()
        state = self._state_threads()
        managed, foreign, missing = reconcile_threads(state, platform, secs)
        # (a state thread resolved by us but seen active on the platform is a
        # platform-side reopen; report it, never hide it.)
        state_by_id = {t.comment_id: t for t in state}
        reopened: list[str] = []
        for t in managed:
            old = state_by_id.get(t.comment_id)
            if old is not None and old.status == "resolved" and t.status == "active":
                reopened.append(t.comment_id)
        missing_ids = {t.comment_id for t in missing}
        platform_by_id0 = {p.comment_id: p for p in platform}
        mention_forced: set[str] = set()
        if self.mention_open_id:
            for t in managed:
                if t.status != "active":
                    continue
                pc0 = platform_by_id0.get(t.comment_id)
                has_mention = pc0 is not None and self.mention_open_id in (pc0.mentions or ())
                t.mention_verified = bool(has_mention)
                t.mention_sha256 = self.mention_sha256 if has_mention else ""
                if not has_mention:
                    mention_forced.add(t.comment_id)
        existing: list[dict[str, Any]] = []
        for t in managed:
            if t.comment_id in missing_ids:
                continue
            plan_thread = t.to_plan_thread()
            # Existing active comment without the required @mention: force update
            # even when its content_hash is unchanged (plan then replaces it).
            if t.comment_id in mention_forced:
                plan_thread["content_hash"] = ""
            existing.append(plan_thread)
        plan = plan_comments(existing, new_reviews=review_list, resolve_absent=resolve_absent)
        needs_review: list[str] = [f"状态批注 {t.comment_id} 已不在平台列表（{t.needs_review}）" for t in missing]
        for cid in reopened:
            needs_review.append(f"批注 {cid} 在平台上被重新打开为 active")
        executed: list[dict[str, Any]] = []
        if not apply:
            readback = self._build_readback(secs, review_list, managed, foreign, missing, platform)
            readback["threads"] = [t.to_dict() for t in managed] + [t.to_dict() for t in missing]
            return OnlineSyncResult(
                plan=plan, executed=[], readback=readback, threads=list(managed) + list(missing),
                qa=self._compute_qa(secs, review_list, managed), needs_review=needs_review,
                status="planned", applied=False, synced_at=now,
            )

        # Working state: reconciled managed threads (with platform truth) + missing.
        working: list[ThreadRecord] = [copy.deepcopy(t) for t in managed]
        by_id: dict[str, ThreadRecord] = {t.comment_id: t for t in working}
        reply_supported: bool | None = getattr(gw, "CAPABILITIES", {}).get("reply") if isinstance(getattr(gw, "CAPABILITIES", None), Mapping) else None

        def _new_thread(cid: str, action_text: str, action: Any) -> ThreadRecord:
            rv = next((r for r in review_list if r.chapter_key == action.chapter or r.chapter.strip() == (action.chapter_title or "").strip()), None)
            prov_source = str(((rv.usage if isinstance(rv.usage, Mapping) else {}) or {}).get("source") or "") if rv is not None else ""
            source = "online_fallback" if prov_source == "online_fallback" else "online_review"
            rec = ThreadRecord(
                comment_id=cid,
                chapter=action.chapter,
                chapter_title=action.chapter_title,
                status="active",
                rating=action.rating,
                content_hash=action.content_hash or "",
                created_at=self._now(),
                updated_at=self._now(),
                last_text=action_text,
                last_text_hash=_sha256_text(action_text),
                source=source,
                mention_sha256=self.mention_sha256 if self.mention_open_id else "",
                mention_verified=not self.mention_open_id,
                comment_format="structured-v2" if STRUCTURED_SECTIONS[0] in action_text else "legacy-flat",
            )
            if rv is not None:
                rec.chapter_content_hash = rv.chapter_content_hash or ""
            return rec

        def _exec_create(action: Any) -> dict[str, Any]:
            text = action.text or ""
            try:
                cid, mention_sent = self._gw_create(gw, text)
            except Exception as exc:  # noqa: BLE001 - recorded transparently
                msg = f"创建批注失败[{action.chapter_title or action.chapter}]：{type(exc).__name__}: {str(exc)[:200]}"
                needs_review.append(msg)
                return {"action": "create", "chapter": action.chapter, "chapter_title": action.chapter_title,
                        "status": "failed", "reason": action.reason, "error": str(exc)[:300]}
            if self.mention_open_id and not mention_sent:
                needs_review.append(f"创建批注未携带@当前用户（mention）：网关不支持 mention_open_id 参数 [{action.chapter_title or action.chapter}]")
            rec = _new_thread(cid, text, action)
            working.append(rec)
            by_id[cid] = rec
            return {"action": "create", "chapter": action.chapter, "chapter_title": action.chapter_title,
                    "comment_id": cid, "status": "created", "reason": action.reason,
                    "mention_sent": bool(mention_sent), "mention_sha256": self.mention_sha256 if mention_sent else ""}

        def _exec_update(action: Any) -> dict[str, Any]:
            nonlocal reply_supported
            cid = action.comment_id or ""
            target = by_id.get(cid)
            text = action.text or ""
            if target is None:
                msg = f"update 目标批注不在状态中：{cid}"
                needs_review.append(msg)
                return {"action": "update", "chapter": action.chapter, "chapter_title": action.chapter_title,
                        "comment_id": cid, "status": "failed", "reason": action.reason, "error": msg}
            # 1) preferred: follow-up reply (追评) on the same thread, when supported.
            if reply_supported is not False:
                try:
                    rid, mention_sent = self._gw_reply(gw, cid, text)
                    if self.mention_open_id and not mention_sent:
                        raise CommentCapabilityError("reply path cannot carry @mention")
                    old = {"rating": target.rating, "content_hash": target.content_hash, "text_hash": target.last_text_hash}
                    target.history.append({"type": "reply", "reply_id": rid, "at": self._now(), **old,
                                           "new_content_hash": action.content_hash, "new_text_hash": _sha256_text(text)})
                    target.rating = action.rating
                    target.content_hash = action.content_hash or ""
                    target.last_text = text
                    target.last_text_hash = _sha256_text(text)
                    target.updated_at = self._now()
                    if rid and rid not in target.reply_ids:
                        target.reply_ids.append(rid)
                    target.mention_verified = True
                    target.mention_sha256 = self.mention_sha256 if mention_sent else ""
                    reply_supported = True
                    return {"action": "update", "chapter": action.chapter, "chapter_title": action.chapter_title,
                            "comment_id": cid, "reply_id": rid, "update_mode": "reply", "status": "updated",
                            "reason": action.reason, "old_content_hash": old["content_hash"],
                            "new_content_hash": action.content_hash,
                            "mention_sent": bool(mention_sent), "mention_sha256": self.mention_sha256 if mention_sent else ""}
                except CommentCapabilityError as exc:
                    reply_supported = False
                    # fall through to replace
                    cap_note = str(exc)[:200]
                except Exception as exc:  # noqa: BLE001 - reply failed for another reason; do not lose the update
                    cap_note = f"{type(exc).__name__}: {str(exc)[:180]}"
                    reply_supported = False
            else:
                cap_note = "reply capability unavailable/cached"
            # 2) fallback: replace — create the new active comment first, then resolve old.
            try:
                new_cid, mention_sent = self._gw_create(gw, text)
            except Exception as exc:  # noqa: BLE001
                msg = f"update(替换) 创建新批注失败[{action.chapter_title or action.chapter}]：{type(exc).__name__}: {str(exc)[:180]}"
                needs_review.append(msg)
                return {"action": "update", "chapter": action.chapter, "chapter_title": action.chapter_title,
                        "comment_id": cid, "update_mode": "replace", "status": "failed", "error": str(exc)[:300],
                        "reason": action.reason, "reply_unsupported": cap_note}
            new_rec = _new_thread(new_cid, text, action)
            working.append(new_rec)
            by_id[new_cid] = new_rec
            if self.mention_open_id and not mention_sent:
                needs_review.append(f"替换新批注未携带@当前用户（mention）：网关不支持 mention_open_id 参数 [{action.chapter_title or action.chapter}]")
            old_resolved = False
            resolve_error = ""
            try:
                gw.resolve_comment(self.doc_token, cid)
                old_resolved = True
            except Exception as exc:  # noqa: BLE001
                resolve_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                msg = f"update(替换) 旧批注未成功解决[{action.chapter_title or action.chapter}] {cid}：{resolve_error}"
                needs_review.append(msg)
                target.needs_review = msg
            old = {"rating": target.rating, "content_hash": target.content_hash, "text_hash": target.last_text_hash}
            target.history.append({"type": "replaced", "replaced_by": new_cid, "at": self._now(), **old,
                                   "new_content_hash": action.content_hash, "resolved_old": old_resolved})
            target.updated_at = self._now()
            if old_resolved:
                target.status = "resolved"
                target.resolved_at = self._now()
                target.resolved_reason = "replaced_on_update"
                target.platform_status = "resolved"
            else:
                target.needs_review = f"resolve_failed: {resolve_error}"
            new_rec.history.append({"type": "replaces", "replaced_comment_id": cid, "at": self._now()})
            return {"action": "update", "chapter": action.chapter, "chapter_title": action.chapter_title,
                    "comment_id": new_cid, "previous_comment_id": cid, "update_mode": "replace",
                    "old_resolved": old_resolved, "status": "updated" if old_resolved else "partial",
                    "reason": action.reason, "reply_unsupported": cap_note,
                    "new_content_hash": action.content_hash,
                    "mention_sent": bool(mention_sent), "mention_sha256": self.mention_sha256 if mention_sent else ""}

        def _exec_resolve(action: Any) -> dict[str, Any]:
            cid = action.comment_id or ""
            target = by_id.get(cid)
            try:
                gw.resolve_comment(self.doc_token, cid)
            except Exception as exc:  # noqa: BLE001
                msg = f"{action.action} 失败[{action.chapter_title or action.chapter}] {cid}：{type(exc).__name__}: {str(exc)[:180]}"
                needs_review.append(msg)
                if target is not None:
                    target.needs_review = msg
                return {"action": action.action, "chapter": action.chapter, "chapter_title": action.chapter_title,
                        "comment_id": cid, "status": "failed", "reason": action.reason, "error": str(exc)[:300]}
            if target is not None:
                target.history.append({"type": "resolved", "at": self._now(), "reason": action.reason})
                target.status = "resolved"
                target.resolved_at = self._now()
                target.resolved_reason = action.reason
                target.updated_at = self._now()
                target.platform_status = "resolved"
            return {"action": action.action, "chapter": action.chapter, "chapter_title": action.chapter_title,
                    "comment_id": cid, "status": "resolved", "reason": action.reason}

        for action in plan.actions:
            if action.action == "create":
                executed.append(_exec_create(action))
            elif action.action == "update":
                executed.append(_exec_update(action))
            elif action.action in ("resolve", "cleanup"):
                executed.append(_exec_resolve(action))
            elif action.action == "skip":
                executed.append({"action": "skip", "chapter": action.chapter, "chapter_title": action.chapter_title,
                                 "comment_id": action.comment_id, "reason": action.reason, "status": "skipped"})
            else:
                msg = f"未知批注动作：{action.action}"
                needs_review.append(msg)
                executed.append({"action": action.action, "status": "failed", "error": msg})

        # ---- readback: platform list is the truth ----
        try:
            platform2 = self._readback_platform()
        except Exception as exc:  # noqa: BLE001 - post-write readback failure must not be reported as success
            msg = f"回读失败[readback]：{type(exc).__name__}: {str(exc)[:200]}"
            needs_review.append(msg)
            for t in working:
                if t.status == "active" and not t.needs_review:
                    t.needs_review = msg
                if t.status == "active":
                    t.readback_verified = False
            saved = working + list(missing)
            self._save_state(saved)
            unverified = self._build_readback(secs, review_list, [], foreign, missing, [])
            unverified["readback_failed"] = True
            unverified["readback_error"] = msg
            unverified["verification"] = {"ok": False, "issues": [msg]}
            unverified["active_count"] = 0
            unverified["covered_count"] = 0
            unverified["threads"] = [t.to_dict() for t in saved]
            # QA facts are computed from ZERO verified active comments: the reply
            # must be marked incomplete/red, never claim all chapters were posted.
            qa = self._compute_qa(secs, review_list, [])
            return OnlineSyncResult(
                plan=plan, executed=executed, readback=unverified, threads=saved, qa=qa,
                needs_review=needs_review, status="partial", applied=True, synced_at=now,
            )
        state_for_readback = working + list(missing)
        managed2, foreign2, missing2 = reconcile_threads(state_for_readback, platform2, secs)
        # thread metadata for comments created/replaced in this run is already in working;
        # reconcile returns copies with platform status. Persist reconciled metadata.
        final_threads = managed2 + missing2
        readback = self._build_readback(secs, review_list, managed2, foreign2, missing2, platform2)
        for msg in readback["verification"]["issues"]:
            if msg not in needs_review:
                needs_review.append(msg)
        # failures recorded on threads
        for t in final_threads:
            if t.needs_review and t.needs_review not in needs_review:
                needs_review.append(t.needs_review)
        # Also persist final_text metadata changes from replaced/reply: managed2 copies carry working fields.
        self._save_state(final_threads)
        readback["threads"] = [t.to_dict() for t in final_threads]
        qa = self._compute_qa(secs, review_list, managed2)
        status = "ok" if not needs_review and readback["verification"]["ok"] else "partial"
        return OnlineSyncResult(
            plan=plan, executed=executed, readback=readback, threads=final_threads, qa=qa,
            needs_review=needs_review, status=status, applied=True, synced_at=now,
        )

    # -- finalize gate ---------------------------------------------------------
    def finalize(self, confirmation: FinalizeConfirmation | Mapping[str, Any] | None = None, *,
                 sections: Sequence[Section] | None = None) -> OnlineSyncResult:
        """Seal/archive all active comments — only with explicit human confirmation.

        Without a valid user / business-owner ``FinalizeConfirmation`` the offline
        ``plan_comments`` gate emits no destructive action and ``can_finalize`` is
        false; this method then returns ``status='blocked'`` without any write.
        AI self-confirmation is rejected (blocker ``ai_cannot_finalize``).
        """
        secs = list(sections if sections is not None else self.extract_sections())
        now = self._now()
        platform = self._readback_platform()
        state = self._state_threads()
        managed, foreign, missing = reconcile_threads(state, platform, secs)
        existing = [t.to_plan_thread() for t in managed]
        plan = plan_comments(existing, new_reviews=(), confirmation=confirmation, finalize=True)
        if not plan.can_finalize:
            blockers = list(plan.blockers) or ["user_confirmation_required"]
            readback = self._build_readback(secs, (), managed, foreign, missing, platform, finalize=True)
            readback["threads"] = [t.to_dict() for t in managed] + [t.to_dict() for t in missing]
            return OnlineSyncResult(
                plan=plan, executed=[], readback=readback, threads=list(managed) + list(missing),
                qa=self._compute_qa(secs, (), managed), needs_review=[],
                status="blocked", blockers=blockers, finalize=True, applied=False, synced_at=now,
            )
        gw = self._require_comments()
        working = [copy.deepcopy(t) for t in managed]
        by_id = {t.comment_id: t for t in working}
        executed: list[dict[str, Any]] = []
        needs_review: list[str] = []
        for action in plan.actions:
            if action.action == "resolve":
                cid = action.comment_id or ""
                try:
                    gw.resolve_comment(self.doc_token, cid)
                except Exception as exc:  # noqa: BLE001
                    msg = f"finalize 解决批注失败 {cid}：{type(exc).__name__}: {str(exc)[:180]}"
                    needs_review.append(msg)
                    executed.append({"action": "resolve", "chapter": action.chapter, "comment_id": cid,
                                     "status": "failed", "reason": action.reason, "error": str(exc)[:300]})
                    continue
                t = by_id.get(cid)
                if t is not None:
                    t.history.append({"type": "finalize", "at": self._now(), "reason": action.reason})
                    t.status = "resolved"
                    t.resolved_at = self._now()
                    t.resolved_reason = action.reason
                    t.updated_at = self._now()
                    t.platform_status = "resolved"
                executed.append({"action": "resolve", "chapter": action.chapter, "chapter_title": action.chapter_title,
                                 "comment_id": cid, "status": "resolved", "reason": action.reason})
            elif action.action == "skip":
                executed.append({"action": "skip", "chapter": action.chapter, "comment_id": action.comment_id,
                                 "reason": action.reason, "status": "skipped"})
        platform2 = self._readback_platform()
        managed2, foreign2, missing2 = reconcile_threads(working + list(missing), platform2, secs)
        final_threads = managed2 + missing2
        readback = self._build_readback(secs, (), managed2, foreign2, missing2, platform2, finalize=True)
        for msg in readback["verification"]["issues"]:
            if msg not in needs_review:
                needs_review.append(msg)
        self._save_state(final_threads)
        readback["threads"] = [t.to_dict() for t in final_threads]
        qa = self._compute_qa(secs, (), managed2)
        status = "ok" if not needs_review and readback["verification"]["ok"] else "partial"
        return OnlineSyncResult(
            plan=plan, executed=executed, readback=readback, threads=final_threads, qa=qa,
            needs_review=needs_review, status=status, blockers=[], finalize=True, applied=True,
            synced_at=now,
        )

    # -- reply -----------------------------------------------------------------
    def build_reply(
        self,
        reviews: Any,
        *,
        completed: Sequence[Any] | None = None,
        pending: Sequence[Any] | None = None,
        sections: Sequence[Section] | None = None,
        flow_title: str | None = None,
        readback_threads: Sequence[ThreadRecord] | None = None,
    ) -> OnlineReplyResult:
        """Build + validate the three-section reply from real readback + delivery facts.

        ``completed`` / ``pending`` are caller-provided delivery facts (plain strings
        or ``{"summary": ...}``); nothing is invented here when they are missing.
        ``qa`` is computed by ``qa_facts`` from the actual platform comment readback
        (and local metadata) against all current sections — so the 质检情况 paragraph
        always matches real active comment counts. The reply is never delivered.
        """
        if hasattr(reviews, "reviews"):
            review_list: list[ChapterReview] = list(reviews.reviews)  # type: ignore[union-attr]
        else:
            review_list = list(reviews)
        secs = list(sections if sections is not None else self.extract_sections())
        if readback_threads is None:
            managed = self._readback_managed(secs)
        else:
            managed = [t for t in readback_threads
                       if not t.missing_on_platform and getattr(t, "readback_verified", True)]
        qa = self._compute_qa(secs, review_list, managed)
        title = str(flow_title if flow_title is not None else self.flow_title).strip()
        if not title:
            meta = self._last_meta or self.reader.get_doc_meta(self.doc_token)
            title = str((meta or {}).get("title") or "")
        facts = ReplyFacts(
            flow_title=title,
            doc_url=self.doc_url,
            completed=tuple(filter_excluded_facts(list(completed or ()))),
            pending=tuple(filter_excluded_facts(list(pending or ()))),
            qa=qa,
        )
        result = self.reply_builder.build_result(facts)
        issues = [i.to_dict() for i in result.issues]
        if result.ok and result.text:
            issues = [i.to_dict() for i in validate_reply(result.text, facts, self.reply_builder.policy)]
        return OnlineReplyResult(
            facts=facts, result=result, issues=issues, qa=qa,
            delivered=False, delivery_channel="none", generated_at=self._now(),
        )

    def _readback_managed(self, sections: Sequence[Section]) -> list[ThreadRecord]:
        platform = self._readback_platform()
        state = self._state_threads()
        managed, _foreign, _missing = reconcile_threads(state, platform, sections)
        return managed

    # -- evidence helpers ------------------------------------------------------
    def comment_ids_summary(self, threads: Sequence[ThreadRecord]) -> dict[str, Any]:
        """Stable per-chapter comment id summary for comment_ids.json."""
        by_chapter: dict[str, dict[str, Any]] = {}
        resolved_ids: list[str] = []
        active_ids: list[str] = []
        for t in threads:
            row = by_chapter.setdefault(t.chapter_title or t.chapter, {
                "chapter": t.chapter, "chapter_title": t.chapter_title or t.chapter,
                "active_comment_ids": [], "resolved_comment_ids": [], "ratings": [], "content_hashes": [],
            })
            if t.status == "active":
                row["active_comment_ids"].append(t.comment_id)
                row["ratings"].append(t.rating)
                row["content_hashes"].append(t.content_hash)
                active_ids.append(t.comment_id)
            else:
                row["resolved_comment_ids"].append(t.comment_id)
                resolved_ids.append(t.comment_id)
        return {
            "schema": "flow.expert.online-review.comment-ids/1.0",
            "doc_token": self.doc_token,
            "doc_url": self.doc_url,
            "active_comment_ids": active_ids,
            "resolved_comment_ids": resolved_ids,
            "chapters": by_chapter,
            "generated_at": self._now(),
        }
