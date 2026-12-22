"""Immutable FlowModel revisions + local JSON revision store.

Layout under ``root``::

    models/<processId>/rev_000001.json   # immutable revision document
    models/<processId>/current.json      # pointer to the current revision

Rules enforced here:
* revision files are written exclusively (never overwritten);
* the current pointer is replaced atomically after the revision file exists;
* every load re-hashes the model and raises ``RevisionIntegrityError`` on drift;
* ``expected_revision`` gives optimistic concurrency for commits.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .model import MODEL_SCHEMA, FlowModel, canonical_json, sha256_hex, stable_id

REVISION_SCHEMA = "flow-expert.revision/1.0"
CURRENT_SCHEMA = "flow-expert.current/1.0"


class RevisionError(Exception):
    pass


class RevisionExistsError(RevisionError):
    pass


class RevisionConflictError(RevisionError):
    pass


class RevisionIntegrityError(RevisionError):
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validate_process_id(process_id: str) -> str:
    if not isinstance(process_id, str) or not process_id.strip():
        raise RevisionError("process_id must be a non-empty string")
    if process_id in (".", "..") or process_id != process_id.strip():
        raise RevisionError(f"unsafe process_id: {process_id!r}")
    if re.search(r'[\\/:*?"<>|\x00-\x1f]', process_id):
        raise RevisionError(f"unsafe process_id: {process_id!r}")
    return process_id


@dataclass(frozen=True)
class Revision:
    process_id: str
    revision: int
    parent_revision: int | None
    created_at: str
    message: str
    model_hash: str
    model: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": REVISION_SCHEMA,
            "process_id": self.process_id,
            "revision": self.revision,
            "parent_revision": self.parent_revision,
            "created_at": self.created_at,
            "message": self.message,
            "model_hash": self.model_hash,
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Revision":
        return cls(
            process_id=data["process_id"],
            revision=int(data["revision"]),
            parent_revision=(int(data["parent_revision"]) if data.get("parent_revision") is not None else None),
            created_at=str(data.get("created_at", "")),
            message=str(data.get("message", "")),
            model_hash=str(data["model_hash"]),
            model=dict(data["model"]),
        )

    def to_model(self) -> FlowModel:
        return FlowModel.from_dict(self.model)


class LocalRevisionStore:
    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)

    # -- paths -------------------------------------------------------------
    def _dir(self, process_id: str) -> Path:
        pid = _validate_process_id(process_id)
        base = (self.root / "models").resolve()
        target = (base / pid).resolve()
        if target.parent != base:
            raise RevisionError(f"unsafe process_id: {process_id!r}")
        return target

    def _rev_path(self, process_id: str, revision: int) -> Path:
        return self._dir(process_id) / f"rev_{int(revision):06d}.json"

    def _current_path(self, process_id: str) -> Path:
        return self._dir(process_id) / "current.json"

    # -- read --------------------------------------------------------------
    def revision_numbers(self, process_id: str) -> list[int]:
        d = self._dir(process_id)
        if not d.is_dir():
            return []
        nums = []
        for p in d.iterdir():
            m = re.fullmatch(r"rev_(\d{6,})\.json", p.name)
            if m:
                nums.append(int(m.group(1)))
        return sorted(nums)

    def load(self, process_id: str, revision: int | None = None) -> Revision:
        document = self.read_revision(process_id, revision)
        rev = Revision.from_dict(document)
        recomputed = sha256_hex(canonical_json(rev.model))
        if recomputed != rev.model_hash:
            raise RevisionIntegrityError(
                f"model hash mismatch for {rev.process_id} rev {rev.revision}: "
                f"stored={rev.model_hash} actual={recomputed}"
            )
        model_rev = (rev.model.get("meta") or {}).get("revision")
        if model_rev is not None and int(model_rev) != rev.revision:
            raise RevisionIntegrityError(
                f"model meta.revision={model_rev} does not match revision file {rev.revision}"
            )
        return rev

    def read_revision(self, process_id: str, revision: int | None = None) -> dict[str, Any]:
        """Read the raw revision document (hash verification is done by load())."""
        pid = _validate_process_id(process_id)
        if revision is None:
            pointer = self._read_pointer(pid)
            if pointer is None:
                raise RevisionError(f"no revisions for process {pid!r}")
            revision = int(pointer["revision"])
            if not self._rev_path(pid, revision).is_file():
                raise RevisionIntegrityError(
                    f"current pointer references missing revision {revision} for {pid!r}"
                )
        path = self._rev_path(pid, int(revision))
        if not path.is_file():
            raise RevisionError(f"revision {revision} not found for process {pid!r}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("process_id") != pid or int(data.get("revision", -1)) != int(revision):
            raise RevisionIntegrityError(
                f"revision document identity mismatch: {path.name}"
            )
        return data

    def _read_pointer(self, process_id: str) -> dict[str, Any] | None:
        path = self._current_path(process_id)
        if not path.is_file():
            return None
        pointer = json.loads(path.read_text(encoding="utf-8"))
        if pointer.get("process_id") != process_id:
            raise RevisionIntegrityError("current pointer process_id mismatch")
        return pointer

    def current_revision(self, process_id: str) -> Revision | None:
        pointer = self._read_pointer(_validate_process_id(process_id))
        if pointer is None:
            return None
        return self.load(process_id, int(pointer["revision"]))

    def replay(self, process_id: str) -> list[Revision]:
        return [self.load(process_id, r) for r in self.revision_numbers(process_id)]

    # -- write -------------------------------------------------------------
    def commit(
        self,
        model: FlowModel,
        message: str = "",
        created_at: str | None = None,
        expected_revision: int | None = None,
        process_id: str | None = None,
    ) -> Revision:
        pid = _validate_process_id(process_id or model.process.code or str((model.meta or {}).get("model_id", "")))
        directory = self._dir(pid)
        directory.mkdir(parents=True, exist_ok=True)

        pointer = self._read_pointer(pid)
        current: Revision | None = None
        current_rev_no = 0
        if pointer is not None:
            current = self.load(pid, int(pointer["revision"]))
            current_rev_no = current.revision

        if expected_revision is not None and int(expected_revision) != current_rev_no:
            raise RevisionConflictError(
                f"expected revision {expected_revision} but current is {current_rev_no} for {pid!r}"
            )

        new_no = current_rev_no + 1
        rev_path = self._rev_path(pid, new_no)
        if rev_path.exists():
            raise RevisionExistsError(f"revision file already exists (immutable): {rev_path}")

        m = model.copy()
        m.meta["revision"] = new_no
        if not m.meta.get("model_id"):
            m.meta["model_id"] = stable_id(pid, "model", pid)
        if not m.meta.get("id_namespace"):
            m.meta["id_namespace"] = pid
        m.schema_version = m.schema_version or MODEL_SCHEMA
        model_dict = m.to_dict()
        model_hash = sha256_hex(canonical_json(model_dict))
        created = created_at or _now_iso()
        rev = Revision(
            process_id=pid,
            revision=new_no,
            parent_revision=current_rev_no if current is not None else None,
            created_at=created,
            message=message,
            model_hash=model_hash,
            model=model_dict,
        )

        # Exclusive creation: an existing revision can never be overwritten.
        payload = json.dumps(rev.to_dict(), ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        try:
            with open(rev_path, "x", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except FileExistsError as exc:
            raise RevisionExistsError(f"revision file already exists (immutable): {rev_path}") from exc

        pointer_doc = {
            "schema": CURRENT_SCHEMA,
            "process_id": pid,
            "revision": new_no,
            "model_hash": model_hash,
            "updated_at": created,
        }
        tmp = directory / f".current.{uuid4().hex}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(pointer_doc, fh, ensure_ascii=False, sort_keys=True, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._current_path(pid))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return rev
