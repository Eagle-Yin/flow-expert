#!/usr/bin/env python3
"""R2/R3/R4: bind executable evidence and installation bytes to one immutable artifact.

The artifact manifest is always re-derived from the ZIP bytes.  Evidence is
written only after a trusted command ran, and every verifier re-hashes the raw
output and the actual extracted/installed tree.  No declared release flag is
trusted on its own.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_SCHEMA = "flow-expert.release-evidence/1.0"
INSTALL_RECEIPT_SCHEMA = "flow-expert.install-receipt/1.0"
PROBE_MARKER = "ARTIFACT_PROBE_RESULT "


class ReleaseEvidenceError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def load_verified_artifact(manifest_path: Path, archive_path: Path | None = None) -> tuple[dict[str, Any], Path]:
    """Return an artifact manifest only after R1 byte-level re-verification."""
    from tools.release.build_release import verify_artifact_manifest

    manifest_path = manifest_path.resolve()
    issues = verify_artifact_manifest(manifest_path, archive_path)
    if issues:
        raise ReleaseEvidenceError("artifact verification failed: " + "; ".join(issues[:12]))
    try:
        data = _read_json(manifest_path)
    except Exception as exc:
        raise ReleaseEvidenceError(f"artifact manifest unreadable: {type(exc).__name__}") from exc
    archive = (archive_path.resolve() if archive_path else manifest_path.parent / data["archive_name"])
    return data, archive


def runtime_digest(root: Path, files: list[dict[str, Any]], *, allow_extra: bool = False) -> tuple[str, list[str]]:
    """Recompute the runtime digest from file bytes; optionally allow host-added files."""
    root = Path(root).resolve()
    issues: list[str] = []
    expected = {e["path"]: e for e in files}
    actual: set[str] = set()
    digest = hashlib.sha256()
    for path in root.rglob("*"):
        if not path.is_file() or path.name == "release.json":
            continue
        rel = path.relative_to(root).as_posix()
        if "__pycache__" in path.relative_to(root).parts or path.suffix.lower() in (".pyc", ".pyo"):
            continue
        actual.add(rel)
        if rel not in expected:
            if not allow_extra:
                issues.append("unexpected:" + rel)
            continue
        raw = path.read_bytes()
        e = expected[rel]
        if len(raw) != e.get("bytes"):
            issues.append("bytes_mismatch:" + rel)
        if _sha256_bytes(raw) != e.get("sha256"):
            issues.append("sha256_mismatch:" + rel)
    for rel in sorted(set(expected) - actual):
        issues.append("missing:" + rel)
    for rel in sorted(expected):
        p = root / rel
        if not p.is_file():
            continue
        digest.update((rel + "\0" + _sha256_file(p) + "\n").encode("utf-8"))
    return digest.hexdigest(), issues


def extract_artifact(manifest_path: Path, destination: Path) -> dict[str, Any]:
    """R3: unpack into a brand-new directory and verify every byte against R1."""
    from deploy.release_contract import extract_package

    data, archive = load_verified_artifact(manifest_path)
    destination = Path(destination).resolve()
    if destination.exists():
        raise ReleaseEvidenceError("extraction destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    extract_package(archive, destination)
    embedded = destination / "release.json"
    if not embedded.is_file() or _sha256_file(embedded) != data.get("embedded_release_json_sha256"):
        raise ReleaseEvidenceError("extracted release.json does not match artifact manifest")
    meta = _read_json(embedded)
    digest, issues = runtime_digest(destination, meta.get("files") or [])
    if digest != data.get("runtime_tree_hash") or issues:
        raise ReleaseEvidenceError("extracted runtime mismatch: " + "; ".join(issues[:10]))
    return {
        "runtime_root": str(destination),
        "build_id": data["build_id"],
        "git_commit": data["git_commit"],
        "archive_sha256": data["archive_sha256"],
        "runtime_digest": data["runtime_tree_hash"],
        "release_json_sha256": data["embedded_release_json_sha256"],
    }


def _artifact_binding(manifest_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    data, archive = load_verified_artifact(manifest_path)
    manifest_sha = _sha256_file(manifest_path.resolve())
    binding = {
        "artifact_manifest_sha256": manifest_sha,
        "build_id": data["build_id"],
        "release_id": data["release_id"],
        "git_commit": data["git_commit"],
        "archive_sha256": data["archive_sha256"],
        "archive_bytes": data["archive_bytes"],
        "runtime_digest": data["runtime_tree_hash"],
        "source_tree_hash": data["source_tree_hash"],
        "build_recipe_sha256": data["build_recipe_sha256"],
    }
    return data, binding


def _evidence_id(kind: str, binding: Mapping[str, Any], evidence: Mapping[str, Any]) -> str:
    selected = {k: evidence.get(k) for k in (
        "kind", "raw_output_sha256", "raw_report_sha256", "records_sha256", "returncode", "passed",
        "probe_result_sha256", "diagram_png_sha256", "diagram_width", "diagram_height",
    )}
    text = json.dumps({"kind": kind, "binding": binding, "evidence": selected}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "ev-" + _sha256_bytes(text.encode("utf-8"))[:20]


def run_artifact_probe(manifest_path: Path, out_root: Path, *, model_path: Path | None = None) -> tuple[dict[str, Any], Path]:
    """R2/R3: execute the renderer from the extracted product in an isolated Python process."""
    out_root = Path(out_root).resolve()
    if out_root.exists():
        raise ReleaseEvidenceError("evidence directory already exists")
    if ROOT.resolve() in out_root.parents or out_root == ROOT.resolve():
        raise ReleaseEvidenceError("artifact acceptance output must live outside the development tree")
    data, binding = _artifact_binding(manifest_path)
    out_root.mkdir(parents=True)
    unpacked = out_root / "unpacked"
    extracted = extract_artifact(manifest_path, unpacked)
    probe = Path(__file__).with_name("artifact_probe.py").resolve()
    if not probe.is_file():
        raise ReleaseEvidenceError("artifact probe script missing")
    diagram_out = out_root / "diagram"
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(probe), "--runtime-root", str(unpacked), "--output-dir", str(diagram_out)]
    if model_path is not None:
        mp = Path(model_path).resolve()
        if not mp.is_file():
            raise ReleaseEvidenceError("representative FlowModel missing")
        command += ["--model", str(mp)]
    started = _now()
    cp = subprocess.run(command, cwd=str(out_root), capture_output=True, text=True, encoding="utf-8", errors="replace", env={"PYTHONUTF8": "1", "PATH": os.environ.get("PATH", "")})
    finished = _now()
    stdout_path = out_root / "probe.stdout.txt"
    stderr_path = out_root / "probe.stderr.txt"
    stdout_path.write_bytes(cp.stdout.encode("utf-8"))
    stderr_path.write_bytes(cp.stderr.encode("utf-8"))
    payload: dict[str, Any] | None = None
    for line in reversed(cp.stdout.splitlines()):
        if line.startswith(PROBE_MARKER):
            try:
                payload = json.loads(line[len(PROBE_MARKER):])
            except Exception:
                payload = None
            break
    probe_result_path = out_root / "probe-result.json"
    if payload is not None:
        probe_result_path.write_bytes((json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    after_digest, after_issues = runtime_digest(unpacked, _read_json(unpacked / "release.json")["files"])
    passed = bool(cp.returncode == 0 and payload and payload.get("ok") is True and not after_issues and after_digest == extracted["runtime_digest"])
    evidence: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        "kind": "artifact_probe",
        "recorded_at": _now(),
        **binding,
        "execution_root": str(unpacked),
        "execution_root_outside_repo": ROOT.resolve() not in unpacked.parents and unpacked != ROOT.resolve(),
        "command": command,
        "probe_script_sha256": _sha256_file(probe),
        "started_at": started,
        "finished_at": finished,
        "returncode": cp.returncode,
        "passed": passed,
        "raw_output_path": str(stdout_path),
        "raw_output_sha256": _sha256_file(stdout_path),
        "raw_error_path": str(stderr_path),
        "raw_error_sha256": _sha256_file(stderr_path),
        "probe_result_path": str(probe_result_path) if payload is not None else "",
        "probe_result_sha256": _sha256_file(probe_result_path) if payload is not None else "",
        "observed_runtime_digest": after_digest,
        "runtime_after_issues": after_issues,
        "diagram_png_path": str((payload or {}).get("diagram", {}).get("png_path", "")),
        "diagram_png_sha256": str((payload or {}).get("diagram", {}).get("sha256", "")),
        "diagram_width": int((payload or {}).get("diagram", {}).get("width", 0) or 0),
        "diagram_height": int((payload or {}).get("diagram", {}).get("height", 0) or 0),
        "imports": (payload or {}).get("imports", []),
    }
    evidence["evidence_id"] = _evidence_id("artifact_probe", binding, evidence)
    evidence_path = out_root / "artifact-probe-evidence.json"
    _write_json(evidence_path, evidence)
    return evidence, evidence_path


def bind_source_summary(manifest_path: Path, summary_path: Path, evidence_path: Path) -> dict[str, Any]:
    """R2: bind an existing trusted-runner summary to the exact artifact bytes."""
    data, binding = _artifact_binding(manifest_path)
    summary_path = Path(summary_path).resolve()
    summary = _read_json(summary_path)
    checks = {
        "summary_is_object": isinstance(summary, dict),
    }
    if not checks["summary_is_object"]:
        raise ReleaseEvidenceError("source regression summary must be an object")
    required_true = ("valid", "passed_all")
    issues: list[str] = []
    if summary.get("schema") != "flow-expert.run-summary/3.0" or summary.get("runner_version") != "3.0.0":
        issues.append("summary_runner_schema_mismatch")
    if summary.get("backend") != "flow-expert-unittest" or summary.get("project") != "flow-expert":
        issues.append("summary_backend_mismatch")
    if summary.get("status") != "passed":
        issues.append("summary_status_not_passed")
    for key in required_true:
        if summary.get(key) is not True:
            issues.append(f"summary_{key}_not_true")
    for key in ("failed", "errors", "skipped", "expected_failures"):
        if summary.get(key) != 0:
            issues.append(f"summary_{key}_nonzero")
    if summary.get("git_dirty") is not False:
        issues.append("summary_worktree_not_clean")
    if summary.get("git_head") != data["git_commit"]:
        issues.append("summary_commit_mismatch")
    if summary.get("release_id") != data["build_id"]:
        issues.append("summary_release_id_not_build_id")
    if summary.get("artifact_sha256") != data["archive_sha256"]:
        issues.append("summary_archive_sha256_mismatch")
    artifacts = summary.get("artifacts_under_test")
    bound_artifacts = [
        a for a in (artifacts if isinstance(artifacts, list) else [])
        if isinstance(a, dict) and a.get("sha256") == data["archive_sha256"] and a.get("bytes") == data["archive_bytes"]
    ]
    if len(bound_artifacts) != 1:
        issues.append("summary_artifacts_under_test_not_bound_to_archive")
    elif Path(str(bound_artifacts[0].get("path") or "")).resolve() != (Path(manifest_path).resolve().parent / data["archive_name"]).resolve():
        issues.append("summary_artifact_path_mismatch")
    tests_run, passed = summary.get("tests_run"), summary.get("passed")
    if not isinstance(tests_run, int) or tests_run <= 0 or passed != tests_run:
        issues.append("summary_test_counts_not_complete")
    records_file = summary.get("records_file")
    records_sha = summary.get("records_sha256")
    if not isinstance(records_file, str) or not Path(records_file).is_file():
        issues.append("summary_records_file_missing")
    elif _sha256_file(Path(records_file)) != records_sha:
        issues.append("summary_records_sha256_mismatch")
    if issues:
        raise ReleaseEvidenceError("source evidence does not bind artifact: " + "; ".join(issues))
    evidence_path = Path(evidence_path).resolve()
    evidence: dict[str, Any] = {
        "schema": EVIDENCE_SCHEMA,
        "kind": "source_regression",
        "recorded_at": _now(),
        **binding,
        "source_summary_path": str(summary_path),
        "source_summary_sha256": _sha256_file(summary_path),
        "records_path": records_file,
        "records_sha256": records_sha,
        "profile": summary.get("profile"),
        "scope": summary.get("scope"),
        "gate_verdict": summary.get("gate_verdict"),
        "tests_run": tests_run,
        "passed": True,
        "returncode": 0,
        "raw_report_sha256": _sha256_file(summary_path),
    }
    evidence["evidence_id"] = _evidence_id("source_regression", binding, evidence)
    _write_json(evidence_path, evidence)
    return evidence


def verify_evidence(path: Path, manifest_path: Path) -> list[str]:
    """Recompute every bound identity and raw output digest from an evidence file."""
    from tools.release.build_release import verify_artifact_manifest

    issues: list[str] = []
    path = Path(path).resolve()
    try:
        e = _read_json(path)
        if not isinstance(e, dict) or e.get("schema") != EVIDENCE_SCHEMA:
            return ["evidence_schema_mismatch"]
    except Exception as exc:
        return [f"evidence_unreadable:{type(exc).__name__}"]
    try:
        data, binding = _artifact_binding(manifest_path)
    except ReleaseEvidenceError as exc:
        return [f"artifact_invalid:{exc}"]
    for key, expected in binding.items():
        if e.get(key) != expected:
            issues.append(f"evidence_{key}_mismatch")
    if e.get("passed") is not True or e.get("returncode") != 0:
        issues.append("evidence_not_passed")
    kind = e.get("kind")
    if kind == "artifact_probe":
        probes = [
            ("raw_output_path", "raw_output_sha256"), ("raw_error_path", "raw_error_sha256"),
            ("probe_result_path", "probe_result_sha256"),
        ]
        for pk, hk in probes:
            p = Path(str(e.get(pk) or ""))
            if not p.is_file() or _sha256_file(p) != e.get(hk):
                issues.append(f"evidence_{hk}_mismatch")
        if e.get("observed_runtime_digest") != binding["runtime_digest"]:
            issues.append("evidence_runtime_digest_mismatch")
        if e.get("runtime_after_issues"):
            issues.append("evidence_runtime_after_issues")
        if e.get("execution_root_outside_repo") is not True:
            issues.append("evidence_not_outside_repo")
        if not isinstance(e.get("imports"), list) or not e["imports"]:
            issues.append("evidence_import_provenance_missing")
        probe_path = Path(str(e.get("probe_result_path") or ""))
        if probe_path.is_file():
            try:
                pr = _read_json(probe_path)
                if pr.get("ok") is not True or not pr.get("imports"):
                    issues.append("probe_result_not_ok")
                for imp in pr.get("imports", []):
                    root = Path(str(e.get("execution_root", ""))).resolve()
                    file = Path(str(imp.get("file", ""))).resolve()
                    if not imp.get("under_runtime_root") or root not in file.parents:
                        issues.append("probe_import_outside_runtime_root:" + str(imp.get("module")))
                dg = pr.get("diagram") or {}
                if dg.get("png_path") and Path(str(dg["png_path"])).is_file():
                    png = Path(str(dg["png_path"]))
                    if _sha256_file(png) != e.get("diagram_png_sha256") or _sha256_file(png) != dg.get("sha256"):
                        issues.append("evidence_diagram_png_sha256_mismatch")
            except Exception as exc:
                issues.append(f"probe_result_invalid:{type(exc).__name__}")
    elif kind == "source_regression":
        sp = Path(str(e.get("source_summary_path") or ""))
        if not sp.is_file() or _sha256_file(sp) != e.get("source_summary_sha256"):
            issues.append("evidence_source_summary_sha256_mismatch")
        else:
            s = _read_json(sp)
            if s.get("valid") is not True or s.get("passed_all") is not True or s.get("failed") != 0 or s.get("errors") != 0 or s.get("skipped") != 0 or s.get("expected_failures") != 0:
                issues.append("evidence_source_summary_not_all_green")
            if s.get("git_dirty") is not False or s.get("git_head") != binding["git_commit"]:
                issues.append("evidence_source_commit_or_dirty_mismatch")
            if s.get("release_id") != binding["build_id"] or s.get("artifact_sha256") != binding["archive_sha256"]:
                issues.append("evidence_source_identity_mismatch")
            if s.get("schema") != "flow-expert.run-summary/3.0" or s.get("runner_version") != "3.0.0" or s.get("backend") != "flow-expert-unittest" or s.get("status") != "passed":
                issues.append("evidence_source_runner_mismatch")
            arts = s.get("artifacts_under_test")
            # Recompute from artifacts_under_test without trusting the summary's
            # claims: the exact ZIP path must exist and hash to the bound bytes.
            matched_art = False
            if isinstance(arts, list):
                for a in arts:
                    if not isinstance(a, dict) or a.get("sha256") != binding["archive_sha256"] or a.get("bytes") != binding["archive_bytes"]:
                        continue
                    apath = Path(str(a.get("path") or ""))
                    if apath.is_file() and _sha256_file(apath) == binding["archive_sha256"]:
                        matched_art = True
            if not matched_art:
                issues.append("evidence_source_artifacts_under_test_mismatch")
            if s.get("records_sha256") != e.get("records_sha256"):
                issues.append("evidence_source_records_sha256_mismatch")
        rp = Path(str(e.get("records_path") or ""))
        if not rp.is_file() or _sha256_file(rp) != e.get("records_sha256"):
            issues.append("evidence_source_records_bytes_mismatch")
    else:
        issues.append("evidence_unknown_kind")
    return sorted(set(issues))


def verify_installation(receipt_path: Path, manifest_path: Path) -> list[str]:
    """R4: compare a real install receipt and installed bytes with the same artifact."""
    issues: list[str] = []
    try:
        data, _binding = _artifact_binding(manifest_path)
        receipt = _read_json(Path(receipt_path).resolve())
    except Exception as exc:
        return [f"install_receipt_or_artifact_unreadable:{type(exc).__name__}"]
    if not isinstance(receipt, dict) or receipt.get("schema") != INSTALL_RECEIPT_SCHEMA:
        return ["install_receipt_schema_mismatch"]
    prefix = Path(str(receipt.get("prefix") or "")).resolve()
    if ROOT.resolve() == prefix or ROOT.resolve() in prefix.parents:
        issues.append("installed_prefix_inside_development_tree")
    expected_fields = {
        "build_id": data["build_id"], "release_id": data["release_id"],
        "git_commit": data["git_commit"], "archive_sha256": data["archive_sha256"],
        "runtime_digest": data["runtime_tree_hash"],
    }
    for key, expected in expected_fields.items():
        if receipt.get(key) != expected:
            issues.append(f"receipt_{key}_mismatch")
    if receipt.get("files_verified") != data["runtime_files_count"]:
        issues.append("receipt_files_verified_mismatch")
    if not prefix.is_dir():
        return issues + ["installed_prefix_missing"]
    rj = prefix / "release.json"
    if not rj.is_file() or _sha256_file(rj) != data["embedded_release_json_sha256"]:
        issues.append("installed_release_json_mismatch")
    meta = _read_json(rj) if rj.is_file() else {}
    digest, mismatches = runtime_digest(prefix, meta.get("files") or [], allow_extra=True)
    if mismatches:
        issues.extend("installed_" + x for x in mismatches[:20])
    if digest != data["runtime_tree_hash"]:
        issues.append("installed_runtime_digest_mismatch")
    return sorted(set(issues))


def _backup_tree_issues(prefix: Path, receipt: Mapping[str, Any]) -> list[str]:
    """Verify a previous install can safely be restored after drift."""
    issues: list[str] = []
    if receipt.get("schema") != INSTALL_RECEIPT_SCHEMA:
        return ["backup_receipt_schema_mismatch"]
    if not receipt.get("runtime_digest") or not receipt.get("archive_sha256") or not receipt.get("build_id"):
        return ["backup_receipt_not_cryptographically_bound"]
    rj = prefix / "release.json"
    if not rj.is_file():
        return ["backup_release_json_missing"]
    try:
        meta = _read_json(rj)
    except Exception as exc:
        return [f"backup_release_json_invalid:{type(exc).__name__}"]
    if meta.get("runtime_tree_hash") != receipt.get("runtime_digest"):
        issues.append("backup_release_runtime_digest_mismatch")
    digest, mismatches = runtime_digest(prefix, meta.get("files") or [], allow_extra=True)
    issues.extend("backup_" + x for x in mismatches[:20])
    if digest != receipt.get("runtime_digest"):
        issues.append("backup_recomputed_runtime_digest_mismatch")
    return sorted(set(issues))


def recover_installation(receipt_path: Path, manifest_path: Path, *, quarantine: Path | None = None) -> dict[str, Any]:
    """R4: stop a drifted install and restore the prior verified tree, or remove it.

    No files are changed when the receipt does not bind the requested artifact
    or when the backup itself fails independent byte verification.
    """
    data, _binding = _artifact_binding(manifest_path)
    receipt = _read_json(Path(receipt_path).resolve())
    if not isinstance(receipt, dict) or receipt.get("schema") != INSTALL_RECEIPT_SCHEMA:
        return {"ok": False, "action": "refused", "issues": ["install_receipt_schema_mismatch"]}
    expected = {
        "build_id": data["build_id"], "release_id": data["release_id"], "git_commit": data["git_commit"],
        "archive_sha256": data["archive_sha256"], "runtime_digest": data["runtime_tree_hash"],
    }
    if any(receipt.get(k) != v for k, v in expected.items()):
        return {"ok": False, "action": "refused", "issues": ["install_receipt_identity_mismatch"]}
    issues = verify_installation(Path(receipt_path), manifest_path)
    if not issues:
        return {"ok": True, "action": "none", "issues": [], "prefix": receipt["prefix"]}
    prefix = Path(str(receipt.get("prefix") or "")).resolve()
    root = ROOT.resolve()
    if prefix == root or root in prefix.parents or prefix.parent == prefix:
        return {"ok": False, "action": "refused", "issues": ["installed_prefix_not_safe_for_rollback"]}
    backup = prefix.parent / (prefix.name + ".previous")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    quarantine = (Path(quarantine).resolve() if quarantine else prefix.parent / (prefix.name + ".drifted-" + stamp))
    if quarantine.exists() or prefix.parent in (quarantine, prefix) or quarantine in prefix.parents and quarantine == prefix:
        return {"ok": False, "action": "refused", "issues": ["rollback_quarantine_path_invalid"]}
    issues = list(issues)
    restored = False
    if backup.is_dir():
        try:
            backup_receipt = _read_json(backup / "install_receipt.json")
        except Exception:
            backup_receipt = {}
        backup_issues = _backup_tree_issues(backup, backup_receipt)
        if backup_issues:
            return {"ok": False, "action": "refused", "issues": issues + backup_issues, "prefix": str(prefix), "backup": str(backup)}
        if backup_receipt.get("prefix") != str(prefix):
            return {"ok": False, "action": "refused", "issues": issues + ["backup_receipt_prefix_mismatch"], "prefix": str(prefix), "backup": str(backup)}
        moved_current = False
        try:
            if prefix.exists():
                os.replace(prefix, quarantine)
                moved_current = True
            os.replace(backup, prefix)
            restored = True
            restored_issues = _backup_tree_issues(prefix, backup_receipt)
            if restored_issues:
                raise ReleaseEvidenceError("restored tree failed verification: " + "; ".join(restored_issues))
        except Exception as exc:
            if restored and prefix.exists():
                try:
                    os.replace(prefix, backup)
                except OSError:
                    pass
            if moved_current and quarantine.exists() and not prefix.exists():
                try:
                    os.replace(quarantine, prefix)
                except OSError:
                    pass
            return {"ok": False, "action": "rollback_failed", "issues": issues + [f"rollback_error:{type(exc).__name__}"], "prefix": str(prefix)}
        return {"ok": True, "action": "restored_previous_verified_install", "issues": issues, "prefix": str(prefix), "quarantine": str(quarantine), "restored_build_id": backup_receipt.get("build_id"), "restored_runtime_digest": backup_receipt.get("runtime_digest")}
    # First installation: no earlier tree exists; move the damaged tree out of
    # the executable prefix and leave the prefix absent (deterministic rollback).
    if not prefix.exists():
        return {"ok": True, "action": "already_absent", "issues": issues, "prefix": str(prefix)}
    try:
        os.replace(prefix, quarantine)
    except OSError as exc:
        return {"ok": False, "action": "rollback_failed", "issues": issues + [f"rollback_error:{type(exc).__name__}"], "prefix": str(prefix)}
    return {"ok": True, "action": "removed_first_install_to_quarantine", "issues": issues, "prefix": str(prefix), "quarantine": str(quarantine), "prefix_absent": not prefix.exists()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_probe = sub.add_parser("probe")
    p_probe.add_argument("--manifest", required=True)
    p_probe.add_argument("--out-root", required=True)
    p_probe.add_argument("--model")
    p_bind = sub.add_parser("bind-source")
    p_bind.add_argument("--manifest", required=True)
    p_bind.add_argument("--summary", required=True)
    p_bind.add_argument("--evidence", required=True)
    p_verify = sub.add_parser("verify-evidence")
    p_verify.add_argument("--manifest", required=True)
    p_verify.add_argument("evidence", nargs="+")
    p_install = sub.add_parser("verify-install")
    p_install.add_argument("--manifest", required=True)
    p_install.add_argument("--receipt", required=True)
    p_recover = sub.add_parser("recover-install")
    p_recover.add_argument("--manifest", required=True)
    p_recover.add_argument("--receipt", required=True)
    p_recover.add_argument("--quarantine")
    a = ap.parse_args(argv)
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        if a.cmd == "probe":
            ev, ep = run_artifact_probe(Path(a.manifest), Path(a.out_root), model_path=Path(a.model) if a.model else None)
            print(json.dumps({"ok": ev["passed"], "evidence": str(ep), "evidence_id": ev["evidence_id"], "build_id": ev["build_id"], "diagram": {"sha256": ev["diagram_png_sha256"], "width": ev["diagram_width"], "height": ev["diagram_height"]}}, ensure_ascii=False))
            return 0 if ev["passed"] else 1
        if a.cmd == "bind-source":
            ev = bind_source_summary(Path(a.manifest), Path(a.summary), Path(a.evidence))
            print(json.dumps({"ok": True, "evidence_id": ev["evidence_id"], "build_id": ev["build_id"]}, ensure_ascii=False))
            return 0
        if a.cmd == "verify-evidence":
            bad = 0
            for item in a.evidence:
                issues = verify_evidence(Path(item), Path(a.manifest))
                print(json.dumps({"evidence": item, "ok": not issues, "issues": issues}, ensure_ascii=False))
                bad += bool(issues)
            return 1 if bad else 0
        if a.cmd == "verify-install":
            issues = verify_installation(Path(a.receipt), Path(a.manifest))
            print(json.dumps({"ok": not issues, "issues": issues}, ensure_ascii=False))
            return 1 if issues else 0
        result = recover_installation(Path(a.receipt), Path(a.manifest), quarantine=Path(a.quarantine) if a.quarantine else None)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("ok") else 1
    except (ReleaseEvidenceError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
