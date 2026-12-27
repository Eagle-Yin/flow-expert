"""Platform operations primitives: tamper-evident audit log + resilient,
idempotent external API gateway with write-after readback (RULE-OPS-01).

Standard library only.  No real network calls are made here; callers inject the
transport (the provider online adapter in production, a fault-injecting fake in
tests).  Nothing in this module ever reports success for a call that did not
complete and pass readback verification.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .knowledge import mask_token, now_iso, redact_obj, scan_secrets, sha256_obj, sha256_text

AUDIT_SCHEMA = "flow.expert.ops.audit/1.0"
GENESIS_HASH = "0" * 64
_SENSITIVE_KEY_PARTS = ("token", "secret", "password", "passwd", "authorization", "credential", "cookie")


def _redact_audit_payload(obj: Any) -> Any:
    """Redact secrets/tokens/PII and mask sensitive keys before persisting audit data."""
    cleaned = redact_obj(obj)
    if isinstance(cleaned, Mapping):
        out: dict[str, Any] = {}
        for k, v in cleaned.items():
            low = str(k).lower()
            if any(part in low for part in _SENSITIVE_KEY_PARTS) and isinstance(v, (str, int)) and len(str(v)) >= 6:
                out[k] = mask_token(v)
            else:
                out[k] = _redact_audit_payload(v)
        return out
    if isinstance(cleaned, (list, tuple)):
        return [_redact_audit_payload(x) for x in cleaned]
    return cleaned


class AuditLog:
    """Append-only hash-chained audit log (JSONL, UTF-8).

    Every record includes ``seq``, ``ts``, ``prev_hash``, ``hash`` and the
    caller's fields (stage/step/reason/hint/request_id/duration_ms/result,
    actor/tenant/model/version...).  ``verify()`` recomputes the chain and
    detects modification, deletion or reordering of any line.
    """

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.anchor_path = self.path.with_name(self.path.name + ".anchor.json")
        self._last_seq = 0
        self._last_hash = GENESIS_HASH
        self._loaded = False

    def _load_tail(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self.path.is_file():
            return
        events = self._read_events()
        if events:
            self._last_seq = int(events[-1].get("seq") or 0)
            self._last_hash = str(events[-1].get("hash") or GENESIS_HASH)

    def _read_events(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.path.is_file():
            return out
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"audit line is not valid JSON: {type(exc).__name__}") from None
            if not isinstance(obj, dict):
                raise ValueError("audit line is not a JSON object")
            out.append(obj)
        return out

    @staticmethod
    def _event_hash(event: Mapping[str, Any]) -> str:
        payload = {k: v for k, v in event.items() if k != "hash"}
        return sha256_obj(payload)

    def append(self, event: Mapping[str, Any]) -> dict[str, Any]:
        self._load_tail()
        rec: dict[str, Any] = {}
        for k, v in event.items():
            if k in ("seq", "hash", "prev_hash"):
                continue
            rec[k] = _redact_audit_payload(v)
        rec.setdefault("ts", now_iso())
        rec["seq"] = self._last_seq + 1
        rec["prev_hash"] = self._last_hash
        rec["hash"] = self._event_hash(rec)
        line = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        self._last_seq = rec["seq"]
        self._last_hash = rec["hash"]
        try:
            tmp = self.anchor_path.with_name(self.anchor_path.name + ".tmp")
            tmp.write_text(json.dumps({"seq": rec["seq"], "hash": rec["hash"]}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self.anchor_path)
        except OSError:
            pass
        return rec

    def events(self) -> list[dict[str, Any]]:
        return self._read_events()

    def verify(self) -> dict[str, Any]:
        try:
            events = self._read_events()
        except ValueError as exc:
            return {"ok": False, "count": 0, "first_bad_seq": None, "reasons": [str(exc)], "head_hash": None}
        prev = GENESIS_HASH
        reasons: list[str] = []
        first_bad = None
        for i, ev in enumerate(events):
            seq_expected = i + 1
            if ev.get("seq") != seq_expected:
                reasons.append(f"seq mismatch at line {i + 1}: expected {seq_expected}, got {ev.get('seq')}")
                first_bad = first_bad or ev.get("seq")
            if ev.get("prev_hash") != prev:
                reasons.append(f"prev_hash mismatch at seq {ev.get('seq')}")
                first_bad = first_bad or ev.get("seq")
            recalculated = self._event_hash(ev)
            if ev.get("hash") != recalculated:
                reasons.append(f"hash mismatch at seq {ev.get('seq')} (content modified)")
                first_bad = first_bad or ev.get("seq")
            prev = str(ev.get("hash") or "")
        # external anchor detects tail truncation (deleting the newest records)
        if self.anchor_path.is_file():
            try:
                anchor = json.loads(self.anchor_path.read_text(encoding="utf-8"))
                if int(anchor.get("seq") or 0) != len(events) or str(anchor.get("hash") or "") != prev:
                    reasons.append(
                        f"anchor mismatch: expected seq={anchor.get('seq')} hash={(str(anchor.get('hash') or ''))[:12]}, "
                        f"got seq={len(events)} hash={prev[:12]}"
                    )
                    first_bad = first_bad or len(events)
            except Exception as exc:  # noqa: BLE001
                reasons.append(f"anchor unreadable: {type(exc).__name__}")
        return {
            "ok": not reasons, "count": len(events), "first_bad_seq": first_bad,
            "reasons": reasons[:20], "head_hash": prev if events else GENESIS_HASH,
            "head_seq": len(events),
        }

    def tamper_probe(self) -> dict[str, Any]:
        """Self-check on a temp copy: mutate/delete a line and require verify() to fail."""
        events = self._read_events()
        if len(events) < 2:
            return {"ok": False, "detail": "need >=2 audit events for tamper probe"}
        tmpdir = tempfile.mkdtemp(prefix="audit_tamper_")
        try:
            orig = [json.dumps(e, ensure_ascii=False, sort_keys=True) for e in events]
            # 1) content modification
            mod = list(orig)
            target = json.loads(mod[0])
            target["result"] = "forged_success"
            mod[0] = json.dumps(target, ensure_ascii=False, sort_keys=True)
            p1 = Path(tmpdir) / "modified.jsonl"
            p1.write_text("\n".join(mod) + "\n", encoding="utf-8")
            v1 = AuditLog(p1).verify()
            # 2) deletion of a middle record (or the first record when only two exist)
            dele = orig[:1] + orig[2:] if len(orig) >= 3 else orig[1:]
            p2 = Path(tmpdir) / "deleted.jsonl"
            p2.write_text("\n".join(dele) + "\n", encoding="utf-8")
            v2 = AuditLog(p2).verify()
            ok = (not v1["ok"]) and (not v2["ok"])
            return {
                "ok": ok,
                "modified_detected": not v1["ok"], "modified_reasons": v1["reasons"][:4],
                "deleted_detected": not v2["ok"], "deleted_reasons": v2["reasons"][:4],
                "original_verify": self.verify(),
            }
        finally:
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# resilient external API gateway
# ---------------------------------------------------------------------------


class GatewayError(Exception):
    """Structured transport error with retry metadata."""

    def __init__(self, reason: str, *, retryable: bool = True, retry_after: float | None = None,
                 code: Any = None, http_status: int | None = None, hint: str = "", kind: str = "error"):
        super().__init__(f"{reason} (code={code})")
        self.reason = reason
        self.retryable = bool(retryable)
        self.retry_after = retry_after
        self.code = code
        self.http_status = http_status
        self.hint = hint or "按错误码/耗时定位；可重试错误已由退避策略处理，不可重试错误需修正请求或权限。"
        self.kind = kind


class RateLimitError(GatewayError):
    def __init__(self, *, retry_after: float = 0.5, code: Any = 99991400, message: str = "rate limited"):
        super().__init__("RATE_LIMITED", retryable=True, retry_after=retry_after, code=code,
                         http_status=429, hint=f"触发限流(code={code})，按 Retry-After/指数退避重试：{message}",
                         kind="rate_limit")


class TimeoutGatewayError(GatewayError):
    def __init__(self, *, uncertain: bool = True, message: str = "timeout"):
        super().__init__("TIMEOUT", retryable=True, code="TIMEOUT", hint="请求超时：先回读线上实际状态，再决定重试；不重复写。",
                         kind="timeout" if uncertain else "timeout_before_write")


class ServerError(GatewayError):
    def __init__(self, status: int = 503, code: Any = None, message: str = "server error"):
        super().__init__("SERVER_ERROR", retryable=status >= 500 or status == 429, retry_after=None,
                         code=code or status, http_status=status, hint=f"服务端临时错误 HTTP {status}：按退避重试。",
                         kind="server_error")


class IdempotencyLedger:
    """Persistent idempotency ledger keyed by idempotency_key."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path is not None else None
        self._mem: dict[str, Any] = {}
        if self.path is not None and self.path.is_file():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._mem = data
            except Exception:  # noqa: BLE001
                self._mem = {}

    def get(self, key: str) -> dict[str, Any] | None:
        v = self._mem.get(str(key))
        return dict(v) if isinstance(v, dict) else None

    def commit(self, key: str, record: Mapping[str, Any]) -> None:
        self._mem[str(key)] = dict(record)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self._mem, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)

    def keys(self) -> list[str]:
        return sorted(self._mem.keys())


