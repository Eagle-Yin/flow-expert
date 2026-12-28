#!/usr/bin/env python3
"""R3 executable probe: run only the unpacked product, from outside the repo.

This file is a harness, not product code.  It is deliberately executed with
``python -I`` by release_evidence.py; the product renderer is imported only
from --runtime-root.  The raw stdout marker and generated PNG are independently
re-hashed by the trusted parent process.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

PROBE_MARKER = "ARTIFACT_PROBE_RESULT "


def _generic_model() -> dict:
    """A small synthetic model used when the caller does not supply one."""
    return {
        "schema_version": "flow.expert.model/1.0",
        "process_code": "SYN-PROBE",
        "process_name": "合成探针流程",
        "roles": [{"seq": 1, "id": "R01", "code": "R1", "name": "经办角色"}],
        "activities": [
            {"code": "001", "seq": 1, "name": "提出申请", "role_refs": ["R01"], "responsible_role": "经办角色", "role_text": "经办角色"},
            {"code": "002", "seq": 2, "name": "办理事项", "role_refs": ["R01"], "responsible_role": "经办角色", "role_text": "经办角色"},
            {"code": "003", "seq": 3, "name": "归档", "role_refs": ["R01"], "responsible_role": "经办角色", "role_text": "经办角色"},
        ],
        "flow_nodes": [
            {"id": "START", "type": "start", "name": "开始"},
            {"id": "001", "type": "activity", "name": "提出申请", "code": "001", "role": "经办角色"},
            {"id": "002", "type": "activity", "name": "办理事项", "code": "002", "role": "经办角色"},
            {"id": "003", "type": "activity", "name": "归档", "code": "003", "role": "经办角色"},
            {"id": "END", "type": "end", "name": "结束"},
        ],
        "flow_edges": [
            {"id": "E1", "from": "START", "to": "001", "kind": "start", "condition": "申请到达", "label": "开始"},
            {"id": "E2", "from": "001", "to": "002", "kind": "sequence", "condition": "受理完成", "label": "转办理"},
            {"id": "E3", "from": "002", "to": "003", "kind": "sequence", "condition": "审核通过", "label": "转归档"},
            {"id": "E4", "from": "003", "to": "END", "kind": "end", "condition": "归档完成", "label": "办结"},
        ],
    }


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime-root", required=True)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--model")
    args = ap.parse_args()
    root = Path(args.runtime_root).resolve()
    if not (root / "flow_expert_core" / "diagram_service.py").is_file():
        print(json.dumps({"ok": False, "reason": "runtime_root_missing_product"}))
        return 2
    sys.path.insert(0, str(root))
    try:
        from flow_expert_core import diagram_service as ds
        model = json.loads(Path(args.model).read_text(encoding="utf-8")) if args.model else _generic_model()
        out = ds.render_source_flow_diagram(model, Path(args.output_dir))
        imports = []
        for name in sorted(sys.modules):
            mod = sys.modules.get(name)
            file = getattr(mod, "__file__", None)
            if not file:
                continue
            f = Path(file).resolve()
            if name == "flow_expert_core" or name.startswith("flow_expert_core.") or root in f.parents:
                imports.append({"module": name, "file": str(f), "under_runtime_root": root in f.parents})
        png = Path(out.get("png_path") or "")
        info = out.get("png_info") or {}
        width = int(info.get("width") or info.get("w") or 0)
        height = int(info.get("height") or info.get("h") or 0)
        payload = {
            "ok": bool(out.get("png_path") and png.is_file()),
            "runtime_root": str(root),
            "diagram": {
                "png_path": str(png) if png.is_file() else "",
                "sha256": _sha256(png) if png.is_file() else "",
                "width": width,
                "height": height,
                "renderer_sha256": str(out.get("png_sha256") or ""),
                "renderer_mode": out.get("engine_mode"),
                "real_full_pass": out.get("real_full_pass"),
                "ready_for_embed": out.get("ready_for_embed"),
                "audit_rule_count": out.get("observed_rule_count"),
                "presentation_ok": out.get("presentation_ok"),
            },
            "imports": imports,
        }
        print(PROBE_MARKER + json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0 if payload["ok"] else 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
