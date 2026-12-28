"""Read and verify the immutable runtime identity installed beside this package.

Release acceptance must name the bytes that actually executed, not a caller's
claim about which build it used.  Immutable ZIP installs carry ``release.json``
and the installer's ``install_receipt.json`` at the runtime root.  Development
source trees and legacy installs have no such binding and are reported as
unavailable rather than guessed.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

SCHEMA = "flow-expert.runtime-release-binding/1.0"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class RuntimeProvenanceError(RuntimeError):
    pass


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def installed_release_binding(root: Path | None = None) -> dict[str, Any]:
    """Verify installed files against their embedded manifest and receipt.

    Returns a receipt suitable for a finalize audit record.  Raises on any
    mismatch; callers that merely want to annotate non-release runs catch
    ``RuntimeProvenanceError`` and record availability=false.
    """
    base = Path(root).resolve() if root is not None else Path(__file__).resolve().parents[1]
    release_path = base / "release.json"
    receipt_path = base / "install_receipt.json"
    if not release_path.is_file() or not receipt_path.is_file():
        raise RuntimeProvenanceError("runtime_release_binding_unavailable")
    try:
        meta = json.loads(release_path.read_text(encoding="utf-8"))
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeProvenanceError("runtime_release_binding_unreadable") from exc
    if not isinstance(meta, dict) or not isinstance(receipt, dict):
        raise RuntimeProvenanceError("runtime_release_binding_invalid")
    if meta.get("schema") != "flow-expert.release/1.0" or meta.get("source_clean") is not True:
        raise RuntimeProvenanceError("runtime_release_metadata_not_clean_release")
    if receipt.get("schema") != "flow-expert.install-receipt/1.0":
        raise RuntimeProvenanceError("runtime_install_receipt_schema_invalid")
    for key in ("build_id", "release_id", "git_commit", "source_tree_hash"):
        if not meta.get(key) or receipt.get(key) != meta.get(key):
            raise RuntimeProvenanceError("runtime_install_receipt_identity_mismatch:" + key)
    runtime_digest = str(meta.get("runtime_tree_hash") or "")
    archive_sha = str(receipt.get("archive_sha256") or "")
    archive_bytes = receipt.get("archive_bytes")
    if (not HEX64.match(runtime_digest) or not HEX64.match(archive_sha)
            or receipt.get("runtime_digest") != runtime_digest
            or type(archive_bytes) is not int or archive_bytes <= 0):
        raise RuntimeProvenanceError("runtime_install_receipt_binding_incomplete")
    files = meta.get("files")
    if (not isinstance(files, list) or not files
            or len(files) != meta.get("runtime_files_count")
            or sum(int(e.get("bytes") or 0) for e in files) != meta.get("runtime_bytes")):
        raise RuntimeProvenanceError("runtime_release_file_manifest_invalid")
    seen: set[str] = set()
    total = 0
    for entry in files:
        if not isinstance(entry, dict):
            raise RuntimeProvenanceError("runtime_release_file_manifest_invalid")
        rel = str(entry.get("path") or "")
        if not rel or rel.startswith("/") or "\\" in rel or ".." in rel.split("/") or rel == "release.json":
            raise RuntimeProvenanceError("runtime_release_file_manifest_unsafe_path")
        if rel in seen:
            raise RuntimeProvenanceError("runtime_release_file_manifest_duplicate")
        seen.add(rel)
        target = base / rel
        if target.is_symlink() or not target.is_file():
            raise RuntimeProvenanceError("runtime_release_file_missing:" + rel)
        if target.stat().st_size != entry.get("bytes") or _sha(target) != entry.get("sha256"):
            raise RuntimeProvenanceError("runtime_release_file_drift:" + rel)
        total += int(entry["bytes"])
    if total != meta.get("runtime_bytes"):
        raise RuntimeProvenanceError("runtime_release_bytes_mismatch")
    identity = {
        "build_id": str(meta["build_id"]),
        "release_id": str(meta["release_id"]),
        "artifact_sha256": archive_sha,
        "archive_bytes": archive_bytes,
        "runtime_digest": runtime_digest,
        "source_tree_hash": str(meta["source_tree_hash"]),
        "build_recipe_sha256": str(meta["build_recipe_sha256"]),
        "git_commit": str(meta["git_commit"]),
    }
    return {
        "schema": SCHEMA,
        "verified": True,
        "root": str(base),
        "identity": identity,
        "release_json_sha256": _sha(release_path),
        "install_receipt_sha256": _sha(receipt_path),
    }