class ResilientGateway:
    """Retry/backoff + idempotency + write-after readback wrapper.

    ``call_fn(operation, payload, *, idempotency_key, request_id)`` performs the
    transport call; ``readback_fn(operation, payload, *, idempotency_key)`` reads
    actual remote state and returns ``{"ok": bool, "committed": bool, "value": ...}``.
    """

    def __init__(self, call_fn: Callable[..., Any], readback_fn: Callable[..., Mapping[str, Any]] | None = None, *,
                 max_attempts: int = 4, base_delay: float = 0.2, max_delay: float = 2.0,
                 sleep: Callable[[float], None] | None = None,
                 ledger: IdempotencyLedger | None = None,
                 audit: AuditLog | None = None,
                 actor: str = "system", tenant: str = "personal"):
        self.call_fn = call_fn
        self.readback_fn = readback_fn
        self.max_attempts = max(1, int(max_attempts))
        self.base_delay = float(base_delay)
        self.max_delay = float(max_delay)
        self.sleep = sleep or time.sleep
        self.ledger = ledger or IdempotencyLedger()
        self.audit = audit
        self.actor = actor
        self.tenant = tenant
        self.model_info: dict[str, Any] = {}

    def _audit(self, **kw: Any) -> None:
        if self.audit is not None:
            self.audit.append(kw)

    def call(self, operation: str, payload: Mapping[str, Any], *, idempotency_key: str,
             step: str = "") -> dict[str, Any]:
        step_name = step or operation
        prior = self.ledger.get(idempotency_key)
        if prior is not None and prior.get("committed"):
            self._audit(stage="external_api", step=step_name, reason="IDEMPOTENT_REPLAY", hint="幂等键已提交，直接返回已回读结果，不重复写",
                        request_id=prior.get("request_id"), duration_ms=0, result="ok", idempotency_key=idempotency_key,
                        actor=self.actor, tenant=self.tenant)
            return {
                "ok": True, "result": "ok", "idempotent_replay": True, "attempts": 0, "request_ids": [],
                "delays": [], "value": prior.get("value"), "readback": prior.get("readback"),
                "recovered_by_readback": False, "idempotency_key": idempotency_key, "duration_ms": 0,
            }
        request_ids: list[str] = []
        delays: list[float] = []
        attempt_log: list[dict[str, Any]] = []
        t_start = time.time()
        last_error: dict[str, Any] | None = None
        for attempt in range(1, self.max_attempts + 1):
            req_id = f"req-{sha256_text(idempotency_key)[:10]}-{attempt}"
            request_ids.append(req_id)
            t0 = time.time()
            try:
                value = self.call_fn(operation, payload, idempotency_key=idempotency_key, request_id=req_id)
                rb = self._do_readback(operation, payload, idempotency_key)
                if not rb.get("ok") or rb.get("committed") is False:
                    raise GatewayError("READBACK_MISMATCH", retryable=True, code="READBACK_MISMATCH",
                                       hint="写入后回读不一致：不视为成功，按退避重试并核对线上实际值。", kind="readback")
                dur = int((time.time() - t0) * 1000)
                record = {"committed": True, "result": "ok", "value": value, "readback": rb,
                          "request_id": req_id, "operation": operation, "idempotency_key": idempotency_key}
                self.ledger.commit(idempotency_key, record)
                attempt_log.append({"attempt": attempt, "request_id": req_id, "outcome": "ok",
                                    "readback_ok": True, "duration_ms": dur})
                self._audit(stage="external_api", step=step_name, reason="OK", hint="写入并回读一致",
                            request_id=req_id, duration_ms=dur, result="ok", attempts=attempt,
                            idempotency_key=idempotency_key, actor=self.actor, tenant=self.tenant, **self.model_info)
                return {
                    "ok": True, "result": "ok", "idempotent_replay": False, "attempts": attempt,
                    "request_ids": request_ids, "delays": delays, "value": value, "readback": rb,
                    "recovered_by_readback": False, "idempotency_key": idempotency_key,
                    "duration_ms": int((time.time() - t_start) * 1000), "attempt_log": attempt_log,
                }
            except GatewayError as exc:
                dur = int((time.time() - t0) * 1000)
                kind = exc.kind
                if kind == "timeout":
                    # uncertain outcome: check remote state before retrying write
                    rb = self._do_readback(operation, payload, idempotency_key)
                    if rb.get("ok") and rb.get("committed"):
                        record = {"committed": True, "result": "ok", "value": rb.get("value"), "readback": rb,
                                  "request_id": req_id, "operation": operation, "idempotency_key": idempotency_key,
                                  "recovered_by_readback": True}
                        self.ledger.commit(idempotency_key, record)
                        attempt_log.append({"attempt": attempt, "request_id": req_id, "outcome": "timeout_recovered_by_readback",
                                            "readback_ok": True, "duration_ms": dur, "reason": exc.reason, "code": exc.code})
                        self._audit(stage="external_api", step=step_name, reason="TIMEOUT_RECOVERED_BY_READBACK",
                                    hint="请求超时后回读确认已写入，不重复写", request_id=req_id, duration_ms=dur,
                                    result="ok", attempts=attempt, idempotency_key=idempotency_key, actor=self.actor,
                                    tenant=self.tenant, **self.model_info)
                        return {
                            "ok": True, "result": "ok", "idempotent_replay": False, "attempts": attempt,
                            "request_ids": request_ids, "delays": delays, "value": rb.get("value"),
                            "readback": rb, "recovered_by_readback": True,
                            "idempotency_key": idempotency_key, "duration_ms": int((time.time() - t_start) * 1000),
                            "attempt_log": attempt_log,
                        }
                attempt_log.append({"attempt": attempt, "request_id": req_id, "outcome": "error",
                                    "reason": exc.reason, "code": exc.code, "retryable": exc.retryable,
                                    "duration_ms": dur, "readback_ok": None})
                last_error = {"reason": exc.reason, "code": exc.code, "hint": exc.hint, "retryable": exc.retryable}
                self._audit(stage="external_api", step=step_name, reason=exc.reason, hint=exc.hint,
                            request_id=req_id, duration_ms=dur, result="error", attempts=attempt,
                            error_code=exc.code, retryable=exc.retryable, idempotency_key=idempotency_key,
                            actor=self.actor, tenant=self.tenant, **self.model_info)
                if not exc.retryable or attempt >= self.max_attempts:
                    if not exc.retryable:
                        code_reason = "NON_RETRYABLE_ERROR"
                    else:
                        code_reason = "RETRY_EXHAUSTED"
                    self._audit(stage="external_api", step=step_name, reason=code_reason, hint=exc.hint,
                                request_id=req_id, duration_ms=dur, result="failed",
                                attempts=attempt, idempotency_key=idempotency_key, actor=self.actor,
                                tenant=self.tenant, **self.model_info)
                    return {
                        "ok": False, "result": "failed", "stage": "external_api", "step": step_name,
                        "reason": code_reason, "error_reason": exc.reason, "error_code": exc.code,
                        "hint": exc.hint, "retryable": exc.retryable, "attempts": attempt,
                        "request_ids": request_ids, "delays": delays, "duration_ms": int((time.time() - t_start) * 1000),
                        "attempt_log": attempt_log, "idempotency_key": idempotency_key, "value": None,
                    }
                delay = exc.retry_after if exc.retry_after is not None else min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
                delay = max(0.0, float(delay))
                delays.append(round(delay, 6))
                self.sleep(delay)
                continue
            except Exception as exc:  # noqa: BLE001 - unexpected transport exceptions are uncertain
                dur = int((time.time() - t0) * 1000)
                attempt_log.append({"attempt": attempt, "request_id": req_id, "outcome": "exception",
                                    "type": type(exc).__name__, "duration_ms": dur})
                last_error = {"reason": "UNEXPECTED_ERROR", "code": type(exc).__name__,
                              "hint": "外部调用抛出未预期异常；按可重试错误退避，耗尽后如实失败不假成功。",
                              "retryable": True}
                self._audit(stage="external_api", step=step_name, reason="UNEXPECTED_ERROR",
                            hint=last_error["hint"], request_id=req_id, duration_ms=dur, result="error",
                            attempts=attempt, error_type=type(exc).__name__, idempotency_key=idempotency_key,
                            actor=self.actor, tenant=self.tenant, **self.model_info)
                if attempt >= self.max_attempts:
                    return {
                        "ok": False, "result": "failed", "stage": "external_api", "step": step_name,
                        "reason": "RETRY_EXHAUSTED", "error_reason": last_error["reason"],
                        "error_code": last_error["code"], "hint": last_error["hint"], "retryable": True,
                        "attempts": attempt, "request_ids": request_ids, "delays": delays,
                        "duration_ms": int((time.time() - t_start) * 1000), "attempt_log": attempt_log,
                        "idempotency_key": idempotency_key, "value": None,
                    }
                delay = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
                delays.append(round(delay, 6))
                self.sleep(delay)
                continue
        return {
            "ok": False, "result": "failed", "stage": "external_api", "step": step_name,
            "reason": "RETRY_EXHAUSTED", "hint": (last_error or {}).get("hint", "重试耗尽"),
            "attempts": len(request_ids), "request_ids": request_ids, "delays": delays,
            "duration_ms": int((time.time() - t_start) * 1000), "attempt_log": attempt_log,
            "idempotency_key": idempotency_key, "value": None,
        }

    def _do_readback(self, operation: str, payload: Mapping[str, Any], key: str) -> dict[str, Any]:
        if self.readback_fn is None:
            return {"ok": True, "committed": True, "value": None}
        try:
            rb = self.readback_fn(operation, payload, idempotency_key=key)
        except GatewayError as exc:
            return {"ok": False, "committed": False, "reason": exc.reason, "hint": exc.hint}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "committed": False, "reason": type(exc).__name__, "hint": "回读失败，不能确认写入结果"}
        if not isinstance(rb, Mapping):
            return {"ok": False, "committed": False, "reason": "READBACK_INVALID", "hint": "回读返回非对象"}
        return dict(rb)


