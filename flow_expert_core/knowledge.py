"""Personal knowledge base + knowledge-first retrieval router (PRD v4.3 RULE-KB-01/RULE-SEC-01).

Real local implementation, standard library only:

* ``KnowledgeBase`` stores FinalSnapshot records on disk (``meta.json`` +
  ``original.md`` + ``snapshot.json`` per record) and indexes them in a
  SQLite database (FTS5 when available, deterministic LIKE fallback otherwise).
  Draft snapshots are rejected; re-finalising identical content is idempotent;
  re-finalising changed content creates a new version and keeps the old one.
* Spaces isolate users (``personal:<user>``) and tenants
  (``enterprise:<tenant>``); cross-space reads/searches raise a structured
  ``KnowledgeError`` with stage/reason/hint.
* ``RetrievalRouter`` enforces the knowledge-first order
  ``standard_assets -> personal_kb -> external_web`` and records a traceable
  retrieval log.  External providers are invoked only when the first two
  layers are insufficient.
* ``SourceRegistry`` registers adopted / not-used sources from the real
  research source file and masks credentials / PII in logs, evidence and
  replies.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

KNOWLEDGE_SCHEMA = "flow.expert.knowledge/1.0"
RETRIEVAL_LOG_SCHEMA = "flow.expert.knowledge.retrieval/1.0"
SOURCE_REGISTRY_SCHEMA = "flow.expert.knowledge.sources/1.0"

# ---------------------------------------------------------------------------
# secret / PII scanning + redaction
# ---------------------------------------------------------------------------

MASK = "***REDACTED***"
_TOKEN_CHARS = r"[A-Za-z0-9_\-\.]{8,}"
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("app_secret", re.compile(r"(?i)\bapp_secret\b\s*[:=]\s*[\"']?([A-Za-z0-9_\-\.]{6,})")),
    ("app_id_secretish", re.compile(r"(?i)\b(?:tenant|user|app|refresh)_access_token\b\s*[:=]\s*[\"']?(" + _TOKEN_CHARS + ")")),
    ("access_token", re.compile(r"(?i)\baccess_token\b\s*[:=]\s*[\"']?(" + _TOKEN_CHARS + ")")),
    ("authorization", re.compile(r"(?i)\bauthorization\b\s*[:=]\s*[\"']?bearer\s+(" + _TOKEN_CHARS + ")")),
    ("bearer", re.compile(r"(?i)\bbearer\s+([A-Za-z0-9_\-\.]{12,})")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("secret_kv", re.compile(r"(?i)\b(?:client_secret|api_key|apikey|password|passwd|secret)\b\s*[:=]\s*[\"']?([A-Za-z0-9_\-\.]{8,})")),
]
_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("cn_mobile", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("cn_id_card", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("email", re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")),
    ("bank_card", re.compile(r"(?<!\d)(?:62\d{14,17}|4\d{15}|5[1-5]\d{14})(?!\d)")),
]
_SECRET_LABELS = {
    "app_secret", "app_id_secretish", "access_token", "authorization",
    "bearer", "private_key", "secret_kv",
}
_PII_LABELS = {"cn_mobile", "cn_id_card", "email", "bank_card"}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_obj(obj: Any) -> str:
    return sha256_text(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def mask_token(value: Any, *, prefix: int = 4) -> str:
    """Mask a token/secret as prefix + short hash (never the full value)."""
    s = "" if value is None else str(value)
    if not s:
        return ""
    h = sha256_text(s)[:8]
    if len(s) <= prefix + 2:
        return f"***#{h}"
    return f"{s[:prefix]}…{h}"


def scan_secrets(text: str, *, include_pii: bool = False) -> dict[str, Any]:
    """Return structured secret / PII findings without echoing raw values."""
    findings: list[dict[str, Any]] = []
    if not isinstance(text, str):
        text = str(text)
    for kind, pat in _SECRET_PATTERNS:
        for m in pat.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            raw = m.group(1) if m.groups() else (m.group(0)[:24] + "…")
            findings.append({
                "kind": kind, "line": line, "index": m.start(),
                "value_masked": mask_token(raw) if kind != "private_key" else "***private-key***",
                "length": len(raw),
            })
    if include_pii:
        for kind, pat in _PII_PATTERNS:
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                findings.append({
                    "kind": kind, "line": line, "index": m.start(),
                    "value_masked": mask_token(m.group(0), prefix=2), "length": len(m.group(0)),
                })
    cred = [f for f in findings if f["kind"] in _SECRET_LABELS]
    pii = [f for f in findings if f["kind"] in _PII_LABELS]
    return {
        "ok": not findings,
        "credential_hits": len(cred),
        "pii_hits": len(pii),
        "findings": findings,
        "kinds": sorted({f["kind"] for f in findings}),
    }


def redact(text: str, *, extra_secrets: Iterable[str] = (), include_pii: bool = True) -> str:
    """Mask credentials, optionally PII, and any known secret values."""
    if not isinstance(text, str):
        text = str(text)
    out = text
    for sec in sorted({str(s) for s in extra_secrets if s and len(str(s)) >= 6}, key=len, reverse=True):
        if sec in out:
            out = out.replace(sec, mask_token(sec))
    for kind, pat in _SECRET_PATTERNS:
        if kind == "private_key":
            out = pat.sub("***PRIVATE_KEY***", out)
        else:
            def _sub(m: re.Match[str]) -> str:
                raw = m.group(1) if m.groups() else m.group(0)
                return m.group(0).replace(raw, mask_token(raw))
            out = pat.sub(_sub, out)
    if include_pii:
        for kind, pat in _PII_PATTERNS:
            out = pat.sub(lambda m: mask_token(m.group(0), prefix=2), out)
    return out


def redact_obj(obj: Any, *, extra_secrets: Iterable[str] = ()) -> Any:
    """Recursively redact strings in a JSON-like object."""
    if isinstance(obj, str):
        return redact(obj, extra_secrets=extra_secrets)
    if isinstance(obj, Mapping):
        return {k: redact_obj(v, extra_secrets=extra_secrets) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, extra_secrets=extra_secrets) for v in obj]
    return obj


def scan_files(paths: Iterable[str | os.PathLike[str]], *, include_pii: bool = False) -> dict[str, Any]:
    """Scan text/JSON/log files for secrets; report file/line locations only."""
    files = []
    hits: list[dict[str, Any]] = []
    for raw in paths:
        p = Path(raw)
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            files.append({"path": str(p), "readable": False, "error": f"{type(exc).__name__}: {exc}"[:120]})
            continue
        res = scan_secrets(text, include_pii=include_pii)
        files.append({"path": str(p), "readable": True, "bytes": p.stat().st_size, "hits": len(res["findings"])})
        for f in res["findings"]:
            hits.append({"path": str(p), **f})
    by_file: dict[str, int] = {}
    for h in hits:
        by_file[h["path"]] = by_file.get(h["path"], 0) + 1
    return {
        "ok": not hits,
        "files_scanned": len([f for f in files if f.get("readable")]),
        "files": files,
        "hit_count": len(hits),
        "hits": hits[:50],
        "files_with_hits": by_file,
    }


# ---------------------------------------------------------------------------
# errors
# ---------------------------------------------------------------------------


class KnowledgeError(Exception):
    def __init__(self, stage: str, reason: str, hint: str, *, extra: Mapping[str, Any] | None = None):
        super().__init__(f"{stage}: {reason}: {hint}")
        self.stage = stage
        self.reason = reason
        self.hint = hint
        self.extra = dict(extra or {})

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "stage": self.stage, "reason": self.reason, "hint": self.hint, **self.extra}


class AccessDeniedError(KnowledgeError):
    def __init__(self, stage: str, reason: str, hint: str, *, auth_steps: list[str] | None = None,
                 extra: Mapping[str, Any] | None = None):
        payload = dict(extra or {})
        payload["auth_steps"] = list(auth_steps or [])
        super().__init__(stage, reason, hint, extra=payload)


# ---------------------------------------------------------------------------
# Source registry (adopted / not-used sources from real research evidence)
# ---------------------------------------------------------------------------


def _norm_title(s: str) -> str:
    s = str(s or "")
    for ch in "《》〈〉“”\"' \t\r\n　":
        s = s.replace(ch, "")
    return s.lower()


class SourceRegistry:
    """Registry of citable sources; unregistered titles never become citations."""

    def __init__(self, adopted: list[dict[str, Any]], not_used: list[dict[str, Any]],
                 meta: Mapping[str, Any] | None = None):
        self.adopted = [dict(x) for x in adopted]
        self.not_used = [dict(x) for x in not_used]
        self.meta = dict(meta or {})
        self._by_id = {str(x.get("id")): x for x in self.adopted if x.get("id")}
        self._alias: list[tuple[str, dict[str, Any]]] = []
        for src in self.adopted:
            for alias in self._aliases_for(src):
                self._alias.append((alias, src))
        self._alias.sort(key=lambda x: len(x[0]), reverse=True)

    @staticmethod
    def _aliases_for(src: Mapping[str, Any]) -> list[str]:
        title = str(src.get("title") or "")
        candidates = {title}
        for sep in ("（", "(", "——", "—", ":", "："):
            if sep in title:
                candidates.add(title.split(sep, 1)[0])
        base = _norm_title(title)
        candidates.add(base)
        # strip a trailing bracket group and punctuation from the normalised form
        candidates.add(re.sub(r"[（(【\[].*?[）)】\]]$", "", base))
        return sorted({_norm_title(c) for c in candidates if len(_norm_title(c)) >= 4})

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> "SourceRegistry":
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        adopted: list[dict[str, Any]] = []
        for src in data.get("sources") or []:
            item = dict(src)
            item["sha256"] = sha256_obj({k: v for k, v in item.items() if k != "sha256"})
            item["registered"] = True
            item["status"] = "adopted"
            adopted.append(item)
        not_used = []
        for item in data.get("not_used") or []:
            rec = dict(item)
            rec["status"] = "not_used"
            rec["registered"] = False
            rec["sha256"] = sha256_obj(item)
            not_used.append(rec)
        meta = {
            "source_file_sha256": sha256_bytes(p.read_bytes()),
            "research_topic": data.get("research_topic"),
            "access_date": data.get("access_date"),
            "access_method": data.get("access_method"),
            "schema_version": data.get("schema_version"),
        }
        return cls(adopted, not_used, meta)

    def match(self, title: str) -> dict[str, Any] | None:
        key = _norm_title(title)
        if not key:
            return None
        for alias, src in self._alias:
            if alias and (key == alias or alias in key or key in alias):
                return src
        return None

    def by_id(self, source_id: str) -> dict[str, Any] | None:
        return self._by_id.get(str(source_id))

    def is_registered(self, source_id_or_title: str) -> bool:
        return bool(self.by_id(source_id_or_title) or self.match(source_id_or_title))

    def register_to(self, root: str | os.PathLike[str]) -> dict[str, Any]:
        """Persist the registry snapshot into the personal KB root (idempotent)."""
        p = Path(root)
        p.mkdir(parents=True, exist_ok=True)
        dest = p / "sources_registry.json"
        payload = {
            "schema": SOURCE_REGISTRY_SCHEMA,
            "registered_at": now_iso(),
            "meta": self.meta,
            "adopted": self.adopted,
            "not_used": self.not_used,
            "counts": {"adopted": len(self.adopted), "not_used": len(self.not_used)},
        }
        if payload_unchanged := (dest.is_file() and json.loads(dest.read_text(encoding="utf-8")).get("meta") == self.meta
                                 and json.loads(dest.read_text(encoding="utf-8")).get("adopted") == self.adopted):
            _ = payload_unchanged
            payload["registered_at"] = json.loads(dest.read_text(encoding="utf-8")).get("registered_at")
        tmp = dest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, dest)
        return {
            "ok": True, "path": str(dest), "counts": payload["counts"],
            "adopted_ids": [s.get("id") for s in self.adopted],
            "not_used_titles": [s.get("item") for s in self.not_used],
            "registry_sha256": sha256_obj({"adopted": self.adopted, "not_used": self.not_used, "meta": self.meta}),
        }

    def citations(self, *, only_ids: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Normalised citable records (each carries id/url/title/accessed_at/hash)."""
        want = {str(x) for x in only_ids} if only_ids is not None else None
        out: list[dict[str, Any]] = []
        for s in self.adopted:
            if want is not None and str(s.get("id")) not in want:
                continue
            out.append({
                "source_id": s.get("id"), "title": s.get("title"), "publisher": s.get("publisher"),
                "url": s.get("url"), "accessed_at": s.get("accessed_at") or s.get("published_date"),
                "version": s.get("published_date") or s.get("accessed_at"),
                "sha256": s.get("sha256"), "registered": True, "status": "adopted",
            })
        return out

    def rejected_citations(self) -> list[dict[str, Any]]:
        """Items explicitly not adopted; must never appear in citations."""
        return [
            {"title": s.get("item"), "url": s.get("url"), "status": "not_used", "reason": s.get("reason")}
            for s in self.not_used
        ]

    def integrity(self) -> dict[str, Any]:
        base_keys = ("id", "title", "url", "publisher", "accessed_at")
        adopted_ok = all(all(s.get(k) for k in base_keys) and s.get("sha256") for s in self.adopted)
        not_used_urls = {str(s.get("url")) for s in self.not_used if s.get("url")}
        cited_urls = {str(s.get("url")) for s in self.adopted if s.get("url")}
        overlap = sorted(not_used_urls & cited_urls)
        return {
            "ok": bool(adopted_ok and not overlap and len(self.adopted) > 0),
            "adopted_count": len(self.adopted),
            "not_used_count": len(self.not_used),
            "adopted_fields_complete": adopted_ok,
            "not_used_in_citations": overlap,
            "adopted_ids": [s.get("id") for s in self.adopted],
            "meta": self.meta,
        }


