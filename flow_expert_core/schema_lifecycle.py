"""Certified runtime schema baseline for newly created testbed copies.

The initial template capture proves provenance. After the product's own
support normalization succeeds and is read back under R05-R08, a certified
runtime baseline may be persisted for THIS copy only. No arbitrary actual
snapshot may overwrite a baseline.
"""
from __future__ import annotations

import hashlib
import copy
import json
from pathlib import Path
from typing import Any, Mapping


class SchemaLifecycleError(ValueError):
    pass


def copy_key(tokens: Mapping[str, Any]) -> str:
    clean = {k: str(tokens.get(k) or "") for k in ("doc", "support", "scene")}
    if not all(clean.values()):
        raise SchemaLifecycleError("doc, support and scene tokens are required")
    return hashlib.sha256(json.dumps(clean, sort_keys=True).encode("utf-8")).hexdigest()


def baseline_path(state_dir: str | Path, tokens: Mapping[str, Any]) -> Path:
    return Path(state_dir) / "schema_runtime" / (copy_key(tokens) + ".json")


def load_runtime_baseline(state_dir: str | Path, tokens: Mapping[str, Any]) -> dict[str, Any] | None:
    path = baseline_path(state_dir, tokens)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("copy_key") != copy_key(tokens):
        raise SchemaLifecycleError("runtime schema baseline copy_key mismatch")
    if not isinstance(data.get("schema"), dict):
        raise SchemaLifecycleError("runtime schema baseline has no schema")
    return data


def certify_support_normalization(
    *, initial_schema: Mapping[str, Any], actual_schema: Mapping[str, Any],
    format_result: Mapping[str, Any], tokens: Mapping[str, Any],
    model_content_hash: str,
) -> dict[str, Any]:
    """Certify a runtime baseline only from a fully verified owned normalization."""
    if format_result.get("ok") is not True:
        vr = format_result.get("verify") if isinstance(format_result.get("verify"), Mapping) else {}
        rules = vr.get("rules") if isinstance(vr.get("rules"), Mapping) else {}
        summary = {
            "ok": format_result.get("ok"), "error": format_result.get("error"),
            "write_calls": format_result.get("write_calls"),
            "content_write_calls": format_result.get("content_write_calls"),
            "verify_ok": vr.get("ok"),
            "rules": {k: {"ok": (rules.get(k) or {}).get("ok") if isinstance(rules.get(k), Mapping) else None,
                          "issues": len((rules.get(k) or {}).get("issues") or []) if isinstance(rules.get(k), Mapping) else None}
                      for k in ("R05", "R06", "R07", "R08")},
        }
        raise SchemaLifecycleError("support format did not report ok=true: " + json.dumps(summary, ensure_ascii=False)[:1200])
    verify = format_result.get("verify") if isinstance(format_result.get("verify"), Mapping) else {}
    if verify.get("ok") is not True:
        raise SchemaLifecycleError("support format verify.ok is not true")
    rules = verify.get("rules") if isinstance(verify.get("rules"), Mapping) else {}
    for rule in ("R05", "R06", "R07", "R08"):
        if not isinstance(rules.get(rule), Mapping) or rules[rule].get("ok") is not True:
            raise SchemaLifecycleError(f"support format rule {rule} is not verified")
    if verify.get("before_after_issues"):
        raise SchemaLifecycleError("support format reported before/after issues")
    if not actual_schema.get("fingerprint"):
        raise SchemaLifecycleError("actual schema capture has no fingerprint")
    plan = format_result.get("plan") if isinstance(format_result.get("plan"), Mapping) else {}
    plan_sha = plan.get("plan_sha256") or hashlib.sha256(
        json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "flow-expert.schema-runtime-baseline/1.0",
        "copy_key": copy_key(tokens),
        "model_content_hash": str(model_content_hash or ""),
        "initial_schema_fingerprint": initial_schema.get("fingerprint"),
        "normalized_schema_fingerprint": actual_schema.get("fingerprint"),
        "normalization_plan_sha256": plan_sha,
        "verified_rules": ["R05", "R06", "R07", "R08"],
        "content_write_calls": int(format_result.get("content_write_calls") or 0),
        "schema": dict(actual_schema),
    }


def persist_runtime_baseline(state_dir: str | Path, record: Mapping[str, Any]) -> Path:
    if record.get("schema_version") != "flow-expert.schema-runtime-baseline/1.0":
        raise SchemaLifecycleError("invalid runtime baseline record")
    if not record.get("copy_key") or not record.get("normalization_plan_sha256"):
        raise SchemaLifecycleError("runtime baseline lacks certification evidence")
    path = Path(state_dir) / "schema_runtime" / (str(record["copy_key"]) + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def certify_owned_doc_resize(
    runtime_record: Mapping[str, Any], *, actual_schema: Mapping[str, Any],
    resize_plan: Mapping[str, Any], resize_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Extend a certified baseline after the product's own verified table resize."""
    if runtime_record.get("schema_version") != "flow-expert.schema-runtime-baseline/1.0":
        raise SchemaLifecycleError("runtime baseline was not certified before doc resize")
    if resize_plan.get("status") != "ready" or resize_plan.get("ok") is not True:
        raise SchemaLifecycleError("doc resize plan is not ready")
    if resize_result.get("ok") is not True or resize_result.get("remaining"):
        raise SchemaLifecycleError("doc resize did not complete cleanly")
    if not actual_schema.get("fingerprint"):
        raise SchemaLifecycleError("post-resize schema capture has no fingerprint")
    audit = build_doc_resize_audit(resize_plan, resize_result)
    out = copy.deepcopy(dict(runtime_record))
    out["previous_schema_fingerprint"] = out.get("normalized_schema_fingerprint")
    out["normalized_schema_fingerprint"] = actual_schema.get("fingerprint")
    out["schema"] = dict(actual_schema)
    out["doc_resize_audit"] = audit
    return out


def build_doc_resize_audit(resize_plan: Mapping[str, Any], resize_result: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic audit evidence for a completed product-owned resize."""
    if resize_plan.get("status") != "ready" or resize_plan.get("ok") is not True:
        raise SchemaLifecycleError("doc resize plan is not ready")
    if resize_result.get("ok") is not True or resize_result.get("remaining"):
        raise SchemaLifecycleError("doc resize did not complete cleanly")
    def _sha(obj: Any) -> str:
        return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode("utf-8")).hexdigest()
    return {
        "plan_sha256": resize_plan.get("plan_sha256") or _sha(resize_plan),
        "result_sha256": _sha(resize_result),
        "completed_operations": len(resize_result.get("completed") or []),
        "remaining_operations": 0,
    }
