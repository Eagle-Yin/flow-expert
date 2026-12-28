"""R5: bind one immutable release artifact to executable evidence and final acceptance.

No source-tree green run can approve a public release.  A release proof is
derived only from a clean, verified archive and evidence that inherits its
bytes.  Approval additionally requires the product's persisted finalize
audit record, a verified immutable snapshot/KB pair, and the runtime release
binding read from the installed artifact (never a caller-invented identity).
The request produced here is read-only evidence for a human release reviewer;
it is not an authorization.  Public release approval and provenance belong to
GitHub's protected environment and native artifact attestation, not a
hand-rolled signing PKI in this package.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.release import build_release, release_evidence

SCHEMA = "flow-expert.release-proof/1.0"
APPROVAL_REQUEST_SCHEMA = "flow-expert.github-release-approval-request/1.0"
FINALIZE_AUDIT_SCHEMA = "flow.expert.finalize-audit/1.0"
RUNTIME_BINDING_SCHEMA = "flow-expert.runtime-release-binding/1.0"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class ReleaseProofError(RuntimeError):
    pass


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_exclusive(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as f:
        json.dump(value, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")


def _identity(data: dict[str, Any]) -> dict[str, str]:
    return {
        "build_id": str(data.get("build_id") or ""),
        "release_id": str(data.get("release_id") or ""),
        "artifact_sha256": str(data.get("archive_sha256") or ""),
        "archive_bytes": int(data.get("archive_bytes") or 0),
        "runtime_digest": str(data.get("runtime_tree_hash") or ""),
        "source_tree_hash": str(data.get("source_tree_hash") or ""),
        "build_recipe_sha256": str(data.get("build_recipe_sha256") or ""),
        "git_commit": str(data.get("git_commit") or ""),
    }


def _manifest_binding(manifest_path: Path) -> tuple[Path, dict[str, Any], str]:
    manifest_path = manifest_path.resolve()
    if not manifest_path.is_file():
        raise ReleaseProofError("artifact manifest missing")
    issues = build_release.verify_artifact_manifest(manifest_path)
    if issues:
        raise ReleaseProofError("; ".join("artifact_invalid:" + i for i in issues))
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    identity = _identity(data)
    if not all(identity.values()):
        raise ReleaseProofError("artifact identity incomplete")
    return manifest_path, data, _sha(manifest_path)


def issue_release_proof(manifest_path: Path, evidence_paths: list[Path], output_path: Path) -> dict[str, Any]:
    """Issue a non-authorizing provenance proof for a clean artifact."""
    manifest_path, data, manifest_sha = _manifest_binding(Path(manifest_path))
    if data.get("source_clean") is not True or "-dirty-" in data["build_id"] or "-dirty" in data["release_id"]:
        raise ReleaseProofError("dirty_source_never_releasable")
    if not evidence_paths:
        raise ReleaseProofError("evidence_required")
    records: list[dict[str, Any]] = []
    evidence_issues: list[str] = []
    seen: set[str] = set()
    for raw in evidence_paths:
        path = Path(raw).resolve()
        if not path.is_file():
            evidence_issues.append("evidence_missing:" + str(path))
            continue
        digest = _sha(path)
        if digest in seen:
            evidence_issues.append("duplicate_evidence_bytes:" + str(path))
            continue
        seen.add(digest)
        issues = release_evidence.verify_evidence(path, manifest_path)
        if issues:
            evidence_issues.extend(str(i) + ":" + path.name for i in issues)
            continue
        item = json.loads(path.read_text(encoding="utf-8"))
        kind = item.get("kind")
        if kind == "artifact_probe":
            if not (item.get("passed") is True and item.get("returncode") == 0 and item.get("execution_root_outside_repo") is True):
                evidence_issues.append("artifact_probe_not_passed:" + path.name)
            if not HEX64.match(str(item.get("diagram_png_sha256") or "")) or not Path(str(item["diagram_png_path"])).is_file():
                evidence_issues.append("artifact_probe_diagram_unbound:" + path.name)
        elif kind == "source_regression":
            if not (item.get("passed") is True and item.get("scope") == "gate_full"
                    and item.get("gate_verdict") == "PASS" and item.get("returncode") == 0):
                evidence_issues.append("source_regression_is_not_complete_gate:" + path.name)
        else:
            evidence_issues.append("unsupported_evidence_kind:" + path.name)
            continue
        records.append({"kind": kind, "evidence_id": item.get("evidence_id"), "path": str(path), "sha256": digest})
    kinds = {r["kind"] for r in records}
    if "artifact_probe" not in kinds:
        evidence_issues.append("artifact_probe_evidence_missing")
    if "source_regression" not in kinds:
        evidence_issues.append("source_full_gate_evidence_missing")
    if evidence_issues:
        raise ReleaseProofError("; ".join(evidence_issues))
    proof = {
        "schema": SCHEMA,
        "status": "proven",
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "identity": _identity(data),
        "artifact_manifest_path": str(manifest_path),
        "artifact_manifest_sha256": manifest_sha,
        "embedded_release_json_sha256": data.get("embedded_release_json_sha256"),
        "evidence": sorted(records, key=lambda r: (r["kind"], r["evidence_id"] or "")),
        "public_release_authorized": False,
        "authority_required": "A real finalize audit receipt, verified snapshot/KB and matching installed runtime binding.",
    }
    _write_exclusive(output_path, proof)
    return proof


def verify_release_proof(proof_path: Path, manifest_path: Path) -> list[str]:
    try:
        proof = json.loads(Path(proof_path).read_text(encoding="utf-8"))
        manifest_path, data, manifest_sha = _manifest_binding(Path(manifest_path))
    except Exception as exc:
        return ["release_proof_invalid:" + str(exc)]
    issues: list[str] = []
    if proof.get("schema") != SCHEMA or proof.get("status") != "proven":
        issues.append("release_proof_schema_or_status_invalid")
    if data.get("source_clean") is not True or "-dirty-" in data["build_id"] or "-dirty" in data["release_id"]:
        issues.append("dirty_source_never_releasable")
    if proof.get("identity") != _identity(data):
        issues.append("release_proof_identity_mismatch")
    if proof.get("artifact_manifest_sha256") != manifest_sha:
        issues.append("release_proof_manifest_sha_mismatch")
    if proof.get("public_release_authorized") is not False:
        issues.append("proof_must_not_self_authorize")
    kinds: set[str] = set()
    for record in proof.get("evidence") or []:
        path = Path(str(record.get("path") or ""))
        if not path.is_file() or _sha(path) != record.get("sha256"):
            issues.append("release_proof_evidence_bytes_changed:" + path.name)
            continue
        ev_issues = release_evidence.verify_evidence(path, manifest_path)
        if ev_issues:
            issues.extend(ev_issues)
            continue
        item = json.loads(path.read_text(encoding="utf-8"))
        if item.get("kind") != record.get("kind") or item.get("evidence_id") != record.get("evidence_id"):
            issues.append("release_proof_evidence_kind_or_id_mismatch:" + path.name)
            continue
        kinds.add(item["kind"])
        if item["kind"] == "artifact_probe":
            png = Path(str(item.get("diagram_png_path") or ""))
            if not PNG_or_none(png) or _sha(png) != item.get("diagram_png_sha256") or item.get("passed") is not True:
                issues.append("release_probe_artifact_or_png_not_bound")
        elif item["kind"] == "source_regression":
            if item.get("scope") != "gate_full" or item.get("gate_verdict") != "PASS" or item.get("passed") is not True or item.get("returncode") != 0:
                issues.append("release_source_gate_not_complete")
    if "artifact_probe" not in kinds or "source_regression" not in kinds:
        issues.append("release_evidence_class_missing")
    return sorted(set(issues))


def PNG_or_none(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as f:
        return f.read(8) == b"\x89PNG\r\n\x1a\n"


def acceptance_issues(receipt: dict[str, Any], proof: dict[str, Any], runtime_root: Path | None = None) -> list[str]:
    """Reject invented receipts and verify persisted finalize plus current runtime.

    A JSON field asserting a verified binding is only a claim.  Re-read the
    runtime that is authorizing now and require that verified binding to equal
    both the audit record and the independent release proof.  Source checkouts
    without an installer receipt therefore cannot authorize a release.
    """
    issues: list[str] = []
    if not isinstance(receipt, dict):
        return ["finalize_audit_invalid"]
    if receipt.get("schema") != FINALIZE_AUDIT_SCHEMA:
        issues.append("finalize_audit_schema_invalid")
    if receipt.get("ok") is not True or receipt.get("status") not in ("finalized", "already_finalized"):
        issues.append("finalize_not_successful")
    if receipt.get("confirm_role") not in ("user", "business_owner") or not str(receipt.get("confirm_by") or "").strip() or not str(receipt.get("confirm_evidence") or "").strip():
        issues.append("real_human_confirmation_missing")
    if receipt.get("active_comments_after") != 0:
        issues.append("final_active_comments_not_zero")
    snap_hash = str(receipt.get("snapshot_hash") or "")
    snap_path = Path(str(receipt.get("snapshot_path") or ""))
    kb_path = Path(str(receipt.get("kb_path") or ""))
    if not HEX64.match(snap_hash):
        issues.append("final_snapshot_hash_invalid")
    if not snap_path.is_file():
        issues.append("final_snapshot_file_missing")
    if not kb_path.is_file():
        issues.append("final_kb_record_missing")
    if snap_path.is_file() and kb_path.is_file():
        try:
            from flow_expert_core.finalize import verify_kb_record, verify_snapshot_file
            snap = verify_snapshot_file(snap_path)
            if snap.get("ok") is not True or snap.get("snapshot_sha256") != snap_hash:
                issues.append("final_snapshot_hash_not_verified")
            kb = verify_kb_record(kb_path, snap_path)
            if kb.get("ok") is not True:
                issues.append("final_kb_readback_not_verified")
            if str(kb.get("record_id") or "") != str(receipt.get("kb_record_id") or ""):
                issues.append("final_kb_record_id_mismatch")
        except Exception:  # noqa: BLE001 - fail closed on invalid persisted evidence
            issues.append("final_snapshot_or_kb_verification_failed")
    binding = receipt.get("release_binding")
    if not isinstance(binding, dict) or binding.get("schema") != RUNTIME_BINDING_SCHEMA or binding.get("verified") is not True:
        issues.append("installed_runtime_binding_not_verified")
    else:
        if binding.get("identity") != proof.get("identity"):
            issues.append("final_acceptance_identity_mismatch")
        if not HEX64.match(str(binding.get("release_json_sha256") or "")) or binding.get("release_json_sha256") != proof.get("embedded_release_json_sha256"):
            issues.append("final_acceptance_embedded_release_hash_mismatch")
        if not HEX64.match(str(binding.get("install_receipt_sha256") or "")):
            issues.append("final_acceptance_install_receipt_invalid")
    try:
        from flow_expert_core.runtime_provenance import installed_release_binding
        actual_binding = installed_release_binding(runtime_root)
    except Exception:  # noqa: BLE001 - no real installed identity, fail closed
        issues.append("installed_runtime_binding_not_reverified")
    else:
        if actual_binding.get("identity") != proof.get("identity"):
            issues.append("installed_runtime_identity_mismatch")
        fields = ("schema", "verified", "identity", "release_json_sha256", "install_receipt_sha256")
        actual_core = {key: actual_binding.get(key) for key in fields}
        recorded_core = {key: binding.get(key) for key in fields} if isinstance(binding, dict) else None
        if actual_core != recorded_core:
            issues.append("finalize_runtime_binding_not_current_install")
    return sorted(set(issues))


def bind_final_acceptance(proof_path: Path, audit_path: Path, output_path: Path, runtime_root: Path | None = None, *,
                           repo: str, tag: str, version: str) -> dict[str, Any]:
    """Write the verified identity and acceptance facts a human reviewer checks.

    A receipt inside the artifact never authorizes publication.  Native GitHub
    artifact provenance and the protected public-release environment are the
    authority boundary; this request neither signs nor claims that approval.
    """
    try:
        proof = json.loads(Path(proof_path).read_text(encoding="utf-8"))
    except Exception as exc:
        raise ReleaseProofError("release proof unreadable: " + str(exc)) from exc
    manifest_path = Path(str(proof.get("artifact_manifest_path") or ""))
    issues = verify_release_proof(proof_path, manifest_path)
    audit_path = Path(audit_path).resolve()
    if not audit_path.is_file() or audit_path.parent.name != "finalize":
        issues.append("finalize_audit_missing_or_wrong_location")
        receipt: dict[str, Any] = {}
    else:
        try:
            receipt = json.loads(audit_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            receipt = {}
            issues.append("finalize_audit_unreadable")
        if isinstance(receipt, dict) and receipt:
            issues.extend(acceptance_issues(receipt, proof, runtime_root))
        elif not issues:
            issues.append("finalize_audit_empty_or_invalid")
    if issues:
        raise ReleaseProofError("; ".join(sorted(set(issues))))
    request = {
        "schema": APPROVAL_REQUEST_SCHEMA,
        "requested_at": datetime.now(timezone.utc).isoformat(),
        "identity": proof["identity"],
        "release_target": {"repo": repo, "tag": tag, "version": version},
        "release_proof_sha256": _sha(Path(proof_path)),
        "finalize_audit_path": str(audit_path),
        "finalize_audit_sha256": _sha(audit_path),
        "confirmation": {
            "confirm_by": receipt["confirm_by"], "confirm_role": receipt["confirm_role"],
            "confirm_evidence": receipt["confirm_evidence"], "confirm_at": receipt.get("confirm_at"),
        },
        "final_snapshot_sha256": receipt["snapshot_hash"],
        "runtime_release_json_sha256": receipt["release_binding"]["release_json_sha256"],
        "public_release_authorized": False,
        "requires_github_environment_approval": True,
        "requires_native_artifact_attestation": True,
        "notice": "REVIEW REQUEST ONLY; not a release approval; publish only the attested bytes approved by the protected GitHub environment",
    }
    _write_exclusive(output_path, request)
    return request


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    issue = sub.add_parser("issue", help="issue a non-authorizing provenance proof")
    issue.add_argument("--manifest", type=Path, required=True)
    issue.add_argument("--evidence", type=Path, action="append", required=True)
    issue.add_argument("--output", type=Path, required=True)
    check = sub.add_parser("verify", help="verify an existing proof")
    check.add_argument("--proof", type=Path, required=True)
    check.add_argument("--manifest", type=Path, required=True)
    auth = sub.add_parser("request-approval", help="write a verified candidate request for GitHub protected-environment review; never approves release")
    auth.add_argument("--proof", type=Path, required=True)
    auth.add_argument("--finalize-audit", type=Path, required=True)
    auth.add_argument("--output", type=Path, required=True)
    auth.add_argument("--runtime-root", type=Path, default=None, help="installed runtime root; defaults to the package carrying this module")
    auth.add_argument("--repo", required=True, help="owner/name release destination bound into the review request")
    auth.add_argument("--tag", required=True, help="GitHub release tag bound into the review request")
    auth.add_argument("--version", required=True, help="package version and asset filename bound into the review request")
    args = parser.parse_args(argv)
    try:
        if args.command == "issue":
            result = issue_release_proof(args.manifest, args.evidence, args.output)
            print(json.dumps({"ok": True, "status": result["status"], "public_release_authorized": False, "proof": str(args.output)}, ensure_ascii=False))
        elif args.command == "verify":
            issues = verify_release_proof(args.proof, args.manifest)
            print(json.dumps({"ok": not issues, "issues": issues}, ensure_ascii=False))
            return 1 if issues else 0
        else:
            result = bind_final_acceptance(args.proof, args.finalize_audit, args.output, args.runtime_root,
                                           repo=args.repo, tag=args.tag, version=args.version)
            print(json.dumps({"ok": True, "status": "review_request_only", "public_release_authorized": False, "request": str(args.output), "requires_github_environment_approval": True}, ensure_ascii=False))
    except (ReleaseProofError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "reason": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