# ---------------------------------------------------------------------------
# KnowledgeBase (personal / enterprise spaces, SQLite FTS5, file records)
# ---------------------------------------------------------------------------


def _safe_name(value: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._\-]+", "_", str(value or "default")).strip("._-")
    return s or "default"


def _spaced_fts(text: str) -> str:
    """Tokenise CJK per character so FTS5 can match Chinese substrings."""
    out: list[str] = []
    for ch in str(text or ""):
        cp = ord(ch)
        if 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF:
            out.append(" " + ch + " ")
        elif ch.isalnum() or ch == "_":
            out.append(ch.lower())
        else:
            out.append(" ")
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _fts_query(query: str) -> str:
    tokens: list[str] = []
    for term in re.split(r"\s+", str(query or "").strip()):
        if not term:
            continue
        spaced = _spaced_fts(term)
        if not spaced:
            continue
        words = spaced.split(" ")
        if len(words) == 1:
            # prefix match on latin words / digits
            safe = words[0].replace('"', "")
            if safe:
                tokens.append(f'"{safe}"*')
        else:
            tokens.append('"' + " ".join(w.replace('"', "") for w in words) + '"')
    return " AND ".join(tokens)


def _has_fts5() -> bool:
    try:
        c = sqlite3.connect(":memory:")
        try:
            c.execute("CREATE VIRTUAL TABLE __fts_probe USING fts5(x)")
            return True
        finally:
            c.close()
    except Exception:  # noqa: BLE001
        return False


