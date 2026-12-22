"""Three-stage incremental flow-document compiler (format invariant, content staged).

stage1_l5 -> stage2_semantics -> stage3_support
Only changed stages are recomputed; cached stage artifacts and per-activity
Stage3 results are reused by fingerprint. Stage3 uses bounded per-activity
concurrency, a total budget, and progress events instead of long serial
whole-document retries.

Pure-tool boundary: this module contains no transport/provider/env config and
the product plugin/CLI never builds or wires a completion callable here. Any
``completion_fn`` is strictly caller-injected by offline tests/embedding; the
core itself never calls a model.
"""
from __future__ import annotations
import time
import threading
import tempfile
import copy
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError
from typing import Any, Callable, Mapping

from .model import stable_id
from .staged_artifact_store import StagedArtifactStore, content_fingerprint
from .source_staged_generation import (
    StagedGenerationError, run_staged_batch, extract_skeleton, extract_scene_seeds, extract_roles, extract_activities,
    map_activities_to_scenes,
    extract_activity_skeletons, detail_activity,
    extract_bi_items_fieldwise,
    _l5_io_fields,
    refine_role_responsibilities,
    extract_scenes, extract_kcps, extract_ppis, derive_metrics_from_ppis, extract_business_rules,
    extract_l6_tasks, derive_l6_tasks_from_activities, extract_bi_items,
    assemble_staged_candidate, evaluate_staged_candidate, derive_flow_graph, _convert_model_exception,
)