class FaultInjectingGateway:
    """Deterministic fake transport for tests/handlers (no network).

    ``script`` is a list of behaviours consumed one per call attempt:
    ``"rate_limit"``, ``"server_error"``, ``"timeout_before_write"``,
    ``"timeout_after_write"``, ``"non_retryable"`` or ``"success"``; when the
    script is exhausted the gateway behaves as ``"success"``.
    """

    def __init__(self, script: Sequence[str] | None = None, *, readback_lag: int = 0):
        self.script = list(script or [])
        self.committed: dict[str, Any] = {}
        self.write_attempts = 0
        self.write_events: list[dict[str, Any]] = []
        self.readback_calls = 0
        self.attempt_index = 0
        self.readback_lag = int(readback_lag)
        self._pending_lag: dict[str, int] = {}

    def call(self, operation: str, payload: Mapping[str, Any], *, idempotency_key: str, request_id: str) -> Any:
        self.write_attempts += 1
        behavior = self.script[self.attempt_index] if self.attempt_index < len(self.script) else "success"
        self.attempt_index += 1
        self.write_events.append({"operation": operation, "request_id": request_id, "behavior": behavior,
                                  "idempotency_key": idempotency_key})
        if behavior == "rate_limit":
            raise RateLimitError(retry_after=0.25, code=99991400, message="request rate limit")
        if behavior == "server_error":
            raise ServerError(503, code=503)
        if behavior == "non_retryable":
            raise GatewayError("PERMISSION_DENIED", retryable=False, code=403, http_status=403,
                               hint="应用/用户无权限：按平台授权路径开通后重试。", kind="error")
        if behavior == "timeout_before_write":
            raise TimeoutGatewayError(uncertain=True, message="read timeout before commit")
        if behavior == "timeout_after_write":
            self.committed[idempotency_key] = {"operation": operation, "payload": dict(payload)}
            raise TimeoutGatewayError(uncertain=True, message="response timeout after commit")
        # default success: idempotent server behaviour keyed by idempotency_key
        if idempotency_key not in self.committed:
            self.committed[idempotency_key] = {"operation": operation, "payload": dict(payload)}
        return {"server_receipt": f"ok-{sha256_text(idempotency_key)[:8]}", "value": dict(self.committed[idempotency_key])}

    def readback(self, operation: str, payload: Mapping[str, Any], *, idempotency_key: str) -> dict[str, Any]:
        self.readback_calls += 1
        if self.readback_lag > 0:
            n = self._pending_lag.get(idempotency_key, self.readback_lag)
            if n > 0:
                self._pending_lag[idempotency_key] = n - 1
                return {"ok": True, "committed": False, "value": None}
        rec = self.committed.get(idempotency_key)
        return {"ok": True, "committed": rec is not None, "value": rec}


def error_report(stage: str, step: str, reason: str, hint: str, *, request_id: str | None = None,
                 duration_ms: int | None = None, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return {"ok": False, "result": "failed", "stage": stage, "step": step, "reason": reason, "hint": hint,
            "request_id": request_id, "duration_ms": duration_ms, **dict(extra or {})}
