#!/usr/bin/env python3
"""R0: single-source ownership and deterministic generation of embedded mirrors.

Only canonical runtime files are authoritative.  The portable Agent Plugins
package carries byte-identical mirrors so that it can run independently after
installation; those mirrors are generated build inputs, never a second place to
edit product logic.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_RELPATH = Path("tools/release/embedded_inheritance.json")
MANIFEST_SCHEMA = "flow-expert.release-inheritance/1.0"


class InheritanceError(RuntimeError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_rel(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise InheritanceError(f"invalid {label}: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") or ":" in part for part in parts):
        raise InheritanceError(f"unsafe {label}: {value!r}")
    return value


def manifest_required(repo: Path) -> bool:
    """Real source trees with the shipped portable runtime must own their mirrors.

    Tiny packaging fixtures predating the portable runtime remain valid; they
    have no embedded runtime copy to inherit.  Once both the canonical and
    embedded entry_service.py exist, a missing manifest is a hard failure.
    """
    canonical = repo / "flow_expert_core" / "entry_service.py"
    mirrored = repo / "plugins/flow-expert-agent-plugin/flow_expert_core/entry_service.py"
    return canonical.is_file() and mirrored.is_file()


def load_manifest(repo: Path) -> dict | None:
    path = repo / MANIFEST_RELPATH
    if not path.is_file():
        if manifest_required(repo):
            raise InheritanceError(f"embedded mirror ownership manifest missing: {MANIFEST_RELPATH.as_posix()}")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise InheritanceError(f"embedded inheritance manifest unreadable: {type(exc).__name__}") from exc
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        raise InheritanceError("embedded inheritance manifest schema mismatch")
    rules = data.get("generated_mirrors")
    if not isinstance(rules, list):
        raise InheritanceError("embedded inheritance manifest generated_mirrors must be a list")
    seen_sources: set[str] = set()
    seen_mirrors: set[str] = set()
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise InheritanceError(f"generated_mirrors[{index}] must be an object")
        source = _safe_rel(rule.get("source"), f"generated_mirrors[{index}].source")
        mirror = _safe_rel(rule.get("mirror"), f"generated_mirrors[{index}].mirror")
        if source == mirror or mirror.startswith(source + "/") or source.startswith(mirror + "/"):
            raise InheritanceError(f"source and mirror overlap: {source} -> {mirror}")
        if source in seen_sources or mirror in seen_mirrors:
            raise InheritanceError(f"duplicate inheritance ownership: {source} -> {mirror}")
        seen_sources.add(source)
        seen_mirrors.add(mirror)
    return data


def _under(rel: str, root: str) -> bool:
    return rel == root or rel.startswith(root + "/")


def _mirror_files(repo: Path, mirror: str) -> dict[str, bytes]:
    base = repo / mirror
    if not base.is_dir():
        return {}
    found: dict[str, bytes] = {}
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(base)
        if "__pycache__" in rel.parts or path.suffix.lower() in (".pyc", ".pyo"):
            continue
        found[rel.as_posix()] = path.read_bytes()
    return found


def expected_mirrors(repo: Path, inventory: Iterable[str]) -> dict[str, dict[str, bytes]]:
    """Return mirror-root -> {relative path: canonical bytes} from one inventory."""
    manifest = load_manifest(repo)
    if manifest is None:
        return {}
    selected = sorted(set(inventory))
    result: dict[str, dict[str, bytes]] = {}
    for rule in manifest["generated_mirrors"]:
        source_root, mirror_root = rule["source"], rule["mirror"]
        source_base = repo / source_root
        if not source_base.is_dir():
            raise InheritanceError(f"canonical source root missing: {source_root}")
        expected: dict[str, bytes] = {}
        for rel in selected:
            if _under(rel, source_root):
                suffix = rel[len(source_root):].lstrip("/")
                expected[suffix] = (repo / rel).read_bytes()
        if not expected:
            raise InheritanceError(f"canonical source has no selected runtime files: {source_root}")
        result[mirror_root] = expected
    return result


def check_inheritance(repo: Path, inventory: Iterable[str]) -> list[str]:
    """Return all R0 violations; an empty list is necessary but not sufficient for release."""
    repo = repo.resolve()
    try:
        manifest = load_manifest(repo)
        if manifest is None:
            return []
        expected_all = expected_mirrors(repo, inventory)
    except InheritanceError as exc:
        return [str(exc)]
    issues: list[str] = []
    selected = sorted(set(inventory))
    sources = [rule["source"] for rule in manifest["generated_mirrors"]]
    mirrors = list(expected_all)
    for mirror_root, expected in expected_all.items():
        actual = _mirror_files(repo, mirror_root)
        for suffix, wanted in sorted(expected.items()):
            actual_bytes = actual.get(suffix)
            rel = f"{mirror_root}/{suffix}"
            if actual_bytes is None:
                issues.append(f"mirror_missing:{rel}")
            elif actual_bytes != wanted:
                issues.append(f"mirror_drift:{rel}")
        for suffix in sorted(set(actual) - set(expected)):
            issues.append(f"mirror_unregistered_file:{mirror_root}/{suffix}")
    owners = [root for root in sources + mirrors]
    for rel in selected:
        if any(_under(rel, root) for root in owners):
            continue
        parts = rel.split("/")
        # A new copy placed elsewhere is not allowed to silently bypass ownership.
        for source in sources:
            marker = source.split("/")
            n = len(marker)
            if any(parts[i:i + n] == marker for i in range(0, len(parts) - n + 1)):
                issues.append(f"unregistered_embedded_copy:{rel}")
                break
    return sorted(set(issues))


def sync_mirrors(repo: Path, inventory: Iterable[str]) -> dict[str, list[str]]:
    """Generate every registered mirror from canonical bytes and remove stale extras."""
    repo = repo.resolve()
    expected_all = expected_mirrors(repo, inventory)
    report: dict[str, list[str]] = {"written": [], "removed": [], "unchanged": []}
    for mirror_root, expected in expected_all.items():
        base = repo / mirror_root
        actual = _mirror_files(repo, mirror_root)
        for suffix, wanted in sorted(expected.items()):
            rel = f"{mirror_root}/{suffix}"
            current = actual.get(suffix)
            if current == wanted:
                report["unchanged"].append(rel)
                continue
            target = base / suffix
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(wanted)
            report["written"].append(rel)
        for suffix in sorted(set(actual) - set(expected)):
            rel = f"{mirror_root}/{suffix}"
            target = base / suffix
            resolved = target.resolve()
            if base.resolve() not in resolved.parents:
                raise InheritanceError(f"refusing to remove path outside mirror root: {rel}")
            target.unlink()
            report["removed"].append(rel)
        # Remove now-empty generated directories, never the mirror root itself.
        for directory in sorted((p for p in base.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
    return report


def materialize_staging(staging_root: Path, inventory: Iterable[str], *, load_manifest, repo: Path) -> None:
    """Replace registered mirrors in a copied staging tree from staged canonical bytes."""
    manifest = load_manifest(repo)
    if manifest is None:
        return
    selected = sorted(set(inventory))
    for rule in manifest["generated_mirrors"]:
        source_root, mirror_root = rule["source"], rule["mirror"]
        mirror_dir = staging_root / mirror_root
        if mirror_dir.exists():
            shutil.rmtree(mirror_dir)
        mirror_dir.mkdir(parents=True, exist_ok=True)
        generated = 0
        for rel in selected:
            if not _under(rel, source_root):
                continue
            suffix = rel[len(source_root):].lstrip("/")
            source = staging_root / rel
            if not source.is_file():
                raise InheritanceError(f"staged canonical file missing: {rel}")
            target = mirror_dir / suffix
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            generated += 1
        if not generated:
            raise InheritanceError(f"staged canonical source has no selected runtime files: {source_root}")


def _inventory_for(repo: Path) -> list[str]:
    # Local import avoids making the synchronizer depend on build at import time.
    from tools.release.build_release import _runtime_source_paths

    return [p.relative_to(repo).as_posix() for p in _runtime_source_paths(repo)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(ROOT))
    parser.add_argument("--check", action="store_true", help="read-only drift check; never writes")
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve()
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        inventory = _inventory_for(repo)
        if args.check:
            issues = check_inheritance(repo, inventory)
            for issue in issues:
                print(issue)
            print(f"R0_EMBEDDED_INHERITANCE {'PASS' if not issues else 'FAIL'} issues={len(issues)}")
            return 0 if not issues else 1
        report = sync_mirrors(repo, inventory)
    except InheritanceError as exc:
        print(f"R0_EMBEDDED_INHERITANCE FAIL {exc}")
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    issues = check_inheritance(repo, _inventory_for(repo))
    print(f"R0_EMBEDDED_INHERITANCE {'PASS' if not issues else 'FAIL'} issues={len(issues)}")
    return 0 if not issues else 1


if __name__ == "__main__":
    raise SystemExit(main())
