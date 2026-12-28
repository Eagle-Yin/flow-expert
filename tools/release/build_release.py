#!/usr/bin/env python3
"""Build one verified, platform-neutral runtime release for all Flow Expert targets.

The release is assembled from an explicit runtime inventory, never from a manual
candidate directory. Tests, research history and developer fixtures are excluded.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from deploy.release_contract import (
    PORTABLE_PLUGIN_ROOT,
    SCHEMA,
    portable_plugin_manifest,
    sha256_file as _sha256_file,
    verify_portable_plugin,
    verify_runtime_tree,
)
from tools.release.release_inheritance import (
    InheritanceError,
    check_inheritance,
    load_manifest as _load_inheritance_manifest,
    materialize_staging as _materialize_inheritance_staging,
)

DEFAULT_VERSION = "0.2.1"
ARTIFACT_MANIFEST_SCHEMA = "flow-expert.artifact-manifest/1.0"
ZIP_WRITE_SCHEME = "flow-expert-deterministic-zip/1"
RUNTIME_DIRS = (
    "flow_expert_core",
    "vendor/pelint-flow",
    "vendor/pelint-flow-legacy",
    "plugins/dsh-flow-expert",
    "deploy",
)
RUNTIME_FILES = (
    "README.md",
)
# Runtime-inventory hygiene: modules that architecture_audit proves unreachable
# from the formal entry points (cli / mcp_server / entry_service).  They stay
# in the source tree for historical tests/audits, but are not shipped in the
# user runtime package.  Keep this list aligned with
# flow_expert_core.architecture_audit audit_open_platform()["inventory"]
# ["unreferenced_core_modules"]; test_release_runtime_hygiene guards drift.
EXCLUDED_UNREFERENCED_MODULES = frozenset({
    "architecture_audit", "content_checks", "delivery",
    "document_platforms.__main__",
    "draft_bi_supplement", "draft_gate", "draft_normalizer", "draft_repair",
    "draft_supplement", "gateways",
    "new_copy_plan", "real_case_governance", "source_artifact_store",
    "source_authoring", "source_capture", "source_guard", "source_intake",
    "source_new_copy_runtime", "source_pipeline", "source_prod",
    "source_runtime", "source_runtime_optin", "source_sod_resolver",
    "source_staged_builder", "source_staged_generation",
    "staged_artifact_store", "staged_compiler", "staged_research", "versions",
})
# Non-runtime policy data that must not ship in the user runtime package:
# open_platform_audit.json is a guard denylist read only by the audit/test
# tooling; finance_sod_example.json is an optional organization-policy example
# (never enabled by default, used only via FLOW_EXPERT_ORG_POLICY).
EXCLUDED_RUNTIME_FILES = frozenset({
    "flow_expert_core/policies/open_platform_audit.json",
    "flow_expert_core/policies/organizations/finance_sod_example.json",
})
OPTIONAL_PUBLICATION_FILES = (
    "LICENSE",
    "CHANGELOG.md",
    "SECURITY.md",
)


class ReleaseBuildError(RuntimeError):
    pass


def _is_excluded_legacy_module(rel: Path) -> bool:
    if len(rel.parts) < 2 or rel.parts[0] != "flow_expert_core" or rel.suffix != ".py":
        return False
    sub = list(rel.with_suffix("").parts[1:])
    if sub and sub[-1] == "__init__":
        sub = sub[:-1]
    return ".".join(sub) in EXCLUDED_UNREFERENCED_MODULES


def _is_excluded_runtime_file(rel: Path) -> bool:
    """True for non-runtime policy data and developer-only vendor docs."""
    if rel.as_posix() in EXCLUDED_RUNTIME_FILES:
        return True
    if len(rel.parts) >= 2 and rel.parts[0] == "vendor" and rel.suffix.lower() == ".md":
        return True
    return False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _runtime_source_paths(repo: Path) -> list[Path]:
    paths: list[Path] = []
    for rel in RUNTIME_DIRS:
        base = repo / rel
        if not base.is_dir():
            raise ReleaseBuildError(f"runtime directory missing: {rel}")
        paths.extend(p for p in base.rglob("*") if p.is_file())
    for rel in RUNTIME_FILES:
        p = repo / rel
        if not p.is_file():
            raise ReleaseBuildError(f"runtime file missing: {rel}")
        paths.append(p)
    for rel in OPTIONAL_PUBLICATION_FILES:
        p = repo / rel
        if p.is_file():
            paths.append(p)
    # Standard Agent Plugins package: shipped whenever present in the source
    # tree (legacy fixture repos without it keep their previous inventory).
    portable_dir = repo / PORTABLE_PLUGIN_ROOT
    if portable_dir.is_dir():
        paths.extend(p for p in portable_dir.rglob("*") if p.is_file())
    result = []
    for p in paths:
        rel = p.relative_to(repo)
        if "__pycache__" in rel.parts or p.suffix.lower() in (".pyc", ".pyo"):
            continue
        if _is_excluded_legacy_module(rel):
            continue
        if _is_excluded_runtime_file(rel):
            continue
        result.append(p)
    return sorted(result, key=lambda p: str(p.relative_to(repo)).replace("\\", "/"))


def collect_runtime_manifest(repo: Path) -> tuple[list[dict[str, Any]], str]:
    repo = repo.resolve()
    entries: list[dict[str, Any]] = []
    for p in _runtime_source_paths(repo):
        data = p.read_bytes()
        entries.append({
            "path": str(p.relative_to(repo)).replace("\\", "/"),
            "bytes": len(data),
            "sha256": _sha256_bytes(data),
        })
    digest = hashlib.sha256()
    for e in entries:
        digest.update((e["path"] + "\0" + e["sha256"] + "\n").encode("utf-8"))
    return entries, digest.hexdigest()


def _git(repo: Path, *args: str) -> str:
    cp = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if cp.returncode != 0:
        raise ReleaseBuildError("git failed: " + " ".join(args) + ": " + cp.stderr.strip()[:300])
    return cp.stdout.strip()


def source_identity(repo: Path) -> tuple[str, bool]:
    head = _git(repo, "rev-parse", "HEAD")
    # A publishable artifact must be reproducible from a clean commit: source
    # inputs AND the build/ownership recipe are part of its identity.  A local
    # --allow-dirty experiment may still build, but is never publishable.
    status = _git(repo, "status", "--porcelain")
    return head, not bool(status.strip())


def _write_deterministic_zip(root: Path, archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in sorted(root.rglob("*"), key=lambda x: str(x.relative_to(root)).replace("\\", "/")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(root)).replace("\\", "/")
            zi = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
            zi.external_attr = 0o100644 << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, p.read_bytes(), compresslevel=9)


def build_toolchain() -> dict[str, str]:
    """Identity of deterministic build semantics, recorded outside the ZIP."""
    return {
        "python": platform.python_version(),
        "zlib": str(zlib.ZLIB_VERSION),
        "zip_write_scheme": ZIP_WRITE_SCHEME,
    }


def build_recipe_sha256(repo: Path) -> str:
    """Hash builder + ownership manifest + toolchain so recipe changes make a new identity."""
    here = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for label, path in (
        ("tools/release/build_release.py", Path(__file__).resolve()),
        ("tools/release/release_inheritance.py", here / "release_inheritance.py"),
        ("tools/release/embedded_inheritance.json", repo / "tools/release/embedded_inheritance.json"),
    ):
        digest.update(label.encode("utf-8") + b"\0")
        if path.is_file():
            digest.update(_sha256_bytes(path.read_bytes()).encode("ascii"))
        else:
            digest.update(b"<absent>")
        digest.update(b"\n")
    digest.update(json.dumps(build_toolchain(), sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return digest.hexdigest()


def build_release(repo: Path, out_root: Path, *, version: str = DEFAULT_VERSION, allow_dirty: bool = False) -> dict[str, Any]:
    repo = repo.resolve()
    out_root = out_root.resolve()
    head, clean = source_identity(repo)
    if not clean and not allow_dirty:
        raise ReleaseBuildError("runtime inputs differ from git HEAD; commit or pass --allow-dirty for a non-publishable local build")
    # R0: never consume a shipped mirror unless it was generated from the one
    # canonical source and every mirror destination is registered.
    try:
        inventory = [p.relative_to(repo).as_posix() for p in _runtime_source_paths(repo)]
        inheritance_issues = check_inheritance(repo, inventory)
    except (InheritanceError, ValueError) as exc:
        inheritance_issues = [str(exc)]
    if inheritance_issues:
        raise ReleaseBuildError("embedded inheritance verification failed: " + "; ".join(inheritance_issues[:12]))
    portable_root = repo / PORTABLE_PLUGIN_ROOT
    portable_info: dict[str, Any] | None = None
    if portable_root.is_dir():
        problems = verify_portable_plugin(portable_root)
        if problems:
            raise ReleaseBuildError("portable plugin package invalid: " + "; ".join(problems[:10]))
        portable_info = portable_plugin_manifest(portable_root)
    manifest, tree_hash = collect_runtime_manifest(repo)
    release_id = f"flow-expert-{version}-{head[:12]}" + ("" if clean else "-dirty")
    recipe_sha = build_recipe_sha256(repo)
    # build_id binds source content + deterministic build recipe.  release_id is
    # kept as the human/version label; two different recipes over the same
    # commit are deliberately different immutable artifacts.
    identity = hashlib.sha256(f"{release_id}\0{tree_hash}\0{recipe_sha}".encode("utf-8")).hexdigest()
    build_id = f"{release_id}-b{identity[:12]}"
    release_dir = out_root / build_id
    runtime_dir = release_dir / "runtime"
    archive = out_root / f"{build_id}.zip"
    artifact_manifest_path = out_root / f"{build_id}.artifact.json"
    if release_dir.exists():
        raise ReleaseBuildError(f"immutable release directory already exists: {release_dir}")
    if archive.exists() or artifact_manifest_path.exists():
        raise ReleaseBuildError(f"immutable artifact identity already exists: {build_id}")
    runtime_dir.mkdir(parents=True)
    for e in manifest:
        src = repo / e["path"]
        dst = runtime_dir / e["path"]
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
    # R0 staging: generate registered mirrors from staged canonical bytes.
    # Checked-in mirror bytes were already verified identical above; this makes
    # the build output a deterministic function of canonical inputs.
    try:
        _materialize_inheritance_staging(runtime_dir, inventory, load_manifest=_load_inheritance_manifest, repo=repo)
    except InheritanceError as exc:
        raise ReleaseBuildError(f"staging mirror generation failed: {exc}") from exc
    errors = verify_runtime_tree(runtime_dir, manifest)
    if errors:
        raise ReleaseBuildError("staged runtime verification failed: " + "; ".join(errors[:10]))
    if portable_info is not None:
        errors = verify_portable_plugin(runtime_dir / PORTABLE_PLUGIN_ROOT, portable_info)
        if errors:
            raise ReleaseBuildError("staged portable plugin verification failed: " + "; ".join(errors[:10]))
    metadata: dict[str, Any] = {
        "schema": SCHEMA,
        "release_id": release_id,
        "build_id": build_id,
        "version": version,
        "git_commit": head,
        "source_clean": clean,
        "build_recipe_sha256": recipe_sha,
        "build_toolchain": build_toolchain(),
        "publication_blockers": ([] if (repo / "LICENSE").is_file() else ["LICENSE missing at repository root"]),
        "source_tree_hash": tree_hash,
        "runtime_tree_hash": tree_hash,
        "runtime_files_count": len(manifest),
        "runtime_bytes": sum(e["bytes"] for e in manifest),
        "platforms": ["windows", "macos"],
        "targets": ["dsh", "hermes", "doubao"],
        "entrypoints": {"cli": "flow_expert_core.cli", "mcp": "flow_expert_core.mcp_server"},
        "portable_plugin": portable_info,
        "files": manifest,
    }
    metadata["publishable"] = bool(clean and not metadata["publication_blockers"])
    release_json = runtime_dir / "release.json"
    release_json.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    (release_dir / "release.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    _write_deterministic_zip(runtime_dir, archive)
    archive_sha256 = _sha256_file(archive)
    artifact_manifest: dict[str, Any] = {
        "schema": ARTIFACT_MANIFEST_SCHEMA,
        "build_id": build_id,
        "release_id": release_id,
        "version": version,
        "git_commit": head,
        "source_clean": clean,
        "source_tree_hash": tree_hash,
        "runtime_tree_hash": tree_hash,
        "runtime_files_count": len(manifest),
        "runtime_bytes": metadata["runtime_bytes"],
        "portable_plugin_digest": (portable_info or {}).get("digest", ""),
        "build_recipe_sha256": recipe_sha,
        "build_toolchain": build_toolchain(),
        "archive_name": archive.name,
        "archive_bytes": archive.stat().st_size,
        "archive_sha256": archive_sha256,
        "embedded_release_json_sha256": _sha256_file(runtime_dir / "release.json"),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    artifact_manifest_path.write_text(
        json.dumps(artifact_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    verification = verify_artifact_manifest(artifact_manifest_path)
    if verification:
        raise ReleaseBuildError("fresh artifact manifest verification failed: " + "; ".join(verification[:10]))
    metadata_out = dict(metadata)
    metadata_out["runtime_dir"] = str(runtime_dir)
    metadata_out["archive"] = str(archive)
    metadata_out["archive_sha256"] = archive_sha256
    metadata_out["artifact_manifest"] = str(artifact_manifest_path)
    return metadata_out


def verify_artifact_manifest(manifest_path: Path, archive_path: Path | None = None) -> list[str]:
    """R1 verifier: recompute archive, embedded and runtime hashes from bytes."""
    issues: list[str] = []
    manifest_path = manifest_path.resolve()
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"artifact_manifest_unreadable:{type(exc).__name__}"]
    if not isinstance(data, dict) or data.get("schema") != ARTIFACT_MANIFEST_SCHEMA:
        return ["artifact_manifest_schema_mismatch"]
    archive_name = data.get("archive_name")
    if not isinstance(archive_name, str) or Path(archive_name).name != archive_name or archive_name in ("", ".", ".."):
        return ["artifact_manifest_invalid_archive_name"]
    archive = (archive_path.resolve() if archive_path else manifest_path.parent / archive_name)
    if not archive.is_file():
        return [f"artifact_archive_missing:{archive_name}"]
    actual_archive_bytes = archive.read_bytes()
    if len(actual_archive_bytes) != data.get("archive_bytes"):
        issues.append("archive_bytes_mismatch")
    if _sha256_bytes(actual_archive_bytes) != data.get("archive_sha256"):
        issues.append("archive_sha256_mismatch")
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            names = [i.filename for i in infos]
            if len(names) != len(set(names)):
                issues.append("archive_duplicate_entries")
            for name in names:
                if name.startswith("/") or "\\" in name or ".." in name.split("/") or ":" in name:
                    issues.append(f"archive_unsafe_entry:{name}")
            if any(i.startswith(("archive_duplicate_entries", "archive_unsafe_entry:")) for i in issues):
                return issues
            entries = {name: zf.read(name) for name in names}
    except Exception as exc:
        return [f"artifact_archive_invalid:{type(exc).__name__}"]
    if "release.json" not in entries:
        return ["archive_embedded_release_json_missing"]
    if _sha256_bytes(entries["release.json"]) != data.get("embedded_release_json_sha256"):
        issues.append("embedded_release_json_sha256_mismatch")
    try:
        embedded = json.loads(entries["release.json"].decode("utf-8"))
    except Exception as exc:
        return issues + [f"embedded_release_json_invalid:{type(exc).__name__}"]
    if not isinstance(embedded, dict):
        return issues + ["embedded_release_json_not_object"]
    for key in ("build_id", "release_id", "version", "git_commit", "source_clean", "source_tree_hash", "runtime_tree_hash", "build_recipe_sha256"):
        if embedded.get(key) != data.get(key):
            issues.append(f"identity_mismatch:{key}")
    if embedded.get("schema") != SCHEMA:
        issues.append("embedded_schema_mismatch")
    runtime_entries = {name: raw for name, raw in entries.items() if name != "release.json"}
    recorded = embedded.get("files")
    if not isinstance(recorded, list):
        return issues + ["embedded_runtime_manifest_missing"]
    recorded_map = {e.get("path"): e for e in recorded if isinstance(e, dict) and isinstance(e.get("path"), str)}
    if len(recorded_map) != len(recorded):
        issues.append("embedded_runtime_manifest_duplicate_or_invalid")
    if set(recorded_map) != set(runtime_entries):
        for missing in sorted(set(recorded_map) - set(runtime_entries)):
            issues.append(f"archive_runtime_file_missing:{missing}")
        for extra in sorted(set(runtime_entries) - set(recorded_map)):
            issues.append(f"archive_runtime_file_unregistered:{extra}")
    digest = hashlib.sha256()
    for rel in sorted(recorded_map):
        expected = recorded_map[rel]
        raw = runtime_entries.get(rel)
        if raw is None:
            continue
        if len(raw) != expected.get("bytes"):
            issues.append(f"runtime_file_bytes_mismatch:{rel}")
        digest.update((rel + "\0" + _sha256_bytes(raw) + "\n").encode("utf-8"))
        if _sha256_bytes(raw) != expected.get("sha256"):
            issues.append(f"runtime_file_sha256_mismatch:{rel}")
    if digest.hexdigest() != data.get("runtime_tree_hash"):
        issues.append("runtime_tree_hash_recompute_mismatch")
    if len(runtime_entries) != data.get("runtime_files_count"):
        issues.append("runtime_files_count_mismatch")
    if sum(len(v) for v in runtime_entries.values()) != data.get("runtime_bytes"):
        issues.append("runtime_bytes_mismatch")
    return issues


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=str(ROOT))
    ap.add_argument("--out", default="")
    ap.add_argument("--version", default=DEFAULT_VERSION)
    ap.add_argument("--allow-dirty", action="store_true")
    a = ap.parse_args(argv)
    repo = Path(a.repo).resolve()
    out = Path(a.out).resolve() if a.out else repo / "dist"
    try:
        meta = build_release(repo, out, version=a.version, allow_dirty=a.allow_dirty)
    except ReleaseBuildError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps({
        "ok": True, "release_id": meta["release_id"], "build_id": meta["build_id"],
        "publishable": meta["publishable"],
        "publication_blockers": meta["publication_blockers"],
        "files": meta["runtime_files_count"], "bytes": meta["runtime_bytes"],
        "source_tree_hash": meta["source_tree_hash"], "runtime_dir": meta["runtime_dir"],
        "archive": meta["archive"], "archive_sha256": meta["archive_sha256"],
        "artifact_manifest": meta["artifact_manifest"], "build_recipe_sha256": meta["build_recipe_sha256"],
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
