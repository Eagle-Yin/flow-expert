"""Adapter: run the mandatory staged flow compiler as a source_model_builder.

The formal create_from_sources entry already owns read-only source snapshots,
draft normalization, QualityGuard and new-copy guards. This adapter only turns
those real snapshots into the staged compiler's evidence index, runs the staged
compiler in an isolated temporary directory, and returns the validated candidate
FlowModel dict to that existing orchestrator. It never reads or writes online
documents and never persists credentials.
"""
from __future__ import annotations

import copy
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

from .source_model_builder import SourceModelBuilderError
from .source_staged_generation import StagedGenerationError, build_evidence_index
from .staged_artifact_store import StagedArtifactStore
from .staged_compiler import StagedFlowCompiler
from .collaboration_enrich import normalize_bi_options

_STAGED_CAPTURE_SECTIONS = (
    "roles", "activities", "scenes", "scene_columns", "kcps", "ppis", "metrics",
    "l6_tasks", "bi_items", "business_rules", "flow_nodes", "flow_edges",
)


def _prepare_staged_candidate(model: Mapping[str, Any]) -> dict[str, Any]:
    """Finalize a real staged candidate for FlowModel/projector consumers."""
    out = copy.deepcopy(dict(model))
    # Legacy FlowModel.from_dict requires a list of dict rows; the staged
    # candidate may carry an empty mapping when no scenario elements exist.
    se = out.get("scenario_elements")
    if isinstance(se, Mapping):
        out["scenario_elements"] = [dict(v) if isinstance(v, Mapping) else {"value": v} for v in se.values()]
    normalize_bi_options(out.get("bi_items"))
    meta = out.get("meta") if isinstance(out.get("meta"), dict) else {}
    captured = {str(x) for x in (meta.get("captured_sections") or []) if str(x)}
    captured.update(name for name in _STAGED_CAPTURE_SECTIONS if isinstance(out.get(name), list))
    # projector checks the sheet-facing "l6" section name; confirmed FlowModels
    # carry both the alias and the entity list name.
    if isinstance(out.get("l6_tasks"), list):
        captured.add("l6")
    meta["captured_sections"] = sorted(captured)
    out["meta"] = meta
    return out


def build_staged_model_builder(
    completion_fn: Callable[..., Any],
    *,
    model_fp: str = "runtime-staged-v2",
    research_by_purpose: Mapping[str, str] | None = None,
    max_attempts: int = 3,
    max_workers: int = 4,
    template_fp: str = "canonical-v27",
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """Build a source_model_builder callable backed by StagedFlowCompiler."""
    def builder(snapshot: Mapping[str, Any]) -> dict[str, Any]:
        raw_sources = snapshot.get("sources") if isinstance(snapshot, Mapping) else None
        if not isinstance(raw_sources, (list, tuple)) or not raw_sources:
            raise SourceModelBuilderError("来源快照缺少 sources，无法运行分段流程编译器",
                                          code="STAGED_SOURCE_SNAPSHOT_INVALID")
        sources: list[dict[str, Any]] = []
        for i, item in enumerate(raw_sources, start=1):
            if not isinstance(item, Mapping):
                raise SourceModelBuilderError("来源快照项不是对象", code="STAGED_SOURCE_SNAPSHOT_INVALID")
            blocks = []
            raw_blocks = item.get("blocks")
            if isinstance(raw_blocks, (list, tuple)):
                for j, b in enumerate(raw_blocks, start=1):
                    if not isinstance(b, Mapping):
                        raise SourceModelBuilderError("来源快照块不是对象", code="STAGED_SOURCE_SNAPSHOT_INVALID")
                    text = b.get("text")
                    if not isinstance(text, str) or not text.strip():
                        continue
                    pointer = str(b.get("pointer") or b.get("block_id") or f"block:{j}")
                    blocks.append({"block_id": pointer, "pointer": pointer, "text": text})
            sources.append({"source_id": str(item.get("source_id") or f"source-{i}"),
                            "kind": str(item.get("kind") or ""),
                            "title": str(item.get("title") or ""), "blocks": blocks})
        index = build_evidence_index({"sources": sources})
        with tempfile.TemporaryDirectory(prefix="fe-staged-entry-") as td:
            store = StagedArtifactStore(Path(td) / "artifact_store.json")
            compiler = StagedFlowCompiler(
                completion_fn, index, max_attempts=max_attempts,
                research_by_purpose=dict(research_by_purpose or {}), model_fp=model_fp,
                max_workers=max_workers, progress=progress,
                diagram_outdir=Path(td) / "diagrams",
            )
            try:
                result = compiler.run(store, template_fp=template_fp)
            except StagedGenerationError as exc:
                raise SourceModelBuilderError(
                    f"分段流程编译失败：{exc.code} {str(exc)[:240]}",
                    code=str(exc.code), detail=str(exc)[:400]) from None
        candidate = result.get("candidate") if isinstance(result, Mapping) else None
        model = candidate.get("candidate") if isinstance(candidate, Mapping) else None
        if not isinstance(model, Mapping):
            raise SourceModelBuilderError("分段流程编译未返回候选模型", code="STAGED_ENTRY_NO_CANDIDATE")
        return _prepare_staged_candidate(model)
    return builder


__all__ = ["build_staged_model_builder"]
