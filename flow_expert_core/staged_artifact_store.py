"""Persistent stage artifacts and incremental scheduling for flow authoring.

Stages are ordered dependencies: stage1_l5 -> stage2_semantics -> stage3_support.
An artifact is reusable only when its own input/research/template/model
fingerprints still match and it is not marked stale. Upstream changes only
invalidate downstream stages; up-to-date stages never call the generator again.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping

STORE_SCHEMA = "flow.expert.staged-artifacts/1.0"
STAGE_ORDER = ("stage1_l5", "stage2_semantics", "stage3_support")
_FP_KEYS = ("inputs_fp", "research_fp", "template_fp", "model_fp")


class StageArtifactError(ValueError):
    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


def content_fingerprint(value: Any) -> str:
    """Stable SHA256 for JSON-compatible content."""
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise StageArtifactError(f"无法计算指纹: {exc}", "STAGE_FINGERPRINT_INVALID") from None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class StagedArtifactStore:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self._data: dict[str, Any] = {"schema": STORE_SCHEMA, "stages": {}, "activity_cache": {}}
        if self.path is not None and self.path.is_file():
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict) or not isinstance(loaded.get("stages"), dict):
                raise StageArtifactError("阶段存储格式无效", "STAGE_STORE_INVALID")
            self._data = loaded
            self._data.setdefault("activity_cache", {})

    def _stage(self, stage: str) -> str:
        if stage not in STAGE_ORDER:
            raise StageArtifactError(f"未知阶段: {stage}", "STAGE_UNKNOWN")
        return stage

    def _save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def is_fresh(self, stage: str, *, inputs_fp: str, research_fp: str = "",
                 template_fp: str = "", model_fp: str = "") -> bool:
        self._stage(stage)
        rec = self._data["stages"].get(stage)
        if not isinstance(rec, dict) or rec.get("stale"):
            return False
        expected = {"inputs_fp": inputs_fp, "research_fp": research_fp,
                    "template_fp": template_fp, "model_fp": model_fp}
        return all(rec.get(k) == v for k, v in expected.items())

    def get_fresh(self, stage: str, **fingerprints: str) -> Any | None:
        return self._data["stages"][stage]["payload"] if self.is_fresh(stage, **fingerprints) else None

    def put(self, stage: str, payload: Any, *, inputs_fp: str, research_fp: str = "",
            template_fp: str = "", model_fp: str = "", output_fp: str | None = None) -> dict[str, Any]:
        self._stage(stage)
        rec = {"payload": payload, "stale": False, "inputs_fp": inputs_fp, "research_fp": research_fp,
               "template_fp": template_fp, "model_fp": model_fp,
               "output_fp": output_fp or content_fingerprint(payload)}
        self._data["stages"][stage] = rec
        pos = STAGE_ORDER.index(stage)
        for downstream in STAGE_ORDER[pos + 1:]:
            if downstream in self._data["stages"]:
                self._data["stages"][downstream]["stale"] = True
        self._save()
        return {k: rec[k] for k in ("stale", "inputs_fp", "research_fp", "template_fp", "model_fp", "output_fp")}

    def invalidate_from(self, stage: str) -> list[str]:
        self._stage(stage)
        pos = STAGE_ORDER.index(stage)
        changed: list[str] = []
        for target in STAGE_ORDER[pos:]:
            rec = self._data["stages"].get(target)
            if rec is not None:
                rec["stale"] = True
                changed.append(target)
        self._save()
        return changed

    def get_activity(self, key: str) -> Any | None:
        """Return cached per-activity result (e.g. stage3 L6/BI) if present."""
        return self._data.get("activity_cache", {}).get(key)

    def put_activity(self, key: str, payload: Any) -> None:
        """Persist one activity result so partial stage3 progress survives retry."""
        self._data.setdefault("activity_cache", {})[key] = payload
        self._save()


def run_incremental_stage(store: StagedArtifactStore, stage: str, *, inputs_fp: str,
                          generator: Callable[[], Any], research_fp: str = "",
                          template_fp: str = "", model_fp: str = "") -> dict[str, Any]:
    """Call generator only when this stage is not fresh; persist and reuse result."""
    cached = store.get_fresh(stage, inputs_fp=inputs_fp, research_fp=research_fp,
                             template_fp=template_fp, model_fp=model_fp)
    if cached is not None:
        return {"stage": stage, "payload": cached, "cached": True, "generator_calls": 0}
    payload = generator()
    meta = store.put(stage, payload, inputs_fp=inputs_fp, research_fp=research_fp,
                     template_fp=template_fp, model_fp=model_fp)
    return {"stage": stage, "payload": payload, "cached": False, "generator_calls": 1, "meta": meta}


__all__ = ["STORE_SCHEMA", "STAGE_ORDER", "StageArtifactError", "content_fingerprint",
           "StagedArtifactStore", "run_incremental_stage"]
