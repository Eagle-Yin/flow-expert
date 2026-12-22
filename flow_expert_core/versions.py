"""Versioned assets + workspace upgrade / rollback without data loss
(PRD v4.3 RULE-OPS-01, TC-D13-09).

* ``AssetVersionStore`` publishes immutable releases of templates / standards /
  models / code (each asset pinned by sha256), keeps every old release file,
  tracks the single active release and supports rollback.
* ``migrate_workspace`` binds a flow workspace (delivered artifacts, model,
  knowledge records, annotation threads) to a release.  Upgrading or rolling
  back only rewrites the version binding; delivered URLs/tokens, model files,
  knowledge records and annotation state are preserved byte-for-byte and the
  before/after data snapshot is verified.  All transitions are audited and
  repeated operations are idempotent.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from .knowledge import now_iso, sha256_bytes, sha256_obj, sha256_text
from .ops import AuditLog

VERSION_SCHEMA = "flow.expert.versions.release/1.0"
BINDING_SCHEMA = "flow.expert.versions.binding/1.0"
_SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
_SKIP_NAMES = {"binding.json", "migrations.jsonl", "audit.jsonl", "versions_audit.jsonl"}


class VersionError(Exception):
    def __init__(self, stage: str, reason: str, hint: str, *, extra: Mapping[str, Any] | None = None):
        super().__init__(f"{stage}: {reason}: {hint}")
        self.stage = stage
        self.reason = reason
        self.hint = hint
        self.extra = dict(extra or {})

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "stage": self.stage, "reason": self.reason, "hint": self.hint, **self.extra}


def hash_path(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Hash a file or directory tree deterministically (sorted relative paths)."""
    p = Path(path)
    if p.is_file():
        data = p.read_bytes()
        return {"exists": True, "kind": "file", "sha256": sha256_bytes(data), "bytes": len(data), "file_count": 1}
    if p.is_dir():
        lines: list[str] = []
        total = 0
        count = 0
        for f in sorted(x for x in p.rglob("*") if x.is_file() and "__pycache__" not in x.parts):
            rel = f.relative_to(p).as_posix()
            b = f.read_bytes()
            total += len(b)
            count += 1
            lines.append(f"{rel}:{sha256_bytes(b)}")
        return {"exists": True, "kind": "dir", "sha256": sha256_text("\n".join(lines)), "bytes": total, "file_count": count}
    return {"exists": False, "kind": "missing", "sha256": None, "bytes": 0, "file_count": 0}


