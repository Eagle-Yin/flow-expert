"""Real reply message delivery (Feishu IM) with receipt, readback and idempotency.

This module closes the last gap of the review/reply loop: the reply text built by
``ReplyBuilder`` is sent as ONE formal message through the Feishu IM API using
``receive_id_type=open_id``, and delivery is only reported as successful when the
platform returns ``code=0`` plus a non-empty ``message_id`` (``om_...``) AND an
independent message readback returns the same content hash.

Design rules (R-RPY-01 / D11-08 / D11-10):
  * ``deliver`` is idempotent by ``idempotency_key``: a delivered key is never
    sent twice; the Feishu send body also carries ``uuid`` so the platform
    deduplicates retries within its window.
  * A failed send NEVER fabricates ``message_id`` or success. The receipt records
    ``stage`` / ``reason`` / ``hint`` / ``retryable`` and can be retried with the
    same key.
  * The reply text is validated (forbidden terms / local paths / shape) before
    any network call.
  * Raw text is never written to ledger/journal files; only masked preview and
    SHA-256 are persisted.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping

from .reply import ReplyIssue, ReplyPolicy, validate_reply

__all__ = [
    "DeliveryError",
    "FeishuImTransport",
    "ReplyDeliveryService",
    "extract_message_text",
    "DELIVERY_RECEIPT_SCHEMA",
]

DELIVERY_RECEIPT_SCHEMA = "flow.expert.message-delivery/1.0"

_LOCAL_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[A-Za-z]:[\\/]|\\\\\\\\[A-Za-z0-9._-]+\\\\|file://|(?:^|[\s(])/(?:Users|home|tmp|var|etc|opt|root)/)"
)
_DOC_URL_RE = re.compile(r"(https?://[^\s)\]]*?/(?:docx|sheets|wiki|file)/[A-Za-z0-9]+)")
_EXCLUDED_TOPIC_RE = re.compile(r"(?:7\s*[\.．]\s*2|制度支撑|请补充制度支撑文件|请补充制度文件)")


class DeliveryError(RuntimeError):
    def __init__(self, message: str, *, stage: str = "delivery", reason: str = "DELIVERY_FAILED",
                 hint: str = "核对接收人 open_id、应用消息权限与网络后重试；本次未送达"):
        super().__init__(message)
        self.stage = stage
        self.reason = reason
        self.hint = hint


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mask_doc_tokens(text: str) -> str:
    def repl(m: re.Match[str]) -> str:
        url = m.group(1)
        parts = url.rsplit("/", 1)
        tok = parts[-1]
        if len(tok) > 10:
            tok = tok[:4] + "…" + tok[-4:]
        return parts[0] + "/" + tok

    return _DOC_URL_RE.sub(repl, str(text or ""))


def _mask_id(value: Any, head: int = 6, tail: int = 4) -> str:
    s = str(value or "")
    if not s:
        return ""
    if len(s) <= head + tail + 2:
        return s[:2] + "***"
    return s[:head] + "…" + s[-tail:]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def extract_message_text(item: Mapping[str, Any]) -> str:
    """Extract plain text from a Feishu IM message item (msg_type=text)."""
    body = item.get("body") if isinstance(item, Mapping) else None
    content = body.get("content") if isinstance(body, Mapping) else None
    if isinstance(content, str):
        try:
            obj = json.loads(content)
        except Exception:  # noqa: BLE001
            return ""
        if isinstance(obj, Mapping) and isinstance(obj.get("text"), str):
            return str(obj["text"])
    if isinstance(item, Mapping) and isinstance(item.get("text"), str):
        return str(item["text"])
    return ""


class FeishuImTransport:
    """Thin Feishu IM transport over the product ``FeishuClient`` (tenant token)."""

    def __init__(self, client: Any, *, receive_id_type: str = "open_id"):
        self.client = client
        self.receive_id_type = receive_id_type

    def send_text(self, receive_id: str, text: str, *, uuid: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {
            "receive_id": receive_id,
            "msg_type": "text",
            "content": json.dumps({"text": text}, ensure_ascii=False),
        }
        if uuid:
            body["uuid"] = str(uuid)[:50]
        return self.client.call(
            "POST", "/im/v1/messages", body=body,
            params={"receive_id_type": self.receive_id_type},
            what="im:send_text",
        )

    def get_message(self, message_id: str) -> dict[str, Any]:
        return self.client.call("GET", f"/im/v1/messages/{message_id}", what="im:get_message")

    def list_chat_messages(self, chat_id: str, start_time: int, end_time: int) -> dict[str, Any]:
        return self.client.call(
            "GET", "/im/v1/messages",
            params={
                "container_id_type": "chat", "container_id": chat_id,
                "start_time": str(max(0, int(start_time))), "end_time": str(max(0, int(end_time))),
                "page_size": 50, "sort_type": "ByCreateTimeAsc",
            },
            what="im:list_chat_messages",
        )


class ReplyDeliveryService:
    """Send one formal reply message with receipt + readback + idempotency ledger."""

    def __init__(self, transport: Any, *, state_dir: str | Path, policy: ReplyPolicy | None = None,
                 clock: Callable[[], str] | None = None):
        self.transport = transport
        self.state_dir = Path(state_dir)
        self.policy = policy or ReplyPolicy()
        self._clock = clock or (lambda: "")
        self.ledger_path = self.state_dir / "delivery_ledger.json"
        self.receipts_dir = self.state_dir / "receipts"

    # -- validation -----------------------------------------------------------
    def validate_text(self, text: str) -> list[ReplyIssue]:
        issues: list[ReplyIssue] = []
        if not isinstance(text, str) or not text.strip():
            return [ReplyIssue("REPLY_EMPTY", "回复内容为空，拒绝发送")]
        if _LOCAL_PATH_RE.search(text):
            issues.append(ReplyIssue("LOCAL_PATH", "回复包含本地路径/文件地址，禁止发送"))
        if _EXCLUDED_TOPIC_RE.search(text):
            issues.append(ReplyIssue(
                "FORBIDDEN_TERM", "回复提及 7.2 制度支撑（不校验/不提示/不索要，禁止进入正式回复）",
                detail={"term": _EXCLUDED_TOPIC_RE.search(text).group(0), "kind": "excluded_topic"},
            ))
        try:
            issues.extend(validate_reply(text, None, self.policy))
        except Exception as exc:  # noqa: BLE001
            issues.append(ReplyIssue("REPLY_INVALID", f"回复校验异常：{type(exc).__name__}: {str(exc)[:120]}"))
        return issues

    # -- ledger ---------------------------------------------------------------
    def _load_ledger(self) -> dict[str, Any]:
        if not self.ledger_path.is_file():
            return {"schema": DELIVERY_RECEIPT_SCHEMA, "receipts": {}}
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {"schema": DELIVERY_RECEIPT_SCHEMA, "receipts": {}}
        if not isinstance(raw, dict) or not isinstance(raw.get("receipts"), dict):
            return {"schema": DELIVERY_RECEIPT_SCHEMA, "receipts": {}}
        return raw

    def _save_receipt(self, receipt: dict[str, Any]) -> None:
        key = str(receipt.get("idempotency_key") or "")
        ledger = self._load_ledger()
        ledger["receipts"][key] = dict(receipt)
        _atomic_write_json(self.ledger_path, ledger)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", key)[:80] or "receipt"
        _atomic_write_json(self.receipts_dir / f"{safe_name}.json", receipt)

    # -- deliver --------------------------------------------------------------
    def deliver(
        self,
        text: str,
        *,
        receive_id: str,
        idempotency_key: str = "",
        flow_title: str = "",
        doc_url: str = "",
    ) -> dict[str, Any]:
        now = str(self._clock() or "")
        base: dict[str, Any] = {
            "schema": DELIVERY_RECEIPT_SCHEMA,
            "channel": "feishu_im",
            "flow_title": flow_title,
            "receive_id_type": str(getattr(self.transport, "receive_id_type", "open_id")),
            "receive_id_masked": _mask_id(receive_id),
            "sent_at": now,
            "delivered": False,
            "message_id": None,
            "code": None,
        }
        if not str(receive_id or "").strip():
            return {**base, "ok": False, "status": "failed", "stage": "delivery_send",
                    "reason": "RECEIVE_ID_REQUIRED", "hint": "缺少接收人 open_id，未发送", "send_calls": 0,
                    "retryable": False, "idempotency_key": idempotency_key or None}
        issues = self.validate_text(text)
        if issues:
            return {**base, "ok": False, "status": "rejected", "stage": "delivery_validate",
                    "reason": "REPLY_INVALID", "hint": "回复文本未通过禁项/格式校验，未发送",
                    "issues": [i.to_dict() for i in issues], "send_calls": 0, "retryable": False,
                    "idempotency_key": idempotency_key or None}
        key = str(idempotency_key or "").strip() or _sha256_text(f"{receive_id}|{flow_title}|{text}")[:32]
        key = key[:50]
        ledger = self._load_ledger()
        existing = ledger["receipts"].get(key)
        if isinstance(existing, dict) and existing.get("delivered") is True and existing.get("message_id"):
            return {**existing, "ok": True, "status": "delivered", "stage": "delivered",
                    "deduplicated": True, "idempotent_replay": True, "send_calls": 0}
        attempts = int((existing or {}).get("attempts") or 0) + 1
        content_sha = _sha256_text(text)
        receipt: dict[str, Any] = {
            **base,
            "idempotency_key": key,
            "attempts": attempts,
            "send_calls": 1,
            "content_sha256": content_sha,
            "content_chars": len(text),
            "content_masked": _mask_doc_tokens(text),
            "doc_url_masked": _mask_doc_tokens(doc_url),
        }
        # ---- send ----
        try:
            payload = self.transport.send_text(receive_id, text, uuid=key)
        except Exception as exc:  # noqa: BLE001 - failure recorded, never fabricated as success
            target = getattr(exc, "to_dict", None)
            info = target() if callable(target) else {}
            stage = str(info.get("stage") or getattr(exc, "stage", "") or "im:send")
            reason = str(info.get("reason") or getattr(exc, "reason", "") or type(exc).__name__).upper()
            hint = str(info.get("hint") or getattr(exc, "hint", "") or
                       "发送失败：核对 open_id 接收人、应用 im:message 权限与网络后重试；本次未送达")
            out = {**receipt, "ok": False, "status": "failed", "stage": "delivery_send", "reason": reason,
                   "hint": hint, "error": f"{type(exc).__name__}: {str(exc)[:240]}", "retryable": True}
            self._save_receipt(out)
            return out
        code = payload.get("code") if isinstance(payload, Mapping) else None
        data = payload.get("data") if isinstance(payload, Mapping) and isinstance(payload.get("data"), Mapping) else {}
        message_id = str(data.get("message_id") or "") if isinstance(data, Mapping) else ""
        chat_id = str(data.get("chat_id") or "") if isinstance(data, Mapping) else ""
        receipt["code"] = code
        receipt["message_id"] = message_id or None
        receipt["chat_id_masked"] = _mask_id(chat_id) if chat_id else ""
        if code not in (0, None) or not message_id:
            out = {**receipt, "ok": False, "status": "failed", "stage": "delivery_send",
                   "reason": "MESSAGE_ID_MISSING" if code == 0 else f"SEND_FAILED_CODE_{code}",
                   "hint": "飞书发送接口未返回 code=0 或 message_id；不视为送达，可用同一幂等键重试",
                   "retryable": True}
            self._save_receipt(out)
            return out
        # ---- readback: GET /im/v1/messages/{message_id} ----
        readback: dict[str, Any] = {"checked": False, "ok": False, "content_sha256": None,
                                    "content_matches": False, "chat_window_count": None}
        try:
            msg_payload = self.transport.get_message(message_id)
            items = ((msg_payload.get("data") or {}).get("items") or []) if isinstance(msg_payload, Mapping) else []
            item = items[0] if items and isinstance(items[0], Mapping) else {}
            rb_text = extract_message_text(item)
            rb_sha = _sha256_text(rb_text) if rb_text else None
            readback.update({
                "checked": True,
                "ok": bool(rb_sha is not None and rb_sha == content_sha and item.get("deleted") is not True),
                "content_sha256": rb_sha,
                "content_matches": bool(rb_sha is not None and rb_sha == content_sha),
                "message_id_matches": str(item.get("message_id") or "") == message_id,
                "msg_type": item.get("msg_type"),
                "chat_id_masked": _mask_id(item.get("chat_id") or chat_id),
                "create_time": item.get("create_time"),
            })
            rb_chat = str(item.get("chat_id") or chat_id or "")
            if rb_chat and item.get("create_time"):
                try:
                    ct = int(str(item.get("create_time")))
                    if ct > 10 ** 12:  # Feishu create_time is milliseconds; list window is seconds
                        ct_sec = ct // 1000
                    else:
                        ct_sec = ct
                    start_sec = max(0, ct_sec - 120)
                    end_sec = ct_sec + 15
                    citems: list[Any] = []
                    page_token = ""
                    for _ in range(5):
                        if page_token:
                            listed = self.transport.client.call(
                                "GET", "/im/v1/messages",
                                params={"container_id_type": "chat", "container_id": rb_chat,
                                        "start_time": str(start_sec), "end_time": str(end_sec),
                                        "page_size": 50, "sort_type": "ByCreateTimeAsc",
                                        "page_token": page_token},
                                what="im:list_chat_messages",
                            )
                        else:
                            listed = self.transport.list_chat_messages(rb_chat, start_sec, end_sec)
                        data_obj = (listed.get("data") or {}) if isinstance(listed, Mapping) else {}
                        citems.extend(data_obj.get("items") or [])
                        if not data_obj.get("has_more"):
                            break
                        page_token = str(data_obj.get("page_token") or "")
                        if not page_token:
                            break
                    same = [m for m in citems if (str(m.get("message_id") or "") == message_id
                                                  or _sha256_text(extract_message_text(m)) == content_sha)]
                    readback["chat_window_count"] = len(same)
                    readback["chat_window_messages"] = len(citems)
                    readback["chat_window_seconds"] = [start_sec, end_sec]
                    readback["chat_window_ok"] = len(same) == 1
                except Exception as exc:  # noqa: BLE001 - conversation listing may be permission-limited
                    readback["chat_window_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        except Exception as exc:  # noqa: BLE001
            readback["checked"] = True
            readback["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        receipt["readback"] = readback
        if not readback.get("ok"):
            out = {**receipt, "ok": False, "status": "unconfirmed", "stage": "delivery_readback",
                   "reason": "READBACK_FAILED" if readback.get("error") else "READBACK_MISMATCH",
                   "hint": "发送已返回 message_id，但独立回读未确认为同一内容；不报成功，请按 message_id 人工核对或重试",
                   "retryable": True}
            self._save_receipt(out)
            return out
        if readback.get("chat_window_count") is not None and readback.get("chat_window_count") != 1:
            out = {**receipt, "ok": False, "status": "unconfirmed", "stage": "delivery_readback",
                   "reason": "DUPLICATE_OR_MISSING_IN_CHAT", "hint": "会话记录中同一消息不是恰好 1 条；不报成功",
                   "retryable": False}
            self._save_receipt(out)
            return out
        out = {**receipt, "ok": True, "status": "delivered", "stage": "delivered",
               "delivered": True, "message_id_prefix_ok": message_id.startswith("om_"),
               "delivery_note": "飞书 IM 发送 code=0 + message_id 非空 + 独立回读内容哈希一致；仅 1 条正式文本消息"}
        self._save_receipt(out)
        return out