_FTS5_AVAILABLE = _has_fts5()


class KnowledgeBase:
    """File + SQLite FTS5 personal knowledge base of FinalSnapshot records."""

    def __init__(self, root: str | os.PathLike[str], *, user: str = "local-user",
                 space_id: str | None = None):
        self.root = Path(root)
        self.user = user
        self.space_id = space_id or f"personal:{user}"
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "index.sqlite3"
        self._init_db()

    # -- schema -----------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    record_id TEXT PRIMARY KEY,
                    space_id TEXT NOT NULL,
                    flow_key TEXT NOT NULL,
                    flow_name TEXT,
                    version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    doc_url TEXT,
                    doc_token_masked TEXT,
                    template_version TEXT,
                    standard_version TEXT,
                    model_version TEXT,
                    content_hash TEXT,
                    snapshot_hash TEXT,
                    tags_json TEXT,
                    confirmed_by TEXT,
                    confirmed_role TEXT,
                    confirmed_at TEXT,
                    owner TEXT,
                    visibility TEXT,
                    excerpt TEXT,
                    original_chars INTEGER,
                    record_dir TEXT,
                    created_at TEXT,
                    superseded_by TEXT,
                    source_paths_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_records_space_flow ON records(space_id, flow_key);
                """)
            if _FTS5_AVAILABLE:
                try:
                    conn.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5("
                        "record_id UNINDEXED, space_id UNINDEXED, flow_key, flow_name, title, tags, body)"
                    )
                except sqlite3.OperationalError:
                    pass
            conn.commit()
        finally:
            conn.close()

    # -- paths / helpers --------------------------------------------------
    def _space_dir(self) -> Path:
        return self.root / "spaces" / _safe_name(self.space_id)

    def _records_dir(self) -> Path:
        d = self._space_dir() / "records"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _atomic_write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)

    def append_log(self, event: Mapping[str, Any]) -> dict[str, Any]:
        rec = dict(event)
        rec.setdefault("at", now_iso())
        log_path = self._space_dir() / "retrieval_log.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    # -- snapshot validation / normalisation -----------------------------
    @staticmethod
    def _is_ai_actor(name: str) -> bool:
        low = str(name or "").strip().lower()
        if not low:
            return True
        markers = ("ai", "assistant", "bot", "qwen", "deepseek", "model", "gpt", "auto")
        tokens = re.split(r"[\s_\-/]+", low)
        return any(t in markers for t in tokens) or low.startswith(("ai", "gpt", "qwen", "deepseek", "bot"))

    def normalize_snapshot(self, snapshot: Mapping[str, Any]) -> dict[str, Any]:
        """Validate that a snapshot is final & human-confirmed; return canonical fields."""
        if not isinstance(snapshot, Mapping):
            raise KnowledgeError("knowledge.ingest", "SNAPSHOT_INVALID",
                                 "FinalSnapshot 必须是 JSON 对象；请从定稿流程重新导出快照。")
        status_raw = str(snapshot.get("status") or snapshot.get("snapshot_status") or "").strip().lower()
        final_statuses = {"final", "final_snapshot", "finalsnapshot", "sealed", "confirmed", "finalized"}
        is_final = status_raw in final_statuses or bool(snapshot.get("is_final")) or bool(snapshot.get("sealed"))
        if not is_final:
            raise KnowledgeError(
                "knowledge.ingest", "NOT_FINAL_SNAPSHOT",
                "只有人工确认后的 FinalSnapshot 才能入库；草稿/Working Copy 不写入知识库，请先完成业务定稿确认。",
                extra={"status": status_raw or "draft", "ingested": False},
            )
        flow_key = str(snapshot.get("flow_key") or snapshot.get("flow") or snapshot.get("process_code")
                       or snapshot.get("process_id") or "").strip()
        flow_name = str(snapshot.get("flow_name") or snapshot.get("process_name") or snapshot.get("title")
                        or snapshot.get("flow_title") or "").strip()
        original_text = str(snapshot.get("original_text") or snapshot.get("text") or snapshot.get("original")
                            or snapshot.get("content") or snapshot.get("summary") or "").strip()
        if not flow_key or not original_text:
            raise KnowledgeError(
                "knowledge.ingest", "SNAPSHOT_INCOMPLETE",
                "FinalSnapshot 需包含 flow_key 与原文摘要/正文（original_text）；请补全后重试。",
                extra={"has_flow_key": bool(flow_key), "has_original_text": bool(original_text)},
            )
        confirmed_by = str(snapshot.get("confirmed_by") or snapshot.get("finalized_by") or "").strip()
        role = str(snapshot.get("confirmed_role") or snapshot.get("confirm_role") or "user").strip().lower()
        evidence = str(snapshot.get("confirm_evidence") or snapshot.get("confirmation_evidence")
                       or snapshot.get("evidence") or "").strip()
        if not confirmed_by or self._is_ai_actor(confirmed_by) or role not in ("user", "business_owner") or not evidence:
            raise KnowledgeError(
                "knowledge.finalize", "CONFIRMATION_REQUIRED",
                "定稿入库必须由真实用户/业务负责人确认（confirmed_by、confirmed_role、confirm_evidence 均必填）；AI 不能代确认。",
                extra={"confirmed": False, "ai_cannot_confirm": True},
            )
        doc_url = str(snapshot.get("doc_url") or snapshot.get("url") or snapshot.get("online_url") or "").strip()
        doc_token = str(snapshot.get("doc_token") or snapshot.get("token") or "").strip()
        template_version = str(snapshot.get("template_version") or snapshot.get("template_ver") or "").strip()
        standard_version = str(snapshot.get("standard_version") or snapshot.get("standard_ver") or "").strip()
        model_version = str(snapshot.get("model_version") or snapshot.get("model") or "").strip()
        raw_tags = snapshot.get("tags") or []
        if isinstance(raw_tags, str):
            raw_tags = [raw_tags]
        tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        for base in (flow_key, flow_name):
            if base and base not in tags:
                tags.append(base)
        if "final" not in tags:
            tags.append("final")
        content_hash = sha256_text(original_text)
        declared_hash = str(snapshot.get("content_hash") or "").strip()
        if declared_hash and declared_hash != content_hash:
            raise KnowledgeError(
                "knowledge.ingest", "CONTENT_HASH_MISMATCH",
                "快照声明的 content_hash 与原文不一致，可能快照被篡改或未同步；请重新生成 FinalSnapshot。",
            )
        snapshot_hash = str(snapshot.get("snapshot_hash") or "").strip() or sha256_obj({
            "flow_key": flow_key, "flow_name": flow_name, "content_hash": content_hash,
            "doc_url": doc_url, "template_version": template_version,
            "standard_version": standard_version, "model_version": model_version,
            "confirmed_by": confirmed_by, "confirmed_role": role,
            "version_label": str(snapshot.get("version_label") or snapshot.get("flow_version") or ""),
        })
        return {
            "flow_key": flow_key, "flow_name": flow_name, "original_text": original_text,
            "content_hash": content_hash, "snapshot_hash": snapshot_hash,
            "doc_url": doc_url, "doc_token_masked": mask_token(doc_token) if doc_token else "",
            "template_version": template_version, "standard_version": standard_version,
            "model_version": model_version, "tags": tags,
            "confirmed_by": confirmed_by, "confirmed_role": role,
            "confirmed_at": str(snapshot.get("confirmed_at") or snapshot.get("finalized_at") or now_iso()),
            "confirm_evidence": evidence,
            "version_label": str(snapshot.get("version_label") or snapshot.get("flow_version") or ""),
            "source_paths": list(snapshot.get("source_paths") or []),
            "visibility": str(snapshot.get("visibility") or "personal").strip() or "personal",
            "owner": str(snapshot.get("owner") or self.user),
            "space_id": str(snapshot.get("space_id") or self.space_id),
            "status": "final",
        }

    # -- ingest -----------------------------------------------------------
    def _row_to_public(self, row: Mapping[str, Any]) -> dict[str, Any]:
        tags = json.loads(row["tags_json"] or "[]")
        return {
            "record_id": row["record_id"], "flow_key": row["flow_key"], "flow_name": row["flow_name"],
            "version": row["version"], "status": row["status"], "doc_url": row["doc_url"],
            "doc_token_masked": row["doc_token_masked"], "template_version": row["template_version"],
            "standard_version": row["standard_version"], "model_version": row["model_version"],
            "content_hash": row["content_hash"], "snapshot_hash": row["snapshot_hash"],
            "tags": tags, "confirmed_by": row["confirmed_by"], "confirmed_role": row["confirmed_role"],
            "confirmed_at": row["confirmed_at"], "owner": row["owner"], "visibility": row["visibility"],
            "space_id": row["space_id"], "excerpt": row["excerpt"], "original_chars": row["original_chars"],
            "created_at": row["created_at"], "superseded_by": row["superseded_by"],
            "permissions": {
                "visibility": row["visibility"], "owner": row["owner"], "space_id": row["space_id"],
                "readable": True, "editable": True, "personal_only": str(row["space_id"]).startswith("personal:"),
            },
            "files": {"meta": "meta.json", "original": "original.md", "snapshot": "snapshot.json"},
            "source_paths": json.loads(row["source_paths_json"] or "[]"),
        }

    def ingest_final_snapshot(self, snapshot: Mapping[str, Any], *, actor: str | None = None) -> dict[str, Any]:
        norm = self.normalize_snapshot(snapshot)
        if norm["space_id"] != self.space_id:
            raise AccessDeniedError(
                "knowledge.ingest", "SPACE_FORBIDDEN",
                "只能向当前用户/租户自己的知识空间写入；请切换 space 或由目标空间所有者操作。",
                auth_steps=authorization_steps("kb_space"),
                extra={"target_space": norm["space_id"], "current_space": self.space_id},
            )
        if actor is not None and actor != self.user and not self.space_id.startswith("enterprise:"):
            raise AccessDeniedError(
                "knowledge.ingest", "USER_FORBIDDEN",
                "个人空间只允许本人写入；他人不得代写。",
                auth_steps=authorization_steps("kb_space"),
                extra={"current_space": self.space_id},
            )
        conn = self._connect()
        try:
            latest = conn.execute(
                "SELECT * FROM records WHERE space_id=? AND flow_key=? ORDER BY version DESC LIMIT 1",
                (self.space_id, norm["flow_key"]),
            ).fetchone()
            same = conn.execute(
                "SELECT * FROM records WHERE space_id=? AND flow_key=? AND content_hash=? AND snapshot_hash=? "
                "ORDER BY version DESC LIMIT 1",
                (self.space_id, norm["flow_key"], norm["content_hash"], norm["snapshot_hash"]),
            ).fetchone()
            if same is not None and same["superseded_by"] is None:
                return {"ok": True, "created": False, "idempotent": True, "version": same["version"],
                        "record": self._row_to_public(same), "backend": self._backend()}
            new_version = (int(latest["version"]) + 1) if latest is not None else 1
            record_id = f"{_safe_name(norm['flow_key'])}-v{new_version}"
            record_dir = self._records_dir() / record_id
            record_dir.mkdir(parents=True, exist_ok=True)
            created_at = now_iso()
            excerpt = norm["original_text"][:240]
            public = {
                "schema": KNOWLEDGE_SCHEMA, "record_id": record_id, "flow_key": norm["flow_key"],
                "flow_name": norm["flow_name"], "version": new_version, "status": "final",
                "doc_url": norm["doc_url"], "doc_token_masked": norm["doc_token_masked"],
                "template_version": norm["template_version"], "standard_version": norm["standard_version"],
                "model_version": norm["model_version"], "content_hash": norm["content_hash"],
                "snapshot_hash": norm["snapshot_hash"], "tags": norm["tags"],
                "confirmed_by": norm["confirmed_by"], "confirmed_role": norm["confirmed_role"],
                "confirmed_at": norm["confirmed_at"], "confirm_evidence": norm["confirm_evidence"],
                "version_label": norm["version_label"], "owner": norm["owner"],
                "visibility": norm["visibility"], "space_id": self.space_id,
                "excerpt": excerpt, "original_chars": len(norm["original_text"]), "created_at": created_at,
                "superseded_by": None, "source_paths": norm["source_paths"],
                "permissions": {"visibility": norm["visibility"], "owner": norm["owner"],
                                "space_id": self.space_id, "readable": True, "editable": True,
                                "personal_only": self.space_id.startswith("personal:")},
                "files": {"meta": "meta.json", "original": "original.md", "snapshot": "snapshot.json"},
                "tenant_scope": "personal" if self.space_id.startswith("personal:") else "enterprise",
            }
            self._atomic_write(record_dir / "original.md", norm["original_text"])
            self._atomic_write(record_dir / "meta.json", json.dumps(public, ensure_ascii=False, indent=2))
            self._atomic_write(record_dir / "snapshot.json", json.dumps({
                "schema": "flow.expert.final_snapshot/1.0", "record_id": record_id,
                "flow_key": norm["flow_key"], "flow_name": norm["flow_name"],
                "version": new_version, "content_hash": norm["content_hash"],
                "snapshot_hash": norm["snapshot_hash"], "original_text": norm["original_text"],
                "original_excerpt": excerpt, "doc_url": norm["doc_url"],
                "template_version": norm["template_version"], "standard_version": norm["standard_version"],
                "model_version": norm["model_version"], "tags": norm["tags"],
                "confirmed_by": norm["confirmed_by"], "confirmed_role": norm["confirmed_role"],
                "confirmed_at": norm["confirmed_at"], "confirm_evidence": norm["confirm_evidence"],
                "owner": norm["owner"], "visibility": norm["visibility"], "space_id": self.space_id,
                "status": "final",
            }, ensure_ascii=False, indent=2))
            if latest is not None:
                conn.execute("UPDATE records SET superseded_by=? WHERE record_id=?",
                             (record_id, latest["record_id"]))
                # update old meta.json superseded_by while keeping old files
                old_meta = self._records_dir() / latest["record_id"] / "meta.json"
                if old_meta.is_file():
                    try:
                        m = json.loads(old_meta.read_text(encoding="utf-8"))
                        m["superseded_by"] = record_id
                        self._atomic_write(old_meta, json.dumps(m, ensure_ascii=False, indent=2))
                    except Exception:  # noqa: BLE001
                        pass
            conn.execute(
                "INSERT INTO records (record_id, space_id, flow_key, flow_name, version, status, doc_url, "
                "doc_token_masked, template_version, standard_version, model_version, content_hash, snapshot_hash, "
                "tags_json, confirmed_by, confirmed_role, confirmed_at, owner, visibility, excerpt, original_chars, "
                "record_dir, created_at, superseded_by, source_paths_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (record_id, self.space_id, norm["flow_key"], norm["flow_name"], new_version, "final",
                 norm["doc_url"], norm["doc_token_masked"], norm["template_version"], norm["standard_version"],
                 norm["model_version"], norm["content_hash"], norm["snapshot_hash"],
                 json.dumps(norm["tags"], ensure_ascii=False), norm["confirmed_by"], norm["confirmed_role"],
                 norm["confirmed_at"], norm["owner"], norm["visibility"], excerpt,
                 len(norm["original_text"]), f"spaces/{_safe_name(self.space_id)}/records/{record_id}",
                 created_at, None, json.dumps(norm["source_paths"], ensure_ascii=False)),
            )
            if _FTS5_AVAILABLE:
                try:
                    conn.execute(
                        "INSERT INTO records_fts (record_id, space_id, flow_key, flow_name, title, tags, body) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (record_id, self.space_id, _spaced_fts(norm["flow_key"]), _spaced_fts(norm["flow_name"]),
                         _spaced_fts(" ".join([norm["flow_key"], norm["flow_name"]])), _spaced_fts(" ".join(norm["tags"])),
                         _spaced_fts(norm["original_text"])),
                    )
                except sqlite3.OperationalError:
                    pass
            conn.commit()
            row = conn.execute("SELECT * FROM records WHERE record_id=?", (record_id,)).fetchone()
            return {"ok": True, "created": True, "idempotent": False, "version": new_version,
                    "record": self._row_to_public(row), "backend": self._backend()}
        finally:
            conn.close()

    def _backend(self) -> str:
        if _FTS5_AVAILABLE:
            conn = self._connect()
            try:
                has = conn.execute("SELECT 1 FROM sqlite_master WHERE name='records_fts'").fetchone()
                return "sqlite-fts5" if has else "sqlite-like-fallback"
            finally:
                conn.close()
        return "sqlite-like-fallback"

    # -- search / read ----------------------------------------------------
    def _check_space(self, space_id: str, accessor: str | None, *, stage: str = "knowledge.search") -> None:
        if space_id == self.space_id:
            return
        raise AccessDeniedError(
            stage, "SPACE_FORBIDDEN",
            "无权读取其他个人空间或租户的数据；请切换到本人空间，或按平台授权路径申请访问。",
            auth_steps=authorization_steps("kb_space"),
            extra={"requested_space": space_id, "allowed_space": self.space_id},
        )

    def search(self, query: str, *, tags: Iterable[str] | None = None, limit: int = 10,
               log: bool = True, tag_filter_mode: str = "any") -> dict[str, Any]:
        q = str(query or "").strip()
        started = time.time()
        hits: list[dict[str, Any]] = []
        backend = self._backend()
        conn = self._connect()
        try:
            if q and backend == "sqlite-fts5":
                try:
                    fts_q = _fts_query(q)
                    rows = conn.execute(
                        "SELECT r.*, bm25(records_fts) AS rank FROM records_fts JOIN records r ON r.record_id=records_fts.record_id "
                        "WHERE records_fts MATCH ? AND r.space_id=? ORDER BY rank LIMIT ?",
                        (fts_q, self.space_id, max(1, int(limit)) * 3),
                    ).fetchall()
                    hits = [dict(r) for r in rows]
                except sqlite3.OperationalError:
                    hits = []
                    backend = "sqlite-like-fallback"
            elif q:
                backend = "sqlite-like-fallback"
            if q and not hits:
                like = f"%{q}%"
                rows = conn.execute(
                    "SELECT * FROM records WHERE space_id=? AND (flow_key LIKE ? OR flow_name LIKE ? OR tags_json LIKE ? "
                    "OR excerpt LIKE ? OR record_id IN (SELECT record_id FROM records WHERE space_id=? AND record_id LIKE ?)) "
                    "ORDER BY version DESC LIMIT ?",
                    (self.space_id, like, like, like, like, self.space_id, like, max(1, int(limit)) * 3),
                ).fetchall()
                hits = [dict(r) for r in rows]
                if hits:
                    backend = "sqlite-like-fallback"
            if not q:
                rows = conn.execute("SELECT * FROM records WHERE space_id=? ORDER BY flow_key, version DESC LIMIT ?",
                                    (self.space_id, max(1, int(limit)))).fetchall()
                hits = [dict(r) for r in rows]
        finally:
            conn.close()
        tag_set = {str(t).strip().lower() for t in (tags or []) if str(t).strip()}
        out: list[dict[str, Any]] = []
        for pos, row in enumerate(hits):
            pub = self._row_to_public(row)
            if tag_set:
                rtags = {t.lower() for t in pub["tags"]}
                ok = bool(tag_set & rtags) if tag_filter_mode == "any" else tag_set <= rtags
                if not ok:
                    continue
            q_low = q.lower()
            score = 0
            if q_low:
                if q_low in str(pub["flow_key"]).lower() or q_low in str(pub["flow_name"]).lower():
                    score += 3
                if q_low in " ".join(pub["tags"]).lower():
                    score += 2
                if q_low in str(pub["excerpt"]).lower():
                    score += 1
            else:
                score = 1
            out.append({
                "layer": "personal_kb", "source_id": pub["record_id"], "record_id": pub["record_id"],
                "title": pub["flow_name"] or pub["flow_key"], "flow_key": pub["flow_key"],
                "flow_name": pub["flow_name"], "version": f"v{pub['version']}", "version_number": pub["version"],
                "status": pub["status"], "url": pub["doc_url"], "doc_url": pub["doc_url"],
                "sha256": pub["content_hash"], "content_hash": pub["content_hash"],
                "snapshot_hash": pub["snapshot_hash"], "template_version": pub["template_version"],
                "standard_version": pub["standard_version"], "tags": pub["tags"],
                "fetched_at": pub["confirmed_at"], "created_at": pub["created_at"],
                "readability": True, "permissions": pub["permissions"], "owner": pub["owner"],
                "visibility": pub["visibility"], "space_id": pub["space_id"],
                "superseded_by": pub["superseded_by"], "score": score,
                "rank": pos, "excerpt": pub["excerpt"][:200],
            })
            if len(out) >= max(1, int(limit)):
                break
        out.sort(key=lambda h: (-int(h["score"]), h["rank"]))
        result = {
            "ok": True, "query": q, "space_id": self.space_id, "backend": backend,
            "hit_count": len(out), "hits": out,
            "elapsed_ms": int((time.time() - started) * 1000),
        }
        if log:
            self.append_log({
                "event": "search", "space_id": self.space_id, "query": q, "backend": backend,
                "hit_count": len(out), "hit_ids": [h["record_id"] for h in out],
                "hit_hashes": [h["content_hash"] for h in out], "elapsed_ms": result["elapsed_ms"],
            })
        return result

    def get(self, record_id: str, *, space_id: str | None = None) -> dict[str, Any]:
        want_space = space_id or self.space_id
        self._check_space(want_space, None, stage="knowledge.get")
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM records WHERE record_id=?", (record_id,)).fetchone()
        finally:
            conn.close()
        if row is None or row["space_id"] != self.space_id:
            # do not reveal whether the record exists in another space
            raise AccessDeniedError(
                "knowledge.get", "SPACE_FORBIDDEN" if row is not None else "RECORD_NOT_FOUND",
                "无权访问该记录或记录不存在；请确认记录属于当前空间。" if row is not None else "当前空间没有该知识记录。",
                auth_steps=authorization_steps("kb_space"),
                extra={"record_id": record_id},
            )
        pub = self._row_to_public(row)
        orig = self._records_dir() / record_id / "original.md"
        pub["original_text"] = orig.read_text(encoding="utf-8") if orig.is_file() else ""
        self.append_log({"event": "get", "space_id": self.space_id, "record_id": record_id,
                         "content_hash": pub["content_hash"]})
        return {"ok": True, "record": pub, "backend": self._backend()}

    def list_records(self, *, flow_key: str | None = None) -> dict[str, Any]:
        conn = self._connect()
        try:
            if flow_key:
                rows = conn.execute("SELECT * FROM records WHERE space_id=? AND flow_key=? ORDER BY version",
                                    (self.space_id, flow_key)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM records WHERE space_id=? ORDER BY flow_key, version",
                                    (self.space_id,)).fetchall()
        finally:
            conn.close()
        return {"ok": True, "space_id": self.space_id, "backend": self._backend(),
                "count": len(rows), "records": [self._row_to_public(r) for r in rows]}

    def versions(self, flow_key: str) -> dict[str, Any]:
        res = self.list_records(flow_key=flow_key)
        return {"ok": True, "flow_key": flow_key, "count": res["count"],
                "versions": [{"record_id": r["record_id"], "version": r["version"],
                              "content_hash": r["content_hash"], "superseded_by": r["superseded_by"],
                              "status": r["status"]} for r in res["records"]]}

    def status(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            n = conn.execute("SELECT COUNT(*) AS c FROM records WHERE space_id=?", (self.space_id,)).fetchone()["c"]
            flows = conn.execute("SELECT COUNT(DISTINCT flow_key) AS c FROM records WHERE space_id=?",
                                 (self.space_id,)).fetchone()["c"]
        finally:
            conn.close()
        return {"ok": True, "schema": KNOWLEDGE_SCHEMA, "root": str(self.root), "space_id": self.space_id,
                "user": self.user, "backend": self._backend(), "fts5_available": _FTS5_AVAILABLE,
                "record_count": int(n), "flow_count": int(flows)}

    def export_record(self, record_id: str, dest: str | os.PathLike[str]) -> dict[str, Any]:
        got = self.get(record_id)
        d = Path(dest)
        d.mkdir(parents=True, exist_ok=True)
        rec = got["record"]
        (d / "original.md").write_text(rec.get("original_text") or "", encoding="utf-8", newline="\n")
        meta = {k: v for k, v in rec.items() if k != "original_text"}
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "dest": str(d), "files": ["meta.json", "original.md"]}


# ---------------------------------------------------------------------------
# permissions / standard authorization guidance
# ---------------------------------------------------------------------------


def authorization_steps(kind: str = "doc", platform: str = "") -> list[str]:
    """Platform-standard authorization path (no CUA, no pop-up question)."""
    if kind == "kb_space":
        return [
            "确认当前登录账号与知识空间 owner 一致（个人空间仅本人可读）。",
            "如需共享，由空间所有者导出记录并显式授予目标租户/用户只读权限，再重试。",
            "企业多租户/SSO 属 P2 未启动能力，不应由个人版绕过租户隔离。",
        ]
    steps = [
        "由文档/文件夹所有者在天文档分享面板把目标账号或应用添加为可编辑/可读协作者。",
        "管理员在开放平台为应用开通对应权限：drive:drive（云盘读写）、docx:document（文档）、sheets:spreadsheet（表格）。",
        "在开放平台「权限管理」确认应用可用范围包含当前用户/部门，并重新发布应用版本使权限生效。",
        "无需桌面控制或人工改配置文件；完成授权后重新执行同一操作即可（可重试）。",
    ]
    if platform and platform not in ("default", "generic"):
        steps.insert(0, f"平台 {platform}：请按该平台官方授权流程授予目标资源访问权限。")
    return steps


def material_read_error(resource: str, *, reason: str = "NO_PERMISSION", platform: str = "",
                        detail: str = "") -> dict[str, Any]:
    """Standard structured error for unreadable material; never fabricates content."""
    return {
        "ok": False, "stage": "permission", "reason": reason,
        "hint": "当前账号/应用无该材料读取权限；按 auth_steps 完成授权后重试，系统未编造或缓存替代内容。",
        "resource": resource, "platform": platform or "default", "detail": detail[:300],
        "retryable": True, "auth_steps": authorization_steps("doc", platform),
        "content": None, "citations": [],
    }


def resolve_material(resource: str, reader: Callable[[str], Any], *, platform: str = "") -> dict[str, Any]:
    """Resolve a material through a reader port; permission errors return guidance."""
    try:
        value = reader(resource)
    except PermissionError as exc:
        return material_read_error(resource, detail=str(exc), platform=platform)
    except KnowledgeError as exc:
        return material_read_error(resource, reason=exc.reason, detail=exc.hint, platform=platform)
    if value is None:
        return material_read_error(resource, reason="NOT_FOUND", detail="reader returned no content", platform=platform)
    return {"ok": True, "resource": resource, "content": value, "source": resource, "readable": True}


# ---------------------------------------------------------------------------
# Retrieval router: standard assets -> personal KB -> external web
# ---------------------------------------------------------------------------


DEFAULT_STANDARD_ASSETS = [
    {"source_id": "std:document-template", "title": "流程文件模板（在线模板副本）", "kind": "template", "version": "readonly-v1"},
    {"source_id": "std:support-template", "title": "流程支撑文件模板", "kind": "template", "version": "readonly-v1"},
    {"source_id": "std:quality-standard", "title": "流程专家质量规范与规则域（42 域）", "kind": "standard", "version": "v4.3"},
    {"source_id": "std:diagram-standard", "title": "流程图规范/审图判据（53 条）", "kind": "rule_set", "version": "pelint-flow-fork"},
]


def normalize_hit(hit: Mapping[str, Any], layer: str) -> dict[str, Any] | None:
    """Every retrieval hit must carry a source id, hash and version/time."""
    source_id = hit.get("source_id") or hit.get("id") or hit.get("record_id")
    sha = hit.get("sha256") or hit.get("hash") or hit.get("content_hash") or hit.get("snapshot_hash")
    if not source_id or not sha:
        return None
    return {
        "layer": layer,
        "source_id": str(source_id),
        "title": str(hit.get("title") or hit.get("name") or source_id),
        "url": hit.get("url") or hit.get("doc_url") or "",
        "publisher": hit.get("publisher") or "",
        "version": str(hit.get("version") or ""),
        "fetched_at": hit.get("fetched_at") or hit.get("accessed_at") or hit.get("created_at") or "",
        "sha256": str(sha),
        "readability": bool(hit.get("readability", True)),
        "permission": hit.get("permission") or hit.get("permissions") or {"readable": True},
        "kind": hit.get("kind") or layer,
        "excerpt": str(hit.get("excerpt") or "")[:200],
    }


class RetrievalRouter:
    """Ordered retrieval with an auditable log; external only when insufficient."""

    def __init__(self, kb: KnowledgeBase, *, registry: SourceRegistry | None = None,
                 standard_provider: Callable[[str], list[dict[str, Any]]] | None = None,
                 external_provider: Callable[[str], list[dict[str, Any]]] | None = None,
                 allow_external: bool = True):
        self.kb = kb
        self.registry = registry
        self.standard_provider = standard_provider or self._default_standard
        self.external_provider = external_provider
        self.allow_external = bool(allow_external)
        self.external_calls = 0

    def _default_standard(self, query: str) -> list[dict[str, Any]]:
        from .standards import StandardSuite, default_standards_index_path  # lazy to keep import light

        manifest = default_standards_index_path()
        out: list[dict[str, Any]] = []
        if manifest.is_file():
            try:
                suite = StandardSuite.from_manifest(manifest)
                for a in suite.assets():
                    out.append({
                        "source_id": f"std:{a.name}", "title": a.name, "kind": a.kind,
                        "version": a.version, "sha256": a.sha256 or sha256_text(a.name),
                        "fetched_at": a.version, "readability": bool(a.exists),
                        "permission": {"readable": bool(a.exists), "readonly": True},
                    })
            except Exception:  # noqa: BLE001
                out = []
        if not out:
            for item in DEFAULT_STANDARD_ASSETS:
                item = dict(item)
                item["sha256"] = sha256_obj(item)
                item["fetched_at"] = item["version"]
                item["readability"] = True
                out.append(item)
        # standard assets are governing references: keep all for authoring queries
        return out

    def registered_external_provider(self) -> Callable[[str], list[dict[str, Any]]]:
        """External evidence provider backed by the registered adopted sources."""
        registry = self.registry

        def _provider(query: str) -> list[dict[str, Any]]:
            if registry is None:
                return []
            return [dict(c, layer="external_web", readability=True, kind="registered_source")
                    for c in registry.citations()]

        return _provider

    def retrieve(self, query: str, *, tags: Iterable[str] | None = None, limit: int = 8,
                 allow_external: bool | None = None, external_provider: Callable[[str], list[dict[str, Any]]] | None = None
                 ) -> dict[str, Any]:
        q = str(query or "").strip()
        use_external = self.allow_external if allow_external is None else bool(allow_external)
        provider = external_provider if external_provider is not None else self.external_provider
        log: list[dict[str, Any]] = []
        hits: list[dict[str, Any]] = []

        # 1) standard assets
        raw_std = list(self.standard_provider(q) or [])
        std_hits = [h for h in (normalize_hit(x, "standard_assets") for x in raw_std) if h is not None]
        hits.extend(std_hits)
        log.append({"seq": 1, "layer": "standard_assets", "query": q, "hit_count": len(std_hits),
                    "source_ids": [h["source_id"] for h in std_hits]})

        # 2) personal KB (always queried after standard assets)
        kb_res = self.kb.search(q, tags=tags, limit=limit, log=False)
        kb_hits = [h for h in (normalize_hit(x, "personal_kb") for x in kb_res["hits"]) if h is not None]
        hits.extend(kb_hits)
        log.append({"seq": 2, "layer": "personal_kb", "query": q, "hit_count": len(kb_hits),
                    "source_ids": [h["source_id"] for h in kb_hits], "backend": kb_res["backend"]})

        # 3) external only when insufficient
        sufficient = bool(std_hits or kb_hits)
        ext_hits: list[dict[str, Any]] = []
        if sufficient:
            ext_status = "skipped_sufficient"
        elif not use_external:
            ext_status = "disabled_insufficient"
        elif provider is None:
            ext_status = "no_provider_insufficient"
        else:
            ext_status = "called"
            self.external_calls += 1
            raw_ext = list(provider(q) or [])
            ext_hits = [h for h in (normalize_hit(x, "external_web") for x in raw_ext) if h is not None]
            hits.extend(ext_hits)
        log.append({"seq": 3, "layer": "external_web", "query": q, "status": ext_status,
                    "hit_count": len(ext_hits), "source_ids": [h["source_id"] for h in ext_hits],
                    "called": ext_status == "called"})
        for h in hits:
            h["sourced"] = bool(h.get("source_id") and h.get("sha256") and (h.get("url") or h.get("version")))
        result = {
            "ok": True, "query": q, "sufficient": bool(sufficient or ext_hits),
            "knowledge_sufficient": sufficient, "external_called": ext_status == "called",
            "external_status": ext_status, "order": [e["layer"] for e in log],
            "log": log, "hits": hits,
            "counts": {"standard_assets": len(std_hits), "personal_kb": len(kb_hits), "external_web": len(ext_hits)},
        }
        self.kb.append_log({"event": "retrieve", "space_id": self.kb.space_id, "query": q,
                            "order": result["order"], "log": log, "hit_hashes": [h["sha256"] for h in hits]})
        return result


def sourced_evidence(hits: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Filter retrieval hits to those provably sourced (id + hash + url/version)."""
    out = []
    for h in hits:
        if h.get("sourced") and h.get("source_id") and h.get("sha256") and (h.get("url") or h.get("version")):
            out.append(dict(h))
    return out


def citations_from_sources(registry: SourceRegistry) -> dict[str, Any]:
    """Adopted citations (S1..Sn) with traceable fields; rejected items excluded."""
    adopted = registry.citations()
    rejected = registry.rejected_citations()
    rejected_urls = {str(r.get("url")) for r in rejected if r.get("url")}
    leaked = [c for c in adopted if str(c.get("url")) in rejected_urls]
    return {
        "ok": bool(adopted) and not leaked,
        "adopted": adopted, "rejected": rejected, "adopted_count": len(adopted),
        "rejected_count": len(rejected), "rejected_in_citations": leaked,
        "integrity": registry.integrity(),
    }