def _atomic_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class AssetVersionStore:
    def __init__(self, root: str | os.PathLike[str], *, base_dir: str | os.PathLike[str] | None = None):
        self.root = Path(root)
        self.base_dir = Path(base_dir) if base_dir is not None else self.root
        self.releases_dir = self.root / "releases"
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "active.json"
        self.audit = AuditLog(self.root / "versions_audit.jsonl")

    def _resolve(self, path: str) -> Path:
        p = Path(path)
        if p.is_absolute():
            return p
        cand = self.base_dir / p
        return cand if cand.exists() else p

    def release_path(self, version: str) -> Path:
        if not _SAFE_VERSION_RE.match(str(version or "")):
            raise VersionError("versions", "INVALID_VERSION", "version 仅允许字母/数字/._-，长度 1..60。")
        return self.releases_dir / f"{version}.json"

    # -- publish / activate ----------------------------------------------
    def publish(self, version: str, assets: Iterable[Mapping[str, Any]], *, publisher: str,
                notes: str = "", metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not str(publisher or "").strip():
            raise VersionError("versions.publish", "PUBLISHER_REQUIRED", "发布必须记录发布者（publisher）。")
        if not _SAFE_VERSION_RE.match(str(version or "")):
            raise VersionError("versions.publish", "INVALID_VERSION", "version 仅允许字母/数字/._-，长度 1..60。")
        norm_assets: list[dict[str, Any]] = []
        for a in assets:
            kind = str(a.get("kind") or "other")
            name = str(a.get("name") or Path(str(a.get("path") or "")).name)
            rel = str(a.get("path") or "")
            full = self._resolve(rel)
            info = hash_path(full)
            if not info["exists"]:
                raise VersionError("versions.publish", "ASSET_MISSING",
                                   f"资产 {kind}/{name} 路径不存在或不可读：{rel}；请核对发布包路径后重试。",
                                   extra={"asset": name, "kind": kind})
            expected = str(a.get("sha256") or "").strip()
            if expected and expected != info["sha256"]:
                raise VersionError("versions.publish", "ASSET_HASH_MISMATCH",
                                   f"资产 {kind}/{name} 实际哈希与声明不一致，拒绝发布可能被改动的版本。",
                                   extra={"asset": name, "expected": expected, "actual": info["sha256"]})
            norm_assets.append({
                "kind": kind, "name": name, "path": rel, "version": str(a.get("version") or version),
                "sha256": info["sha256"], "bytes": info["bytes"], "file_count": info["file_count"],
            })
        if not norm_assets:
            raise VersionError("versions.publish", "NO_ASSETS", "版本发布至少需要一个资产。")
        body = {
            "schema": VERSION_SCHEMA, "version": version, "publisher": str(publisher),
            "notes": str(notes or ""), "metadata": dict(metadata or {}),
            "assets": sorted(norm_assets, key=lambda x: (x["kind"], x["name"])),
        }
        body["release_hash"] = sha256_obj(body)
        path = self.release_path(version)
        if path.is_file():
            existing = json.loads(path.read_text(encoding="utf-8"))
            same_assets = sorted((a["kind"], a["name"], a["sha256"]) for a in existing.get("assets") or []) == \
                          sorted((a["kind"], a["name"], a["sha256"]) for a in body["assets"])
            same_meta = existing.get("metadata") == body["metadata"]
            if same_assets and same_meta:
                self.audit.append({"stage": "versions", "step": "publish", "reason": "IDEMPOTENT_REPLAY",
                                   "hint": "相同版本与资产哈希已存在，返回已发布记录", "result": "ok",
                                   "actor": publisher, "data": {"version": version, "release_hash": existing.get("release_hash")}})
                return {"ok": True, "created": False, "idempotent": True, "release": existing}
            raise VersionError("versions.publish", "VERSION_EXISTS",
                               "版本号已存在且内容不同；旧版本不可覆盖，请使用新版本号发布。",
                               extra={"version": version, "existing_hash": existing.get("release_hash")})
        record = dict(body, created_at=now_iso())
        _atomic_json(path, record)
        self.audit.append({"stage": "versions", "step": "publish", "reason": "OK",
                           "hint": "版本已发布并保留（不可变）", "result": "ok", "actor": publisher,
                           "data": {"version": version, "release_hash": record["release_hash"],
                                    "asset_count": len(record["assets"])}})
        return {"ok": True, "created": True, "idempotent": False, "release": record}

    def get(self, version: str) -> dict[str, Any]:
        p = self.release_path(version)
        if not p.is_file():
            raise VersionError("versions.get", "RELEASE_NOT_FOUND", f"未找到版本 {version}；先发布该版本再操作。")
        return json.loads(p.read_text(encoding="utf-8"))

    def list_releases(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self.releases_dir.glob("*.json")):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
                out.append({"version": r.get("version"), "release_hash": r.get("release_hash"),
                            "created_at": r.get("created_at"), "publisher": r.get("publisher"),
                            "asset_count": len(r.get("assets") or [])})
            except Exception:  # noqa: BLE001
                continue
        return out

    def active(self) -> dict[str, Any] | None:
        if not self.state_path.is_file():
            return None
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return None

    def activate(self, version: str, *, actor: str = "system", action: str = "activate") -> dict[str, Any]:
        rel = self.get(version)
        cur = self.active()
        prev = (cur or {}).get("active")
        if prev == version:
            return {"ok": True, "changed": False, "idempotent": True, "active": version,
                    "previous": prev, "release_hash": rel["release_hash"]}
        state = {"schema": "flow.expert.versions.active/1.0", "active": version, "previous": prev,
                 "release_hash": rel["release_hash"], "activated_at": now_iso(), "actor": actor}
        _atomic_json(self.state_path, state)
        self.audit.append({"stage": "versions", "step": action, "reason": "OK",
                           "hint": "激活版本已切换；旧版本保留可回滚", "result": "ok", "actor": actor,
                           "data": {"from": prev, "to": version, "release_hash": rel["release_hash"]}})
        return {"ok": True, "changed": True, "idempotent": False, "active": version,
                "previous": prev, "release_hash": rel["release_hash"]}

    def rollback(self, to_version: str | None = None, *, actor: str = "system") -> dict[str, Any]:
        cur = self.active()
        target = to_version or (cur or {}).get("previous")
        if not target:
            raise VersionError("versions.rollback", "NO_ROLLBACK_TARGET", "没有可回滚的旧版本；请显式指定 to_version。")
        res = self.activate(str(target), actor=actor, action="rollback")
        return dict(res, rolled_back=bool(res.get("changed")), target=str(target))


# ---------------------------------------------------------------------------
# workspace binding: migrate / rollback with data preservation
# ---------------------------------------------------------------------------


def data_snapshot(workspace: str | os.PathLike[str], *, exclude: Iterable[str] = ()) -> dict[str, str]:
    """Hash every data file in the workspace except version-binding/audit files."""
    ws = Path(workspace)
    skip = _SKIP_NAMES | {str(x) for x in exclude}
    snap: dict[str, str] = {}
    if not ws.is_dir():
        return snap
    for p in sorted(ws.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(ws).as_posix()
        if rel in skip or rel.endswith(".anchor.json") or p.suffix == ".tmp" or "__pycache__" in p.parts:
            continue
        snap[rel] = sha256_bytes(p.read_bytes())
    return snap


def snapshot_digest(snap: Mapping[str, str]) -> str:
    return sha256_obj(dict(snap))


def read_binding(workspace: str | os.PathLike[str]) -> dict[str, Any] | None:
    p = Path(workspace) / "binding.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def init_binding(workspace: str | os.PathLike[str], *, workspace_id: str, delivered: Iterable[Mapping[str, Any]] = (),
                 initial_version: str | None = None, release_hash: str | None = None) -> dict[str, Any]:
    """Create a workspace binding seeded with delivered artifacts (tokens masked)."""
    ws = Path(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    for i, d in enumerate(delivered, 1):
        item = dict(d)
        item.setdefault("artifact_id", f"artifact-{i}")
        item.setdefault("versions_trail", [])
        items.append(item)
    binding = {
        "schema": BINDING_SCHEMA, "workspace_id": workspace_id, "active_version": initial_version,
        "release_hash": release_hash, "delivered": items, "migration_count": 0,
        "created_at": now_iso(), "updated_at": now_iso(),
    }
    _atomic_json(ws / "binding.json", binding)
    return binding


def migrate_workspace(store: AssetVersionStore, workspace: str | os.PathLike[str], to_version: str, *,
                      actor: str = "system", action: str = "migrate") -> dict[str, Any]:
    """Bind workspace to ``to_version``; verify every data file is byte-identical."""
    ws = Path(workspace)
    if not ws.is_dir():
        raise VersionError("versions.migrate", "WORKSPACE_NOT_FOUND", f"工作区不存在：{ws}")
    try:
        rel = store.get(to_version)
    except VersionError:
        raise VersionError("versions.migrate", "RELEASE_NOT_FOUND",
                           f"目标版本 {to_version} 未发布；工作区绑定未改动，可先发布版本再迁移。",
                           extra={"workspace_unchanged": True}) from None
    binding = read_binding(ws)
    if binding is None:
        binding = init_binding(ws, workspace_id=ws.name, delivered=[])
    before = data_snapshot(ws)
    prev_version = binding.get("active_version")
    if prev_version == to_version:
        return {"ok": True, "changed": False, "idempotent": True, "workspace_id": binding.get("workspace_id"),
                "from": prev_version, "to": to_version, "release_hash": rel["release_hash"],
                "data_unchanged": True, "data_files": len(before), "delivered_count": len(binding.get("delivered") or []),
                "duplicate_delivery": False, "delivered": binding.get("delivered") or []}
    meta = rel.get("metadata") or {}
    delivered = []
    trail_item = {"version": to_version, "release_hash": rel["release_hash"], "at": now_iso(), "action": action}
    for d in binding.get("delivered") or []:
        item = dict(d)
        trail = list(item.get("versions_trail") or [])
        trail.append(trail_item)
        item["versions_trail"] = trail
        item["bound_version"] = to_version
        item["bound_release_hash"] = rel["release_hash"]
        if "template_version" in meta:
            item["template_version"] = meta["template_version"]
        if "standard_version" in meta:
            item["standard_version"] = meta["standard_version"]
        if item.get("original_version") is None:
            item["original_version"] = prev_version or d.get("bound_version") or to_version
        delivered.append(item)
    new_binding = dict(binding)
    new_binding.update({
        "active_version": to_version, "release_hash": rel["release_hash"], "delivered": delivered,
        "migration_count": int(binding.get("migration_count", 0)) + 1, "updated_at": now_iso(),
        "previous_version": prev_version,
    })
    _atomic_json(ws / "binding.json", new_binding)
    after = data_snapshot(ws)
    unchanged = before == after
    audit = AuditLog(ws / "audit.jsonl")
    rec = audit.append({
        "stage": "versions", "step": action, "reason": "OK" if unchanged else "DATA_DRIFT",
        "hint": "仅更新版本绑定；交付物 URL/凭据、模型、知识库、批注数据未改动" if unchanged else "检测到数据文件变化，需排查",
        "result": "ok" if unchanged else "error", "actor": actor,
        "data": {"from": prev_version, "to": to_version, "release_hash": rel["release_hash"],
                 "data_files": len(before), "data_digest_before": snapshot_digest(before),
                 "data_digest_after": snapshot_digest(after), "unchanged": unchanged,
                 "delivered_count": len(delivered)},
    })
    with (ws / "migrations.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"at": now_iso(), "action": action, "from": prev_version, "to": to_version,
                             "release_hash": rel["release_hash"], "data_unchanged": unchanged,
                             "delivered_count": len(delivered), "audit_seq": rec["seq"]}, ensure_ascii=False) + "\n")
    store.audit.append({"stage": "versions", "step": f"workspace_{action}", "reason": "OK" if unchanged else "DATA_DRIFT",
                        "hint": "工作区版本绑定已更新", "result": "ok" if unchanged else "error", "actor": actor,
                        "data": {"workspace_id": new_binding.get("workspace_id"), "from": prev_version,
                                 "to": to_version, "release_hash": rel["release_hash"],
                                 "data_unchanged": unchanged, "delivered_count": len(delivered)}})
    return {
        "ok": bool(unchanged), "changed": True, "idempotent": False, "workspace_id": new_binding.get("workspace_id"),
        "from": prev_version, "to": to_version, "release_hash": rel["release_hash"],
        "data_unchanged": unchanged, "data_files": len(before),
        "data_digest_before": snapshot_digest(before), "data_digest_after": snapshot_digest(after),
        "delivered_count": len(delivered), "duplicate_delivery": False,
        "delivered": delivered, "audit_seq": rec["seq"],
    }


def verify_release_assets(store: AssetVersionStore, version: str, *, root: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Re-hash every asset of a release to prove old versions remain intact."""
    rel = store.get(version)
    base = Path(root) if root is not None else store.base_dir
    checks = []
    ok = True
    for a in rel.get("assets") or []:
        full = Path(a["path"]) if Path(a["path"]).is_absolute() else base / a["path"]
        info = hash_path(full)
        match = bool(info["exists"] and info["sha256"] == a["sha256"])
        ok = ok and match
        checks.append({"kind": a["kind"], "name": a["name"], "version": a.get("version"),
                       "sha256": a["sha256"], "actual_sha256": info["sha256"], "exists": info["exists"], "match": match})
    return {"ok": ok, "version": version, "release_hash": rel["release_hash"], "assets": checks,
            "asset_count": len(checks)}
