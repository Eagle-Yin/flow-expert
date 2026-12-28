# -*- coding: utf-8 -*-
"""Export a clean, source-only public repository candidate.

Only explicitly whitelisted, git-tracked files are copied from the working
tree. Historical research, reports, candidate bundles, dist output, local
credentials and unrelated workspace changes are never included.

The exporter does not create commits, remotes, tags or push anything. It writes
an adjacent receipt so the candidate can be reviewed before publication.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

SOURCE_DIRS = (
    "flow_expert_core",
    "vendor/pelint-flow",
    "vendor/pelint-flow-legacy",
    "plugins/dsh-flow-expert",
    "plugins/flow-expert-agent-plugin",
    "deploy",
    "tools/release",
)
SOURCE_FILES = (
    # Line-ending policy must ship with the exported repository: without it a
    # fresh Windows checkout rewrites the reviewed release workflow to CRLF.
    ".gitattributes",
    # The reviewed public-release workflow is part of the product's
    # production entry, not repository-only CI metadata. Omitting it makes a
    # public mirror that cannot perform the attested release it documents.
    ".github/workflows/release.yml",
    "README.md",
    "LICENSE",
    "tests/flow_expert_core/__init__.py",
    "tests/flow_expert_core/_gateway_fixture.py",
    "tests/flow_expert_core/test_release_contract.py",
    "tests/test_portable_plugin_install.py",
)
# Product-owned model configuration / external-model modules and guides are
# intentionally not part of the public product surface (ADR-0009). Keep them
# out even if a path is still git-tracked during the migration.
EXCLUDED_PUBLIC_PATHS = frozenset({
    "flow_expert_core/runtime_config.py",
    "flow_expert_core/source_llm.py",
    "flow_expert_core/fallback_gateway.py",
    "tests/flow_expert_core/test_runtime_config.py",
    "tests/flow_expert_core/test_fallback_gateway.py",
    "tests/flow_expert_core/test_source_llm.py",
    "docs/flow-expert-development/RUNTIME_MODEL_CONFIG.md",
    # Internal contamination-audit blacklist and optional organization SOD
    # example are not part of the public product/runtime surface: their data
    # intentionally names business examples/platforms to audit against.
    "flow_expert_core/policies/open_platform_audit.json",
    "flow_expert_core/policies/organizations/finance_sod_example.json",
    "docs/flow-expert-development/PORTABILITY_BINDING_AUDIT_20261221.md",
})
PLACEHOLDER_LICENSE_TOKENS = ("copyright", "license", "mit license", "apache license")
TEXT_EXTENSIONS = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json", ".md", ".txt",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".cmd", ".bat", ".ps1", ".sh",
    ".svg", ".html", ".htm", ".xml", ".css", ".csv", ".rst",
})

# Official service hosts and the documented example host are safe to publish.
# Any other feishu.cn tenant host is a private origin and blocks the export.
ALLOWED_FEISHU_HOSTS = frozenset({"open.feishu.cn", "accounts.feishu.cn", "example.feishu.cn"})
_FEISHU_HOST_RE = re.compile(
    r"(?i)(?<![a-z0-9.-])((?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+feishu\.cn)(?![a-z0-9-])"
)
_ALNUM_TOKEN_RE = re.compile(r"[A-Za-z0-9]{20,}")
# Historical private document/table tokens are matched by SHA-256 so the guard
# itself stays publishable and never embeds the private identifiers it blocks.
# tests/flow_expert_core/test_runtime_private_origin_scan.py is the marker source
# of truth and its companion test asserts this registry stays in sync.
PRIVATE_MARKER_SHA256_BY_LEN = {
    27: frozenset({
        "a58f0e32024f3afb80e393704ed49d223d45db4aa2d3f7919b38226ffb98c4b8",
        "756ec0f5b7f6b7f90e712a083ecc3f41224c6ae388713c58e387774805686b49",
        "901ebde8be22b366f16c6a98a53e40ea4336fe178fa56f5b2faa4dce172793f6",
        "7c0d0acf92eb68b2f16c7ed09f61a2e5dd9454e8616bab972da62ce0122fd4e8",
        "234cc8ad0a85b2cf8ac7da903919c4055e748ee67810ac194b6cb25866de1fd6",
        "0f0f6982e2caf5724d8826f9de7b2002bedfb76867e4f67bdc18b6b2a7cb4cb4",
    }),
}
_USER_PATH_PLACEHOLDERS = frozenset({
    "user", "username", "you", "yourname", "your_name", "your-user-name", "name",
    "example", "test", "demo", "public", "你的用户名", "用户名",
})
_WIN_USER_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])[A-Z]:[\\/]+Users[\\/]+([^\\/\s\"'<>|:;()\[\]{}$%]+)"
)
_UNIX_USER_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:])/(?:Users|home)/([^/\s\"'<>|:;()\[\]{}$%]+)"
)


class PublicExportPrivacyError(RuntimeError):
    """Fail-closed privacy gate: no output is written when findings exist."""

    def __init__(self, findings: list[dict]):
        self.findings = findings
        super().__init__(f"public export privacy scan blocked {len(findings)} finding(s)")


def _personal_path_is_placeholder(user: str) -> bool:
    candidate = user.rstrip(".,;")
    if not candidate or candidate.casefold() in _USER_PATH_PLACEHOLDERS:
        return True
    if not re.fullmatch(r"[\w.\-]+", candidate, flags=re.UNICODE):
        return True
    return False


def scan_public_privacy(texts: dict[str, str]) -> list[dict]:
    """Return structured privacy findings for exported text files."""
    findings: list[dict] = []
    for path, text in texts.items():
        seen: set[tuple[str, str]] = set()

        def add(kind: str, detail: str) -> None:
            key = (kind, detail)
            if key not in seen:
                seen.add(key)
                findings.append({"path": path, "kind": kind, "detail": detail})

        for match in _FEISHU_HOST_RE.finditer(text):
            host = match.group(1).lower()
            if host not in ALLOWED_FEISHU_HOSTS:
                add("private_tenant_domain", host)

        for match in _ALNUM_TOKEN_RE.finditer(text):
            token = match.group(0)
            for length, hashes in PRIVATE_MARKER_SHA256_BY_LEN.items():
                if len(token) == length:
                    windows = (token,)
                elif length < len(token) <= 64:
                    windows = (token[i:i + length] for i in range(len(token) - length + 1))
                else:
                    continue
                for window in windows:
                    digest = hashlib.sha256(window.encode("ascii")).hexdigest()
                    if digest in hashes:
                        add("private_document_id", "sha256:" + digest[:12])

        for match in _WIN_USER_PATH_RE.finditer(text):
            if not _personal_path_is_placeholder(match.group(1)):
                add("personal_absolute_path", "windows_user_dir")
        for match in _UNIX_USER_PATH_RE.finditer(text):
            if not _personal_path_is_placeholder(match.group(1)):
                add("personal_absolute_path", "unix_user_dir")
    return findings


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tracked(patterns: tuple[str, ...]) -> list[str]:
    cp = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=str(ROOT),
                        capture_output=True)
    if cp.returncode != 0:
        raise RuntimeError("git ls-files failed")
    return sorted({x for x in cp.stdout.decode("utf-8").split("\0") if x})


def _is_real_license(text: str) -> bool:
    low = " ".join(text.lower().split())
    if len(low) < 200:
        return False
    if "mit license" in low and "permission is hereby granted" in low:
        return True
    if "apache license" in low and "version 2.0" in low and "definitions" in low:
        return True
    if "gnu affero general public license" in low or "gnu general public license" in low:
        return True
    if "mozilla public license" in low and "version 2.0" in low:
        return True
    return "copyright" in low and "all rights reserved" in low


def export(out_dir: Path) -> dict:
    out_dir = out_dir.resolve()
    if out_dir == ROOT or ROOT in out_dir.parents and out_dir == ROOT:
        raise ValueError("refusing to export over repository root")
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError("output directory must not exist or must be empty")
    names = [n for n in _tracked(SOURCE_DIRS) if n not in EXCLUDED_PUBLIC_PATHS]
    tracked_files = {n for n in _tracked(SOURCE_FILES) if n not in EXCLUDED_PUBLIC_PATHS}
    files = sorted(set(names) | tracked_files)
    copied, missing, warnings = [], [], []
    secret = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\-]{20,}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")
    source_data: dict[str, bytes] = {}
    texts: dict[str, str] = {}
    for rel in files:
        src = ROOT / rel
        if not src.is_file():
            missing.append(rel)
            continue
        data = src.read_bytes()
        source_data[rel] = data
        if src.suffix.lower() in TEXT_EXTENSIONS:
            texts[rel] = data.decode("utf-8", errors="ignore")
    # Fail closed before creating or writing anything in the output directory.
    findings = scan_public_privacy(texts)
    if findings:
        raise PublicExportPrivacyError(findings)
    out_dir.mkdir(parents=True, exist_ok=True)
    for rel, data in source_data.items():
        src = ROOT / rel
        dst = out_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append({"path": rel, "bytes": len(data), "sha256": _sha(data)})
        if rel in texts and secret.search(texts[rel]):
            warnings.append({"path": rel, "kind": "credential_like_pattern_requires_review"})
    # Runtime inputs that are explicitly optional: LICENSE
    license_path = out_dir / "LICENSE"
    blockers = []
    if not license_path.is_file():
        blockers.append("LICENSE missing at repository root")
    elif not _is_real_license(license_path.read_text(encoding="utf-8", errors="ignore")):
        blockers.append("root LICENSE does not look like a recognized license text")
    if missing:
        blockers.append("required source files missing: " + ", ".join(missing[:5]))
    (out_dir / ".gitignore").write_text(
        "__pycache__/\n*.pyc\ndist/\n.flow-expert/\nstate/\n*.tmp\n.DS_Store\n", encoding="utf-8")
    return {
        "schema": "flow-expert.public-repo-export/1.0",
        "source_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(ROOT), text=True).strip(),
        "output": str(out_dir),
        "files": len(copied),
        "bytes": sum(x["bytes"] for x in copied),
        "tree_sha256": _sha("\n".join(f"{x['path']}:{x['sha256']}" for x in copied).encode()),
        "manifest": copied,
        "missing_optional_or_required": missing,
        "privacy_scan": {"checked_files": len(texts), "findings": findings},
        "warnings": warnings,
        "publication_blockers": blockers,
        "publishable": not blockers and not warnings,
        "pushed": False,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Export clean source-only public repo candidate (never pushes)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--receipt")
    a = ap.parse_args(argv)
    try:
        receipt = export(Path(a.out))
    except PublicExportPrivacyError as exc:
        print(json.dumps({
            "ok": False,
            "error": str(exc),
            "error_code": "PUBLIC_EXPORT_PRIVACY_BLOCKED",
            "findings": exc.findings,
        }, ensure_ascii=False))
        return 2
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 2
    if a.receipt:
        rp = Path(a.receipt)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {k: receipt[k] for k in ("schema", "source_head", "files", "bytes", "tree_sha256",
                                        "publication_blockers", "publishable", "pushed")}
    summary["warnings"] = len(receipt["warnings"])
    print(json.dumps({"ok": not receipt["publication_blockers"], **summary}, ensure_ascii=False))
    return 0 if not receipt["publication_blockers"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
