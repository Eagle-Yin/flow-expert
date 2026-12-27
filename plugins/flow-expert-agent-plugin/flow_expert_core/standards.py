"""Read-only registration of template / standard / engine assets.

``StandardSuite`` only reads: it never copies, edits or writes the registered
files.  Registered paths come from the product ``standards/index.json`` or an
explicitly supplied manifest/argument.  The product index is adapted into the
same read-only asset suite; legacy ``{"assets": [...]}`` manifests remain
supported unchanged.  A missing asset is recorded as ``exists=False`` and
reported by ``verify()``; ``require()`` raises instead of falling back.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .model import sha256_hex

SUITE_SCHEMA = "flow-expert.standard-suite/1.0"
DEFAULT_IGNORE_DIRS = {"__pycache__", ".git", ".mypy_cache", ".pytest_cache"}
DEFAULT_IGNORE_SUFFIXES = {".pyc", ".pyo"}
DEFAULT_STANDARDS_DIR = Path(__file__).resolve().parent / "standards"
DEFAULT_STANDARDS_INDEX = DEFAULT_STANDARDS_DIR / "index.json"


def default_standards_index_path() -> Path:
    """Return the packaged product standards index path (read-only)."""
    return DEFAULT_STANDARDS_INDEX


_INDEX_KIND_MAP = {
    "template": "template",
    "template_xlsx": "template",
    "engine": "engine",
    "rule_registry": "rule_set",
    "rubric": "standard",
    "template_contract": "standard",
    "template_lock_legacy": "standard",
    "standard": "standard",
}


def _index_external_asset_name(entry: dict[str, Any]) -> str:
    """Map product index external assets onto the legacy suite asset names.

    The two bundled xlsx templates keep the names used by preflight baseline
    pins (``template.process-document`` / ``template.process-support``), and
    the engine keeps ``engine.pelint-flow`` so existing pin/config callers do
    not drift when the runtime default moves from the old test manifest to the
    product index.
    """
    kind = str(entry.get("kind") or "").strip()
    ident = str(entry.get("id") or "").strip()
    title = str(entry.get("title") or "").strip()
    raw_path = str(entry.get("path") or "").replace("\\", "/")
    hint = " ".join((ident, title, raw_path))
    low = hint.lower()
    if kind == "engine":
        if "pelint-flow" in low and "legacy" not in raw_path.lower():
            return "engine.pelint-flow"
        return "engine." + (ident or Path(raw_path).name or "unnamed")
    if kind == "template_xlsx":
        if "支撑" in hint or "support" in low:
            return "template.process-support"
        if "模板" in hint or "模版" in hint or "template" in low:
            return "template.process-document"
        return "template." + (ident or Path(raw_path).stem or "unnamed")
    return f"{kind or 'asset'}.{ident or Path(raw_path).stem or 'unnamed'}"


class AssetError(Exception):
    pass


class AssetMissingError(AssetError):
    pass


class AssetIntegrityError(AssetError):
    pass


@dataclass(frozen=True)
class TemplateAsset:
    name: str
    kind: str  # template | standard | rule_set | engine | other
    path: str
    version: str
    exists: bool
    sha256: str | None
    size: int
    file_count: int
    version_source: str = "manifest"
    readonly: bool = True
    notes: str = ""
    expected_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SuiteReport:
    suite: str
    schema: str = SUITE_SCHEMA
    asset_count: int = 0
    ok: bool = True
    issues: list[dict[str, Any]] = field(default_factory=list)
    assets: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "schema": self.schema,
            "asset_count": self.asset_count,
            "ok": self.ok,
            "issues": self.issues,
            "assets": self.assets,
        }

    def raise_for_errors(self) -> None:
        if self.issues:
            first = self.issues[0]
            raise AssetIntegrityError(
                f"{len(self.issues)} asset issue(s); first: {first.get('name')} {first.get('issue')}"
            )


def _scan_path(path: Path, ignore_dirs: set[str], ignore_suffixes: set[str]) -> dict[str, Any]:
    """Hash a file or a directory tree (sorted relative paths, mode-independent)."""
    if not path.exists():
        return {"exists": False, "sha256": None, "size": 0, "file_count": 0}
    if path.is_file():
        data = path.read_bytes()
        return {"exists": True, "sha256": sha256_hex(data), "size": len(data), "file_count": 1}
    if path.is_dir():
        entries: list[tuple[str, Path, int]] = []
        total = 0
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = sorted(d for d in dirnames if d not in ignore_dirs)
            for fn in sorted(filenames):
                if Path(fn).suffix.lower() in ignore_suffixes:
                    continue
                p = Path(dirpath) / fn
                rel = p.relative_to(path).as_posix()
                size = p.stat().st_size
                total += size
                entries.append((rel, p, size))
        lines = []
        for rel, p, _ in sorted(entries, key=lambda x: x[0]):
            lines.append(f"{rel}:{sha256_hex(p.read_bytes())}")
        digest = sha256_hex("\n".join(lines).encode("utf-8"))
        return {"exists": True, "sha256": digest, "size": total, "file_count": len(entries)}
    return {"exists": False, "sha256": None, "size": 0, "file_count": 0}


class StandardSuite:
    """One immutable, read-only registry of the active standard suite."""

    def __init__(self, name: str = "default", manifest_path: str | None = None):
        self.name = name
        self.manifest_path = manifest_path
        self._assets: dict[str, TemplateAsset] = {}

    # -- construction ------------------------------------------------------
    @classmethod
    def from_manifest(
        cls,
        manifest_path: str | os.PathLike[str],
        base_dir: str | os.PathLike[str] | None = None,
        name: str | None = None,
    ) -> "StandardSuite":
        mpath = Path(manifest_path)
        if not mpath.is_file():
            raise AssetMissingError(f"manifest not found: {mpath}")
        data = json.loads(mpath.read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and isinstance(data.get("entries"), list)
            and not isinstance(data.get("assets"), list)
        ):
            return cls.from_index(mpath, name=name)
        if not isinstance(data, dict) or not isinstance(data.get("assets"), list):
            raise AssetError("manifest must be an object with an 'assets' list")
        base = Path(base_dir) if base_dir is not None else mpath.parent
        suite = cls(name=name or data.get("suite_name") or mpath.stem, manifest_path=str(mpath))
        for entry in data["assets"]:
            if not isinstance(entry, dict) or "name" not in entry or "path" not in entry:
                raise AssetError(f"invalid manifest entry: {entry!r}")
            raw_path = Path(entry["path"])
            path = raw_path if raw_path.is_absolute() else (base / raw_path)
            suite.register(
                name=str(entry["name"]),
                kind=str(entry.get("kind", "other")),
                path=path,
                version=entry.get("version"),
                version_file=entry.get("version_file"),
                ignore_dirs=set(entry.get("ignore_dirs", [])) | DEFAULT_IGNORE_DIRS,
                notes=str(entry.get("notes", "")),
                expected_sha256=entry.get("sha256"),
            )
        return suite

    @classmethod
    def from_index(
        cls,
        index_path: str | os.PathLike[str],
        name: str | None = None,
    ) -> "StandardSuite":
        """Adapt the product ``standards/index.json`` into a read-only suite.

        Indexed text assets (``entries``) and external read-only assets
        (``external_assets``: templates and engine) are validated fail-closed
        against their recorded version/sha256/bytes/chars before registration.
        Explicit legacy ``{"assets": [...]}`` manifests are handled by
        ``from_manifest`` and are not affected by this adapter.
        """
        mpath = Path(index_path)
        if not mpath.is_file():
            raise AssetMissingError(f"standards index not found: {mpath}")
        try:
            data = json.loads(mpath.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AssetIntegrityError(f"standards index unreadable/invalid JSON: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise AssetError("standards index must be an object with an 'entries' list")
        entries = data.get("entries") or []
        if not entries:
            raise AssetIntegrityError("standards index must contain a non-empty 'entries' list")
        base = mpath.parent.resolve()
        suite = cls(
            name=name or str(data.get("name") or data.get("suite_name") or mpath.stem),
            manifest_path=str(mpath),
        )
        repo_root = base.parent.parent
        seen_files: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                raise AssetIntegrityError(f"invalid standards index entry: {entry!r}")
            ident = str(entry.get("id") or "").strip()
            version = str(entry.get("version") or "").strip()
            rel = str(entry.get("file") or "").strip()
            if not ident:
                raise AssetIntegrityError(f"standards index entry missing id: {entry!r}")
            if not version:
                raise AssetIntegrityError(f"standards index entry missing version: {ident}")
            if not rel or Path(rel).is_absolute():
                raise AssetIntegrityError(f"invalid index entry file: {rel!r}")
            if rel in seen_files:
                raise AssetIntegrityError(f"duplicate index entry file: {rel}")
            seen_files.add(rel)
            path = (base / rel).resolve()
            if not path.is_relative_to(base):
                raise AssetIntegrityError(f"index entry escapes standards dir: {rel}")
            if not path.is_file():
                raise AssetMissingError(f"indexed standard asset missing: {rel} -> {path}")
            raw = path.read_bytes()
            expected = str(entry.get("sha256") or "")
            actual = sha256_hex(raw)
            if not expected or actual != expected:
                raise AssetIntegrityError(
                    f"indexed asset sha256 mismatch for {rel}: expected={expected or '<missing>'} actual={actual}"
                )
            if "bytes" in entry and int(entry.get("bytes")) != len(raw):
                raise AssetIntegrityError(
                    f"indexed asset bytes mismatch for {rel}: expected={entry.get('bytes')} actual={len(raw)}"
                )
            if "chars" in entry:
                try:
                    chars = len(raw.decode("utf-8"))
                except UnicodeDecodeError as exc:
                    raise AssetIntegrityError(f"indexed asset is not UTF-8 text: {rel}") from exc
                if int(entry.get("chars")) != chars:
                    raise AssetIntegrityError(
                        f"indexed asset chars mismatch for {rel}: expected={entry.get('chars')} actual={chars}"
                    )
            suite.register(
                name=f"standard.{ident}",
                kind=_INDEX_KIND_MAP.get(str(entry.get("kind") or ""), str(entry.get("kind") or "other")),
                path=path,
                version=version,
                notes=str(entry.get("role") or entry.get("notes") or ""),
                expected_sha256=expected,
            )
        for ext in data.get("external_assets") or []:
            if not isinstance(ext, dict):
                raise AssetIntegrityError(f"invalid standards index external asset: {ext!r}")
            ident = str(ext.get("id") or "").strip()
            raw_rel = str(ext.get("path") or "").strip()
            if not ident or not raw_rel:
                raise AssetIntegrityError(f"invalid standards index external asset: {ext!r}")
            raw_path = Path(raw_rel)
            if raw_path.is_absolute():
                path = raw_path
            else:
                candidate = repo_root / raw_path
                alt = base / raw_path
                path = candidate if candidate.exists() or not alt.exists() else alt
            expected = str(ext.get("sha256") or "") or None
            asset = suite.register(
                name=_index_external_asset_name(ext),
                kind=_INDEX_KIND_MAP.get(str(ext.get("kind") or ""), str(ext.get("kind") or "other")),
                path=path,
                version=str(ext.get("version") or "").strip() or None,
                notes=str(ext.get("role") or ext.get("notes") or ""),
                expected_sha256=expected,
            )
            if asset.exists and "file_count" in ext and int(ext.get("file_count")) != asset.file_count:
                raise AssetIntegrityError(
                    f"external asset {ident} file_count mismatch: expected={ext.get('file_count')} actual={asset.file_count}"
                )
        if "standard.index" not in suite._assets:
            index_version = str(data.get("version") or "").strip()
            if not index_version:
                raise AssetIntegrityError("standards index missing version")
            suite.register(
                name="standard.index",
                kind="standard",
                path=mpath,
                version=index_version,
                notes=str(data.get("note") or ""),
            )
        return suite

    def register(
        self,
        name: str,
        kind: str,
        path: str | os.PathLike[str],
        version: str | None = None,
        version_file: str | None = None,
        ignore_dirs: set[str] | None = None,
        notes: str = "",
        expected_sha256: str | None = None,
    ) -> TemplateAsset:
        if not name:
            raise AssetError("asset name must be non-empty")
        if name in self._assets:
            raise AssetError(f"duplicate asset name: {name}")
        p = Path(path)
        scan = _scan_path(p, ignore_dirs or DEFAULT_IGNORE_DIRS, DEFAULT_IGNORE_SUFFIXES)
        resolved_version = version
        version_source = "manifest" if version else "unversioned"
        if resolved_version is None and version_file:
            vf = p / version_file if p.is_dir() else p.parent / version_file
            if vf.is_file():
                resolved_version = vf.read_text(encoding="utf-8").strip()
                version_source = f"file:{version_file}"
        if resolved_version is None:
            resolved_version = "unversioned"
        if expected_sha256 is not None and scan["exists"] and scan["sha256"] != expected_sha256:
            raise AssetIntegrityError(
                f"asset {name} sha256 mismatch against manifest pin: "
                f"expected={expected_sha256} actual={scan['sha256']}"
            )
        asset = TemplateAsset(
            name=name,
            kind=kind,
            path=str(p.resolve()) if p.exists() else str(p),
            version=resolved_version,
            exists=scan["exists"],
            sha256=scan["sha256"],
            size=scan["size"],
            file_count=scan["file_count"],
            version_source=version_source,
            readonly=True,
            notes=notes,
            expected_sha256=expected_sha256,
        )
        self._assets[name] = asset
        return asset

    # -- access ------------------------------------------------------------
    def assets(self) -> list[TemplateAsset]:
        return [self._assets[k] for k in sorted(self._assets)]

    def get(self, name: str) -> TemplateAsset | None:
        return self._assets.get(name)

    def require(self, name: str) -> TemplateAsset:
        asset = self._assets.get(name)
        if asset is None:
            raise AssetMissingError(f"asset not registered: {name}")
        report = self.verify(only=[name])
        if report.issues:
            issue = report.issues[0]
            if issue["issue"] == "MISSING":
                raise AssetMissingError(f"asset missing: {name} -> {asset.path}")
            raise AssetIntegrityError(f"asset drifted: {name} ({issue['issue']})")
        return asset

    def digest(self) -> str:
        """Deterministic fingerprint of the registered suite (names/versions/hashes)."""
        rows = [
            f"{a.name}|{a.kind}|{a.version}|{a.exists}|{a.sha256}"
            for a in self.assets()
        ]
        return sha256_hex("\n".join(rows).encode("utf-8"))

    # -- verification ------------------------------------------------------
    def verify(self, only: list[str] | None = None) -> SuiteReport:
        report = SuiteReport(suite=self.name)
        names = sorted(self._assets) if only is None else [n for n in only if n in self._assets]
        for name in names:
            asset = self._assets[name]
            p = Path(asset.path)
            scan = _scan_path(p, DEFAULT_IGNORE_DIRS, DEFAULT_IGNORE_SUFFIXES)
            row = asset.to_dict()
            row["actual_sha256"] = scan["sha256"]
            row["actual_exists"] = scan["exists"]
            report.assets.append(row)
            if not scan["exists"]:
                report.issues.append({
                    "name": name,
                    "kind": asset.kind,
                    "path": asset.path,
                    "issue": "MISSING",
                    "expected_sha256": asset.sha256,
                    "actual_sha256": None,
                })
            elif asset.sha256 is not None and scan["sha256"] != asset.sha256:
                report.issues.append({
                    "name": name,
                    "kind": asset.kind,
                    "path": asset.path,
                    "issue": "HASH_DRIFT",
                    "expected_sha256": asset.sha256,
                    "actual_sha256": scan["sha256"],
                })
            elif asset.expected_sha256 is not None and scan["sha256"] != asset.expected_sha256:
                report.issues.append({
                    "name": name,
                    "kind": asset.kind,
                    "path": asset.path,
                    "issue": "PIN_MISMATCH",
                    "expected_sha256": asset.expected_sha256,
                    "actual_sha256": scan["sha256"],
                })
        report.asset_count = len(report.assets)
        report.ok = not report.issues
        return report

    def is_readonly_path(self, path: str | os.PathLike[str]) -> bool:
        """True when ``path`` is (inside) a registered asset path."""
        try:
            target = Path(path).resolve()
        except OSError:
            return False
        for asset in self._assets.values():
            root = Path(asset.path).resolve()
            if target == root:
                return True
            if root.is_dir():
                try:
                    target.relative_to(root)
                    return True
                except ValueError:
                    continue
        return False

    def assert_writable(self, path: str | os.PathLike[str]) -> None:
        """Product write paths must refuse registered assets explicitly."""
        if self.is_readonly_path(path):
            raise AssetIntegrityError(f"registered asset is read-only: {path}")
