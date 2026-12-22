"""Append-only, hash-chained ChangeLog + dynamic entity registry for human-AI sync.

Pure standard library.  Used by ``flow_expert_core.sync_engine``.

Design
------
* ``change_log.jsonl`` is append-only.  Each entry stores ``seq`` and
  ``prev_hash`` and its own ``entry_hash`` = sha256(canonical entry without
  ``entry_hash``).  Tampering with an older entry breaks the chain and is
  reported by :func:`verify_chain`.
* Entries carry: job_id, actor, kind (sync / rollback / noop / conflict /
  rejected), baseRevision / headRevision, base/head snapshot hashes,
  intent (structured claims + raw hint), observed_delta / changeset,
  generator + spec version, write locations (with before/after values for
  rollback), readback result, model revision before/after and result hash.
* :class:`EntityRegistryStore` keeps stable entity ids (UUID for dynamically
  added entities) with code/name history aliases and soft-delete markers.
  Old codes / old names stay resolvable forever; ambiguity returns the
  candidate list for NeedsReview instead of guessing.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping

CHANGE_LOG_SCHEMA = "flow-expert.sync.change-log/1.0"
CHANGE_LOG_ENTRY_SCHEMA = "flow-expert.sync.change-log-entry/1.0"
ENTITY_REGISTRY_SCHEMA = "flow-expert.sync.entity-registry/1.0"
GENERATOR = "flow_expert_core.sync_engine"
SPEC_VERSION = "PRD-v4.3/sync-engine-1.0"

_ROLLBACK_MARK = "rollback_of"


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{uuid.uuid4().hex[:6]}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# ChangeLog
# ---------------------------------------------------------------------------


def change_log_path(state_dir: str | Path) -> Path:
    return Path(state_dir) / "change_log.jsonl"


def read_entries(state_dir: str | Path) -> list[dict[str, Any]]:
    p = change_log_path(state_dir)
    if not p.is_file():
        return []
    out: list[dict[str, Any]] = []
    for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            out.append({"_corrupt": True, "_line": i})
            continue
        out.append(obj if isinstance(obj, dict) else {"_corrupt": True, "_line": i})
    return out


def compute_entry_hash(entry: Mapping[str, Any]) -> str:
    return _sha({k: v for k, v in entry.items() if k not in ("entry_hash", "id")})


def append_entry(state_dir: str | Path, entry: Mapping[str, Any]) -> dict[str, Any]:
    """Append one entry; fills schema/seq/prev_hash/entry_hash/id."""
    p = change_log_path(state_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    existing = read_entries(state_dir)
    for e in existing:
        if e.get("_corrupt"):
            raise RuntimeError("change log contains a corrupt line; refusing to append")
    last = existing[-1] if existing else None
    seq = int(last.get("seq") or 0) + 1 if last else 1
    prev_hash = str((last or {}).get("entry_hash") or "GENESIS")
    rec: dict[str, Any] = dict(entry)
    rec.setdefault("schema", CHANGE_LOG_ENTRY_SCHEMA)
    rec.pop("entry_hash", None)
    rec.pop("id", None)
    rec["seq"] = seq
    rec["prev_hash"] = prev_hash
    rec.setdefault("at", _now_iso())
    rec.setdefault("generator", GENERATOR)
    rec.setdefault("spec_version", SPEC_VERSION)
    rec["entry_hash"] = compute_entry_hash(rec)
    rec["id"] = f"cl-{seq:04d}-{rec['entry_hash'][:8]}"
    line = json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n"
    with p.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
    return rec


def verify_chain(state_dir: str | Path) -> dict[str, Any]:
    """Recompute the whole hash chain and report any tampering/reorder."""
    entries = read_entries(state_dir)
    problems: list[dict[str, Any]] = []
    prev = "GENESIS"
    for idx, e in enumerate(entries, 1):
        if e.get("_corrupt"):
            problems.append({"index": idx, "code": "corrupt_line"})
            prev = ""
            continue
        if e.get("seq") != idx:
            problems.append({"index": idx, "code": "seq_mismatch", "seq": e.get("seq"), "expected": idx})
        if e.get("prev_hash") != prev:
            problems.append({"index": idx, "code": "prev_hash_mismatch", "id": e.get("id")})
        h = compute_entry_hash(e)
        if e.get("entry_hash") != h:
            problems.append({"index": idx, "code": "entry_hash_mismatch", "id": e.get("id")})
        prev = str(e.get("entry_hash") or "")
    return {
        "schema": CHANGE_LOG_SCHEMA,
        "ok": not problems,
        "count": len(entries),
        "head_hash": entries[-1].get("entry_hash") if entries and not entries[-1].get("_corrupt") else None,
        "last_id": entries[-1].get("id") if entries and not entries[-1].get("_corrupt") else None,
        "problems": problems,
    }


def find_entry(state_dir: str | Path, ref: Any) -> dict[str, Any] | None:
    """Resolve an entry by id, seq, or 'latest'."""
    entries = read_entries(state_dir)
    valid = [e for e in entries if not e.get("_corrupt")]
    if ref in (None, "", "latest"):
        return valid[-1] if valid else None
    ref_s = str(ref)
    for e in valid:
        if str(e.get("id")) == ref_s or str(e.get("seq")) == ref_s:
            return e
    return None


# ---------------------------------------------------------------------------
# Dynamic entity registry (UUID + aliases)
# ---------------------------------------------------------------------------


def _norm_token(value: Any) -> str:
    return str(value or "").strip().casefold()


class EntityRegistryStore:
    """Persistent stable-id registry with alias history and soft delete."""

    def __init__(self, state_dir: str | Path, data: Mapping[str, Any] | None = None) -> None:
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / "entities.json"
        self.data: dict[str, Any] = {
            "schema": ENTITY_REGISTRY_SCHEMA,
            "entities": {},
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "alias_history": [],
        }
        if data is not None:
            self.data.update(json.loads(json.dumps(data)))
        elif self.path.is_file():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                self.data.update(loaded)
        self.data.setdefault("entities", {})
        self.data.setdefault("alias_history", [])

    # -- persistence -----------------------------------------------------
    def save(self) -> dict[str, Any]:
        self.data["updated_at"] = _now_iso()
        _atomic_write(self.path, (json.dumps(self.data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        return self.data

    # -- registry ops ----------------------------------------------------
    @property
    def entities(self) -> dict[str, dict[str, Any]]:
        return self.data["entities"]

    def get(self, entity_id: str) -> dict[str, Any] | None:
        return self.entities.get(str(entity_id))

    def ensure(self, kind: str, entity_id: str | None = None, *, code: str = "", name: str = "",
               new_id_if_missing: bool = False) -> dict[str, Any]:
        """Ensure one entity exists; returns its record (new UUID if asked)."""
        eid = str(entity_id or "")
        if not eid:
            if not new_id_if_missing:
                raise ValueError("entity_id is required")
            eid = str(uuid.uuid4())
        rec = self.entities.get(eid)
        if rec is None:
            rec = {
                "id": eid, "kind": kind, "code": str(code or ""), "name": str(name or ""),
                "old_codes": [], "old_names": [], "aliases": [],
                "status": "active", "dynamic": bool(new_id_if_missing and not entity_id),
                "created_at": _now_iso(), "updated_at": _now_iso(),
            }
            self.entities[eid] = rec
            if code or name:
                self._record_alias(rec, code=code, name=name, reason="created")
        else:
            # adopt a previously unknown kind (e.g. existing model id)
            if not rec.get("kind"):
                rec["kind"] = kind
            if code and str(code) != str(rec.get("code") or ""):
                self._rename(rec, new_code=code, reason="code_updated")
            if name and str(name) != str(rec.get("name") or ""):
                self._rename(rec, new_name=name, reason="name_updated")
        rec["updated_at"] = _now_iso()
        return rec

    def sync_from_model(self, model: Any) -> None:
        """Register/refresh all modeled entities (ids stay stable)."""
        for kind, attr in (("activity", "activities"), ("scene", "scenes"), ("role", "roles"),
                           ("kcp", "kcps"), ("ppi", "ppis"), ("metric", "metrics"),
                           ("l6_task", "l6_tasks"), ("business_rule", "business_rules")):
            for item in getattr(model, attr, None) or []:
                eid = str(getattr(item, "id", "") or "")
                code = str(getattr(item, "code", "") or "")
                name = str(getattr(item, "name", "") or "")
                if kind == "kcp":
                    code = str(getattr(item, "code", "") or getattr(item, "id", ""))
                    name = str(getattr(item, "activity_name", "") or "")
                if kind == "l6_task":
                    name = str(getattr(item, "task_name", "") or "")
                if kind == "business_rule":
                    name = str(getattr(item, "name", "") or "")
                if eid:
                    self.ensure(kind, eid, code=code, name=name)
        self.save()

    def _record_alias(self, rec: Mapping[str, Any], *, code: str | None = None, name: str | None = None,
                      reason: str = "") -> None:
        for token in (code, name):
            if token and _norm_token(token) not in {_norm_token(a) for a in rec.get("aliases") or []}:
                rec.setdefault("aliases", []).append(str(token))
        self.data["alias_history"].append({
            "at": _now_iso(), "id": rec.get("id"), "kind": rec.get("kind"),
            "code": code, "name": name, "reason": reason,
        })

    def _rename(self, rec: dict[str, Any], *, new_code: str | None = None,
                new_name: str | None = None, reason: str = "") -> dict[str, Any]:
        changed: dict[str, Any] = {}
        if new_code is not None:
            old_code = str(rec.get("code") or "")
            if old_code and old_code != new_code:
                if old_code not in (rec.get("old_codes") or []):
                    rec.setdefault("old_codes", []).append(old_code)
                if old_code not in (rec.get("aliases") or []):
                    rec.setdefault("aliases", []).append(old_code)
                changed["old_code"] = old_code
            rec["code"] = str(new_code)
            if new_code and new_code not in (rec.get("aliases") or []):
                rec.setdefault("aliases", []).append(new_code)
        if new_name is not None:
            old_name = str(rec.get("name") or "")
            if old_name and old_name != new_name:
                if old_name not in (rec.get("old_names") or []):
                    rec.setdefault("old_names", []).append(old_name)
                if old_name not in (rec.get("aliases") or []):
                    rec.setdefault("aliases", []).append(old_name)
                changed["old_name"] = old_name
            rec["name"] = str(new_name)
            if new_name and new_name not in (rec.get("aliases") or []):
                rec.setdefault("aliases", []).append(new_name)
        if changed:
            changed["reason"] = reason
            self.data["alias_history"].append({"at": _now_iso(), "id": rec.get("id"),
                                              "kind": rec.get("kind"), **changed})
        rec["updated_at"] = _now_iso()
        return changed

    def rename(self, entity_id: str, *, new_code: str | None = None, new_name: str | None = None,
               reason: str = "") -> dict[str, Any]:
        rec = self.entities.get(str(entity_id))
        if rec is None:
            raise KeyError(f"unknown entity id {entity_id!r}")
        return self._rename(rec, new_code=new_code, new_name=new_name, reason=reason)

    def soft_delete(self, entity_id: str, *, reason: str = "deleted") -> dict[str, Any] | None:
        rec = self.entities.get(str(entity_id))
        if rec is None:
            return None
        rec["status"] = "deleted"
        rec["deleted_at"] = _now_iso()
        rec["delete_reason"] = reason
        rec["updated_at"] = _now_iso()
        self.data["alias_history"].append({"at": _now_iso(), "id": rec.get("id"),
                                           "kind": rec.get("kind"), "action": "soft_delete",
                                           "reason": reason, "code": rec.get("code"), "name": rec.get("name")})
        return rec

    def resolve(self, kind: str | None, token: str) -> dict[str, Any]:
        """Resolve a historical code/name/id to candidates (never guesses)."""
        t = _norm_token(token)
        if not t:
            return {"status": "not_found", "token": token, "candidates": []}
        hits: list[dict[str, Any]] = []
        for rec in self.entities.values():
            if kind and rec.get("kind") != kind:
                continue
            tokens = {_norm_token(rec.get("id")), _norm_token(rec.get("code")), _norm_token(rec.get("name"))}
            tokens |= {_norm_token(a) for a in rec.get("aliases") or []}
            tokens |= {_norm_token(a) for a in rec.get("old_codes") or []}
            tokens |= {_norm_token(a) for a in rec.get("old_names") or []}
            tokens.discard("")
            if t in tokens:
                hits.append(rec)
        active = [r for r in hits if r.get("status") == "active"]
        if len(active) == 1:
            return {"status": "resolved", "token": token, "active": active[0], "candidates": hits}
        if len(active) > 1:
            return {"status": "ambiguous", "token": token, "candidates": hits,
                    "active_candidates": active}
        if len(hits) > 1:
            return {"status": "ambiguous_deleted", "token": token, "candidates": hits,
                    "active_candidates": active}
        if len(hits) == 1:
            return {"status": "deleted", "token": token, "active": None, "candidates": hits}
        return {"status": "not_found", "token": token, "candidates": []}

    def active_ids(self, kind: str) -> list[str]:
        return [eid for eid, rec in self.entities.items()
                if rec.get("kind") == kind and rec.get("status") == "active"]


__all__ = [
    "CHANGE_LOG_SCHEMA",
    "CHANGE_LOG_ENTRY_SCHEMA",
    "ENTITY_REGISTRY_SCHEMA",
    "GENERATOR",
    "SPEC_VERSION",
    "change_log_path",
    "read_entries",
    "compute_entry_hash",
    "append_entry",
    "verify_chain",
    "find_entry",
    "EntityRegistryStore",
]
