# -*- coding: utf-8 -*-
"""Render installers pinned to one already-built archive digest.

This is a pure asset renderer, not an authorization service.  It never signs,
uploads, creates tags, or claims publication approval.  The GitHub workflow
attests the archive and puts publication behind the protected `public-release`
environment after a human approves the exact reviewed digest.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def render(archive: Path, out: Path, *, version: str, repo: str, tag: str, digest: str) -> dict:
    archive, out = archive.resolve(), out.resolve()
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", version):
        raise ValueError("invalid release version for asset rendering")
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", tag):
        raise ValueError("invalid release tag for asset rendering")
    if not re.fullmatch(r"[0-9A-Za-z_.-]+/[0-9A-Za-z_.-]+", repo):
        raise ValueError("invalid repository for asset rendering")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("reviewed artifact digest must be 64 lowercase hex characters")
    if sha256(archive) != digest:
        raise ValueError("archive bytes differ from the reviewed artifact digest")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("output must be absent or empty")
    with zipfile.ZipFile(archive) as package:
        names = package.namelist()
        release_path = next((name for name in names if name.endswith("release.json")), None)
        if release_path is None:
            raise ValueError("archive release.json missing")
        release_bytes = package.read(release_path)
        release = json.loads(release_bytes.decode("utf-8"))
        prefix = release_path.rsplit("release.json", 1)[0]
        asset_paths = {name[len(prefix):] for name in names if not name.endswith("/") and name != release_path}
        if asset_paths != {entry["path"] for entry in release["files"]} or release.get("version") != version:
            raise ValueError("archive entries or version differ from its release manifest")
        if not release.get("publishable") or release.get("publication_blockers"):
            raise ValueError("archive is not publishable: " + repr(release.get("publication_blockers")))
        bootstrap = package.read(prefix + "deploy/bootstrap.sh").decode("utf-8")
        windows = package.read(prefix + "deploy/install.ps1").decode("utf-8-sig")
    # R3 bind input: the installer verifies this external R1 manifest before
    # staging.  It cannot be embedded in the ZIP (it contains the ZIP digest).
    # Stage the exact builder bytes as a public release asset and pin its
    # digest into both installers; otherwise a published canonical ZIP passes
    # SHA-256 download verification but is rejected by onboard as unbound.
    manifest_path = archive.with_name(f"{release['build_id']}.artifact.json")
    if not manifest_path.is_file():
        raise ValueError("artifact manifest missing beside built archive")
    manifest_bytes = manifest_path.read_bytes()
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("artifact manifest unreadable") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != "flow-expert.artifact-manifest/1.0":
        raise ValueError("artifact manifest schema mismatch")
    for key in ("build_id", "release_id", "version", "git_commit", "source_tree_hash",
                "runtime_tree_hash", "build_recipe_sha256"):
        if manifest.get(key) != release.get(key) or manifest.get(key) in (None, ""):
            raise ValueError(f"artifact manifest identity mismatch: {key}")
    if (manifest.get("archive_name") != archive.name
            or manifest.get("archive_bytes") != archive.stat().st_size
            or manifest.get("archive_sha256") != digest
            or manifest.get("embedded_release_json_sha256") != hashlib.sha256(release_bytes).hexdigest()
            or manifest.get("source_clean") is not True):
        raise ValueError("artifact manifest archive binding mismatch")
    manifest_name = manifest_path.name
    manifest_digest = hashlib.sha256(manifest_bytes).hexdigest()
    asset_name = f"flow-expert-{version}.zip"
    base_url = f"https://github.com/{repo}/releases/download/{tag}"
    bootstrap = bootstrap.replace("VERSION=${FLOW_EXPERT_VERSION:-0.2.1}", f"VERSION=${{FLOW_EXPERT_VERSION:-{version}}}", 1)
    bootstrap = bootstrap.replace("SHA256=${FLOW_EXPERT_SHA256:-}", f"SHA256=${{FLOW_EXPERT_SHA256:-{digest}}}", 1)
    bootstrap = bootstrap.replace("ARTIFACT_MANIFEST_NAME=${FLOW_EXPERT_ARTIFACT_MANIFEST_NAME:-}",
                                  f"ARTIFACT_MANIFEST_NAME=${{FLOW_EXPERT_ARTIFACT_MANIFEST_NAME:-{manifest_name}}}", 1)
    bootstrap = bootstrap.replace("ARTIFACT_MANIFEST_SHA256=${FLOW_EXPERT_ARTIFACT_MANIFEST_SHA256:-}",
                                  f"ARTIFACT_MANIFEST_SHA256=${{FLOW_EXPERT_ARTIFACT_MANIFEST_SHA256:-{manifest_digest}}}", 1)
    old_url = 'URL=${FLOW_EXPERT_PACKAGE_URL:-"https://github.com/Eagle-Yin/flow-expert/releases/download/v${VERSION}/${ASSET}"}'
    bootstrap = bootstrap.replace(old_url, f'URL=${{FLOW_EXPERT_PACKAGE_URL:-"{base_url}/{asset_name}"}}', 1)
    if digest not in bootstrap or base_url not in bootstrap or manifest_name not in bootstrap or manifest_digest not in bootstrap:
        raise ValueError("bootstrap digest/URL pinning failed")
    windows = windows.replace('[string]$Repo = "Eagle-Yin/flow-expert"', f'[string]$Repo = "{repo}"', 1)
    windows = windows.replace('$PinnedVersion = ""', f'$PinnedVersion = "{version}"', 1)
    windows = windows.replace('$PinnedTag = ""', f'$PinnedTag = "{tag}"', 1)
    windows = windows.replace('$PinnedSha256 = ""', f'$PinnedSha256 = "{digest}"', 1)
    windows = windows.replace('$PinnedArtifactManifestName = ""', f'$PinnedArtifactManifestName = "{manifest_name}"', 1)
    windows = windows.replace('$PinnedArtifactManifestSha256 = ""', f'$PinnedArtifactManifestSha256 = "{manifest_digest}"', 1)
    pins = (f'[string]$Repo = "{repo}"', f'$PinnedVersion = "{version}"',
            f'$PinnedTag = "{tag}"', f'$PinnedSha256 = "{digest}"',
            f'$PinnedArtifactManifestName = "{manifest_name}"', f'$PinnedArtifactManifestSha256 = "{manifest_digest}"')
    if any(pin not in windows for pin in pins):
        raise ValueError("Windows installer repository/version/tag/digest pinning failed")
    out.mkdir(parents=True, exist_ok=True)
    (out / "bootstrap.sh").write_text(bootstrap, encoding="utf-8", newline="\n")
    (out / "install.ps1").write_bytes(b"\xef\xbb\xbf" + windows.replace("\r\n", "\n").encode("utf-8"))
    (out / manifest_name).write_bytes(manifest_bytes)
    (out / "SHA256SUMS.txt").write_text(f"{digest}  {asset_name}\n", encoding="utf-8")
    (out / "release-notes.md").write_text("\n".join([
        f"# 流程专家 Flow Expert {tag}", "",
        f"- `{asset_name}` SHA-256: `{digest}`",
        f"- Source release: `{release.get('release_id')}` / git `{release.get('git_commit')}`.",
        "- Assets were built once from the approved commit; verify with `gh attestation verify`.",
    ]) + "\n", encoding="utf-8")
    return {"schema": "flow-expert.github-native-release-assets/1.0", "asset": asset_name,
            "sha256": digest, "size": archive.stat().st_size, "repo": repo, "tag": tag,
            "version": version, "windows_installer_pinned": True,
            "artifact_manifest": manifest_name, "artifact_manifest_sha256": manifest_digest,
            "build_id": manifest["build_id"], "artifact_sha256": digest,
            "publication_authorized": False, "native_attestation_required": True,
            "github_environment": "public-release"}


def stage_archive(archive: Path, out: Path, receipt: dict, expected_digest: str) -> str:
    """Stage the exact built bytes under the receipt's canonical published name.

    The build archive is named by build_id; installers and checksums advertise
    the stable release asset name.  Attestation, artifact upload and publication
    must all consume the file returned here, never the build_id-named original.
    """
    archive, out = archive.resolve(), out.resolve()
    digest = str(expected_digest).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("expected staged archive digest must be 64 hex characters")
    version = receipt.get("version")
    asset = receipt.get("asset")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", version):
        raise ValueError("rendering receipt has invalid version")
    canonical = f"flow-expert-{version}.zip"
    if asset != canonical:
        raise ValueError("staged archive name differs from rendering receipt")
    if receipt.get("sha256") != digest or sha256(archive) != digest:
        raise ValueError("staged archive bytes differ from the rendering receipt digest")
    if not out.is_dir():
        raise ValueError("rendering output directory is missing")
    sums_path = out / "SHA256SUMS.txt"
    if not sums_path.is_file() or sums_path.read_text(encoding="utf-8") != f"{digest}  {canonical}\n":
        raise ValueError("staged archive name/digest differs from SHA256SUMS.txt")
    manifest_name = receipt.get("artifact_manifest")
    manifest_digest = receipt.get("artifact_manifest_sha256")
    if (not isinstance(manifest_name, str)
            or not re.fullmatch(r"flow-expert-[0-9A-Za-z._-]+\.artifact\.json", manifest_name)
            or not isinstance(manifest_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", manifest_digest)):
        raise ValueError("rendering receipt has invalid artifact manifest identity")
    manifest_path = out / manifest_name
    if not manifest_path.is_file() or sha256(manifest_path) != manifest_digest:
        raise ValueError("staged artifact manifest missing or digest mismatch")
    staged = out / canonical
    staged.write_bytes(archive.read_bytes())
    if sha256(staged) != digest:
        raise ValueError("staged archive verification failed")
    return canonical


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args(argv)
    try:
        receipt = render(args.archive, args.out, version=args.version, repo=args.repo, tag=args.tag, digest=args.sha256.lower())
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    (args.out / "release-assets-receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, **receipt}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