class StagedFlowCompiler:
    def __init__(self, completion_fn: Any, index: Mapping[str, Any], *, max_attempts: int = 2,
                 research_by_purpose: Mapping[str, str] | None = None, model_fp: str = "",
                 max_workers: int = 4, stage3_budget_seconds: float = 300.0,
                 progress: Callable[[dict[str, Any]], None] | None = None,
                 diagram_outdir: str | Path | None = None,
                 stage1_budget_seconds: float = 600.0, stage2_budget_seconds: float = 450.0):
        if not isinstance(max_workers, int) or isinstance(max_workers, bool) or not (1 <= max_workers <= 8):
            raise StagedGenerationError("max_workers须1..8", code="STAGE3_WORKERS_INVALID")
        if not isinstance(stage3_budget_seconds, (int, float)) or stage3_budget_seconds < 10:
            raise StagedGenerationError("stage3_budget_seconds须>=10", code="STAGE3_BUDGET_INVALID")
        self.completion_fn = completion_fn
        self.index = index
        self.max_attempts = max_attempts
        self.research_by_purpose = dict(research_by_purpose or {})
        self.model_fp = model_fp
        self.max_workers = max_workers
        self.stage3_budget_seconds = float(stage3_budget_seconds)
        if not isinstance(stage1_budget_seconds, (int, float)) or stage1_budget_seconds < 10:
            raise StagedGenerationError("stage1_budget_seconds须>=10", code="STAGE1_BUDGET_INVALID")
        if not isinstance(stage2_budget_seconds, (int, float)) or stage2_budget_seconds < 10:
            raise StagedGenerationError("stage2_budget_seconds须>=10", code="STAGE2_BUDGET_INVALID")
        self.stage1_budget_seconds = float(stage1_budget_seconds)
        self.stage2_budget_seconds = float(stage2_budget_seconds)
        self.progress = progress
        self.diagram_outdir = Path(diagram_outdir) if diagram_outdir else Path(tempfile.mkdtemp(prefix="flow-expert-diagrams-"))
        self._cache_lock = threading.Lock()

    def _emit(self, event: str, **fields: Any) -> None:
        if callable(self.progress):
            try:
                self.progress({"event": event, **fields})
            except Exception:
                pass

    def _render_diagram(self, label: str, model: Mapping[str, Any]) -> dict[str, Any]:
        """Invoke existing pelint-flow resource skill; fail closed unless audit truly passes."""
        from .diagram_service import render_source_flow_diagram
        m = copy.deepcopy(dict(model))
        id2code = {str(a.get("id")): str(a.get("code")) for a in (m.get("activities") or []) if a.get("id")}
        for n in m.get("flow_nodes") or []:
            n["activity_ref"] = id2code.get(str(n.get("activity_ref") or ""), n.get("activity_ref"))
        self._emit("diagram_render_start", stage=label)
        try:
            res = render_source_flow_diagram(m, self.diagram_outdir / label)
        except Exception as exc:
            raise StagedGenerationError(f"{label}流程图资源技能调用失败: {str(exc)[:200]}", code="G4_DIAGRAM_SKILL_ERROR") from None
        summary = {"ok": bool(res.get("ok")), "ready_for_embed": bool(res.get("ready_for_embed")),
                   "real_pass53": bool(res.get("real_pass53")), "engine_version": res.get("engine_version"),
                   "png_path": res.get("png_path"), "png_sha256": res.get("png_sha256"),
                   "audit_pass": (res.get("flowaudit") or {}).get("pass"), "audit_fail": (res.get("flowaudit") or {}).get("fail")}
        self._emit("diagram_render_done", stage=label, **summary)
        if not summary["ready_for_embed"]:
            raise StagedGenerationError(f"{label}流程图真实审图未通过，禁止作为阶段成果", code="G4_DIAGRAM_AUDIT_NOT_READY",
                                        detail={"stage": label, **summary})
        return summary

    def _batch(self, attempts: dict[str, Any], name: str, fn: Any, *, max_attempts: int | None = None) -> Any:
        try:
            out, hist = run_staged_batch(fn, max_attempts=max_attempts or self.max_attempts,
                                          on_attempt=lambda h: self._emit("batch_attempt", batch=name, **{k: h.get(k) for k in ("attempt", "ok", "code")}))
            attempts[name] = hist
            return out
        except StagedGenerationError as exc:
            attempts[name] = exc.detail.get("attempts") if isinstance(exc.detail, Mapping) else [{"code": exc.code}]
            raise StagedGenerationError(f"分阶段批次{name}失败: {exc.code}", code=exc.code,
                                        detail={"batch": name, "attempts": attempts}) from None

    def _parallel_collect(self, items: list[Any], fn: Callable[[int, Any], Any], deadline: float, label: str) -> list[Any]:
        if not items:
            return []
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise StagedGenerationError(f"{label}开始前已超Stage3预算", code="G3_STAGE_BUDGET_EXCEEDED")
        results: list[Any] = [None] * len(items)
        executor = ThreadPoolExecutor(max_workers=min(self.max_workers, len(items)))
        try:
            fmap = {executor.submit(fn, i, it): i for i, it in enumerate(items)}
            try:
                for fut in as_completed(fmap, timeout=max(0.1, remaining)):
                    results[fmap[fut]] = fut.result()
            except FuturesTimeoutError:
                for fut in fmap:
                    fut.cancel()
                raise StagedGenerationError(f"{label}超过Stage3总预算{self.stage3_budget_seconds:.0f}s",
                                            code="G3_STAGE_BUDGET_EXCEEDED")
        finally:
            # Do not block shutdown on calls still unwinding; successful activities are already cached.
            executor.shutdown(wait=False, cancel_futures=True)
        return results

    def build_stage1(self) -> dict[str, Any]:
        """Latest two-wave L5 stage: definition+scene seeds sync; then flow+L5 activities."""
        attempts: dict[str, Any] = {}; self._emit("stage1_wave1_start")
        draft_pc = "DRAFT-" + str(self.index.get("index_sha256") or "")[:8]
        deadline = time.monotonic() + self.stage1_budget_seconds

        def wave1(i: int, kind: str) -> tuple[Any, list[dict[str, Any]]]:
            self._emit("stage1_wave1_call", part=kind)
            if kind == "definition":
                out, hist = run_staged_batch(lambda: extract_skeleton(self.completion_fn, self.index), max_attempts=self.max_attempts,
                                             on_attempt=lambda h: self._emit("batch_attempt", batch="definition", **{k: h.get(k) for k in ("attempt", "ok", "code")}))
            else:
                out, hist = run_staged_batch(lambda: extract_scene_seeds(self.completion_fn, self.index, draft_pc), max_attempts=self.max_attempts,
                                             on_attempt=lambda h: self._emit("batch_attempt", batch="scene_seeds", **{k: h.get(k) for k in ("attempt", "ok", "code")}))
            self._emit("stage1_wave1_done", part=kind, ok=True)
            return out, hist
        w1 = self._parallel_collect(["definition", "scene_seeds"], wave1, deadline, "Stage1波次1")
        sk, attempts["g1"] = w1[0]; seed, attempts["scene_seeds"] = w1[1]
        pc = sk["process"]["code"]
        self._emit("stage1_wave2_start", definition_code=pc, scenes=len(seed["scenes"]))
        self._emit("stage1_wave2_roles_start")
        ro = self._batch(attempts, "roles_seed", lambda: extract_roles(self.completion_fn, self.index, pc))
        self._emit("stage1_wave2_roles_done", roles=len(ro["roles"]))
        self._emit("stage1_wave2_activities_start", scenes=len(seed["scenes"]))
        self._emit("stage1_wave2_activity_skeletons_start")
        skeletons = self._batch(attempts, "activity_skeletons",
            lambda: extract_activity_skeletons(self.completion_fn, self.index, pc, ro["roles"], scenes=seed["scenes"]))
        sk_acts = skeletons["activities"]
        self._emit("stage1_wave2_activity_skeletons_done", activities=len(sk_acts))
        self._emit("stage1_wave2_activity_details_start", activities=len(sk_acts), workers=self.max_workers)

        def detail_one(i: int, sk: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            a_code = str(sk.get("code") or "")
            self._emit("activity_detail_start", activity=a_code)
            hist: list[dict[str, Any]] = []; feedback = ""; last: StagedGenerationError | None = None
            for attempt in range(1, self.max_attempts + 1):
                try:
                    out = detail_activity(self.completion_fn, self.index, pc, sk, ro["roles"], feedback=feedback)
                    hist.append({"attempt": attempt, "ok": True, "code": None})
                    self._emit("activity_detail_attempt", activity=a_code, attempt=attempt, ok=True, code=None)
                    self._emit("activity_detail_done", activity=a_code, ok=True)
                    return out, hist
                except Exception as raw:
                    exc = _convert_model_exception(raw); last = exc
                    hist.append({"attempt": attempt, "ok": False, "code": exc.code, "message": str(exc)[:200]})
                    self._emit("activity_detail_attempt", activity=a_code, attempt=attempt, ok=False, code=exc.code)
                    feedback = (f"上次错误{exc.code}: {str(exc)[:180]}。必须重新输出：description必须使用规范带冒号段“触发：…\\n动作：…\\n判定条件：…\\n完成标准：…”（不能用【触发】方括号）；"
                                "role_codes必须与骨架完全一致；inputs/outputs每个对象只列3–8个直接承载的简短业务字段，"
                                "不得把制度条款/审批规则/计算派生/日志字段/长括号说明当字段，整个活动去重后字段总数≤12；inputs/outputs非空且满足格式。")
            assert last is not None
            raise last

        detail_results = self._parallel_collect(sk_acts, detail_one, deadline, "Stage1逐活动L5细化")
        activities = [r[0]["activity"] for r in detail_results]
        attempts["activity_detail"] = {str(sk_acts[i].get("code")): detail_results[i][1] for i in range(len(sk_acts))}
        used_role_ids = {rid for a in activities for rid in (a.get("role_refs") or [])}
        pruned_roles = [r for r in ro["roles"] if r.get("id") in used_role_ids]
        removed_roles = [str(r.get("name") or r.get("code")) for r in ro["roles"] if r.get("id") not in used_role_ids]
        if removed_roles:
            ro = {**ro, "roles": pruned_roles,
                  "assumptions_pending_confirmation": list(ro.get("assumptions_pending_confirmation") or [])
                  + [f"未承担任何流程活动的制度背景角色未纳入流程角色职责表：{'、'.join(removed_roles)}（如需作为流程参与角色请补充对应活动）"]}
        ac = {"schema": "flow.expert.staged-activities/1.0", "process_code": pc, "activities": activities,
              "assumptions_pending_confirmation": list(dict.fromkeys(list(skeletons.get("assumptions_pending_confirmation") or []) + [x for r in detail_results for x in (r[0].get("assumptions_pending_confirmation") or [])]))}
        mapped = self._batch(attempts, "scene_mapping",
            lambda: map_activities_to_scenes(self.completion_fn, pc, ac["activities"], seed["scenes"]))
        ac = {**ac, "activity_scene_codes": mapped["activity_scene_codes"]}
        self._emit("stage1_wave2_activities_done", activities=len(ac["activities"]))
        # Assemble scene list with activity mapping (latest order: scenes existed first).
        reverse: dict[str, list[str]] = {}; by_scene: dict[str, list[str]] = {s["code"]: [] for s in seed["scenes"]}
        for a in ac["activities"]:
            for sc_code in (ac.get("activity_scene_codes") or {}).get(a["code"], []):
                by_scene.setdefault(sc_code, []).append(a["id"])
                reverse.setdefault(a["code"], []).append(stable_id(pc, "scene", sc_code))
        scenes_out = []
        for s in seed["scenes"]:
            sid = stable_id(pc, "scene", s["code"]); ids = by_scene.get(s["code"], [])
            scenes_out.append({"id": sid, "code": s["code"], "name": s["name"], "seq": s["seq"], "criteria": s["criteria"],
                               "trigger": s.get("trigger", ""), "approval_route": s.get("approval_route", ""), "example": s.get("example", ""),
                               "activity_refs": ids, "declared_activity_refs": list(ids), "role_assignments": {}, "evidence_refs": s.get("evidence_refs", [])})
        scenes_part = {"schema": "flow.expert.staged-scenes/1.0", "index_sha256": self.index.get("index_sha256"), "process_code": pc,
                       "scenes": scenes_out, "scene_columns": [{"title": f"{a['code']} {a['name']}", "activity_ref": a["id"]} for a in ac["activities"]],
                       "activity_scene_refs": reverse,
                       "assumptions_pending_confirmation": list(dict.fromkeys(list(seed.get("assumptions_pending_confirmation") or []) + list(ac.get("assumptions_pending_confirmation") or [])))}
        # Real pelint-flow audited baseline currently supports the pure-activity DAG path.
        # Keep the flow as an ordered activity overview; multi-scene branch events remain a tracked enhancement.
        flow_stage1 = derive_flow_graph(pc, ac["activities"], None, roles=ro["roles"], kcps=[])
        diag1 = self._render_diagram("stage1", {"roles": ro["roles"], "activities": ac["activities"], "scenes": scenes_out,
                                                  "kcps": [], "flow_nodes": flow_stage1["nodes"], "flow_edges": flow_stage1["edges"]})
        self._emit("stage1_done", activities=len(ac["activities"]), scenes=len(scenes_out))
        return {"process_code": pc, "attempts": attempts,
                "parts": {"skeleton": sk, "roles": ro, "activities": ac, "scenes": scenes_part, "flow": flow_stage1, "diagram": diag1}}

    def build_stage2(self, stage1: Mapping[str, Any]) -> dict[str, Any]:
        """Stage2: role responsibilities + KCP + PPI run concurrently; then pair and project metrics."""
        attempts: dict[str, Any] = {}; pc = stage1["process_code"]; p1 = stage1["parts"]
        deadline = time.monotonic() + self.stage2_budget_seconds
        roles_seed = p1["roles"]["roles"]; activities = p1["activities"]["activities"]
        scenes = p1["scenes"].get("scenes") or []
        self._emit("stage2_start", activities=len(activities), roles=len(roles_seed), workers=self.max_workers)

        def task(i: int, kind: str) -> dict[str, Any]:
            self._emit(f"stage2_{kind}_start")
            if kind == "roles_refine":
                try:
                    out, hist = run_staged_batch(lambda: refine_role_responsibilities(
                        self.completion_fn, self.index, pc, roles_seed, activities, scenes), max_attempts=self.max_attempts)
                    mode = "refined"
                except StagedGenerationError as exc:
                    # Keep the already validated seed roles; explicitly record pending refinement.
                    out = {**p1["roles"], "roles": roles_seed,
                           "assumptions_pending_confirmation": list(p1["roles"].get("assumptions_pending_confirmation") or [])
                           + [f"角色职责深化未完成（{exc.code}），保留阶段一种子职责待确认"]}
                    hist = exc.detail.get("attempts") if isinstance(exc.detail, Mapping) else [{"code": exc.code}]
                    mode = "seed_fallback"
                self._emit(f"stage2_{kind}_done", mode=mode)
                return {"kind": kind, "payload": out, "hist": hist, "mode": mode}
            if kind == "kcps":
                out, hist = run_staged_batch(lambda: extract_kcps(self.completion_fn, self.index, pc, activities, roles_seed), max_attempts=self.max_attempts)
                self._emit(f"stage2_{kind}_done", count=len(out["kcps"]))
                return {"kind": kind, "payload": out, "hist": hist}
            try:
                out, hist = run_staged_batch(lambda: extract_ppis(self.completion_fn, self.index, pc, activities, roles_seed), max_attempts=self.max_attempts)
                self._emit(f"stage2_{kind}_done", count=len(out["ppis"]))
                return {"kind": kind, "payload": out, "hist": hist}
            except StagedGenerationError as exc:
                self._emit("stage2_ppis_empty_for_guided_retry", code=exc.code)
                return {"kind": kind, "payload": None, "hist": exc.detail.get("attempts") if isinstance(exc.detail, Mapping) else [{"code": exc.code}], "error": exc.code}

        results = self._parallel_collect(["roles_refine", "kcps", "ppis"], task, deadline, "Stage2角色/KCP/PPI三同步")
        by_kind = {r["kind"]: r for r in results}
        roles_part = by_kind["roles_refine"]["payload"]; kp = by_kind["kcps"]["payload"]; pp = by_kind["ppis"]["payload"]
        attempts["roles_refine"] = by_kind["roles_refine"]["hist"]; attempts["roles_refine_mode"] = by_kind["roles_refine"]["mode"]
        attempts["kcps"] = by_kind["kcps"]["hist"]; attempts["ppis"] = by_kind["ppis"]["hist"]
        if pp is None:
            self._emit("stage2_ppi_guided_start", reason=by_kind["ppis"].get("error"))
            try:
                repaired, repair_hist = run_staged_batch(
                    lambda: extract_ppis(self.completion_fn, self.index, pc, activities, roles_part["roles"], kcps=kp["kcps"]),
                    max_attempts=3,
                    on_attempt=lambda h: self._emit("batch_attempt", batch="ppis_kcp_guided", attempt=h.get("attempt"), ok=h.get("ok"), code=h.get("code")))
                attempts["ppis_kcp_guided"] = repair_hist
                pp = repaired
            except StagedGenerationError as guided_exc:
                self._emit("stage2_ppi_per_kcp_fallback", reason=guided_exc.code, kcps=len(kp["kcps"]))
                merged_ppis = []; merged_pending = []; per_hist = {}
                for k in kp["kcps"]:
                    k_act_ids = {k.get("activity_ref")}
                    sub_acts = [a for a in activities if a.get("id") in k_act_ids]
                    kcode = str(k.get("code") or "")
                    one, hist1 = run_staged_batch(
                        lambda a=sub_acts, kk=k: extract_ppis(self.completion_fn, self.index, pc, a, roles_part["roles"], kcps=[kk]),
                        max_attempts=3,
                        on_attempt=lambda h, kc=kcode: self._emit("batch_attempt", batch=f"ppi:{kc}", attempt=h.get("attempt"), ok=h.get("ok"), code=h.get("code")))
                    per_hist[kcode] = hist1
                    primary = list(one.get("ppis") or [])[:1]
                    if len(one.get("ppis") or []) > 1:
                        merged_pending.append(f"KCP {kcode} 小批回退仅纳入1条主PPI，其余草稿不纳入指标以免过密")
                    merged_ppis.extend(primary)
                    for x in one.get("assumptions_pending_confirmation") or []:
                        if x not in merged_pending: merged_pending.append(x)
                attempts["ppis_per_kcp_fallback"] = per_hist
                reindexed = []
                for i, item in enumerate(merged_ppis, 1):
                    code = f"P{i:02d}"; p2 = dict(item); p2["code"] = code; p2["seq"] = i; p2["id"] = stable_id(pc, "ppi", code); reindexed.append(p2)
                pp = {"schema": "flow.expert.staged-ppis/1.0", "process_code": pc, "ppis": reindexed, "assumptions_pending_confirmation": merged_pending}
        kcp_activity_ids = {str(k.get("activity_ref") or "") for k in kp["kcps"]}
        kept = [p for p in pp["ppis"] if str(p.get("activity_ref") or "") in kcp_activity_ids]
        dropped = [str(p.get("code") or "") for p in pp["ppis"] if p not in kept]
        covered = {str(p.get("activity_ref") or "") for p in kept}
        missing_kcps = [str(k.get("code") or "") for k in kp["kcps"] if str(k.get("activity_ref") or "") not in covered]
        if missing_kcps:
            self._emit("stage2_ppi_repair_start", missing=missing_kcps)
            repaired, repair_hist = run_staged_batch(
                lambda: extract_ppis(self.completion_fn, self.index, pc, activities, roles_part["roles"], kcps=kp["kcps"]),
                max_attempts=min(3, self.max_attempts + 1),
                on_attempt=lambda h: self._emit("batch_attempt", batch="ppis_kcp_repair", attempt=h.get("attempt"), ok=h.get("ok"), code=h.get("code")))
            attempts["ppis_kcp_repair"] = repair_hist
            pp = repaired
            kept = [p for p in pp["ppis"] if str(p.get("activity_ref") or "") in kcp_activity_ids]
            dropped = [str(p.get("code") or "") for p in pp["ppis"] if p not in kept]
            covered = {str(p.get("activity_ref") or "") for p in kept}
            missing_kcps = [str(k.get("code") or "") for k in kp["kcps"] if str(k.get("activity_ref") or "") not in covered]
            if missing_kcps:
                raise StagedGenerationError("KCP活动经受约束PPI修复后仍无覆盖", code="G3_KCP_PPI_COVERAGE_INCOMPLETE", detail=missing_kcps)
        pp = {**pp, "ppis": kept,
              "assumptions_pending_confirmation": list(pp.get("assumptions_pending_confirmation") or [])
              + ([f"未锚定到真实KCP的PPI草案未纳入：{','.join(dropped)}"] if dropped else []),
              "dropped_unlinked_ppi_codes": dropped}
        me = self._batch(attempts, "metrics_projection", lambda: derive_metrics_from_ppis(pc, pp))
        flow_stage2 = derive_flow_graph(pc, activities, None, roles=roles_part["roles"], kcps=kp["kcps"])
        diag2 = self._render_diagram("stage2", {"roles": roles_part["roles"], "activities": activities, "scenes": scenes,
                                                  "kcps": kp["kcps"], "ppis": pp["ppis"], "metrics": me["metrics"],
                                                  "flow_nodes": flow_stage2["nodes"], "flow_edges": flow_stage2["edges"]})
        self._emit("stage2_done", kcps=len(kp["kcps"]), ppis=len(kept), metrics=len(me["metrics"]))
        return {"attempts": attempts, "parts": {"roles": roles_part, "kcps": kp, "ppis": pp, "metrics": me, "flow": flow_stage2, "diagram": diag2}}

    def build_stage3(self, stage1: Mapping[str, Any], stage2: Mapping[str, Any], *,
                     store: StagedArtifactStore | None = None) -> dict[str, Any]:
        attempts: dict[str, Any] = {}; pc = stage1["process_code"]; p1 = stage1["parts"]; p2 = stage2["parts"]
        activities = p1["activities"]["activities"]; roles = p1["roles"]["roles"]
        stage_budget = self.stage3_budget_seconds + max(0, len(activities) - 10) * 30.0
        deadline = time.monotonic() + stage_budget
        bi_research = str(self.research_by_purpose.get("bi_fields") or "")
        br_research = str(self.research_by_purpose.get("business_rules") or "")
        self._emit("stage3_start", activities=len(activities), workers=self.max_workers, budget=stage_budget)
        # Common deterministic basis for BR so it never waits for model-generated L6.
        rule_l6_basis = derive_l6_tasks_from_activities(pc, activities, roles)["l6_tasks"]

        def cached_get(key: str) -> Any | None:
            if store is None:
                return None
            with self._cache_lock:
                return store.get_activity(key)
        def cached_put(key: str, payload: Any) -> None:
            if store is None:
                return
            with self._cache_lock:
                store.put_activity(key, payload)

        def task_one(i: int, item: tuple[str, Any]) -> dict[str, Any]:
            kind, act = item
            if kind == "l6":
                a_code = str(act.get("code") or "")
                key = content_fingerprint({"stage": "l6", "pc": pc, "act": act,
                                           "roles": [(r.get("id"), r.get("name")) for r in roles],
                                           "model_fp": self.model_fp, "v": 1})
                cached = cached_get(key)
                if cached is not None:
                    self._emit("l6_done", activity=a_code, mode="cached", tasks=len(cached["l6_tasks"]))
                    return {"kind": "l6", "activity": a_code, "mode": "cached", "attempts": 0, "payload": cached}
                self._emit("l6_start", activity=a_code)
                try:
                    got = extract_l6_tasks(self.completion_fn, self.index, pc, [act], roles)
                    mode = "model"; reason = ""
                except Exception as raw:
                    exc = _convert_model_exception(raw)
                    got = derive_l6_tasks_from_activities(pc, [act], roles)
                    got = {**got, "assumptions_pending_confirmation": []}
                    mode = "activity_driven_deterministic_fallback"; reason = exc.code
                cached_put(key, got)
                self._emit("l6_done", activity=a_code, mode=mode, tasks=len(got["l6_tasks"]), reason=reason)
                return {"kind": "l6", "activity": a_code, "mode": mode, "attempts": 1 if mode == "model" else 0, "reason": reason, "payload": got}
            if kind == "br":
                self._emit("br_start")
                hist: list[dict[str, Any]] = []; last: StagedGenerationError | None = None; br_feedback = ""
                for attempt in range(1, self.max_attempts + 1):
                    try:
                        out = extract_business_rules(self.completion_fn, self.index, pc, activities,
                            kcps=p2["kcps"]["kcps"], l6_tasks=rule_l6_basis, research_context=br_research, feedback=br_feedback)
                        hist.append({"attempt": attempt, "ok": True, "code": None}); self._emit("br_done", rules=len(out["business_rules"]))
                        return {"kind": "br", "payload": out, "hist": hist}
                    except Exception as raw:
                        exc = _convert_model_exception(raw)
                        last = exc; hist.append({"attempt": attempt, "ok": False, "code": exc.code})
                        br_feedback = (f"错误{exc.code}: {str(exc)[:180]}。所有evidence_refs必须逐字抄写制度证据清单中的真实evidence_id，"
                                       "activity_codes必须逐字引用已有活动code，is_it只能是是或否；不得引用KCP/L6编号或研究编号当证据。")
                        self._emit("br_retry", attempt=attempt, code=exc.code)
                assert last is not None
                raise last
            a_code = str(act.get("code") or "")
            key = content_fingerprint({"stage": "bi", "pc": pc, "act": act, "research": bi_research, "model_fp": self.model_fp, "v": 5})
            cached = cached_get(key)
            if cached is not None:
                self._emit("bi_done", activity=a_code, mode="cached", fields=len(cached["bi_items"]))
                return {"kind": "bi", "activity": a_code, "mode": "cached", "payload": cached, "hist": []}
            hist = []; feedback = ""; last = None
            for attempt in range(1, min(2, self.max_attempts) + 1):
                self._emit("bi_start", activity=a_code, attempt=attempt)
                try:
                    out = extract_bi_items(self.completion_fn, self.index, pc, [act], feedback=feedback, research_context=bi_research)
                    cached_put(key, out)
                    hist.append({"attempt": attempt, "ok": True, "code": None})
                    self._emit("bi_done", activity=a_code, mode="model", fields=len(out["bi_items"]), attempt=attempt)
                    return {"kind": "bi", "activity": a_code, "mode": "model", "payload": out, "hist": hist}
                except Exception as raw:
                    exc = _convert_model_exception(raw)
                    last = exc; hist.append({"attempt": attempt, "ok": False, "code": exc.code})
                    feedback = f"上次活动{a_code}的BI返回错误{exc.code}: {str(exc)[:140]}。必须为该活动设计专业BI字段并满足schema/引用。"
                    self._emit("bi_retry", activity=a_code, attempt=attempt, code=exc.code)
                    if exc.code in ("G3_BI_EMPTY", "SOURCE_COMPLETION_TIMEOUT", "SOURCE_COMPLETION_EMPTY_RESPONSE"):
                        break
            assert last is not None
            self._emit("bi_fieldwise_needed", activity=a_code, reason=last.code)
            return {"kind": "bi_pending", "activity": a_code, "payload": None, "hist": hist, "reason": last.code}

        # First wave: BR + L6 + whole-activity BI with the concise L5 field contract.
        # Any activity whose BI is empty/timeout still goes to strict field-level parallel contracts.
        items: list[tuple[str, Any]] = [("br", None)]
        for a in activities:
            items.extend([("l6", a), ("bi", a)])
        results = self._parallel_collect(items, task_one, deadline, "BR+L6+BI三路并行")
        l6_by_code: dict[str, dict[str, Any]] = {}; bi_results: dict[str, dict[str, Any]] = {}; br_res: dict[str, Any] | None = None
        for res in results:
            if res["kind"] == "l6":
                l6_by_code[res["activity"]] = res
            elif res["kind"] == "bi":
                bi_results[res["activity"]] = res
            elif res["kind"] == "bi_pending":
                bi_results[res["activity"]] = res
            else:
                br_res = res
        assert br_res is not None and len(l6_by_code) == len(activities) and len(bi_results) == len(activities)
        l6_tasks: list[dict[str, Any]] = []; l6_pending: list[str] = []; l6_report: dict[str, Any] = {}; seq = 0
        for act in activities:
            a_code = str(act.get("code") or ""); res = l6_by_code[a_code]; got = res["payload"]
            for t in got["l6_tasks"]:
                seq += 1; code = f"T{seq:02d}"
                task = dict(t); task["code"] = code; task["seq"] = seq; task["id"] = stable_id(pc, "l6", code)
                l6_tasks.append(task)
                if got.get("derivation") == "activity_driven_deterministic":
                    note = f"L6 {code} 由活动{act.get('code')}确定性细化：online/ai保守草案为否、知会与备注留空，需业务确认。"
                    if note not in l6_pending:
                        l6_pending.append(note)
            for x in got.get("assumptions_pending_confirmation") or []:
                if x not in l6_pending:
                    l6_pending.append(x)
            l6_report[a_code] = {"mode": res["mode"], "attempts": res["attempts"], "reason": res.get("reason", "")}
        l6 = {"schema": "flow.expert.staged-l6-tasks/1.0", "process_code": pc, "l6_tasks": l6_tasks,
              "assumptions_pending_confirmation": l6_pending}
        br = br_res["payload"]; attempts["business_rules"] = br_res["hist"]
        # Second wave: pending BI activities are split into independent field-level tasks.
        field_tasks: list[tuple[str, dict[str, Any], str]] = []
        pending_acts: dict[str, dict[str, Any]] = {}
        for act in activities:
            a_code = str(act.get("code") or "")
            if bi_results[a_code]["kind"] == "bi_pending":
                pending_acts[a_code] = act
                for fn in _l5_io_fields(act):
                    field_tasks.append((a_code, act, fn))
        if field_tasks:
            self._emit("bi_fieldwave_start", tasks=len(field_tasks), activities=len(pending_acts), workers=self.max_workers)

        def field_one(i: int, item: tuple[str, dict[str, Any], str]) -> tuple[str, str, dict[str, Any]]:
            a_code, act, fn = item
            key = content_fingerprint({"stage": "bi_field", "pc": pc, "acode": a_code, "activity_id": act.get("id"),
                                       "field": fn, "research": bi_research, "model_fp": self.model_fp, "v": 4})
            cached = cached_get(key)
            if cached is not None:
                self._emit("bi_field_done", activity=a_code, field=fn, mode="cached")
                return a_code, fn, cached
            self._emit("bi_field_start", activity=a_code, field=fn)
            original_io = f"原L5输入：{' || '.join(act.get('inputs') or [])}\n原L5输出：{' || '.join(act.get('outputs') or [])}"
            mini = {**act, "inputs": [f"L5字段合同｜类型：表单｜字段：{fn}｜说明：来自该活动L5输入输出字段并集"], "outputs": [],
                    "description": str(act.get("description") or "") + "\n" + original_io}
            out = extract_bi_items_fieldwise(self.completion_fn, self.index, pc, mini, research_context=bi_research,
                                              max_attempts=min(2, self.max_attempts))
            if len(out.get("bi_items") or []) != 1:
                raise StagedGenerationError("BI单字段任务必须返回恰好1字段", code="G3_BI_FIELDWISE_INVALID")
            single = out["bi_items"][0]; cached_put(key, single)
            self._emit("bi_field_done", activity=a_code, field=fn, mode="model")
            return a_code, fn, single

        field_results = self._parallel_collect(field_tasks, field_one, deadline, "BI字段级并行回退")
        by_act_fields: dict[str, dict[str, dict[str, Any]]] = {}
        for a_code, fn, single in field_results:
            by_act_fields.setdefault(a_code, {})[fn] = single
        for a_code, act in pending_acts.items():
            items_order = _l5_io_fields(act)
            got_fields = by_act_fields.get(a_code, {})
            to_items = [got_fields[f] for f in items_order if f in got_fields]
            if len(to_items) != len(items_order):
                raise StagedGenerationError("BI字段级回退未完整覆盖L5字段", code="G3_BI_L5_IO_FIELD_UNCOVERED",
                                            detail={"activity": a_code, "missing": [f for f in items_order if f not in got_fields]})
            payload = {"schema": "flow.expert.staged-bi-items/1.0", "process_code": pc, "bi_items": to_items,
                       "assumptions_pending_confirmation": [], "derivation": "fieldwise_parallel"}
            bi_results[a_code] = {"kind": "bi", "activity": a_code, "mode": "fieldwise_parallel", "payload": payload,
                                  "hist": bi_results[a_code].get("hist", [])}
        bi_seq = [bi_results[str(a.get("code") or "")] for a in activities]
        bi_items: list[dict[str, Any]] = []; bi_pending: list[str] = []; bi_report: dict[str, Any] = {}; bseq = 0
        for res in bi_seq:
            got = res["payload"]
            if len(got.get("bi_items") or []) > 4:
                raise StagedGenerationError("BI每活动最多4个关键业务字段", code="G3_BI_TOO_MANY",
                                            detail={"activity": res.get("activity"), "count": len(got.get("bi_items") or [])})
            for b in got["bi_items"]:
                bseq += 1; item = dict(b); item["seq"] = bseq; item["id"] = stable_id(pc, "bi", str(bseq)); bi_items.append(item)
            for x in got.get("assumptions_pending_confirmation") or []:
                if x not in bi_pending:
                    bi_pending.append(x)
            bi_report[str(res["activity"])] = {"mode": res["mode"], "attempts": len(res["hist"]), "fields": len(got["bi_items"])}
        bi = {"schema": "flow.expert.staged-bi-items/1.0", "process_code": pc, "bi_items": bi_items, "assumptions_pending_confirmation": bi_pending}
        attempts["l6_per_activity"] = l6_report; attempts["bi_per_activity"] = bi_report
        self._emit("stage3_done", l6=len(l6_tasks), rules=len(br["business_rules"]), bi=len(bi_items),
                   elapsed=round(stage_budget - (deadline - time.monotonic()), 2))
        return {"attempts": attempts, "parts": {"l6": l6, "bi": bi, "business_rules": br}}

    def run(self, store: StagedArtifactStore, *, template_fp: str = "") -> dict[str, Any]:
        s1_fp = content_fingerprint({"index_sha256": self.index.get("index_sha256"), "stage": "stage1_l5", "v": 10})
        s1 = store.get_fresh("stage1_l5", inputs_fp=s1_fp, research_fp="", template_fp=template_fp, model_fp=self.model_fp)
        c1 = s1 is not None
        if s1 is None:
            s1 = self.build_stage1(); store.put("stage1_l5", s1, inputs_fp=s1_fp, template_fp=template_fp, model_fp=self.model_fp)
        s2_fp = content_fingerprint({"stage1_output": content_fingerprint(s1), "stage": "stage2_semantics", "v": 3})
        s2 = store.get_fresh("stage2_semantics", inputs_fp=s2_fp, research_fp="", template_fp=template_fp, model_fp=self.model_fp)
        c2 = s2 is not None
        if s2 is None:
            s2 = self.build_stage2(s1); store.put("stage2_semantics", s2, inputs_fp=s2_fp, template_fp=template_fp, model_fp=self.model_fp)
        research_fp = content_fingerprint(self.research_by_purpose)
        s3_fp = content_fingerprint({"stage1_output": content_fingerprint(s1), "stage2_output": content_fingerprint(s2),
                                     "stage": "stage3_support", "v": 7})
        s3 = store.get_fresh("stage3_support", inputs_fp=s3_fp, research_fp=research_fp, template_fp=template_fp, model_fp=self.model_fp)
        c3 = s3 is not None
        if s3 is None:
            s3 = self.build_stage3(s1, s2, store=store); store.put("stage3_support", s3, inputs_fp=s3_fp, research_fp=research_fp, template_fp=template_fp, model_fp=self.model_fp)
        p1 = s1["parts"]; p2 = s2["parts"]; p3 = s3["parts"]
        candidate = assemble_staged_candidate(skeleton=p1["skeleton"], roles_part=p2.get("roles", p1["roles"]), activities_part=p1["activities"],
            scenes_part=p1["scenes"], kcps_part=p2["kcps"], ppis_part=p2["ppis"], metrics_part=p2["metrics"],
            l6_part=p3["l6"], bi_part=p3["bi"], br_part=p3["business_rules"],
            flow_part=p2.get("flow", p1.get("flow")))
        evaluation = evaluate_staged_candidate(candidate["candidate"])
        return {"ok": evaluation["ok"], "candidate": candidate, "evaluation": evaluation,
                "cached": {"stage1_l5": c1, "stage2_semantics": c2, "stage3_support": c3},
                "attempts": {"stage1": s1["attempts"], "stage2": s2["attempts"], "stage3": s3["attempts"]},
                "stage_output_fingerprints": {"stage1_l5": content_fingerprint(s1), "stage2_semantics": content_fingerprint(s2), "stage3_support": content_fingerprint(s3)},
                "staged_only": True, "applied": False, "delivered": False}


__all__ = ["StagedFlowCompiler"]
