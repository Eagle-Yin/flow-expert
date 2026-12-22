"""Human-AI collaboration sync engine (PRD v4.3, D12).

Real, bounded sync write-back on a testbed copy:

  evidence channel   : capture_snapshot (doc revision + blocks projection +
                       tables + values + content-derived table revisions)
                       -> StructuralDiff -> block-level doc diff -> ChangeSet
  intent channel     : structured hint claims checked against observed
                       evidence (confirmed / hint_unmatched / hint_conflict /
                       ambiguous); online evidence is authoritative
  merge              : observed edits are merged into the FlowModel
                       (scene columns/rows/marks/roles, support tab cells,
                       doc table cells), with role-rename and activity-delete
                       cascades, field-edit downstream reconciliation and
                       NeedsReview for ambiguity / low confidence
  rebuild            : doc four tables via doc_writer, support tabs via
                       projector + write_executor, scene derived cells only
                       (user-edited scene cells are never rewritten),
                       optional diagram recompile via flow_engine_fork
  audit              : hash-chained ChangeLog (change_log.py), entity
                       registry UUID + aliases, rollback of AI-derived writes
                       only (new revision, user text kept), deterministic
                       replay

The module never touches production / templates / canonical copies by itself;
callers pass the tokens of a fresh testbed copy.
"""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .change_log import (
    GENERATOR,
    SPEC_VERSION,
    EntityRegistryStore,
    append_entry,
    find_entry,
    read_entries,
    verify_chain,
)
from .closure_adapter import adapt_write_plan
from .doc_writer import (
    DOC_KINDS,
    DocTableWriter,
    build_doc_table_plan,
    execute_doc_plan,
    read_doc_document,
)
from .feishu_online import block_text
from .flow_engine_fork import compile_and_run
from .model import FlowModel, Scene, SceneColumn
from .support_format import TAB_BI, TAB_L6, TAB_BR
from .projector import classify_support_tab, build_write_plan, _doc_field_rows, _lookups, _resolve_activity, _resolve_l6
from .schema_guard import SchemaPolicy, capture_schema, col_letter, compare_schema, normalize_header
from .sync import (
    StructuralDiff,
    _now_iso,
    build_noop_receipt,
    capture_snapshot,
    normalize_tokens,
    project_doc_blocks,
    save_snapshot,
)
from .write_executor import WritePlan, execute_plan, load_state, readback_content_hash, save_state

SYNC_APPLY_SCHEMA = "flow-expert.sync.apply-result/1.0"
SYNC_MODEL_STATE_SCHEMA = "flow-expert.sync.model-state/1.0"

_ACTIVITY_HEADER_RE = re.compile(r"^\s*([0-9A-Za-z]+)[\s\u3000]+(.+?)\s*$")
_RULE_SCOPE = "规则"
_MAX_CASCADE_SAMPLES = 8


def _canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha(obj: Any) -> str:
    return hashlib.sha256(_canon(obj).encode("utf-8")).hexdigest()


def _clean(value: Any) -> str:
    return "" if value is None else str(value)


def _norm(value: Any) -> str:
    return re.sub(r"\s+", "", _clean(value)).casefold()


def _is_mark(value: Any) -> bool:
    return _clean(value).replace("\ufe0f", "").strip() in {"✔", "√", "✓"}


def _cell(matrix: Iterable[Iterable[Any]] | None, row: int, col: int) -> str:
    rows = list(matrix or [])
    if row < 0 or row >= len(rows):
        return ""
    r = list(rows[row] or [])
    if col < 0 or col >= len(r):
        return ""
    return _clean(r[col])


def _deep_replace(obj: Any, old: str, new: str, path: str = "", changed: list[dict[str, Any]] | None = None,
                  skip_keys: tuple[str, ...] = ("provenance", "extras", "id", "aliases", "sha256", "source")) -> Any:
    """Recursively replace literal substring ``old`` with ``new`` in data fields."""
    if changed is None:
        changed = []
    if isinstance(obj, str):
        if old and old in obj and old != new:
            # R36: guard already-renamed occurrences. If a field already contains
            # the full new name (e.g. "调入HRBP岗") and new_name extends old_name
            # ("调入HRBP"+"岗"), a plain replace would double the suffix ("岗岗").
            # Mask existing new-name occurrences first, replace remaining old names,
            # then restore masked new names.
            token = "\x00__ROLE_NEW__\x00"
            masked = obj.replace(new, token) if new else obj
            if old in masked:
                new_val = masked.replace(old, new).replace(token, new)
                changed.append({"path": path, "before": obj, "after": new_val})
                return new_val
            return obj
        return obj
    if isinstance(obj, list):
        return [_deep_replace(v, old, new, f"{path}[{i}]", changed, skip_keys) for i, v in enumerate(obj)]
    if isinstance(obj, dict):
        return {k: (v if k in skip_keys else _deep_replace(v, old, new, f"{path}.{k}", changed, skip_keys))
                for k, v in obj.items()}
    if dataclasses.is_dataclass(obj):
        for f in dataclasses.fields(obj):
            if f.name in skip_keys:
                continue
            old_val = getattr(obj, f.name)
            new_val = _deep_replace(old_val, old, new, f"{path}.{f.name}", changed, skip_keys)
            if new_val is not old_val:
                try:
                    setattr(obj, f.name, new_val)
                except Exception:  # noqa: BLE001
                    pass
        return obj
    return obj


def _walk_strings(obj: Any, path: str = "", out: list[dict[str, Any]] | None = None,
                  skip_keys: tuple[str, ...] = ("provenance", "extras", "id", "aliases", "sha256", "source")) -> list[dict[str, Any]]:
    if out is None:
        out = []
    if isinstance(obj, str):
        if obj.strip():
            out.append({"path": path, "text": obj})
        return out
    if isinstance(obj, list):
        for i, v in enumerate(obj):
            _walk_strings(v, f"{path}[{i}]", out, skip_keys)
        return out
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in skip_keys:
                continue
            _walk_strings(v, f"{path}.{k}", out, skip_keys)
        return out
    if dataclasses.is_dataclass(obj):
        for f in dataclasses.fields(obj):
            if f.name in skip_keys:
                continue
            _walk_strings(getattr(obj, f.name), f"{path}.{f.name}", out, skip_keys)
        return out
    return out


def _find_token_occurrences(model: Any, tokens: Iterable[str], *, exclude_paths: Iterable[str] = ()) -> list[dict[str, Any]]:
    excl = set(exclude_paths)
    toks = [t for t in tokens if t]
    hits: list[dict[str, Any]] = []
    for item in _walk_strings(model):
        p = item["path"]
        if p in excl:
            continue
        for tok in toks:
            if tok in item["text"]:
                idx = item["text"].find(tok)
                snippet = item["text"][max(0, idx - 18): idx + len(tok) + 18]
                hits.append({"path": p, "token": tok, "snippet": snippet})
    return hits


# ---------------------------------------------------------------------------
# model state persistence
# ---------------------------------------------------------------------------


def _model_state_path(state_dir: Path) -> Path:
    return state_dir / "model_state.json"


def load_model_file(model_path: str | Path) -> FlowModel:
    from .loaders import from_flow2

    p = Path(model_path)
    if not p.is_file():
        raise FileNotFoundError(f"model file not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    sv = str(data.get("schema_version") or "")
    if sv.startswith("flow2-draft") or "definition_analysis" in data:
        return from_flow2(p)
    return FlowModel.from_json(p.read_text(encoding="utf-8"))


def _load_model_state(state_dir: Path, model_path: str | Path | None) -> tuple[FlowModel, int, str, str]:
    mpath = _model_state_path(state_dir)
    if mpath.is_file():
        st = json.loads(mpath.read_text(encoding="utf-8"))
        model = FlowModel.from_dict(st["model"])
        return model, int(st.get("model_revision") or 0), str(st.get("model_path") or model_path or ""), str(st.get("model_hash") or "")
    if not model_path:
        raise ValueError("model_path is required for the first sync of a state_dir")
    model = load_model_file(model_path)
    rev = int((model.summary() or {}).get("revision") or 0)
    return model, rev, str(model_path), _model_hash(model)


def _model_hash(model: Any) -> str:
    try:
        return str(model.content_hash())
    except Exception:  # noqa: BLE001
        d = model.to_dict() if hasattr(model, "to_dict") else {}
        d.pop("provenance", None)
        return _sha(d)


def _save_model_state(state_dir: Path, model: FlowModel, revision: int, model_path: str,
                      history_note: str = "") -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True)
    d = model.to_dict()
    try:
        d["revision"] = int(revision)
    except Exception:  # noqa: BLE001
        pass
    h = _model_hash(model)
    st = {"schema": SYNC_MODEL_STATE_SCHEMA, "model_revision": int(revision), "model_path": model_path,
          "model_hash": h, "updated_at": _now_iso(), "history_note": history_note, "model": d}
    tmp = _model_state_path(state_dir).with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, _model_state_path(state_dir))
    # model history for replay
    hist = state_dir / "model_history"
    hist.mkdir(exist_ok=True)
    (hist / f"rev{revision:04d}_{h[:12]}.json").write_text(
        json.dumps({"revision": int(revision), "model_hash": h, "model": d}, ensure_ascii=False), encoding="utf-8")
    return {"model_revision": int(revision), "model_hash": h}


# ---------------------------------------------------------------------------
# doc block-level diff
# ---------------------------------------------------------------------------


def doc_block_diff(before_blocks: Iterable[Mapping[str, Any]] | None,
                   after_blocks: Iterable[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Block-level diff between two ``project_doc_blocks`` projections.

    Returns added / removed / modified blocks with block_id, parent_id,
    position, block_type and exact text (additions/modifications carry text).
    """
    bb = [dict(b) for b in (before_blocks or []) if isinstance(b, Mapping)]
    ab = [dict(b) for b in (after_blocks or []) if isinstance(b, Mapping)]
    bmap = {str(b.get("block_id")): b for b in bb}
    amap = {str(b.get("block_id")): b for b in ab}
    # order index in after/before list for stable "position"
    bpos = {str(b.get("block_id")): i for i, b in enumerate(bb)}
    apos = {str(b.get("block_id")): i for i, b in enumerate(ab)}
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    modified: list[dict[str, Any]] = []
    for b in ab:
        bid = str(b.get("block_id"))
        if bid not in bmap:
            added.append({"block_id": bid, "parent_id": b.get("parent_id"), "block_type": b.get("block_type"),
                          "position": apos.get(bid), "index": b.get("index"), "text": b.get("text", "")})
        else:
            old = bmap[bid]
            if _clean(old.get("text")) != _clean(b.get("text")):
                modified.append({"block_id": bid, "parent_id": b.get("parent_id"), "block_type": b.get("block_type"),
                                 "position": apos.get(bid), "index": b.get("index"),
                                 "before": old.get("text", ""), "after": b.get("text", "")})
    for b in bb:
        bid = str(b.get("block_id"))
        if bid not in amap:
            removed.append({"block_id": bid, "parent_id": b.get("parent_id"), "block_type": b.get("block_type"),
                            "position": bpos.get(bid), "old_position": bpos.get(bid), "index": b.get("index"),
                            "text": b.get("text", "")})
    out = {
        "schema": "flow-expert.sync.doc-block-diff/1.0",
        "source": "self-stored snapshot blocks projection vs latest blocks read-back"
                  " (Feishu docx API exposes only current blocks; history fallback = stored snapshot)",
        "before_block_count": len(bb), "after_block_count": len(ab),
        "added_count": len(added), "removed_count": len(removed), "modified_count": len(modified),
        "added": added, "removed": removed, "modified": modified,
        "changed": bool(added or removed or modified),
    }
    out["diff_sha256"] = _sha({k: out[k] for k in ("added", "removed", "modified")})
    return out


# ---------------------------------------------------------------------------
# Structured intent parsing (dual channel)
# ---------------------------------------------------------------------------

_KIND_LABELS = {
    "activity_delete": "删除活动", "activity_rename": "活动改名/改号", "activity_add": "新增活动",
    "scene_rename": "场景改名", "role_rename": "角色改名", "checkmark": "勾选调整", "modify": "修改",
    "unknown": "未解析",
}


def parse_hint_claims(hint: str | None, model: Any) -> list[dict[str, Any]]:
    """Parse natural-language hint into structured EditIntent claims (rule based)."""
    if not hint or not str(hint).strip() or str(hint).strip().lower() in ("刷新", "refresh"):
        return []
    text = str(hint).strip()
    # clause split
    clauses = [c.strip() for c in re.split(
        r"[，,；;。\n]|并且|另外|同时|并把|再改|再把|另把|并(?=删除|改|新增|添加|调整|勾选|修改|移除|把)", text)
        if c.strip()]
    acts_by_code = {str(a.code): a for a in getattr(model, "activities", []) or []}
    acts_by_name = {_norm(a.name): a for a in getattr(model, "activities", []) or []}
    roles = list(getattr(model, "roles", []) or [])
    scenes = list(getattr(model, "scenes", []) or [])
    claims: list[dict[str, Any]] = []
    for raw in clauses:
        c = raw.strip()
        c2 = c
        for pref in ("我把", "我", "帮忙把", "把", "请把", "已将", "已经", "刚把", "用户"):
            if c2.startswith(pref):
                c2 = c2[len(pref):].strip()
        if not c2:
            continue
        claim: dict[str, Any] = {"raw": raw, "kind": "unknown", "target": "", "new_value": "",
                                 "target_kind": "", "confidence": 0.0}
        quoted = re.findall(r"[「『\"'‘“]([^」』\"'’”]+)[」』\"'’”]", c2)
        # role rename
        m_role = re.search(r"角色[^，。；]*?(?:改名|改为|改成|重命名为|名称改为|名为)\s*[「『\"']?([^」』\"'，。；]+)", c2)
        m_role2 = re.search(r"([\u4e00-\u9fa5A-Za-z0-9]{2,20}?)(?:角色)?(?:改名|重命名|改称|改为|改成)(?:为)?\s*[「『\"']?([\u4e00-\u9fa5A-Za-z0-9]{2,30})", c2)
        if m_role or m_role2:
            oldn = ""
            newn = ""
            if m_role2:
                oldn = m_role2.group(1).replace("角色", "").strip()
                for pref in ("把", "将", "这个", "给"):
                    if oldn.startswith(pref):
                        oldn = oldn[len(pref):]
                newn = re.split(r"并|另|再|同时|，|,|。|；|;", m_role2.group(2))[0].replace("角色", "").strip()
            target_role = next((r for r in roles if oldn and _norm(r.name) == _norm(oldn)), None)
            if target_role is None:
                target_role = next((r for r in roles if _norm(r.name) in _norm(c2) and _norm(r.name) != _norm(newn)), None)
            if target_role is not None and not newn and m_role:
                newn = re.split(r"并|另|再|同时|，|,|。|；|;", m_role.group(1))[0].strip()
            if target_role is not None and newn and _norm(newn) != _norm(target_role.name):
                claim = {"raw": raw, "kind": "role_rename", "target": target_role.name,
                         "target_kind": "role", "new_value": newn, "confidence": 0.9}
                claims.append(claim)
                continue
        # scene rename
        if ("场景" in c2 or any(_norm(s.name) in _norm(c2) for s in scenes)) and re.search(r"改名|重命名|名称改为|名称改成|名改为|改为|改成", c2):
            target_scene = next((s for s in scenes if _norm(s.name) in _norm(c2) or str(s.code) in c2
                                 and (_norm(s.name) in _norm(c2))), None)
            if target_scene is None:
                # explicit old name inside quotes
                for q in quoted:
                    target_scene = next((s for s in scenes if _norm(s.name) == _norm(q)), None)
                    if target_scene:
                        break
            newv = ""
            mnew = re.search(r"(?:改名|重命名|名称改为|名称改成|名改为|改为|改成)(?:为)?\s*[「『\"']?([^」』\"'，。；]+)", c2)
            if mnew:
                newv = mnew.group(1).strip()
                if target_scene is not None and newv in (target_scene.name,):
                    newv = ""
            if quoted and (target_scene is None or quoted[-1] != target_scene.name):
                newv = quoted[-1]
            if target_scene is not None or newv:
                claim = {"raw": raw, "kind": "scene_rename",
                         "target": target_scene.name if target_scene is not None else "",
                         "target_kind": "scene", "new_value": newv,
                         "confidence": 0.85 if (newv and target_scene is not None) else 0.5}
                claims.append(claim)
                continue
        # activity delete
        m_del = re.search(r"(?:删除|删了|删掉|移除|去掉)\s*(?:了)?\s*(?:场景(?:清单|表)?\s*)?(?:中的|里的|的)?\s*(?:一个|某)?\s*(?:活动(?:列)?|列)?\s*([0-9]{2,4}|[A-Za-z]+\d+)", c2)
        m_del2 = re.search(r"(?:活动)?\s*([0-9]{2,4})\s*(?:被)?(?:删除|删了|删掉|移除)", c2)
        if re.search(r"删除|删了|删掉|移除|去掉", c2) and (m_del or m_del2):
            code = (m_del or m_del2).group(1)
            claim = {"raw": raw, "kind": "activity_delete", "target": code, "target_kind": "activity",
                     "new_value": "", "confidence": 0.9 if code in acts_by_code else 0.5}
            claims.append(claim)
            continue
        # activity rename / renumber
        if re.search(r"改名|改号为|改号|重命名|名称改为|名称改成|名改为|改为|改成|改了.{1,12}名称", c2) and (
                "活动" in c2 or any(code in c2 for code in acts_by_code) or any(_norm(a.name) in _norm(c2) for a in acts_by_code.values())):
            target_act = None
            for q in quoted:
                target_act = next((a for a in acts_by_code.values() if _norm(a.name) == _norm(q)), None)
                if target_act:
                    break
            if target_act is None:
                for code, a in acts_by_code.items():
                    if code in c2 and not re.search(rf"(?:改为|改成|改号为|改名)\s*{re.escape(code)}\b", c2):
                        target_act = a
                        break
                if target_act is None:
                    for code, a in acts_by_code.items():
                        if _norm(a.name) in _norm(c2):
                            target_act = a
                            break
            m_new = re.search(r"(?:改号为|改号为|改号|改名|重命名为|名称改为|名称改成|名改为|改为|改成)(?:为)?\s*[「『\"']?([^」』\"'，。；]+)", c2)
            if not m_new:
                m_new = re.search(r"改了\s*[0-9]{2,4}\s*的?名称(?:为|成|改为)?\s*[「『\"']?([^」』\"'，。；]+)", c2)
            newv = m_new.group(1).strip() if m_new else ""
            if quoted:
                newv = quoted[-1]
            if target_act is not None:
                claim = {"raw": raw, "kind": "activity_rename", "target": target_act.code,
                         "target_kind": "activity", "old_name": target_act.name,
                         "new_value": newv, "confidence": 0.85 if newv else 0.4}
                claims.append(claim)
                continue
        # add activity / scene
        if re.search(r"新增|添加|加了|加一列|加一", c2):
            code = ""
            mc = re.search(r"(?:新增|添加|加了|加一列|加一)[^\d]{0,8}([0-9]{2,4})", c2) or re.search(r"([0-9]{2,4})", c2)
            if mc:
                code = mc.group(1)
            kind = "activity_add" if ("活动" in c2 or "列" in c2 or code) and "场景" not in c2 else "scene_add"
            claim = {"raw": raw, "kind": kind, "target": code, "target_kind": "activity" if kind == "activity_add" else "scene",
                     "new_value": " ".join(quoted) if quoted else "", "confidence": 0.7}
            if kind == "activity_add":
                anc = re.search(r"在\s*([0-9A-Za-z_]+)\s*(?:和|与|至|到)\s*([0-9A-Za-z_]+)\s*之间", c2)
                if not anc:
                    anc = re.search(r"([0-9A-Za-z_]+)\s*(?:→|->)\s*[0-9]{2,4}\s*(?:→|->)\s*([0-9A-Za-z_]+)", c2)
                if anc:
                    claim["flow_anchors"] = {"after": anc.group(1), "before": anc.group(2)}
            claims.append(claim)
            continue
        # checkmark
        if "勾选" in c2 or "勾" in c2:
            claim = {"raw": raw, "kind": "checkmark", "target": c2, "target_kind": "scene",
                     "new_value": "取消" if "取消" in c2 else "勾选", "confidence": 0.6}
            claims.append(claim)
            continue
        # generic modify
        if re.search(r"改了|修改|调整|变了", c2):
            claim = {"raw": raw, "kind": "modify", "target": c2, "target_kind": "", "new_value": "",
                     "confidence": 0.4}
            claims.append(claim)
            continue
        claim["raw"] = raw
        claims.append(claim)
    return claims


def evaluate_claims(claims: list[dict[str, Any]], changes: list[dict[str, Any]], model: Any,
                    hint: str | None) -> dict[str, Any]:
    """Check each structured claim against observed online changes."""
    out_claims: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    codes = {str(a.code): a for a in getattr(model, "activities", []) or []}
    names = {_norm(a.name): a for a in getattr(model, "activities", []) or []}
    scenes = {_norm(s.name): s for s in getattr(model, "scenes", []) or []}

    def has_change(pred) -> list[dict[str, Any]]:
        return [c for c in changes if pred(c)]

    any_conflict = False
    any_unmatched = False
    for cl in claims:
        kind = cl.get("kind")
        raw = cl.get("raw", "")
        target = str(cl.get("target") or "")
        newv = str(cl.get("new_value") or "")
        status = "unmatched"
        evidence: list[dict[str, Any]] = []
        if kind == "activity_delete":
            evidence = has_change(lambda c: c.get("type") in ("scene_column_removed", "activity_removed")
                                  and (target in str(c.get("header") or "") or target == str(c.get("activity_code") or "")))
            if evidence:
                status = "confirmed"
            elif target in codes:
                status = "contradicted"
            else:
                status = "unmatched"
        elif kind == "activity_rename":
            old_code = target
            old_name = cl.get("old_name", "")
            evidence = [c for c in changes if c.get("type") in ("scene_column_renamed",)
                        and (old_code and old_code in str(c.get("before") or ""))
                        and (not newv or normalize_header([newv])[0] in str(c.get("after") or "")
                             or newv.split()[0] in str(c.get("after") or "")
                             or newv in str(c.get("after") or ""))]
            if not evidence and old_name:
                evidence = [c for c in changes if c.get("type") == "scene_column_renamed"
                            and old_name in str(c.get("before") or "")]
            if evidence:
                status = "confirmed"
            elif old_code in codes or _norm(old_name) in names:
                status = "unmatched"
            else:
                status = "unmatched"
        elif kind == "scene_rename":
            evidence = [c for c in changes if c.get("type") == "scenario_renamed"
                        and (_norm(target) in _norm(c.get("before")) or _norm(target) in _norm(c.get("scenario")))]
            if not evidence and newv:
                evidence = [c for c in changes if c.get("type") == "scenario_renamed"
                            and _norm(newv) == _norm(c.get("after"))]
            if evidence:
                status = "confirmed"
            elif not target and not any(c.get("type") == "scenario_renamed" for c in changes):
                status = "contradicted"
            elif _norm(target) in scenes:
                status = "unmatched"
            else:
                status = "unmatched"
        elif kind == "role_rename":
            roles_by_name = {_norm(r.name): r for r in getattr(model, "roles", []) or []}
            evidence = [c for c in changes if c.get("type") == "doc_cell_changed"
                        and _norm(c.get("header")) == _norm("角色名称")
                        and (not newv or _norm(c.get("after")) == _norm(newv))
                        and (_norm(target) == _norm(c.get("before")) or _norm(target) in roles_by_name)]
            if evidence:
                status = "confirmed"
            elif _norm(target) in roles_by_name:
                status = "unmatched"
            else:
                status = "unmatched"
        elif kind == "activity_add":
            evidence = [c for c in changes if c.get("type") == "scene_column_added"
                        and (not target or target in str(c.get("header") or ""))]
            status = "confirmed" if evidence else "unmatched"
        elif kind == "checkmark":
            evidence = has_change(lambda c: c.get("type") == "checkmark_toggled")
            status = "confirmed" if evidence else "unmatched"
        elif kind == "modify":
            # generic modify: if there is any observed change mentioning the raw text tokens, confirmed
            evidence = [c for c in changes if c.get("type") not in ("doc_revision_changed", "doc_text_changed")]
            status = "confirmed" if evidence and len(claims) == 1 else "unmatched"
        else:
            status = "unmatched"
        rec = dict(cl)
        rec["status"] = status
        rec["evidence"] = [{"type": c.get("type"), "scope": c.get("scope"), "message": c.get("message")}
                           for c in evidence[:5]]
        out_claims.append(rec)
        if status == "contradicted":
            any_conflict = True
            needs_review.append({
                "type": "hint_conflict", "scope": "intent", "claim": rec,
                "message": f"用户提示与线上证据冲突：「{raw}」在线上未被证实（{_KIND_LABELS.get(kind, kind)} {target}），以线上事实为准，不覆盖",
                "online_authoritative": True,
            })
        elif status in ("unmatched", "ambiguous"):
            any_unmatched = True
            needs_review.append({
                "type": "hint_unmatched", "scope": "intent", "claim": rec,
                "message": f"提示未在线上找到依据：「{raw}」未被应用（不按提示强改线上）",
            })
        elif kind == "unknown":
            needs_review.append({"type": "intent_unparsed", "scope": "intent", "claim": rec,
                                 "message": f"提示无法解析为结构化操作：「{raw}」→ NeedsReview，不猜测"})
    return {
        "hint": hint, "provided": bool(hint and str(hint).strip() and str(hint).strip().lower() not in ("刷新", "refresh")),
        "claims": out_claims,
        "hint_conflict": any_conflict,
        "hint_unmatched": any_unmatched,
        "needs_review": needs_review,
        "online_authoritative": True,
    }


# ---------------------------------------------------------------------------
# Model merge
# ---------------------------------------------------------------------------


def _activity_from_header(header: str) -> tuple[str, str]:
    h = _clean(header).strip()
    m = _ACTIVITY_HEADER_RE.match(h)
    if m:
        return m.group(1), m.group(2).strip()
    return "", h


def _new_entity_id(model: Any, kind: str, code: str, name: str, seed: str) -> str:
    ns = str(getattr(getattr(model, "process", None), "code", "") or (model.summary() or {}).get("id_namespace") or "flow")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"flow-expert-sync:{ns}:{kind}:{code}:{name}:{seed}"))


def _wire_new_activity_edges(model: Any, act: Any, *, anchors: Mapping[str, Any] | None = None,
                             seed: str = "") -> dict[str, Any]:
    """Connect a new activity node into the flow graph (split one existing edge)."""
    from .model import FlowEdge

    prev_code = str((anchors or {}).get("after") or "")
    next_code = str((anchors or {}).get("before") or "")
    edge = None
    if prev_code and next_code:
        edge = next((e for e in model.flow_edges
                     if e.source_node_id == prev_code and e.target_node_id == next_code), None)
    if edge is None and prev_code:
        edge = next((e for e in model.flow_edges
                     if e.source_node_id == prev_code and e.kind == "sequence"), None)
    if edge is None:
        act_nodes = [n.node_id for n in model.flow_nodes if n.kind == "activity" and n.node_id != act.code]
        last = act_nodes[-1] if act_nodes else None
        if last:
            edge = next((e for e in model.flow_edges
                         if e.source_node_id == last and e.kind == "end"), None)
            if edge is None:
                edge = next((e for e in model.flow_edges
                             if e.source_node_id == last and e.kind == "sequence"), None)
    if edge is None:
        end_ids = {n.node_id for n in model.flow_nodes if n.kind == "end"}
        edge = next((e for e in model.flow_edges if e.kind == "end" and e.target_node_id in end_ids), None)
    if edge is None:
        return {"wired": False, "reason": "no_splittable_edge"}
    prev, nxt = edge.source_node_id, edge.target_node_id
    kind = edge.kind
    model.flow_edges.remove(edge)
    first_kind = "sequence" if kind in ("end", "terminate", "return") else kind
    e1 = FlowEdge(id=_new_entity_id(model, "flow_edge", f"{edge.code}A", act.code, seed),
                  code=f"{edge.code}A", source_node_id=prev, target_node_id=act.code, kind=first_kind,
                  condition=edge.condition, label=edge.label, aliases=[],
                  provenance={"source": "sync_new_activity_edge", "split_of": edge.code, "split_role": "in",
                              "original_kind": kind, "original_condition": edge.condition,
                              "original_label": edge.label})
    e2 = FlowEdge(id=_new_entity_id(model, "flow_edge", f"{edge.code}B", act.code, seed),
                  code=f"{edge.code}B", source_node_id=act.code, target_node_id=nxt,
                  kind=kind if kind in ("end", "terminate") else "sequence",
                  condition="经新增活动审核通过后继续", label="通过", aliases=[],
                  provenance={"source": "sync_new_activity_edge", "split_of": edge.code, "split_role": "out",
                              "original_kind": kind, "original_condition": edge.condition,
                              "original_label": edge.label})
    model.flow_edges.extend([e1, e2])
    return {"wired": True, "split_edge": edge.code, "from": prev, "via": act.code, "to": nxt,
            "new_edges": [e1.code, e2.code]}


def _scene_field_for_header(header: str) -> str | None:
    h = _norm(header)
    table = {
        _norm("流程场景名称"): "name", _norm("场景名称"): "name", _norm("上游触发业务"): "trigger",
        _norm("触发业务"): "trigger", _norm("审批路径"): "approval_route",
        _norm("是否跨层级"): "cross_level", _norm("跨层级"): "cross_level",
        _norm("场景要素"): "criteria", _norm("适用条件"): "criteria", _norm("适用范围"): "criteria",
        _norm("备注"): "example", _norm("示例"): "example", _norm("序号"): "seq",
    }
    return table.get(h)


def _scenario_business_text(scenes: list[Any], codes: list[str]) -> str:
    """Render L6 business scenario text for a set of scenario codes."""
    chosen = [s for s in scenes if s.code in codes]
    if not chosen:
        return ""
    texts = [f"{s.code} {s.name}" for s in chosen]
    return "\u3001".join(texts)


def _recompute_scene_derived(model: Any) -> None:
    scenes = list(getattr(model, "scenes", []) or [])
    acts = list(getattr(model, "activities", []) or [])
    for s in scenes:
        s.declared_activity_refs = list(s.activity_refs or [])
    for a in acts:
        refs = [s.id for s in scenes if a.id in (s.activity_refs or [])]
        a.scenario_refs = refs
    for t in list(getattr(model, "l6_tasks", []) or []):
        act = next((a for a in acts if a.id == t.l5_ref), None)
        if act is None:
            continue
        old_codes = []
        for s in scenes:
            if s.id in (t.scenario_refs or []):
                old_codes.append(s.code)
        new_codes = []
        for s in scenes:
            if s.id in (act.scenario_refs or []) and s.id not in (t.scenario_refs or []):
                new_codes.append(s.code)
        # keep only activity-applicable scenes; recompute when the set changed
        target_ids = [s.id for s in scenes if s.id in (act.scenario_refs or [])]
        # L6 task may be restricted to a subset of activity scenes in some models; only refresh when activity tick set changed
        changed = False
        old_act_codes = getattr(t, "extras", {}).get("_sync_prev_activity_scene_codes") if isinstance(getattr(t, "extras", None), dict) else None
        # simpler: if any scenario that had this task toggled or any new applies, refresh to activity's full set
        t_codes = [s.code for s in scenes if s.id in (t.scenario_refs or [])]
        full_codes = [s.code for s in scenes if s.id in (act.scenario_refs or [])]
        if set(t_codes) != set(full_codes):
            # only refresh if the difference is due to a tick change (best effort)
            t.scenario_refs = target_ids
            sep = "；" if "；" in str(getattr(t, "business_scenario", "") or "") else "、"
            t.business_scenario = sep.join(f"{s.code} {s.name}" for s in scenes if s.id in target_ids)
            changed = True
        if changed and isinstance(getattr(t, "extras", None), dict):
            t.extras.pop("_sync_prev_activity_scene_codes", None)


def merge_observed_edits(
    model: FlowModel,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    changeset: Mapping[str, Any],
    *,
    registry: EntityRegistryStore,
    hint_result: Mapping[str, Any] | None = None,
    block_diff: Mapping[str, Any] | None = None,
    seed: str = "",
) -> dict[str, Any]:
    """Merge observed online edits into ``model`` (in place). Returns merge report."""
    edits: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    cascades: list[dict[str, Any]] = []
    protected_scene_cells: list[list[int]] = []
    changes = list(changeset.get("changes") or [])
    hint_claims = list((hint_result or {}).get("claims") or [])
    bvals = (before.get("values") or {})
    avals = (after.get("values") or {})
    bsc = bvals.get("scene") or {}
    asc = avals.get("scene") or {}
    bmat = [[_clean(x) for x in (r or [])] for r in (bsc.get("values") or [])]
    amat = [[_clean(x) for x in (r or [])] for r in (asc.get("values") or [])]
    a_header = normalize_header(amat[1] if len(amat) > 1 else [])
    b_header = normalize_header(bmat[1] if len(bmat) > 1 else [])

    def add_edit(**kw: Any) -> None:
        edits.append(kw)

    # -------- Phase 0: explicit ambiguity detection (renumber vs add) ----------
    added_headers = [c for c in changes if c.get("type") == "scene_column_added" and c.get("is_activity_col")]
    renamed_headers = [c for c in changes if c.get("type") == "scene_column_renamed" and c.get("is_activity_col")]
    ambiguous_renames: set[int] = set()
    for rn in renamed_headers:
        old_code, old_name = _activity_from_header(str(rn.get("before") or ""))
        new_code, new_name = _activity_from_header(str(rn.get("after") or ""))
        if not new_code:
            continue
        new_code_taken = any(a.code == new_code and a.code != old_code for a in model.activities)
        new_code_added = any(_activity_from_header(str(ad.get("header") or ""))[0] == new_code for ad in added_headers)
        if new_code_taken or new_code_added:
            # hint disambiguation: explicit "把<old>改号<new>"
            disamb = [c for c in hint_claims if c.get("kind") == "activity_rename"
                      and str(c.get("target")) == old_code and new_code in str(c.get("new_value") or "")
                      and c.get("status") == "confirmed"]
            if disamb:
                continue
            ambiguous_renames.add(int(rn.get("column") or 0))
            needs_review.append({
                "type": "ambiguous_entity_change", "scope": "scene", "row": rn.get("row"), "column": rn.get("column"),
                "candidates": [{"kind": "renumber", "old_code": old_code, "new_code": new_code},
                               {"kind": "delete_plus_add", "removed_code": old_code, "added_code": new_code}],
                "message": (f"歧义：场景表列头「{rn.get('before')}」→「{rn.get('after')}」与新增/既有编号 {new_code} 冲突；"
                            "hint 未消歧 → NeedsReview，不猜测是改号还是删+增，保留用户表头原文"),
                "protected_cells": [[int(rn.get("row") or 2), int(rn.get("column") or 0)]],
            })
            protected_scene_cells.append([int(rn.get("row") or 2), int(rn.get("column") or 0)])

    # -------- Phase A: scene edits -------------------------------------------
    def _find_activity_by_header(header: str) -> Any | None:
        code, name = _activity_from_header(header)
        if code:
            hit = [a for a in model.activities if str(a.code) == code]
            if len(hit) == 1:
                return hit[0]
        if name:
            hit = [a for a in model.activities if _norm(a.name) == _norm(name)]
            if len(hit) == 1:
                return hit[0]
        return None

    # A1. column renames
    for ch in changes:
        if ch.get("type") != "scene_column_renamed" or not ch.get("is_activity_col"):
            continue
        if not str(ch.get("before") or "").strip() and not str(ch.get("after") or "").strip():
            continue
        if int(ch.get("column") or 0) in ambiguous_renames:
            continue
        old_h, new_h = str(ch.get("before") or ""), str(ch.get("after") or "")
        old_code, old_name = _activity_from_header(old_h)
        new_code, new_name = _activity_from_header(new_h)
        act = None
        if old_code:
            hit = [a for a in model.activities if str(a.code) == old_code]
            act = hit[0] if len(hit) == 1 else None
        if act is None and old_name:
            hit = [a for a in model.activities if _norm(a.name) == _norm(old_name)]
            act = hit[0] if len(hit) == 1 else None
        if act is None:
            needs_review.append({"type": "unmatched_entity", "scope": "scene",
                                 "message": f"列头改名 {old_h} → {new_h} 无法唯一匹配活动实体 → NeedsReview"})
            protected_scene_cells.append([int(ch.get("row") or 2), int(ch.get("column") or 0)])
            continue
        before_snapshot = {"code": str(act.code), "name": str(act.name)}
        new_c = new_code or str(act.code)
        new_n = new_name or str(act.name)
        # update code/name; allow combined "005 新名称"
        act.code = new_c
        act.name = new_n
        registry.rename(str(act.id), new_code=new_c, new_name=new_n, reason="scene_column_renamed")
        # update l6 task codes prefix and l5_name
        old_prefix = f"{old_code}-"
        for t in model.l6_tasks:
            if t.l5_ref == act.id:
                if old_prefix and str(t.code).startswith(old_prefix):
                    t.code = f"{new_c}-{str(t.code)[len(old_prefix):]}"
                t.l5_name = new_n
        for b in model.bi_items:
            if b.l5_ref == act.id:
                b.l5_name = new_n
        for k in model.kcps:
            if k.activity_ref == act.id:
                k.activity_name = new_n
        for node in model.flow_nodes:
            if node.activity_ref == act.id or str(node.node_id) == old_code:
                node.node_id = new_c
                node.name = new_n
        for e in model.flow_edges:
            if e.source_node_id == old_code:
                e.source_node_id = new_c
            if e.target_node_id == old_code:
                e.target_node_id = new_c
        for sc in getattr(model, "scene_columns", []) or []:
            if sc.activity_ref == act.id:
                sc.code = new_c
                sc.name = new_n
                sc.title = new_h
        add_edit(scope="scene", type="activity_renamed", target=act.id, before=before_snapshot,
                 after={"code": new_c, "name": new_n}, header_before=old_h, header_after=new_h,
                 row=ch.get("row"), column=ch.get("column"), letter=ch.get("letter"))

    # A2. columns added
    for ch in changes:
        if ch.get("type") != "scene_column_added" or not ch.get("is_activity_col"):
            continue
        header = str(ch.get("header") or "")
        if not header.strip():
            # blank grid columns grown by dimension add are not activities
            continue
        code, name = _activity_from_header(header)
        col = int(ch.get("column") or 0)
        if not code:
            needs_review.append({"type": "unparsed_activity_column", "scope": "scene",
                                 "message": f"新增活动列列头「{header}」无法解析出活动编号 → NeedsReview"})
            protected_scene_cells.append([2, col])
            continue
        # skip header covered by an accepted rename (code already exists -> handled in rename to new code)
        if any(a.code == code for a in model.activities):
            # If an accepted rename targets this code, the existing activity is the renamed one; do not add duplicate.
            continue
        role_text = _cell(amat, 2, col - 1) if col >= 1 else ""
        # flow anchors from hint (e.g. 在005和006之间新增活动009)
        anchors = None
        for cl in hint_claims:
            if cl.get("kind") == "activity_add" and cl.get("flow_anchors"):
                if not code or code in str(cl.get("raw") or "") or code in str(cl.get("target") or "") or not cl.get("target"):
                    anchors = cl.get("flow_anchors")
        # auto-register an unknown responsibility role named by the new activity column
        auto_role = None
        if role_text and not _resolve_role_refs(model, role_text):
            from .model import Role

            codes = [str(r.code) for r in model.roles if str(r.code or "").strip()]
            if codes and all(c.isdigit() for c in codes):
                role_code = str(max(int(c) for c in codes) + 1)
            else:
                role_code = f"R{len(model.roles) + 1:02d}"
            role_id = _new_entity_id(model, "role", role_code, role_text, seed)
            auto_role = Role(id=role_id, code=role_code, name=role_text,
                             duties=[f"承担「{name}」活动的责任角色（协同同步随新增活动登记，具体职责待业务确认）。"],
                             positions=["待确认"], authorization_rules=[f"授权范围待业务确认：仅限与「{name}」相关的活动操作。"],
                             provenance={"source": "sync_new_activity_role", "activity_code": code})
            # place the new lane next to the activity it hands over to (keeps diagram routing clean)
            insert_at = len(model.roles)
            if anchors and anchors.get("before"):
                nxt_act = next((a for a in model.activities if a.code == str(anchors.get("before"))), None)
                if nxt_act is not None:
                    for rid in (nxt_act.role_refs or []):
                        idx = next((i for i, r in enumerate(model.roles) if r.id == rid), None)
                        if idx is not None:
                            insert_at = idx
                            break
            model.roles.insert(insert_at, auto_role)
            registry.ensure("role", role_id, code=role_code, name=role_text)
        new_id = _new_entity_id(model, "activity", code, name, seed)
        act = registry.ensure("activity", None, code=code, name=name, new_id_if_missing=True)
        # deterministic id for replay: override the random uuid generated by ensure
        if act.get("id") != new_id:
            rec = {"id": new_id, "kind": "activity", "code": code, "name": name,
                   "old_codes": [], "old_names": [], "aliases": [code, name], "status": "active",
                   "dynamic": True, "created_at": _now_iso(), "updated_at": _now_iso()}
            registry.entities.pop(act["id"], None)
            registry.entities[new_id] = rec
            act = rec
        from .model import Activity

        new_act = Activity(id=new_id, code=code, name=name, seq=len(model.activities) + 1,
                           role_text=role_text, role_refs=_resolve_role_refs(model, role_text),
                           description="", inputs=[], outputs=[],
                           scenario_refs=[], aliases=[], provenance={"source": "sync_new_activity_column",
                                                                      "header": header})
        new_act.trigger = ""
        model.activities.append(new_act)
        # scene columns (models that use explicit scene_columns)
        if len(getattr(model, "scene_columns", []) or []) > 0:
            model.scene_columns.append(SceneColumn(code=code, activity_ref=new_id, title=header, name=name,
                                                   role_text=role_text, provenance={"source": "sync_new_activity_column"}))
        # flow node for diagram recompile
        from .model import FlowNode

        model.flow_nodes.append(FlowNode(id=_new_entity_id(model, "flow_node", code, name, seed), node_id=code,
                                         kind="activity", name=name, role_text=role_text, activity_ref=new_id,
                                         kcp_ref="", kcp_flag=False, provenance={"source": "sync_new_activity_column"}))
        # wire the new node into the flow graph (anchor from hint or default: before END edge)
        wire = _wire_new_activity_edges(model, new_act, anchors=anchors, seed=seed)
        # scenario ticks from rows 4+
        for ridx in range(3, len(amat)):
            if col - 1 < len(amat[ridx]) and _is_mark(amat[ridx][col - 1]):
                s = _scene_at_row(model, ridx + 1)
                if s is not None and new_id not in s.activity_refs:
                    s.activity_refs.append(new_id)
                    if new_id not in (s.declared_activity_refs or []):
                        s.declared_activity_refs.append(new_id)
                new_act.scenario_refs.append(s.id) if s is not None else None
        registry.ensure("activity", new_id, code=code, name=name)
        add_edit(scope="scene", type="activity_added", target=new_id, code=code, name=name,
                 role_text=role_text, header=header, row=ch.get("row"), column=col, uuid=new_id,
                 flow_wire=wire, auto_role=(auto_role.name if auto_role is not None else None))
        # minimal L6 task + BI row for the new activity (clearly marked placeholders for business confirmation)
        from .model import L6Task, BiItem

        l6_code = f"{code}-01"
        l6_id = _new_entity_id(model, "l6_task", l6_code, name, seed)
        l6_task = L6Task(id=l6_id, code=l6_code, seq=len(model.l6_tasks) + 1, l5_ref=new_id, l5_name=name,
                         business_scenario="", scenario_refs=list(new_act.scenario_refs),
                         task_name=f"执行{name}", task_description=(
                             f"按「{name}」活动要求执行并留存业务记录与审计证据（协同同步为新活动生成的最小 L6 任务，具体步骤待业务确认）。"),
                         responsible_role_ref=(new_act.role_refs[0] if new_act.role_refs else ""),
                         responsible_role_text=role_text, notify_rule="无需知会", notify_role_refs=[],
                         notify_role_text="", online="是", ai="否", current_issue="",
                         design_suggestion="", remark="",
                         provenance={"source": "sync_new_activity_l6_placeholder"})
        model.l6_tasks.append(l6_task)
        registry.ensure("l6_task", l6_id, code=l6_code, name=l6_task.task_name)
        bi_seq = max([int(getattr(b, "seq", 0) or 0) for b in model.bi_items] + [0]) + 1
        bi_id = _new_entity_id(model, "bi_item", f"BI#{bi_seq}", name, seed)
        bi_row = BiItem(id=bi_id, seq=bi_seq, l5_ref=new_id, l5_name=name, page=f"{name}业务记录",
                        category="基本信息", field_name=f"{name}单据编号", field_desc=f"{name}业务单据唯一编号",
                        field_format="文本", editable="否", edit_method="不可编辑", required="是",
                        source_type="新增", source="系统生成", remark="",
                        provenance={"source": "sync_new_activity_bi_placeholder"})
        model.bi_items.append(bi_row)
        registry.ensure("bi_item", bi_id, code=f"BI#{bi_seq}", name=bi_row.field_name)
        needs_review.append({
            "type": "placeholder_derived_for_new_activity", "scope": "new_activity", "activity_id": new_id,
            "activity_code": code, "objects": ["role", "l6_task", "bi_item"],
            "role_created": bool(auto_role is not None), "l6_code": l6_code,
            "message": (f"新增活动 {code} {name}：已生成最小 L6 {l6_code}、最小 BI 占位行"
                        + (f"并登记新角色「{auto_role.name}」" if auto_role is not None else "")
                        + "（职责/授权/步骤为占位，待业务确认）→ 列待确认，不阻断主链"),
        })

    # A3. columns removed -> cascade delete activity
    for ch in changes:
        if ch.get("type") != "scene_column_removed" or not ch.get("is_activity_col"):
            continue
        header = str(ch.get("header") or "")
        if not header.strip():
            continue
        code, name = _activity_from_header(header)
        hits = [a for a in model.activities if (code and str(a.code) == code) or (name and _norm(a.name) == _norm(name))]
        if len(hits) != 1:
            # alias ambiguity
            res = registry.resolve("activity", code or name)
            alt = res.get("active", {}).get("id") if res.get("status") == "resolved" else None
            hits = [a for a in model.activities if a.id == alt] if alt else hits
        if len(hits) != 1:
            needs_review.append({"type": "ambiguous_activity_delete", "scope": "scene",
                                 "candidates": [a.code for a in hits],
                                 "message": f"删除活动列「{header}」匹配到 {len(hits)} 个活动实体 → NeedsReview，不猜测"})
            continue
        act = hits[0]
        cascade = _cascade_delete_activity(model, act, registry, reason="scene_column_removed", seed=seed)
        cascades.append(cascade)
        needs_review.extend(copy.deepcopy(cascade.get("needs_review") or []))
        add_edit(scope="scene", type="activity_removed", target=act.id, code=act.code, name=act.name,
                 header=header, row=ch.get("row"), column=ch.get("column"), cascade=cascade)

    # A4. role row (row 3) cell changes -> activity.role_text / role_refs
    for ch in changes:
        if ch.get("type") != "scene_role_changed":
            continue
        header = str(ch.get("header") or "")
        act = _find_activity_by_header(header)
        if act is None:
            needs_review.append({"type": "unmatched_scene_role_cell", "scope": "scene",
                                 "message": f"场景表第3行角色单元格「{header}」无法匹配活动 → 保留原文，NeedsReview"})
            continue
        old_text = str(ch.get("before") or "")
        new_text = str(ch.get("after") or "")
        act.role_text = new_text
        # resolve role refs by names (split by / 、 ,)
        parts = [p.strip() for p in re.split(r"[/、,，]", new_text) if p.strip()]
        refs = []
        for part in parts:
            rh = [r for r in model.roles if _norm(r.name) == _norm(part)]
            if len(rh) == 1:
                refs.append(rh[0].id)
        act.role_refs = refs
        for sc in getattr(model, "scene_columns", []) or []:
            if getattr(sc, "activity_ref", "") == act.id:
                sc.role_text = new_text
        # scene role_assignments on scenes
        for s in model.scenes:
            if act.id in (s.activity_refs or []):
                if isinstance(getattr(s, "role_assignments", None), dict):
                    s.role_assignments[act.id] = new_text
        add_edit(scope="scene", type="scene_role_edited", target=act.id, code=act.code,
                 before=old_text, after=new_text, row=3, column=ch.get("column"), header=header,
                 unknown_roles=[p for p in parts if not any(_norm(r.name) == _norm(p) for r in model.roles)])

    # A5. scenario renamed
    for ch in changes:
        if ch.get("type") != "scenario_renamed":
            continue
        old_name = str(ch.get("before") or "")
        new_name = str(ch.get("after") or "")
        sc_hits = [s for s in model.scenes if _norm(s.name) == _norm(old_name)]
        if len(sc_hits) != 1:
            row = int(ch.get("row") or 0)
            sc_hits = [s for s in model.scenes if s.seq == row - 3] if 0 < row - 3 <= len(model.scenes) else []
        if len(sc_hits) != 1:
            needs_review.append({"type": "unmatched_scenario_rename", "scope": "scene",
                                 "message": f"场景改名「{old_name}」→「{new_name}」无法唯一匹配场景 → NeedsReview"})
            continue
        s = sc_hits[0]
        s.name = new_name
        registry.rename(str(s.id), new_name=new_name, reason="scenario_renamed")
        for t in model.l6_tasks:
            if isinstance(getattr(t, "business_scenario", None), str) and old_name and old_name in t.business_scenario:
                t.business_scenario = t.business_scenario.replace(old_name, new_name)
        add_edit(scope="scene", type="scenario_renamed", target=s.id, code=s.code, before=old_name, after=new_name,
                 row=ch.get("row"), column=ch.get("column"), letter=ch.get("letter"))

    # A6. scene meta cell changes
    for ch in changes:
        if ch.get("type") != "cell_changed" or ch.get("kind") != "scene_meta":
            continue
        field = _scene_field_for_header(str(ch.get("header") or ""))
        if field is None:
            continue
        s = _scene_at_row(model, int(ch.get("row") or 0))
        if s is None:
            continue
        oldv, newv = str(ch.get("before") or ""), str(ch.get("after") or "")
        if field == "seq":
            try:
                s.seq = int(newv)
            except Exception:  # noqa: BLE001
                pass
        elif field == "name":
            s.name = newv
            registry.rename(str(s.id), new_name=newv, reason="scene_meta_name")
        else:
            setattr(s, field, newv)
        add_edit(scope="scene", type="scene_meta_edited", target=s.id, code=s.code, field=field,
                 header=ch.get("header"), row=ch.get("row"), column=ch.get("column"), letter=ch.get("letter"),
                 before=oldv, after=newv)

    # A7. checkmark toggles
    for ch in changes:
        if ch.get("type") != "checkmark_toggled":
            continue
        row = int(ch.get("row") or 0)
        s = _scene_at_row(model, row)
        if s is None:
            s_hit = [x for x in model.scenes if _norm(x.name) == _norm(ch.get("scenario"))]
            s = s_hit[0] if len(s_hit) == 1 else None
        act = _find_activity_by_header(str(ch.get("activity") or ""))
        if s is None or act is None:
            needs_review.append({"type": "unmatched_checkmark", "scope": "scene",
                                 "message": f"勾选变更 {ch.get('activity')} / {ch.get('scenario')} 无法唯一匹配实体 → NeedsReview"})
            continue
        turned_on = bool(ch.get("turned_on"))
        if turned_on and act.id not in s.activity_refs:
            s.activity_refs.append(act.id)
        if not turned_on and act.id in s.activity_refs:
            s.activity_refs.remove(act.id)
        if turned_on and s.id not in act.scenario_refs:
            act.scenario_refs.append(s.id)
        if not turned_on and s.id in act.scenario_refs:
            act.scenario_refs.remove(s.id)
        add_edit(scope="scene", type="checkmark_toggled", target=s.id, entity_code=act.code,
                 activity=ch.get("activity"), scenario=s.name, row=row, column=ch.get("column"),
                 letter=ch.get("letter"), before=str(ch.get("before") or ""), after=str(ch.get("after") or ""),
                 turned_on=turned_on)

    # A8. scene row added
    for ch in changes:
        if ch.get("type") != "scene_row_added":
            continue
        row = int(ch.get("row") or 0)
        r = amat[row - 1] if 0 < row <= len(amat) else []
        name = r[1] if len(r) > 1 else str(ch.get("scenario") or "")
        if not name.strip():
            continue
        seq_val = 0
        try:
            seq_val = int(str(r[0]).strip())
        except Exception:  # noqa: BLE001
            seq_val = len(model.scenes) + 1
        code = f"S{seq_val}"
        while any(s.code == code for s in model.scenes):
            seq_val += 1
            code = f"S{seq_val}"
        sid = _new_entity_id(model, "scene", code, name, seed)
        rec = registry.ensure("scene", None, code=code, name=name, new_id_if_missing=True)
        if rec.get("id") != sid:
            registry.entities.pop(rec["id"], None)
            registry.entities[sid] = {"id": sid, "kind": "scene", "code": code, "name": name,
                                      "old_codes": [], "old_names": [], "aliases": [code, name],
                                      "status": "active", "dynamic": True,
                                      "created_at": _now_iso(), "updated_at": _now_iso()}
        sc = Scene(id=sid, code=code, seq=seq_val, name=name, trigger="", cross_level="", approval_route="",
                   criteria="", example="", activity_refs=[], declared_activity_refs=[], role_assignments={},
                   aliases=[], provenance={"source": "sync_new_scene_row", "sheet_row": row})
        # apply all meta cells from after row according to header names
        for j, h in enumerate(a_header):
            field = _scene_field_for_header(h)
            if field and field not in ("seq", "name") and j < len(r):
                setattr(sc, field, r[j])
        for j, h in enumerate(a_header):
            if j < 4:
                continue
            act = _find_activity_by_header(h)
            if act is not None and j < len(r) and _is_mark(r[j]):
                sc.activity_refs.append(act.id)
        model.scenes.append(sc)
        registry.ensure("scene", sid, code=code, name=name)
        add_edit(scope="scene", type="scene_added", target=sid, code=code, name=name, row=row,
                 values=[str(x) for x in r[:12]], activity_refs=list(sc.activity_refs))

    # A9. scene row removed
    for ch in changes:
        if ch.get("type") != "scene_row_removed":
            continue
        old_name = str(ch.get("scenario") or "")
        hits = [s for s in model.scenes if _norm(s.name) == _norm(old_name)]
        if len(hits) != 1:
            needs_review.append({"type": "unmatched_scenario_removed", "scope": "scene",
                                 "message": f"删除场景「{old_name}」无法唯一匹配 → NeedsReview"})
            continue
        s = hits[0]
        model.scenes.remove(s)
        for a in model.activities:
            if s.id in a.scenario_refs:
                a.scenario_refs.remove(s.id)
        registry.soft_delete(str(s.id), reason="scene_row_removed")
        add_edit(scope="scene", type="scene_removed", target=s.id, code=s.code, name=old_name, row=ch.get("row"))

    # recompute derived scenario refs/L6 business scenario after scene edits
    _recompute_scene_derived(model)

    # -------- Phase B: support sheet edits ------------------------------------
    _merge_support_edits(model, before, after, changeset, registry, edits, needs_review, seed=seed)

    # -------- Phase C: doc table edits + role rename cascade + field edits -----
    _merge_doc_edits(model, before, after, changeset, registry, edits, needs_review, seed=seed)

    # -------- Phase D: block-level diff facts (non-table body edits) ----------
    bd = block_diff or {}
    if bd.get("changed"):
        # classify: blocks inside table cells were already consumed as doc_cell_changed;
        # anything else is preserved as user prose and listed for confirmation.
        table_cell_ids: set[str] = set()
        try:
            for t in ((avals.get("doc") or {}).get("tables") or []):
                table_cell_ids.add(str(t.get("block_id")))
        except Exception:  # noqa: BLE001
            pass
        outside = []
        for bucket in ("added", "modified", "removed"):
            for b in bd.get(bucket) or []:
                if str(b.get("block_type")) in ("31", "32"):
                    continue
                # heuristics: paragraphs under a table_cell have parent not a text block/root; keep all non-table as factual
                outside.append({"change": bucket, "block_id": b.get("block_id"), "parent_id": b.get("parent_id"),
                                "text": b.get("text") or b.get("after") or ""})
        if outside:
            # preserve; only mark needs_review when a text block is outside doc tables and changed
            doc_changes = [c for c in changes if c.get("type") == "doc_cell_changed"]
            if not doc_changes or any(not any(str(o.get("text") or "") in str(c.get("after") or "") for c in doc_changes)
                                      for o in outside):
                needs_review.append({
                    "type": "doc_block_level_edit", "scope": "doc", "blocks": outside[:20],
                    "count": len(outside),
                    "message": f"文档块级编辑 {len(outside)} 处（新增/修改/删除块）已被快照 diff 捕获；用户原文保留，正文派生联动需人工确认 → NeedsReview",
                })

    # registry sync (keeps existing ids, records renames)
    registry.sync_from_model(model)
    return {
        "edits": edits,
        "needs_review": needs_review,
        "cascades": cascades,
        "protected_scene_cells": protected_scene_cells,
        "edit_count": len(edits),
    }


def _scene_at_row(model: Any, sheet_row: int) -> Any | None:
    """Map 1-based sheet row (first data row = 4) to model.scenes."""
    idx = int(sheet_row) - 4
    scenes = list(getattr(model, "scenes", []) or [])
    if 0 <= idx < len(scenes):
        return scenes[idx]
    return None


def _resolve_role_refs(model: Any, text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[/、,，]", _clean(text)) if p.strip()]
    refs: list[str] = []
    for part in parts:
        hit = [r for r in model.roles if _norm(r.name) == _norm(part)]
        if len(hit) == 1:
            refs.append(hit[0].id)
    return refs


def _cascade_delete_activity(model: FlowModel, act: Any, registry: EntityRegistryStore, *,
                             reason: str, seed: str = "") -> dict[str, Any]:
    aid = str(act.id)
    code = str(act.code)
    name = str(act.name)
    summary: dict[str, Any] = {
        "reason": reason, "activity_id": aid, "activity_code": code, "activity_name": name,
        "removed_activity": True, "kcps": [], "ppis": [], "metrics": [], "l6_tasks": [], "bi_items": [],
        "business_rules_removed": [], "business_rules_refs_cleaned": [], "flow_nodes": [], "flow_edges": [],
        "scene_refs_cleaned": [], "scene_columns_removed": 0, "textual_residual_refs": [], "needs_review": [],
    }
    nr: list[dict[str, Any]] = []
    if act in model.activities:
        model.activities.remove(act)
    registry.soft_delete(aid, reason=f"activity_deleted:{reason}")

    # scenes refs
    for s in model.scenes:
        changed = False
        for attr in ("activity_refs", "declared_activity_refs"):
            lst = getattr(s, attr, None)
            if isinstance(lst, list) and aid in lst:
                lst.remove(aid)
                changed = True
        if isinstance(getattr(s, "role_assignments", None), dict) and aid in s.role_assignments:
            s.role_assignments.pop(aid, None)
            changed = True
        if changed:
            summary["scene_refs_cleaned"].append({"scene_id": s.id, "scene": s.name})

    # KCPs owned by activity
    removed_kcp_ids: set[str] = set()
    for k in list(model.kcps):
        if str(k.activity_ref) == aid:
            model.kcps.remove(k)
            removed_kcp_ids.add(str(k.id))
            registry.soft_delete(str(k.id), reason="cascade_activity_deleted")
            summary["kcps"].append({"id": k.id, "code": getattr(k, "code", ""), "name": getattr(k, "activity_name", "")})

    # PPIs linked to activity or removed KCPs
    removed_ppi_ids: set[str] = set()
    for p in list(model.ppis):
        krefs = [str(x) for x in (getattr(p, "kcp_refs", None) or [])]
        if str(getattr(p, "activity_ref", "")) == aid or any(x in removed_kcp_ids for x in krefs):
            model.ppis.remove(p)
            removed_ppi_ids.add(str(p.id))
            registry.soft_delete(str(p.id), reason="cascade_activity_deleted")
            summary["ppis"].append({"id": p.id, "code": getattr(p, "code", ""), "metric_ref": getattr(p, "metric_ref", "")})
    for k in model.kcps:
        if isinstance(getattr(k, "ppi_refs", None), list):
            k.ppi_refs = [x for x in k.ppi_refs if str(x) not in removed_ppi_ids]

    # Metrics sourced from removed PPIs
    for m in list(model.metrics):
        if str(getattr(m, "source_ppi_ref", "") or "") in removed_ppi_ids:
            model.metrics.remove(m)
            registry.soft_delete(str(m.id), reason="cascade_activity_deleted")
            summary["metrics"].append({"id": m.id, "code": getattr(m, "code", ""), "name": getattr(m, "name", "")})

    # L6 tasks
    for t in list(model.l6_tasks):
        if str(t.l5_ref) == aid:
            model.l6_tasks.remove(t)
            registry.soft_delete(str(t.id), reason="cascade_activity_deleted")
            summary["l6_tasks"].append({"id": t.id, "code": t.code, "task_name": t.task_name})
    # BI items
    for b in list(model.bi_items):
        if str(b.l5_ref) == aid:
            model.bi_items.remove(b)
            registry.soft_delete(str(b.id), reason="cascade_activity_deleted")
            summary["bi_items"].append({"id": b.id, "seq": getattr(b, "seq", None), "field_name": b.field_name})
    # keep BI sequence continuous after row deletion (invariant R-SHEET-004)
    if summary["bi_items"]:
        for i, b in enumerate(model.bi_items, 1):
            try:
                b.seq = i
            except Exception:  # noqa: BLE001
                pass
    # Business rules
    removed_l6_ids = {x["id"] for x in summary["l6_tasks"]}
    for br in list(model.business_rules):
        refs = [str(x) for x in (getattr(br, "applies_to_activity_refs", None) or [])]
        owns_removed = str(getattr(br, "owning_l5_ref", "") or "") == aid or str(getattr(br, "owning_l6_ref", "") or "") in removed_l6_ids
        if owns_removed:
            model.business_rules.remove(br)
            registry.soft_delete(str(br.id), reason="cascade_activity_deleted")
            summary["business_rules_removed"].append({"id": br.id, "code": br.code, "name": br.name})
        elif aid in refs:
            br.applies_to_activity_refs = [x for x in refs if x != aid]
            # also clean extras owning lists for captured employee models
            if isinstance(getattr(br, "extras", None), dict):
                for key, code_key in (("owning_l5_refs", "owning_l5_codes"), ("owning_l6_refs", "owning_l6_codes")):
                    lst = br.extras.get(key)
                    if isinstance(lst, list):
                        if key == "owning_l5_refs":
                            keep_pairs = [(x, c) for x, c in zip(lst, br.extras.get(code_key) or [""] * len(lst)) if str(x) != aid]
                        else:
                            keep_pairs = [(x, c) for x, c in zip(lst, br.extras.get(code_key) or [""] * len(lst)) if str(x) not in removed_l6_ids]
                        br.extras[key] = [p[0] for p in keep_pairs]
                        br.extras[code_key] = [p[1] for p in keep_pairs]
                refs_left = br.extras.get("owning_l5_refs") or []
                if str(getattr(br, "owning_l5_ref", "")) == aid:
                    br.owning_l5_ref = refs_left[0] if refs_left else ""
                refs_l6_left = br.extras.get("owning_l6_refs") or []
                if str(getattr(br, "owning_l6_ref", "")) in removed_l6_ids:
                    br.owning_l6_ref = refs_l6_left[0] if refs_l6_left else ""
            summary["business_rules_refs_cleaned"].append({"id": br.id, "code": br.code})
    # flow nodes / edges (with bypass reconnection so remaining flow stays connected)
    edges_before = list(model.flow_edges)
    nodes_before = list(model.flow_nodes)
    removed_node_ids: set[str] = set()
    removed_node_kinds: dict[str, str] = {}
    summary["bypass_edges"] = []
    for n in list(model.flow_nodes):
        if str(getattr(n, "activity_ref", "") or "") == aid or str(getattr(n, "node_id", "")) == code:
            model.flow_nodes.remove(n)
            removed_node_ids.add(str(n.node_id))
            removed_node_kinds[str(n.node_id)] = str(getattr(n, "kind", "") or "")
            summary["flow_nodes"].append({"id": getattr(n, "id", ""), "node_id": getattr(n, "node_id", ""), "name": getattr(n, "name", "")})
        elif str(getattr(n, "kcp_ref", "") or "") in removed_kcp_ids:
            n.kcp_ref = ""
            n.kcp_flag = False
    for e in list(model.flow_edges):
        if str(e.source_node_id) in removed_node_ids or str(e.target_node_id) in removed_node_ids:
            model.flow_edges.remove(e)
            summary["flow_edges"].append({"id": getattr(e, "id", ""), "code": getattr(e, "code", ""),
                                          "from": e.source_node_id, "to": e.target_node_id})
    # bypass: reconnect surviving predecessor -> surviving successors of removed activity nodes
    from .model import FlowEdge

    for x in sorted(removed_node_ids):
        if removed_node_kinds.get(x) != "activity":
            continue
        # 1) restore edges that were split when the new node was wired in (if still marked split_of)
        incident = [e for e in edges_before if str(e.source_node_id) == x or str(e.target_node_id) == x]
        split_in: dict[str, Any] = {}
        split_out: dict[str, Any] = {}
        for e in incident:
            prov = getattr(e, "provenance", None) or {}
            if prov.get("source") == "sync_new_activity_edge" and prov.get("split_of"):
                if prov.get("split_role") == "in":
                    split_in[str(prov["split_of"])] = e
                elif prov.get("split_role") == "out":
                    split_out[str(prov["split_of"])] = e
        restored_any = False
        for code_k in set(split_in) & set(split_out):
            ei, eo = split_in[code_k], split_out[code_k]
            prov = getattr(ei, "provenance", None) or {}
            orig_kind = str(prov.get("original_kind") or "sequence")
            # make sure no split artifact (already removed with node edges) and no duplicate exists
            if any(str(e.code) == code_k for e in model.flow_edges):
                continue
            re_edge = FlowEdge(id=_new_entity_id(model, "flow_edge", code_k, str(eo.target_node_id), seed),
                               code=code_k, source_node_id=str(ei.source_node_id),
                               target_node_id=str(eo.target_node_id), kind=orig_kind,
                               condition=str(prov.get("original_condition") or ei.condition or ""),
                               label=str(prov.get("original_label") or ei.label or ""), aliases=[],
                               provenance={"source": "sync_restore_split_edge", "restored_from": [ei.code, eo.code],
                                           "removed_node": x})
            model.flow_edges.append(re_edge)
            summary["bypass_edges"].append({"code": code_k, "from": str(ei.source_node_id),
                                            "to": str(eo.target_node_id), "kind": orig_kind,
                                            "restored": True})
            restored_any = True
        if restored_any:
            continue
        incoming = [e for e in edges_before
                    if str(e.target_node_id) == x and str(e.source_node_id) not in removed_node_ids
                    and str(e.kind) not in ("return", "loop")]
        if not incoming:
            continue
        primary = next((e for e in incoming if str(e.kind) in ("sequence", "start", "external_in")), incoming[0])
        u = str(primary.source_node_id)
        outgoing = [e for e in edges_before
                    if str(e.source_node_id) == x and str(e.target_node_id) not in removed_node_ids
                    and str(e.kind) in ("sequence", "end", "terminate", "external_out")]
        for oe in outgoing:
            v = str(oe.target_node_id)
            if v == u:
                continue
            if any(str(e.source_node_id) == u and str(e.target_node_id) == v
                   and str(e.kind) in (str(oe.kind), "sequence") for e in model.flow_edges):
                continue
            new_kind = str(oe.kind) if str(oe.kind) in ("end", "terminate", "external_out") else "sequence"
            base_code = f"{oe.code}V"
            new_code = base_code
            k = 1
            while any(str(e.code) == new_code for e in model.flow_edges):
                new_code = f"{base_code}{k}"
                k += 1
            ne = FlowEdge(id=_new_entity_id(model, "flow_edge", new_code, v, seed), code=new_code,
                          source_node_id=u, target_node_id=v, kind=new_kind,
                          condition=oe.condition, label=oe.label, aliases=[],
                          provenance={"source": "sync_bypass_removed_node", "removed_node": x,
                                      "from_edge": oe.code})
            model.flow_edges.append(ne)
            summary["bypass_edges"].append({"code": new_code, "from": u, "to": v, "kind": new_kind,
                                            "condition": oe.condition, "label": oe.label})
    # scene_columns (models that explicitly carry columns)
    for sc in list(getattr(model, "scene_columns", []) or []):
        if str(getattr(sc, "activity_ref", "") or "") == aid:
            model.scene_columns.remove(sc)
            summary["scene_columns_removed"] += 1
    # remove the role that sync auto-created solely for this activity (if now unused)
    summary["roles_removed"] = []
    for r in list(model.roles):
        prov = getattr(r, "provenance", None) or {}
        if prov.get("source") == "sync_new_activity_role" and str(prov.get("activity_code", "")) == code:
            still_used = any(str(r.id) in [str(x) for x in (a.role_refs or [])] for a in model.activities)
            still_used = still_used or any(str(r.name) == str(getattr(p, "responsible_role_text", "")) for p in model.ppis)
            still_used = still_used or any(str(r.name) in str(getattr(m, "responsible_role_text", "")) for m in model.metrics)
            if not still_used:
                model.roles.remove(r)
                registry.soft_delete(str(r.id), reason="cascade_activity_role_removed")
                summary["roles_removed"].append({"id": r.id, "code": getattr(r, "code", ""), "name": r.name})

    # textual residuals: any remaining field still mentions deleted codes/names/entities
    tokens = [code, name]
    for k in summary["kcps"]:
        if k.get("code"):
            tokens.append(str(k["code"]))
    for p in summary["ppis"]:
        if p.get("code"):
            tokens.append(str(p["code"]))
    for m in summary["metrics"]:
        if m.get("code"):
            tokens.append(str(m["code"]))
    for t in summary["l6_tasks"]:
        if t.get("code"):
            tokens.append(str(t["code"]))
    tokens = [t for t in dict.fromkeys(tokens) if t and len(str(t)) >= 3]
    hits = []
    for h in _find_token_occurrences(model, tokens):
        # skip structured id-like refs / owning extras already cleaned; only report descriptive text
        p = h["path"]
        if any(seg in p for seg in (".extras", ".provenance", ".aliases", "._")):
            continue
        hits.append(h)
    summary["textual_residual_refs"] = hits[:60]
    summary["textual_residual_count"] = len(hits)
    if hits:
        paths = sorted({h["path"] for h in hits})
        nr.append({
            "type": "cascade_textual_residuals", "scope": "cascade", "activity_code": code,
            "tokens": tokens, "count": len(hits), "paths": paths[:20], "samples": hits[:_MAX_CASCADE_SAMPLES],
            "message": (f"活动 {code} 已级联删除其专属 KCP/PPI/指标/L6/BI/规则行/图节点与边；"
                        f"仍有 {len(hits)} 处其他对象的描述文本引用旧编号/名称（如 {paths[:3]}）→ NeedsReview，不静默保留也不擅改他项文本"),
        })
    # duplicated scene activity sets after cascade -> NeedsReview (never auto-merge scenes)
    _groups: dict[frozenset[str], list[Any]] = {}
    for s in model.scenes:
        _groups.setdefault(frozenset(str(x) for x in (s.activity_refs or [])), []).append(s)
    _dups = [g for g in _groups.values() if len(g) > 1]
    if _dups:
        summary["duplicate_scene_sets"] = [[{"code": s.code, "name": s.name} for s in g] for g in _dups]
        nr.append({
            "type": "scene_sets_duplicated_after_cascade", "scope": "cascade", "activity_code": code,
            "groups": summary["duplicate_scene_sets"],
            "message": (f"活动 {code} 级联删除后出现勾选集合相同的场景（{['/'.join(str(getattr(s, 'code', '')) for s in g) for g in _dups]}）→ "
                        "标 NeedsReview 待业务决定是否合并场景，不自动删除场景"),
        })
    summary["needs_review"] = nr
    return summary


def _merge_support_edits(model: FlowModel, before: Mapping[str, Any], after: Mapping[str, Any],
                         changeset: Mapping[str, Any], registry: EntityRegistryStore,
                         edits: list[dict[str, Any]], needs_review: list[dict[str, Any]], *, seed: str = "") -> None:
    changes = list(changeset.get("changes") or [])
    b_tabs = {t.get("title"): t for t in (((before.get("values") or {}).get("support") or {}).get("tabs") or [])}
    a_tabs = {t.get("title"): t for t in (((after.get("values") or {}).get("support") or {}).get("tabs") or [])}
    support_changes = [c for c in changes if str(c.get("scope") or "").startswith("support.")]
    if not support_changes:
        return

    def tab_values(title: str, tabs: Mapping[str, Any]) -> list[list[str]]:
        t = tabs.get(title) or {}
        return [[_clean(x) for x in (r or [])] for r in (t.get("values") or [])]

    def header_idx(mat: list[list[str]]) -> dict[str, int]:
        hdr = mat[0] if mat else []
        return {_norm(h): i for i, h in enumerate(hdr) if _norm(h)}

    def field_col(mat: list[list[str]], aliases: Iterable[str]) -> int | None:
        idx = header_idx(mat)
        for a in aliases:
            if _norm(a) in idx:
                return idx[_norm(a)]
        return None

    # Classify by actual header semantics (not fixed template titles).
    kind_by_title: dict[str, str] = {}
    for _tt, _tab in a_tabs.items():
        _rows = _tab.get("values") or []
        _hdr = [[_clean(x) for x in (r or [])] for r in _rows[:1]]
        _kind = classify_support_tab(_hdr[0] if _hdr else list(_tab.get("header") or []))
        if _kind:
            kind_by_title[str(_tt)] = _kind
    title_by_kind = {v: k for k, v in kind_by_title.items()}
    for kind in ("br", "l6", "bi"):
        title = title_by_kind.get(kind)
        if not title:
            continue
        tchanges = [c for c in support_changes if c.get("sheet") == title or str(c.get("scope")) == f"support.{title}"]
        if not tchanges:
            continue
        bm = tab_values(title, b_tabs)
        am = tab_values(title, a_tabs)
        if not am:
            continue
        cell_changes = [c for c in tchanges if c.get("type") == "cell_changed"]
        row_removed = [c for c in tchanges if c.get("type") == "data_row_removed"]
        row_added = [c for c in tchanges if c.get("type") == "data_row_added"]
        for ch in cell_changes:
            row = int(ch.get("row") or 0)
            col = int(ch.get("column") or 0)
            if row <= 1 or col <= 0 or row > len(am):
                continue
            header = str(ch.get("header") or "")
            oldv, newv = str(ch.get("before") or ""), str(ch.get("after") or "")
            if kind == "br":
                _apply_br_cell(model, am, row, col, header, oldv, newv, registry, edits, needs_review, seed)
            elif kind == "l6":
                _apply_l6_cell(model, am, row, col, header, oldv, newv, registry, edits, needs_review, seed)
            elif kind == "bi":
                _apply_bi_cell(model, am, row, col, header, oldv, newv, registry, edits, needs_review, seed)
        # removed rows -> delete entities for those rows in before snapshot (whole row cleared)
        for ch in row_removed:
            row = int(ch.get("row") or 0)
            if row <= 1:
                continue
            # if the row still has non-empty values in after, treat as content edit only
            if row <= len(am) and any(str(x).strip() for x in (am[row - 1] or [])):
                continue
            if row - 1 <= len(bm) - 1:
                _delete_support_row_entity(model, title, bm, row, registry, edits, needs_review)
        # new rows: if row has entity-defining key not in model, create from after values
        for ch in row_added:
            row = int(ch.get("row") or 0)
            if row <= 1 or row > len(am):
                continue
            _maybe_create_support_row_entity(model, title, am, row, registry, edits, needs_review, seed)


def _apply_br_cell(model: FlowModel, am: list[list[str]], row: int, col: int, header: str,
                   oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                   needs_review: list[dict[str, Any]], seed: str = "") -> None:
    values = am[row - 1] if row - 1 < len(am) else []
    code = _clean(values[0]).strip() if values else ""
    br = next((r for r in model.business_rules if _norm(r.code) == _norm(code)), None)
    if br is None:
        # try by name col
        name_col = next((i for i, h in enumerate(am[0]) if _norm(h) == _norm("规则名称")), None)
        nm = values[name_col] if name_col is not None and name_col < len(values) else ""
        br = next((r for r in model.business_rules if _norm(r.name) == _norm(nm)), None)
    if br is None:
        needs_review.append({"type": "unmatched_support_cell", "scope": f"support.{title}",
                             "message": f"支撑表业务规则第{row}行（{code}）无法匹配模型实体 → 保留原文，NeedsReview"})
        return
    h = _norm(header)
    changed_fields: list[str] = []
    if h == _norm("规则描述"):
        br.description = newv
        changed_fields.append("description")
    elif h == _norm("规则名称"):
        br.name = newv
        changed_fields.append("name")
    elif h == _norm("是否IT实现"):
        br.is_it = newv
        changed_fields.append("is_it")
    elif h == _norm("所属L5"):
        act = next((a for a in model.activities if str(a.code) == newv.strip() or _norm(a.name) == _norm(newv)), None)
        br.owning_l5_ref = act.id if act is not None else br.owning_l5_ref
        changed_fields.append("owning_l5_ref")
    elif h == _norm("所属L6"):
        l6 = next((t for t in model.l6_tasks if _norm(t.code) == _norm(newv)), None)
        br.owning_l6_ref = l6.id if l6 is not None else br.owning_l6_ref
        changed_fields.append("owning_l6_ref")
    else:
        return
    edits.append({"scope": f"support.{title}", "type": "support_cell_edited", "target": br.id, "code": br.code,
                  "row": row, "column": col, "letter": col_letter(col), "header": header, "field": changed_fields[0],
                  "before": oldv, "after": newv, "entity_type": "business_rule"})
    if "description" in changed_fields or "name" in changed_fields:
        _threshold_reconcile(model, br, oldv, newv, header=header, row=row, col=col, title=title,
                             needs_review=needs_review, exclude_code=br.code)


_NUM_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![\d.])")


def _numeric_tokens(text: str) -> list[str]:
    toks = []
    for m in _NUM_RE.finditer(_clean(text)):
        t = m.group(1)
        if len(t) >= 3 or "," in t or "." in t:
            toks.append(t)
    return list(dict.fromkeys(toks))


def _threshold_reconcile(model: FlowModel, entity: Any, oldv: str, newv: str, *, header: str, row: int, col: int,
                         title: str, needs_review: list[dict[str, Any]], exclude_code: str = "") -> None:
    old_toks = _numeric_tokens(oldv)
    new_toks = _numeric_tokens(newv)
    removed = [t for t in old_toks if t not in new_toks]
    if not removed:
        return
    # scan other places still using old numeric threshold
    hits = []
    for item in _walk_strings(model):
        p = item["path"]
        if any(seg in p for seg in (".provenance", ".extras")):
            continue
        if getattr(entity, "description", None) == item["text"] or getattr(entity, "name", None) == item["text"]:
            continue
        for t in removed:
            if t in item["text"]:
                hits.append({"path": p, "token": t, "snippet": item["text"][:120]})
    if hits:
        needs_review.append({
            "type": "threshold_cross_reference_inconsistency", "scope": title, "row": row, "column": col,
            "letter": col_letter(col), "header": header, "entity_code": getattr(entity, "code", ""),
            "old_thresholds": removed, "new_thresholds": new_toks, "other_occurrences": hits[:20],
            "other_occurrence_count": len(hits),
            "message": (f"「{getattr(entity, 'code', '')}」{header} 中阈值 {removed} 已改为 {new_toks}，但模型其他位置仍有 "
                        f"{len(hits)} 处引用旧值（{sorted({h['path'] for h in hits})[:4]}）→ 标 NeedsReview/告警，不静默改写他处"),
        })


def _apply_l6_cell(model: FlowModel, am: list[list[str]], row: int, col: int, header: str,
                   oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                   needs_review: list[dict[str, Any]], seed: str = "") -> None:
    values = am[row - 1] if row - 1 < len(am) else []
    hdr = am[0] if am else []
    code_col = next((i for i, h in enumerate(hdr) if _norm(h) == _norm("L6编号")), None)
    code = _clean(values[code_col]).strip() if code_col is not None and code_col < len(values) else ""
    t = next((x for x in model.l6_tasks if _norm(x.code) == _norm(code)), None)
    if t is None:
        needs_review.append({"type": "unmatched_support_cell", "scope": f"support.{title}",
                             "message": f"支撑表 L6 第{row}行（{code}）无法匹配模型实体 → 保留原文，NeedsReview"})
        return
    h = _norm(header)
    field = None
    mapping = {
        _norm("L6任务"): ("task_name", "text"), _norm("L6作业顺序/操作步骤描述"): ("task_description", "text"),
        _norm("知会规则"): ("notify_rule", "text"), _norm("知会角色"): ("notify_role_text", "text"),
        _norm("是否线上化"): ("online", "text"), _norm("是否AI"): ("ai", "text"),
        _norm("现状问题描述"): ("current_issue", "text"), _norm("流程设计建议"): ("design_suggestion", "text"),
        _norm("备注"): ("remark", "text"), _norm("业务场景"): ("business_scenario", "text"),
        _norm("L6责任角色"): ("responsible_role_text", "text"), _norm("L5活动"): ("l5_name", "text"),
    }
    if h in mapping:
        field, _typ = mapping[h]
        setattr(t, field, newv)
        if field == "responsible_role_text":
            refs = _resolve_role_refs(model, newv)
            t.responsible_role_ref = refs[0] if len(refs) >= 1 else t.responsible_role_ref
        if field == "notify_role_text":
            refs = _resolve_role_refs(model, newv)
            t.notify_role_refs = refs
    elif h == _norm("L6编号"):
        field = "code"
        old_code = t.code
        t.code = newv
        # update BR owning_l6 refs/codes
        for br in model.business_rules:
            if br.owning_l6_ref == t.id:
                br.extras = getattr(br, "extras", {}) or {}
        registry.rename(str(t.id), new_code=newv, reason="l6_code_edited")
    else:
        return
    edits.append({"scope": f"support.{title}", "type": "support_cell_edited", "target": t.id, "code": t.code,
                  "row": row, "column": col, "letter": col_letter(col), "header": header, "field": field,
                  "before": oldv, "after": newv, "entity_type": "l6_task"})


def _apply_bi_cell(model: FlowModel, am: list[list[str]], row: int, col: int, header: str,
                   oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                   needs_review: list[dict[str, Any]], seed: str = "") -> None:
    values = am[row - 1] if row - 1 < len(am) else []
    hdr = am[0] if am else []
    fname_col = next((i for i, h in enumerate(hdr) if _norm(h) == _norm("属性字段名称")), None)
    l5_col = next((i for i, h in enumerate(hdr) if _norm(h) == _norm("L5")), None)
    field_name = _clean(values[fname_col]).strip() if fname_col is not None and fname_col < len(values) else ""
    l5_text = _clean(values[l5_col]).strip() if l5_col is not None and l5_col < len(values) else ""
    l5_code = l5_text.split()[0] if l5_text else ""
    hit = []
    for b in model.bi_items:
        act = next((a for a in model.activities if a.id == b.l5_ref), None)
        if _norm(b.field_name) == _norm(field_name) and (not l5_code or (act is not None and str(act.code) == l5_code)):
            hit.append(b)
    if len(hit) != 1:
        needs_review.append({"type": "unmatched_support_cell", "scope": f"support.{title}",
                             "message": f"支撑表 BI 第{row}行（{field_name}）匹配到 {len(hit)} 个模型实体 → 保留原文，NeedsReview"})
        return
    b = hit[0]
    h = _norm(header)
    mapping = {
        _norm("属性字段说明"): "field_desc", _norm("字段格式"): "field_format", _norm("是否可编辑"): "editable",
        _norm("编辑方式"): "edit_method", _norm("是否必填"): "required", _norm("新增/引用"): "source_type",
        _norm("来源"): "source", _norm("备注"): "remark", _norm("属性字段名称"): "field_name",
        _norm("BI页面名称"): "page", _norm("属性字段分类"): "category",
    }
    if h not in mapping:
        return
    field = mapping[h]
    setattr(b, field, newv)
    edits.append({"scope": f"support.{title}", "type": "support_cell_edited", "target": b.id,
                  "code": f"BI#{getattr(b, 'seq', '')}", "row": row, "column": col, "letter": col_letter(col),
                  "header": header, "field": field, "before": oldv, "after": newv, "entity_type": "bi_item"})


def _delete_support_row_entity(model: FlowModel, title: str, bm: list[list[str]], row: int,
                               registry: EntityRegistryStore, edits: list[dict[str, Any]],
                               needs_review: list[dict[str, Any]]) -> None:
    values = bm[row - 1] if row - 1 < len(bm) else []
    if kind == "br":
        code = _clean(values[0]).strip() if values else ""
        br = next((r for r in model.business_rules if _norm(r.code) == _norm(code)), None)
        if br is not None:
            model.business_rules.remove(br)
            registry.soft_delete(str(br.id), reason="support_row_removed")
            edits.append({"scope": f"support.{title}", "type": "support_row_removed", "target": br.id,
                          "code": br.code, "row": row, "values": values[:6]})
        else:
            needs_review.append({"type": "unmatched_support_row_removed", "scope": f"support.{title}",
                                 "message": f"支撑表业务规则第{row}行被删除但无法匹配模型实体 → NeedsReview"})
    elif kind == "l6":
        hdr = bm[0] if bm else []
        ccol = next((i for i, h in enumerate(hdr) if _norm(h) == _norm("L6编号")), None)
        code = _clean(values[ccol]).strip() if ccol is not None and ccol < len(values) else ""
        t = next((x for x in model.l6_tasks if _norm(x.code) == _norm(code)), None)
        if t is not None:
            model.l6_tasks.remove(t)
            registry.soft_delete(str(t.id), reason="support_row_removed")
            edits.append({"scope": f"support.{title}", "type": "support_row_removed", "target": t.id,
                          "code": t.code, "row": row, "values": values[:8]})
    elif kind == "bi":
        needs_review.append({"type": "support_row_removed_unhandled", "scope": f"support.{title}",
                             "message": f"BI 清单第{row}行被清空；BI 行与场景驱动无直接主键，标 NeedsReview 不猜测"})


def _maybe_create_support_row_entity(model: FlowModel, title: str, am: list[list[str]], row: int,
                                     registry: EntityRegistryStore, edits: list[dict[str, Any]],
                                     needs_review: list[dict[str, Any]], *, seed: str = "") -> None:
    values = am[row - 1] if row - 1 < len(am) else []
    hdr = am[0] if am else []
    if kind == "br":
        code = _clean(values[0]).strip() if values else ""
        if not code or any(_norm(r.code) == _norm(code) for r in model.business_rules):
            return
        from .model import BusinessRule

        colmap = {_norm(h): i for i, h in enumerate(hdr)}
        name = values[colmap.get(_norm("规则名称"), 3)] if len(values) > 3 else ""
        desc = values[colmap.get(_norm("规则描述"), 4)] if len(values) > 4 else ""
        is_it = values[colmap.get(_norm("是否IT实现"), 5)] if len(values) > 5 else ""
        l5code = _clean(values[1]).strip() if len(values) > 1 else ""
        l6code = _clean(values[2]).strip() if len(values) > 2 else ""
        act = next((a for a in model.activities if str(a.code) == l5code), None)
        l6 = next((t for t in model.l6_tasks if _norm(t.code) == _norm(l6code)), None)
        eid = _new_entity_id(model, "business_rule", code, name, seed)
        br = BusinessRule(id=eid, code=code, name=name, owning_l5_ref=act.id if act else "",
                          owning_l6_ref=l6.id if l6 else "", applies_to_activity_refs=[act.id] if act else [],
                          description=desc, is_it=is_it, provenance={"source": "sync_new_support_row"})
        registry.ensure("business_rule", eid, code=code, name=name)
        model.business_rules.append(br)
        edits.append({"scope": f"support.{title}", "type": "support_row_added", "target": eid, "code": code,
                      "row": row, "name": name, "values": values[:6]})

def _merge_doc_edits(model: FlowModel, before: Mapping[str, Any], after: Mapping[str, Any],
                     changeset: Mapping[str, Any], registry: EntityRegistryStore,
                     edits: list[dict[str, Any]], needs_review: list[dict[str, Any]], *, seed: str = "") -> None:
    changes = list(changeset.get("changes") or [])
    doc_changes = [c for c in changes if c.get("type") == "doc_cell_changed"]
    if not doc_changes:
        return
    atabs = [t for t in (((after.get("values") or {}).get("doc") or {}).get("tables") or [])]
    btabs = [t for t in (((before.get("values") or {}).get("doc") or {}).get("tables") or [])]

    def table_by_block(block_id: str, tabs: list[Any]) -> Any | None:
        return next((t for t in tabs if str(t.get("block_id")) == str(block_id)), None)

    look = _lookups(model)
    for ch in doc_changes:
        bid = str(ch.get("block_id") or "")
        at = table_by_block(bid, atabs)
        bt = table_by_block(bid, btabs)
        if at is None:
            continue
        rows = [[_clean(x) for x in (r or [])] for r in (at.get("rows") or [])]
        hdr = normalize_header(rows[0] if rows else [])
        row = int(ch.get("row") or 0)
        col = int(ch.get("column") or 0)
        if row <= 1 or col <= 0:
            continue
        values = rows[row - 1] if row - 1 < len(rows) else []
        header = str(ch.get("header") or (hdr[col - 1] if col - 1 < len(hdr) else ""))
        oldv, newv = str(ch.get("before") or ""), str(ch.get("after") or "")
        kind = _classify_doc_table(hdr)
        if kind is None:
            needs_review.append({"type": "unmatched_doc_table", "scope": f"doc.table[{at.get('index')}]",
                                 "message": f"文档表 {bid} 无法按列头识别类型 → 保留原文，NeedsReview"})
            continue
        if kind == "roles":
            _apply_roles_doc_cell(model, rows, row, col, header, oldv, newv, registry, edits, needs_review, header_row=hdr)
        elif kind == "l5":
            _apply_l5_doc_cell(model, rows, row, col, header, oldv, newv, registry, edits, needs_review, seed=seed)
        elif kind == "kcp":
            _apply_kcp_doc_cell(model, rows, row, col, header, oldv, newv, registry, edits, needs_review, seed=seed)
        elif kind == "kpi":
            _apply_kpi_doc_cell(model, rows, row, col, header, oldv, newv, registry, edits, needs_review, seed=seed)


def _classify_doc_table(header: list[str]) -> str | None:
    keys = {_norm(h) for h in header}
    if _norm("质量与风险控制要求") in keys and (_norm("活动编号") in keys or _norm("活动名称") in keys):
        return "kcp"
    if _norm("角色名称") in keys or _norm("授权规则") in keys:
        return "roles"
    if _norm("活动描述") in keys and _norm("责任角色") in keys:
        return "l5"
    if _norm("指标名称") in keys or (_norm("指标定义") in keys and _norm("目标值") in keys):
        return "kpi"
    return None


def _doc_col_index(rows: list[list[str]], aliases: Iterable[str]) -> int | None:
    hdr = rows[0] if rows else []
    for a in aliases:
        for i, h in enumerate(hdr):
            if _norm(h) == _norm(a):
                return i
    return None


def _apply_roles_doc_cell(model: FlowModel, rows: list[list[str]], row: int, col: int, header: str,
                          oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                          needs_review: list[dict[str, Any]], *, header_row: list[str]) -> None:
    values = rows[row - 1] if row - 1 < len(rows) else []
    seq_col = _doc_col_index(rows, ["序号"])
    seq = _clean(values[seq_col]).strip() if seq_col is not None and seq_col < len(values) else ""
    role = next((r for r in model.roles if str(r.code) == seq), None)
    if role is None and len(model.roles) == len(rows) - 1:
        cand = model.roles[row - 2]
        role = cand
    if role is None:
        needs_review.append({"type": "unmatched_doc_cell", "scope": "doc.roles",
                             "message": f"文档角色表第{row}行（序号 {seq}）无法匹配模型角色 → NeedsReview"})
        return
    h = _norm(header)
    if h == _norm("角色名称"):
        new_name = newv.strip()
        old_name = str(role.name)
        if not new_name:
            needs_review.append({"type": "empty_role_name", "scope": "doc.roles", "message": "角色名称被清空 → NeedsReview"})
            return
        # collision with another role
        other = next((r for r in model.roles if r.id != role.id and _norm(r.name) == _norm(new_name)), None)
        if other is not None:
            needs_review.append({"type": "role_name_collision", "scope": "doc.roles", "row": row,
                                 "candidate": {"id": other.id, "name": other.name},
                                 "message": f"角色改名「{old_name}」→「{new_name}」与既有角色碰撞 → NeedsReview，不自动合并"})
            return
        role.name = new_name
        registry.rename(str(role.id), new_name=new_name, reason="doc_role_renamed")
        replaced = _cascade_role_rename(model, role, old_name, new_name)
        edits.append({"scope": "doc.roles", "type": "role_renamed", "target": role.id, "code": role.code,
                      "row": row, "column": col, "letter": col_letter(col), "header": header,
                      "before": old_name, "after": new_name, "cascade_replaced": len(replaced),
                      "cascade_locations": [x["path"] for x in replaced[:30]]})
        return
    if h == _norm("角色职责"):
        role.duties = [ln.strip() for ln in newv.split("\n") if ln.strip()]
    elif h in (_norm("对应岗位/职位"), _norm("对应岗位")):
        role.positions = [ln.strip() for ln in newv.split("\n") if ln.strip()]
    elif h == _norm("授权规则"):
        role.authorization_rules = [ln.strip() for ln in newv.split("\n") if ln.strip()]
    else:
        return
    edits.append({"scope": "doc.roles", "type": "doc_cell_edited", "target": role.id, "code": role.code,
                  "row": row, "column": col, "letter": col_letter(col), "header": header,
                  "field": h, "before": oldv, "after": newv, "entity_type": "role"})
    if h == _norm("角色职责"):
        # duties may reference role names / thresholds; scan numeric thresholds for downstream cross references
        _threshold_reconcile(model, role, oldv, newv, header=header, row=row, col=col, title="doc.roles",
                             needs_review=needs_review, exclude_code=str(role.code))


def _cascade_role_rename(model: FlowModel, role: Any, old_name: str, new_name: str) -> list[dict[str, Any]]:
    """Replace old role name across every modeled field (doc/support/scene projections)."""
    changed: list[dict[str, Any]] = []
    rid = str(role.id)
    # role_refs -> role_text
    for a in model.activities:
        if rid in (a.role_refs or []) or old_name in _clean(a.role_text):
            if old_name in _clean(a.role_text):
                a.role_text = a.role_text.replace(old_name, new_name)
                changed.append({"path": f"activities[{a.code}].role_text", "before": old_name, "after": new_name})
    for sc in getattr(model, "scene_columns", []) or []:
        if old_name in _clean(sc.role_text):
            sc.role_text = sc.role_text.replace(old_name, new_name)
            changed.append({"path": f"scene_columns[{sc.code}].role_text", "before": old_name, "after": new_name})
    for s in model.scenes:
        if isinstance(getattr(s, "role_assignments", None), dict):
            for k, v in list(s.role_assignments.items()):
                if old_name in _clean(v):
                    s.role_assignments[k] = _clean(v).replace(old_name, new_name)
    # global textual replacement across data fields (skip provenance/extras/ids/aliases)
    repl: list[dict[str, Any]] = []
    _deep_replace(model, old_name, new_name, path="", changed=repl)
    for item in repl:
        if item["path"].startswith(".roles") and item["path"].endswith(".name"):
            continue
        changed.append(item)
    # notify / responsible role refs stay; role name is the canonical display
    return changed


def _apply_l5_doc_cell(model: FlowModel, rows: list[list[str]], row: int, col: int, header: str,
                       oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                       needs_review: list[dict[str, Any]], *, seed: str = "") -> None:
    values = rows[row - 1] if row - 1 < len(rows) else []
    code = _clean(values[0]).strip() if values else ""
    act = next((a for a in model.activities if str(a.code) == code), None)
    if act is None:
        needs_review.append({"type": "unmatched_doc_cell", "scope": "doc.l5",
                             "message": f"文档 L5 表第{row}行（编号 {code}）无法匹配模型活动 → NeedsReview"})
        return
    h = _norm(header)
    field = None
    if h == _norm("活动名称"):
        field = "name"
        act.name = newv
        for t in model.l6_tasks:
            if t.l5_ref == act.id:
                t.l5_name = newv
        for b in model.bi_items:
            if b.l5_ref == act.id:
                b.l5_name = newv
        for k in model.kcps:
            if k.activity_ref == act.id:
                k.activity_name = newv
        for n in model.flow_nodes:
            if n.activity_ref == act.id:
                n.name = newv
        for sc in getattr(model, "scene_columns", []) or []:
            if sc.activity_ref == act.id:
                sc.name = newv
                sc.title = f"{act.code} {newv}".strip()
        registry.rename(str(act.id), new_name=newv, reason="doc_l5_renamed")
    elif h == _norm("活动描述"):
        field = "description"
        act.description = newv
    elif h == _norm("责任角色"):
        field = "role_text"
        act.role_text = newv
        act.role_refs = _resolve_role_refs(model, newv)
        for sc in getattr(model, "scene_columns", []) or []:
            if sc.activity_ref == act.id:
                sc.role_text = newv
    elif h == _norm("输入"):
        field = "inputs"
        act.inputs = [ln.strip() for ln in newv.split("\n") if ln.strip()]
    elif h == _norm("输出"):
        field = "outputs"
        act.outputs = [ln.strip() for ln in newv.split("\n") if ln.strip()]
    elif h == _norm("编号"):
        field = "code"
        old_code = str(act.code)
        act.code = newv
        for t in model.l6_tasks:
            if t.l5_ref == act.id and str(t.code).startswith(old_code + "-"):
                t.code = newv + str(t.code)[len(old_code):]
        registry.rename(str(act.id), new_code=newv, reason="doc_l5_code_edited")
    else:
        return
    edits.append({"scope": "doc.l5", "type": "doc_cell_edited", "target": act.id, "code": act.code,
                  "row": row, "column": col, "letter": col_letter(col), "header": header, "field": field,
                  "before": oldv, "after": newv, "entity_type": "activity"})
    if field == "description":
        _threshold_reconcile(model, act, oldv, newv, header=header, row=row, col=col, title="doc.l5",
                             needs_review=needs_review, exclude_code=str(act.code))


def _apply_kcp_doc_cell(model: FlowModel, rows: list[list[str]], row: int, col: int, header: str,
                        oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                        needs_review: list[dict[str, Any]], *, seed: str = "") -> None:
    values = rows[row - 1] if row - 1 < len(rows) else []
    code = _clean(values[0]).strip() if values else ""
    act = next((a for a in model.activities if str(a.code) == code), None)
    cand = [k for k in model.kcps if act is not None and str(k.activity_ref) == act.id]
    kcp = cand[0] if cand else (model.kcps[row - 2] if 0 <= row - 2 < len(model.kcps) else None)
    if kcp is None:
        needs_review.append({"type": "unmatched_doc_cell", "scope": "doc.kcp",
                             "message": f"文档 KCP 表第{row}行（activity {code}）无法匹配模型 KCP → NeedsReview"})
        return
    h = _norm(header)
    field = None
    if h == _norm("质量与风险控制要求"):
        field = "control_requirement"
        kcp.control_requirement = newv
        if hasattr(kcp, "control_requirement_text"):
            kcp.control_requirement_text = newv
    elif h == _norm("活动名称"):
        field = "activity_name"
        kcp.activity_name = newv
    elif h == _norm("配套PPI"):
        field = "ppi_support_text"
        kcp.ppi_support_text = newv
    else:
        return
    edits.append({"scope": "doc.kcp", "type": "doc_cell_edited", "target": kcp.id, "code": getattr(kcp, "code", ""),
                  "row": row, "column": col, "letter": col_letter(col), "header": header, "field": field,
                  "before": oldv, "after": newv, "entity_type": "kcp"})
    if field == "control_requirement":
        _threshold_reconcile(model, kcp, oldv, newv, header=header, row=row, col=col, title="doc.kcp",
                             needs_review=needs_review, exclude_code=str(getattr(kcp, "code", "")))


def _apply_kpi_doc_cell(model: FlowModel, rows: list[list[str]], row: int, col: int, header: str,
                        oldv: str, newv: str, registry: EntityRegistryStore, edits: list[dict[str, Any]],
                        needs_review: list[dict[str, Any]], *, seed: str = "") -> None:
    values = rows[row - 1] if row - 1 < len(rows) else []
    hdr = rows[0] if rows else []
    name_col = _doc_col_index(rows, ["指标名称"])
    name = _clean(values[name_col]).strip() if name_col is not None and name_col < len(values) else ""
    seq_col = _doc_col_index(rows, ["序号"])
    seq = _clean(values[seq_col]).strip() if seq_col is not None and seq_col < len(values) else ""
    metric = next((m for m in model.metrics if _norm(m.name) == _norm(name) or (seq and str(m.seq) == seq)), None)
    if metric is None:
        metric = model.metrics[row - 2] if 0 <= row - 2 < len(model.metrics) else None
    if metric is None:
        needs_review.append({"type": "unmatched_doc_cell", "scope": "doc.kpi",
                             "message": f"文档 KPI 表第{row}行（{name}）无法匹配模型指标 → NeedsReview"})
        return
    h = _norm(header)
    mapping = {
        _norm("指标名称"): "name", _norm("指标定义"): "definition", _norm("设置目的"): "purpose",
        _norm("目标值"): "target", _norm("责任角色"): "responsible_role_text",
        _norm("指标类型"): "metric_type", _norm("计算公式"): "formula", _norm("适用范围"): "scope",
        _norm("统计频率"): "frequency", _norm("统计维度"): "dimension", _norm("度量单位"): "unit",
        _norm("指标成熟度"): "maturity", _norm("数据来源"): "data_source", _norm("序号"): "seq",
    }
    if h not in mapping:
        return
    field = mapping[h]
    if field == "seq":
        try:
            metric.seq = int(newv)
        except Exception:  # noqa: BLE001
            pass
    elif field == "responsible_role_text":
        metric.responsible_role_text = newv
        refs = _resolve_role_refs(model, newv)
        if refs:
            metric.responsible_role_ref = refs[0]
    else:
        setattr(metric, field, newv)
    edits.append({"scope": "doc.kpi", "type": "doc_cell_edited", "target": metric.id,
                  "code": getattr(metric, "code", ""), "row": row, "column": col, "letter": col_letter(col),
                  "header": header, "field": field, "before": oldv, "after": newv, "entity_type": "metric"})
    if field == "target":
        # PPI <-> metric consistency check
        ppi = next((p for p in model.ppis if str(getattr(p, "id", "")) == str(getattr(metric, "source_ppi_ref", "") or "")), None)
        if ppi is None:
            ppi = next((p for p in model.ppis if str(getattr(p, "metric_ref", "") or "") == str(metric.id)), None)
        if ppi is not None and _norm(getattr(ppi, "target", "")) != _norm(newv):
            needs_review.append({
                "type": "kpi_ppi_target_inconsistency", "scope": "doc.kpi", "row": row, "column": col,
                "metric_id": metric.id, "metric_code": getattr(metric, "code", ""),
                "metric_target_before": oldv, "metric_target_after": newv,
                "ppi_id": getattr(ppi, "id", ""), "ppi_code": getattr(ppi, "code", ""),
                "ppi_target": getattr(ppi, "target", ""),
                "message": (f"KPI 指标 {getattr(metric, 'code', '')} 目标值由「{oldv}」改为「{newv}」，"
                            f"但关联 PPI {getattr(ppi, 'code', '')} 目标仍为「{getattr(ppi, 'target', '')}」→ 标 NeedsReview/告警，不静默判一致"),
            })
    _threshold_reconcile(model, metric, oldv, newv, header=header, row=row, col=col, title="doc.kpi",
                         needs_review=needs_review, exclude_code=str(getattr(metric, "code", "")))


# ---------------------------------------------------------------------------
# Projection helpers (pure, used by apply + replay)
# ---------------------------------------------------------------------------


def _scene_layout_from_snapshot(snap: Mapping[str, Any]) -> dict[str, Any] | None:
    sc = ((snap.get("values") or {}).get("scene")) or None
    if not isinstance(sc, Mapping):
        return None
    vals = [[_clean(x) for x in (r or [])] for r in (sc.get("values") or [])]
    return {
        "sheet_title": sc.get("sheet_title"),
        "sheet_id": sc.get("sheet_id"),
        "header": list(vals[1]) if len(vals) > 1 else list(sc.get("header") or []),
        "role_row": list(vals[2]) if len(vals) > 2 else list(sc.get("role_row") or []),
        "row1": list(vals[0]) if vals else [],
        "meta_col_count": 4,
    }


def _projection_outputs(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic projection artifact extracted from a write plan."""
    support: dict[str, Any] = {}
    for tab in ((plan.get("support") or {}).get("tabs") or []):
        key = str(tab.get("key") or tab.get("sheet") or "")
        writes = tab.get("writes") or []
        rows = []
        for w in writes:
            if w.get("op") in ("update", "noop", "rewrite") and isinstance(w.get("values"), list):
                rows = [[_clean(x) for x in (r or [])] for r in w.get("values")]
        support[key] = {"rows": rows, "row_start": (writes[0].get("row_start") if writes else None)}
    doc: dict[str, Any] = {}
    for t in ((plan.get("doc") or {}).get("tables") or []):
        doc[str(t.get("key"))] = {"rows": [[_clean(x) for x in (r or [])] for r in (t.get("rows") or [])]}
    scene = plan.get("scene") or {}
    return {
        "support": support,
        "doc": doc,
        "scene": {
            "header": [_clean(x) for x in (scene.get("header") or [])],
            "role_row_values": [_clean(x) for x in (scene.get("role_row_values") or [])],
            "rows": [{"sheet_row": r.get("sheet_row"), "values": [_clean(x) for x in (r.get("values") or [])]}
                     for r in (scene.get("rows") or [])],
            "checkmark_count": scene.get("checkmark_count"),
        },
    }


def _expected_doc_field_rows(model: FlowModel, kind: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    look = _lookups(model)
    issues: list[dict[str, Any]] = []
    rows = _doc_field_rows(kind, model, look, f"doc.{kind}", kind, issues)
    return rows, issues


def _build_plan(model: Any, template_schema: Mapping[str, Any] | None,
                layout: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """Projector plan + captured-model adaptation (employee BR multi-owning / BI merges)."""
    plan = build_write_plan(model, template_schema, scene_layout=layout) if template_schema else None
    if plan is None or plan.get("status") != "ready":
        return plan
    has_captured_rules = any(
        any(k in (getattr(rule, "extras", None) or {}) for k in ("owning_l5_codes", "owning_l6_codes"))
        for rule in (getattr(model, "business_rules", None) or [])
    )
    model_flags = getattr(model, "extras", None) or {}
    if has_captured_rules or bool(model_flags.get("support_captured_adaptation")):
        try:
            plan = adapt_write_plan(plan, model, support_only=True)
        except Exception:  # noqa: BLE001
            pass
    return plan


def _doc_row_key(kind: str, field_row: Mapping[str, Any]) -> str:
    if kind == "kcp":
        return _clean(field_row.get("activity_code"))
    if kind == "roles":
        return _clean(field_row.get("seq"))
    if kind == "l5":
        return _clean(field_row.get("code"))
    if kind == "kpi":
        return _clean(field_row.get("seq"))
    return ""


def _doc_table_kind(table: Mapping[str, Any]) -> str | None:
    hdr = table.get("header")
    if not hdr:
        rows = table.get("rows") or []
        hdr = normalize_header(rows[0] if rows else [])
    return _classify_doc_table([_clean(x) for x in (hdr or [])])


def _wait_for_doc_rows(adapter: Any, doc_token: str, block_id: str, expect_nrows: int,
                       sleep_fn: Callable[[float], Any] = time.sleep, attempts: int = 8) -> list[dict[str, Any]]:
    rb = read_doc_document(adapter, doc_token)
    for i in range(max(attempts, 1)):
        tables = rb.get("tables") or []
        t = next((x for x in tables if str(x.get("block_id")) == str(block_id)), None)
        if t is not None and len(t.get("rows") or []) == expect_nrows:
            break
        if i < attempts - 1:
            sleep_fn(0.5)
            rb = read_doc_document(adapter, doc_token)
    return rb


def _reconcile_doc_rows(adapter: Any, doc_token: str, model: FlowModel, *,
                        writes: list[dict[str, Any]], needs_review: list[dict[str, Any]],
                        sleep_fn: Callable[[float], Any] = time.sleep) -> dict[str, Any]:
    """Insert/delete doc table rows so row count matches the model, recording AI writes.

    Only structural row changes are performed here; cell texts of new rows are
    filled by DocTableWriter from the plan afterwards.
    """
    info: dict[str, Any] = {"deleted_rows": [], "inserted_rows": [], "unmatched": []}
    rb = read_doc_document(adapter, doc_token)
    tables = list(rb.get("tables") or [])
    by_kind: dict[str, dict[str, Any]] = {}
    for t in tables:
        k = _doc_table_kind(t)
        if k and k not in by_kind:
            by_kind[k] = t
    for kind in DOC_KINDS:
        t = by_kind.get(kind)
        if t is None:
            continue
        block_id = str(t.get("block_id") or "")
        exp_rows, _issues = _expected_doc_field_rows(model, kind)
        if kind == "roles":
            exp_names = [_clean(r.get("name")) for r in exp_rows]
            # delete surplus role rows not present in expected (bottom-up)
            while True:
                rb = read_doc_document(adapter, doc_token)
                t = next((x for x in (rb.get("tables") or []) if str(x.get("block_id")) == block_id), None)
                if t is None:
                    break
                data = list(t.get("rows") or [])[1:]
                names = [_clean((r or ["", ""])[1]).strip() for r in data]
                if len(data) <= len(exp_names):
                    break
                idx_del = None
                for i in range(len(data) - 1, -1, -1):
                    if names[i] not in exp_names:
                        idx_del = i
                        break
                if idx_del is None:
                    idx_del = len(data) - 1
                row_index = idx_del + 1
                adapter.delete_table_rows(doc_token, block_id, row_index, row_index + 1)
                writes.append({"kind": "doc_row_deleted", "doc_token": doc_token, "table_block_id": block_id,
                               "table_kind": kind, "row_index": row_index,
                               "before_row": [str(x) for x in (data[idx_del] or [])], "after_row": None})
                info["deleted_rows"].append({"kind": kind, "row_index": row_index, "key": names[idx_del]})
                _wait_for_doc_rows(adapter, doc_token, block_id, len(data) + 1 - 1, sleep_fn=sleep_fn)
            # insert missing role rows at their expected position
            for _pass in range(len(exp_names) + 2):
                rb = read_doc_document(adapter, doc_token)
                t = next((x for x in (rb.get("tables") or []) if str(x.get("block_id")) == block_id), None)
                if t is None:
                    break
                data = list(t.get("rows") or [])[1:]
                names = [_clean((r or ["", ""])[1]).strip() for r in data]
                if len(data) >= len(exp_names):
                    break
                pos = 0
                while pos < len(data) and pos < len(exp_names) and names[pos] == exp_names[pos]:
                    pos += 1
                # if current row at pos is an old role whose name is still expected later (insertion before it)
                row_index = pos + 1
                n_before = len(data) + 1
                adapter.insert_table_row(doc_token, block_id, row_index)
                writes.append({"kind": "doc_row_inserted", "doc_token": doc_token, "table_block_id": block_id,
                               "table_kind": kind, "row_index": row_index, "before_row": None,
                               "after_row": None, "inserted_key": exp_names[pos] if pos < len(exp_names) else ""})
                info["inserted_rows"].append({"kind": kind, "row_index": row_index,
                                               "key": exp_names[pos] if pos < len(exp_names) else ""})
                _wait_for_doc_rows(adapter, doc_token, block_id, n_before + 1, sleep_fn=sleep_fn)
            continue
        exp_keys = [_doc_row_key(kind, r) for r in exp_rows]
        exp_counts: dict[str, int] = {}
        for k in exp_keys:
            exp_counts[k] = exp_counts.get(k, 0) + 1
        # ---- deletions (bottom-up) ----
        changed = True
        while changed:
            changed = False
            rb = read_doc_document(adapter, doc_token)
            t = next((x for x in (rb.get("tables") or []) if str(x.get("block_id")) == block_id), None)
            if t is None:
                break
            data = list(t.get("rows") or [])[1:]
            cur_keys = [_clean((r or [""])[0]).strip() for r in data]
            seen: dict[str, int] = {}
            for i, k in enumerate(cur_keys):
                seen[k] = seen.get(k, 0) + 1
                if k not in exp_counts or seen[k] > exp_counts.get(k, 0):
                    row_index = i + 1  # header is table row 0
                    before_row = [str(x) for x in (data[i] or [])]
                    adapter.delete_table_rows(doc_token, block_id, row_index, row_index + 1)
                    writes.append({"kind": "doc_row_deleted", "doc_token": doc_token, "table_block_id": block_id,
                                   "table_kind": kind, "row_index": row_index, "before_row": before_row,
                                   "after_row": None})
                    info["deleted_rows"].append({"kind": kind, "row_index": row_index, "key": k,
                                                 "before": before_row[:4]})
                    _wait_for_doc_rows(adapter, doc_token, block_id, len(data) + 1 - 1, sleep_fn=sleep_fn)
                    changed = True
                    break
        # ---- insertions: each missing expected key is inserted exactly once ----
        inserted_keys: list[str] = []
        for _pass in range(max(len(exp_keys) - len(cur_keys), 0) + 8):
            rb = read_doc_document(adapter, doc_token)
            t = next((x for x in (rb.get("tables") or []) if str(x.get("block_id")) == block_id), None)
            if t is None:
                break
            data = list(t.get("rows") or [])[1:]
            cur_keys = [_clean((r or [""])[0]).strip() for r in data]
            seen = {}
            for k in cur_keys:
                seen[k] = seen.get(k, 0) + 1
            for k in inserted_keys:
                seen[k] = seen.get(k, 0) + 1
            missing = None
            # determine expected missing key (in expected order); append at end is correct when new entities are appended
            for k in exp_keys:
                if seen.get(k, 0) < exp_counts.get(k, 0):
                    missing = k
                    break
            if missing is None:
                break
            # choose insertion row index: position in expected order (0-based data index + 1) capped at current end
            exp_positions = [i for i, k in enumerate(exp_keys) if k == missing]
            target_data_idx = exp_positions[0] if exp_positions else len(data)
            target_data_idx = min(target_data_idx, len(data))
            row_index = target_data_idx + 1
            n_before = len(data) + 1
            adapter.insert_table_row(doc_token, block_id, row_index)
            writes.append({"kind": "doc_row_inserted", "doc_token": doc_token, "table_block_id": block_id,
                           "table_kind": kind, "row_index": row_index, "before_row": None, "after_row": None,
                           "inserted_key": missing})
            info["inserted_rows"].append({"kind": kind, "row_index": row_index, "key": missing})
            inserted_keys.append(missing)
            _wait_for_doc_rows(adapter, doc_token, block_id, n_before + 1, sleep_fn=sleep_fn)
    return info


def _apply_scene_derived_writes(adapter: Any, scene_token: str, plan: Mapping[str, Any], head_snap: Mapping[str, Any],
                                writes: list[dict[str, Any]], protected_cells: Iterable[Iterable[int]] = (),
                                *, sleep_fn: Callable[[float], Any] = time.sleep) -> dict[str, Any]:
    """Write only derived scene cells whose desired value differs from current online.

    User-edited cells are already reflected in the merged model, so desired ==
    current for them and they are not written.  Protected (ambiguous) cells are
    never written.
    """
    scene = plan.get("scene") or {}
    sc = ((head_snap.get("values") or {}).get("scene")) or {}
    sheet_id = str(sc.get("sheet_id") or scene.get("sheet_id") or "")
    cur = [[_clean(x) for x in (r or [])] for r in (sc.get("values") or [])]
    protected = {(int(r), int(c)) for r, c in (protected_cells or [])}
    desired: list[tuple[int, int, str]] = []
    hdr = scene.get("header") or []
    for j, v in enumerate(hdr):
        desired.append((2, j + 1, _clean(v)))
    for j, v in enumerate(scene.get("role_row_values") or []):
        desired.append((3, j + 1, _clean(v)))
    for r in scene.get("rows") or []:
        sheet_row = int(r.get("sheet_row") or 0)
        for j, v in enumerate(r.get("values") or []):
            desired.append((sheet_row, j + 1, _clean(v)))
    ranges: list[tuple[str, list[list[Any]]]] = []
    details: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row, col, val in desired:
        before = _cell(cur, row - 1, col - 1)
        if before == val:
            continue
        if (row, col) in protected:
            skipped.append({"row": row, "column": col, "why": "protected_ambiguous_cell", "before": before, "desired": val})
            continue
        if row < 2 or col < 1:
            continue
        a1 = f"{col_letter(col)}{row}"
        ref = f"{sheet_id}!{a1}:{a1}"
        ranges.append((ref, [[val]]))
        details.append({"kind": "scene_cell", "scene_token": scene_token, "sheet_id": sheet_id,
                        "cell": f"{col_letter(col)}{row}", "range": ref, "row": row, "column": col,
                        "before": before, "after": val})
    if ranges:
        adapter.batch_update_values(scene_token, ranges)
        writes.extend(details)
        if sleep_fn:
            try:
                sleep_fn(1.0)
            except Exception:  # noqa: BLE001
                pass
    return {"written_cells": len(details), "cells": details, "skipped": skipped}


def _support_cell_writes(before_snap: Mapping[str, Any], after_snap: Mapping[str, Any]) -> dict[str, Any]:
    """Derive exact support-sheet cell writes between two snapshots (for changelog/rollback)."""
    out: list[dict[str, Any]] = []
    btabs = {t.get("title"): t for t in (((before_snap.get("values") or {}).get("support") or {}).get("tabs") or [])}
    atabs = {t.get("title"): t for t in (((after_snap.get("values") or {}).get("support") or {}).get("tabs") or [])}
    for title, at in atabs.items():
        bt = btabs.get(title) or {}
        sid = str(at.get("sheet_id") or bt.get("sheet_id") or "")
        bmat = [[_clean(x) for x in (r or [])] for r in (bt.get("values") or [])]
        amat = [[_clean(x) for x in (r or [])] for r in (at.get("values") or [])]
        rows = max(len(bmat), len(amat))
        cols = max([len(r) for r in bmat + amat] + [0])
        for r in range(rows):
            for c in range(cols):
                bv = _cell(bmat, r, c)
                av = _cell(amat, r, c)
                if bv != av:
                    out.append({"kind": "support_cell", "sheet": title, "sheet_id": sid,
                                "cell": f"{col_letter(c + 1)}{r + 1}", "row": r + 1, "column": c + 1,
                                "before": bv, "after": av})
    return {"cells": out, "count": len(out)}


def _doc_cell_writes(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for t in plan.get("tables") or []:
        for ch in t.get("changes") or []:
            out.append({"kind": "doc_cell", "table": t.get("key"), "table_block_id": t.get("block_id"),
                        "row": ch.get("row"), "sheet_row": ch.get("sheet_row"), "col": ch.get("col"),
                        "header": ch.get("header"), "cell_block_id": ch.get("cell_block_id"),
                        "before": ch.get("old_text"), "after": ch.get("new_text")})
    return out


def _run_invariants(model: FlowModel) -> dict[str, Any]:
    try:
        from .invariants import InvariantEngine

        report = InvariantEngine().check(model)
        vs = []
        for v in getattr(report, "violations", []) or []:
            vs.append({"rule_id": getattr(v, "rule_id", ""), "object_type": getattr(v, "object_type", ""),
                       "object_code": getattr(v, "object_code", ""), "field": getattr(v, "field", ""),
                       "message": getattr(v, "message", "")})
        return {"ok": len(vs) == 0, "violation_count": len(vs), "violations": vs[:40]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}", "violation_count": None, "violations": []}


def _diagram_recompile(model: FlowModel, outdir: Path, *, timeout: int = 180,
                       deleted: str | None = None,
                       renamed_role: tuple[str, str] | None = None) -> dict[str, Any]:
    try:
        outdir.mkdir(parents=True, exist_ok=True)
        model_extras = getattr(model, "extras", None) or {}
        if str(model_extras.get("diagram_engine_adapter") or "") == "generic":
            from .diagram_service import render_source_flow_diagram
            res = render_source_flow_diagram(model, outdir)
            audit = res.get("flowaudit") or {}
            png_path = res.get("png_path")
            return {
                "attempted": True,
                "ok": bool(res.get("ready_for_embed")),
                "compile_scheme": "diagram_service.render_source_flow_diagram",
                "audit_pass": audit.get("pass"),
                "audit_fail": audit.get("fail"),
                "audit_failed": audit.get("failed"),
                "real_pass53": bool(res.get("real_pass53")),
                "pngs": ([{"file": Path(png_path).name, "path": png_path,
                           "sha256": res.get("png_sha256")}] if png_path else []),
                "outdir": str((outdir / "out").resolve()),
                "flowgen_exit": (res.get("flowgen") or {}).get("exit_code"),
            }
        # Capability-based dispatch: no specific process code is privileged here.
        # Compile only from the model's own graph. A missing graph is a real
        # capability gap and must surface as NeedsReview; using a bundled
        # legacy golden spec here would silently replace another process's
        # diagram with an unrelated business flow.
        has_explicit_flow_graph = bool(getattr(model, "flow_nodes", None))
        if not has_explicit_flow_graph:
            if not deleted and not renamed_role:
                return {"attempted": False, "ok": None, "reason": "no_structural_diagram_edit"}
            return {"attempted": False, "ok": None,
                    "reason": "diagram_model_missing_flow_graph"}
        from .flow_engine8 import compile_and_run8

        res = compile_and_run8(model, outdir, timeout=timeout)
        run = res.get("run") or {}
        audit = run.get("flowaudit") or {}
        return {
            "attempted": True, "ok": bool(run.get("real_pass53")),
            "compile_scheme": "flow_engine8.compile_and_run8",
            "spec_sha256": (res.get("compile") or {}).get("spec_sha256"),
            "audit_pass": audit.get("pass"), "audit_fail": audit.get("fail"),
            "audit_failed": audit.get("failed"),
            "real_pass53": run.get("real_pass53"),
            "pngs": run.get("pngs"),
            "outdir": str((outdir / "out").resolve()),
            "flowgen_exit": (run.get("flowgen") or {}).get("exit_code"),
            "flowgen_stderr": ((run.get("flowgen") or {}).get("stderr") or "")[-400:],
        }
    except Exception as exc:  # noqa: BLE001
        return {"attempted": True, "ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}


# ---------------------------------------------------------------------------
# apply_sync: the product sync entry (detect + optional real write-back)
# ---------------------------------------------------------------------------


def _stable_idem_key(tokens: Mapping[str, str], head_hash: str, hint: str | None, model_hash: str) -> str:
    return _sha({"tokens": dict(tokens), "head": head_hash, "hint": _clean(hint), "model": model_hash})


def apply_sync(
    adapter: Any,
    tokens: Any,
    *,
    state_dir: str | Path,
    model_path: str | Path | None = None,
    template_schema: Any = None,
    hint: str | None = None,
    base_revision: Any = None,
    base_snapshot_hash: str | None = None,
    allow_write: bool = False,
    actor: str = "user",
    job_id: str | None = None,
    idempotency_key: str | None = None,
    policy: SchemaPolicy | None = None,
    comment_reader: Callable[..., Any] | None = None,
    max_rebase: int = 2,
    op_delay: float = 0.0,
    recompile_diagram: bool = True,
    replace_diagram_image: bool = False,
    pre_write_hook: Callable[[dict[str, Any]], Any] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    result_path: str | Path | None = None,
) -> dict[str, Any]:
    """Sync a testbed copy: read online evidence, merge edits, optionally write back.

    ``allow_write=False`` (default) never writes online content.  When there is
    no baseline yet the current online state becomes the immutable baseline
    (status ``baseline_created``, write_calls=0).

    Returns a JSON-serialisable dict (schema ``SYNC_APPLY_SCHEMA``).  Key fields:
    ok, status, applied, no_op, write_calls, base_revision, head_revision,
    revision (after), base_snapshot_hash, head_snapshot_hash, changeset,
    doc_block_diff, intent, merge (edits/needs_review/cascades), writes,
    chain_order, readback, change_log (id/hash), entity_registry, replay,
    rollback info on rollback_change.
    """
    started = _now_iso()
    tok = normalize_tokens(tokens)
    if not tok["doc"] or not tok["support"]:
        raise ValueError("tokens.doc and tokens.support are required")
    sd = Path(state_dir)
    sd.mkdir(parents=True, exist_ok=True)
    job_id = job_id or f"sync-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    pol = policy or SchemaPolicy(data_area_tabs=(TAB_BI, TAB_L6, TAB_BR))
    if isinstance(template_schema, (str, Path)):
        template_schema = json.loads(Path(template_schema).read_text(encoding="utf-8"))
    if template_schema is not None and not isinstance(template_schema, Mapping):
        template_schema = None
    if isinstance(template_schema, Mapping):
        try:
            (sd / "template_schema.json").write_text(json.dumps(template_schema, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    # ---- model state -------------------------------------------------------
    model, model_rev, model_path_saved, model_hash = _load_model_state(sd, model_path)
    if model_path is None:
        model_path = model_path_saved
    registry = EntityRegistryStore(sd)
    registry.sync_from_model(model)

    # ---- baseline ----------------------------------------------------------
    ledger = load_state(sd) or {}
    prev_snap: dict[str, Any] | None = None
    if ledger.get("latest_snapshot_path"):
        p = Path(str(ledger["latest_snapshot_path"]))
        if p.is_file():
            prev_snap = json.loads(p.read_text(encoding="utf-8"))

    chain_order: list[dict[str, Any]] = []

    def stage(name: str, **kw: Any) -> None:
        chain_order.append({"stage": name, "at": _now_iso(), **kw})

    stage("read_online_snapshot", actor=actor)
    head_snap = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader, run_id=job_id)
    if prev_snap is None:
        saved = save_snapshot(head_snap, sd, run_id=job_id)
        ledger = _init_ledger(sd, tok, pol, template_schema, model_path, model_rev, model_hash, head_snap, saved,
                             actor=actor, job_id=job_id)
        entry = append_entry(sd, {
            "kind": "baseline", "job_id": job_id, "actor": actor,
            "base_revision": head_snap.get("revision"), "head_revision": head_snap.get("revision"),
            "base_snapshot_hash": None, "head_snapshot_hash": head_snap.get("content_hash"),
            "model_revision_before": model_rev, "model_revision_after": model_rev,
            "observed_delta": {"changes": [], "baseline_created": True},
            "writes": [], "readback": {"snapshot_hash": head_snap.get("content_hash")},
            "generator": GENERATOR, "spec_version": SPEC_VERSION,
        })
        out = _envelope(ok=True, status="baseline_created", applied=False, no_op=True, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=None, changeset=None, entry=entry, chain_order=chain_order,
                        extra={"note": "首次同步：保存不可变基线快照，零写入"})
        _maybe_write_result(result_path, out)
        return out

    # ---- idempotency cache ------------------------------------------------
    head_hash = str(head_snap.get("content_hash"))
    reset_model, _r0, _p0, reset_hash = (None, 0, "", "")
    ik = idempotency_key or _stable_idem_key(tok, head_hash, hint, str(ledger.get("base_model_hash") or model_hash))
    if idempotency_key:
        prior = _find_prior_applied(sd, idempotency_key, head_hash)
        if prior is not None:
            out = dict(prior)
            out["idempotent_replay"] = True
            out["write_calls"] = 0
            out["write_calls_this_run"] = 0
            out["reused_change_log_id"] = prior.get("change_log", {}).get("id")
            stage("idempotent_cache_hit", reused_entry=out["reused_change_log_id"])
            _maybe_write_result(result_path, out)
            return out

    # ---- revision / snapshot fence at start --------------------------------
    if base_revision is not None and str(base_revision) != str(head_snap.get("revision")):
        out = _envelope(ok=False, status="revision_conflict", applied=False, no_op=False, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=prev_snap, changeset=None, entry=None, chain_order=chain_order,
                        extra={"error": {"code": "REVISION_CONFLICT", "base_revision": base_revision,
                                         "current_revision": head_snap.get("revision"),
                                         "recoverable": True,
                                         "hint": "baseRevision 与线上不一致：未写入；请重读/rebase（重试不带旧 base 或传新值）"},
                               "revision_conflict": True, "retryable": True})
        _maybe_write_result(result_path, out)
        return out
    if base_snapshot_hash is not None and str(base_snapshot_hash) != str(prev_snap.get("content_hash")):
        out = _envelope(ok=False, status="snapshot_conflict", applied=False, no_op=False, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=prev_snap, changeset=None, entry=None, chain_order=chain_order,
                        extra={"error": {"code": "SNAPSHOT_CONFLICT", "base_snapshot_hash": base_snapshot_hash,
                                         "baseline_snapshot_hash": prev_snap.get("content_hash"),
                                         "recoverable": True,
                                         "hint": "baseSnapshotHash 与基线不一致：未写入；请重读/rebase"},
                               "snapshot_conflict": True, "retryable": True})
        _maybe_write_result(result_path, out)
        return out

    # ---- diff + block diff + intent -----------------------------------------
    events = ledger.get("self_write_events") or []
    changeset = StructuralDiff(pol).diff(prev_snap, head_snap, events=events, hint=hint)
    block_diff = doc_block_diff(prev_snap.get("doc_blocks"), head_snap.get("doc_blocks"))
    changeset["doc_block_diff"] = {k: v for k, v in block_diff.items() if k not in ("added", "removed", "modified")}
    changeset["observed_delta"] = {
        "revision": {"before": prev_snap.get("revision"), "after": head_snap.get("revision")},
        "table_revisions": {"before": prev_snap.get("table_revisions"), "after": head_snap.get("table_revisions")},
        "doc_block_diff": {k: block_diff.get(k) for k in ("added_count", "removed_count", "modified_count", "changed")},
        "changes_count": changeset.get("change_count"),
        "by_type": changeset.get("counts", {}).get("by_type"),
        "block_diff_ref": "doc_block_diff",
    }
    claims = parse_hint_claims(hint, model)
    hint_result = evaluate_claims(claims, changeset.get("changes") or [], model, hint)
    changeset["intent"] = hint_result
    changeset["hint_conflict"] = bool(hint_result.get("hint_conflict"))
    changeset["hint_unmatched"] = bool(hint_result.get("hint_unmatched"))
    changeset["needs_review"] = [n for n in (changeset.get("needs_review") or [])
                                 if not str(n.get("type") or "").startswith(("intent", "hint"))]
    stage("diff_computed", changes=changeset.get("change_count"), block_diff=changeset["observed_delta"]["doc_block_diff"],
          hint_conflict=changeset["hint_conflict"], hint_unmatched=changeset["hint_unmatched"])

    # ---- schema gate --------------------------------------------------------
    schema_decision = (changeset.get("schema_check") or {}).get("decision")
    if schema_decision == "reject" or changeset.get("decision") == "schema_violation":
        entry = append_entry(sd, {
            "kind": "schema_violation", "job_id": job_id, "actor": actor,
            "base_revision": prev_snap.get("revision"), "head_revision": head_snap.get("revision"),
            "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": head_hash,
            "model_revision_before": model_rev, "model_revision_after": model_rev,
            "intent": hint_result, "observed_delta": changeset.get("observed_delta"),
            "changeset": _changeset_brief(changeset), "writes": [],
            "needs_review": (changeset.get("schema_check") or {}).get("violations") or [],
            "generator": GENERATOR, "spec_version": SPEC_VERSION,
        })
        out = _envelope(ok=False, status="schema_violation", applied=False, no_op=False, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=prev_snap, changeset=changeset, entry=entry, chain_order=chain_order,
                        doc_block_diff=block_diff,
                        extra={"error": {"code": "SCHEMA_VIOLATION", "recoverable": False,
                                         "violations": (changeset.get("schema_check") or {}).get("violations") or [],
                                         "hint": "受保护配置被改动：拒绝按内容刷新，零写入"},
                               "schema_violation": True, "needs_review": (changeset.get("schema_check") or {}).get("violations") or []})
        _maybe_write_result(result_path, out)
        return out

    # ---- pure no-op / self-write isolated -----------------------------------
    if not (changeset.get("changes") or []) and not hint_result.get("hint_conflict") and not changeset.get("needs_review"):
        saved = save_snapshot(head_snap, sd, run_id=job_id)
        receipt = _noop_receipt(job_id, prev_snap, head_snap, changeset, ledger)
        entry = append_entry(sd, {
            "kind": "noop", "job_id": job_id, "actor": actor,
            "base_revision": prev_snap.get("revision"), "head_revision": head_snap.get("revision"),
            "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": head_hash,
            "model_revision_before": model_rev, "model_revision_after": model_rev,
            "intent": hint_result, "observed_delta": changeset.get("observed_delta"),
            "changeset": _changeset_brief(changeset), "writes": [],
            "readback": {"snapshot_hash": head_hash, "readback_hash": readback_content_hash(head_snap.get("values"))},
            "self_write_filtered": bool(changeset.get("self_write_filtered")),
            "generator": GENERATOR, "spec_version": SPEC_VERSION,
        })
        ledger["latest_snapshot_hash"] = head_hash
        ledger["latest_snapshot_path"] = saved["path"]
        ledger["sync_snapshot_hash"] = head_hash
        ledger["last_check"] = {"run_id": job_id, "at": _now_iso(), "status": "no_op"}
        ledger["updated_at"] = _now_iso()
        save_state(sd, ledger)
        stage("no_op")
        out = _envelope(ok=True, status="no_op", applied=False, no_op=True, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=prev_snap, changeset=changeset, entry=entry, chain_order=chain_order,
                        doc_block_diff=block_diff,
                        extra={"noop_receipt": receipt, "needs_review": changeset.get("needs_review") or [],
                               "self_write_filtered": bool(changeset.get("self_write_filtered")),
                               "self_write_event": changeset.get("self_write_event"),
                               "write_calls_this_run": 0})
        _maybe_write_result(result_path, out)
        return out

    # ---- hint-only conflict / unresolved with no real changes ---------------
    if not (changeset.get("changes") or []):
        nr = list(changeset.get("needs_review") or []) + list(hint_result.get("needs_review") or [])
        status = "hint_conflict" if changeset.get("hint_conflict") else "needs_review"
        saved = save_snapshot(head_snap, sd, run_id=job_id)
        entry = append_entry(sd, {
            "kind": status, "job_id": job_id, "actor": actor,
            "base_revision": prev_snap.get("revision"), "head_revision": head_snap.get("revision"),
            "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": head_hash,
            "model_revision_before": model_rev, "model_revision_after": model_rev,
            "intent": hint_result, "observed_delta": changeset.get("observed_delta"),
            "changeset": _changeset_brief(changeset), "writes": [], "needs_review": nr,
            "online_authoritative": True, "generator": GENERATOR, "spec_version": SPEC_VERSION,
        })
        stage(status)
        out = _envelope(ok=False, status=status, applied=False, no_op=False, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=prev_snap, changeset=changeset, entry=entry, chain_order=chain_order,
                        doc_block_diff=block_diff,
                        extra={"needs_review": nr, "hint_conflict": bool(changeset.get("hint_conflict")),
                               "hint_unmatched": True, "online_authoritative": True,
                               "reply_md": _render_sync_reply(status=status, applied=False, nr=nr,
                                                              hint_result=hint_result, changeset=changeset),
                               "error": {"code": status.upper(), "recoverable": True,
                                         "detail": "提示与线上证据不一致/未获证据；以线上为准，零写入"}})
        _maybe_write_result(result_path, out)
        return out

    # ---- dry-run (detect only) ----------------------------------------------
    if not allow_write:
        draft_model = FlowModel.from_dict(copy.deepcopy(model.to_dict()))
        draft_reg = EntityRegistryStore(sd, data=registry.data)
        merge = merge_observed_edits(draft_model, prev_snap, head_snap, changeset, registry=draft_reg,
                                     hint_result=hint_result, block_diff=block_diff,
                                     seed=str(prev_snap.get("content_hash") or ""))
        nr = list(changeset.get("needs_review") or []) + list(hint_result.get("needs_review") or []) + merge["needs_review"]
        saved = save_snapshot(head_snap, sd, run_id=job_id)
        ledger["last_observed_snapshot_hash"] = head_hash
        ledger["last_observed_snapshot_path"] = saved["path"]
        ledger["last_check"] = {"run_id": job_id, "at": _now_iso(), "status": "changes_detected_dry_run"}
        ledger["updated_at"] = _now_iso()
        save_state(sd, ledger)
        entry = append_entry(sd, {
            "kind": "dry_run_changes", "job_id": job_id, "actor": actor,
            "base_revision": prev_snap.get("revision"), "head_revision": head_snap.get("revision"),
            "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": head_hash,
            "model_revision_before": model_rev, "model_revision_after": model_rev,
            "intent": hint_result, "observed_delta": changeset.get("observed_delta"),
            "changeset": _changeset_brief(changeset), "writes": [],
            "merge_preview": {"edit_count": merge["edit_count"], "edits": merge["edits"][:80],
                              "needs_review": nr[:80], "cascades": list(merge["cascades"])},
            "needs_review": nr, "generator": GENERATOR, "spec_version": SPEC_VERSION,
        })
        out = _envelope(ok=True, status="changes_detected", applied=False, no_op=False, write_calls=0,
                        job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=head_snap,
                        prev_snap=prev_snap, changeset=changeset, entry=entry, chain_order=chain_order,
                        doc_block_diff=block_diff,
                        extra={"dry_run": True, "merge_preview": {"edit_count": merge["edit_count"],
                                                                  "edits": merge["edits"][:80],
                                                                  "needs_review": nr[:80]},
                               "needs_review": nr, "hint_conflict": bool(changeset.get("hint_conflict")),
                               "hint_unmatched": bool(changeset.get("hint_unmatched")),
                               "reply_md": _render_sync_reply(status="changes_detected", applied=False, nr=nr,
                                                              hint_result=hint_result, changeset=changeset)})
        _maybe_write_result(result_path, out)
        return out

    # ======================================================================
    # WRITE PATH (allow_write=True) with pre-write fence + rebase loop
    # ======================================================================
    work = None
    rebase_events: list[dict[str, Any]] = []
    final_merge: dict[str, Any] | None = None
    final_plan: dict[str, Any] | None = None
    final_hint = hint_result
    final_changeset = changeset
    final_head = head_snap
    final_block_diff = block_diff
    cur_model = FlowModel.from_dict(copy.deepcopy(model.to_dict()))
    cur_reg = EntityRegistryStore(sd, data=registry.data)
    for attempt in range(max(int(max_rebase), 0) + 1):
        draft_model = FlowModel.from_dict(copy.deepcopy(cur_model.to_dict()))
        draft_reg = EntityRegistryStore(sd, data=cur_reg.data)
        merge = merge_observed_edits(draft_model, prev_snap, final_head, final_changeset, registry=draft_reg,
                                     hint_result=final_hint, block_diff=final_block_diff,
                                     seed=str(prev_snap.get("content_hash") or ""))
        layout = _scene_layout_from_snapshot(final_head)
        stage("scene_parse_and_merge", edits=merge["edit_count"],
              scenes=len(draft_model.scenes), activities=[a.code for a in draft_model.activities],
              cascade_count=len(merge["cascades"]))
        plan = _build_plan(draft_model, template_schema, layout) if template_schema else None
        if plan is None or plan.get("status") != "ready":
            nr = list(final_changeset.get("needs_review") or []) + list(final_hint.get("needs_review") or []) + merge["needs_review"]
            if plan is not None:
                nr.extend(plan.get("needs_review") or [])
            out = _envelope(ok=False, status="needs_review", applied=False, no_op=False, write_calls=0,
                            job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=final_head,
                            prev_snap=prev_snap, changeset=final_changeset, entry=None, chain_order=chain_order,
                            doc_block_diff=final_block_diff,
                            extra={"needs_review": nr, "merge_preview": {"edits": merge["edits"][:80]},
                                   "error": {"code": "PLAN_NEEDS_REVIEW", "recoverable": False,
                                             "detail": "投影计划未就绪：零写入", "plan_needs_review": (plan or {}).get("needs_review")},
                                   "reply_md": _render_sync_reply(status="needs_review", applied=False, nr=nr,
                                                                  hint_result=final_hint, changeset=final_changeset)})
            _maybe_write_result(result_path, out)
            return out
        # ---- pre-write fence: re-read online state, auto-rebase if drifted -----
        if pre_write_hook is not None and attempt == 0:
            try:
                pre_write_hook({"attempt": attempt, "job_id": job_id, "tok": tok, "state_dir": str(sd)})
            except Exception as exc:  # noqa: BLE001
                stage("pre_write_hook_error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
        check_snap = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader,
                                      run_id=f"{job_id}-fence-{attempt}")
        if str(check_snap.get("content_hash")) != str(final_head.get("content_hash")):
            rebase_events.append({
                "attempt": attempt + 1, "base_revision": prev_snap.get("revision"),
                "head_revision_before": final_head.get("revision"), "head_revision_detected": check_snap.get("revision"),
                "expected_hash": final_head.get("content_hash"), "detected_hash": check_snap.get("content_hash"),
                "action": "rebase_reread" if attempt < max_rebase else "abort_conflict",
            })
            if attempt < max_rebase:
                # rebase: latest online state becomes new head; merge from the same baseline so both edits survive
                final_head = check_snap
                final_changeset = StructuralDiff(pol).diff(prev_snap, final_head, events=events, hint=hint)
                final_block_diff = doc_block_diff(prev_snap.get("doc_blocks"), final_head.get("doc_blocks"))
                final_changeset["doc_block_diff"] = {k: v for k, v in final_block_diff.items() if k not in ("added", "removed", "modified")}
                final_changeset["observed_delta"] = {
                    "revision": {"before": prev_snap.get("revision"), "after": final_head.get("revision")},
                    "table_revisions": {"before": prev_snap.get("table_revisions"), "after": final_head.get("table_revisions")},
                    "doc_block_diff": {k: final_block_diff.get(k) for k in ("added_count", "removed_count", "modified_count", "changed")},
                    "changes_count": final_changeset.get("change_count"),
                    "by_type": final_changeset.get("counts", {}).get("by_type"), "block_diff_ref": "doc_block_diff",
                    "rebased": True,
                }
                final_claims = parse_hint_claims(hint, draft_model)
                final_hint = evaluate_claims(final_claims, final_changeset.get("changes") or [], draft_model, hint)
                final_changeset["intent"] = final_hint
                final_changeset["hint_conflict"] = bool(final_hint.get("hint_conflict"))
                final_changeset["hint_unmatched"] = bool(final_hint.get("hint_unmatched"))
                final_changeset["needs_review"] = [n for n in (final_changeset.get("needs_review") or [])
                                                   if not str(n.get("type") or "").startswith(("intent", "hint"))]
                stage("concurrency_rebase", **rebase_events[-1])
                try:
                    save_snapshot(final_head, sd, run_id=f"{job_id}-rebased")
                except Exception:  # noqa: BLE001
                    pass
                continue
            nr = list(final_changeset.get("needs_review") or []) + list(final_hint.get("needs_review") or []) + merge["needs_review"]
            nr.append({"type": "concurrent_edit_conflict", "scope": "concurrency",
                       "message": "写入前重读发现线上再次被编辑且重试耗尽 → 返回可恢复冲突，零写入，不覆盖用户编辑",
                       "rebase_events": rebase_events})
            entry = append_entry(sd, {
                "kind": "conflict", "job_id": job_id, "actor": actor,
                "base_revision": prev_snap.get("revision"), "head_revision": final_head.get("revision"),
                "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": final_head.get("content_hash"),
                "model_revision_before": model_rev, "model_revision_after": model_rev,
                "intent": final_hint, "observed_delta": final_changeset.get("observed_delta"),
                "changeset": _changeset_brief(final_changeset), "writes": [], "needs_review": nr,
                "rebase_events": rebase_events, "generator": GENERATOR, "spec_version": SPEC_VERSION,
            })
            out = _envelope(ok=False, status="concurrent_edit_conflict", applied=False, no_op=False, write_calls=0,
                            job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=final_head,
                            prev_snap=prev_snap, changeset=final_changeset, entry=entry, chain_order=chain_order,
                            doc_block_diff=final_block_diff,
                            extra={"needs_review": nr, "rebase_events": rebase_events, "retryable": True,
                                   "error": {"code": "CONCURRENT_EDIT_CONFLICT", "recoverable": True}})
            _maybe_write_result(result_path, out)
            return out
        # fence passed -> freeze this plan
        work = draft_model
        cur_reg = draft_reg
        final_merge = merge
        final_plan = plan
        break
    assert work is not None and final_merge is not None and final_plan is not None
    # R36 (Round40 user principle): when the user deleted/renamed key flow content
    # but did NOT explicitly ask to sync it, the product must first tell the user
    # and ask for confirmation; before approval it must perform ZERO writes.
    _STRUCT_TYPES = ("activity_removed", "activity_added", "activity_renamed",
                     "role_renamed", "scenario_renamed", "scenario_removed")
    _claims = list((final_hint or {}).get("claims") or [])

    def _explicitly_confirmed(e: dict[str, Any]) -> bool:
        typ = str(e.get("type") or "")
        kind_map = {"activity_removed": "activity_delete", "activity_added": "activity_add",
                    "activity_renamed": "activity_rename", "role_renamed": "role_rename",
                    "scenario_renamed": "scene_rename", "scenario_removed": "scene_delete"}
        want_kind = kind_map.get(typ, "")
        for c in _claims:
            if str(c.get("status") or "") != "confirmed" or str(c.get("kind") or "") != want_kind:
                continue
            tgt = str(c.get("target") or "")
            if typ == "activity_removed":
                if tgt == str(e.get("code") or ""):
                    return True
            elif typ == "role_renamed":
                old, new = str(e.get("before") or ""), str(e.get("after") or "")
                nv = str(c.get("new_value") or "")
                if (not tgt or tgt == old) and (not nv or _norm(nv) == _norm(new)):
                    return True
            elif typ == "scenario_renamed":
                old = str(e.get("before") or ""); nv = str(c.get("new_value") or "")
                if (not tgt or tgt == old) and (not nv or _norm(nv) == _norm(str(e.get("after") or ""))):
                    return True
            elif typ in ("activity_added", "activity_renamed"):
                if tgt and tgt in (str(e.get("code") or ""), str(e.get("old_code") or ""), str(e.get("new_code") or "")):
                    return True
            elif not tgt:
                return True
        return False

    _struct_edits = [e for e in final_merge.get("edits") or [] if str(e.get("type") or "") in _STRUCT_TYPES]
    _unconfirmed = [e for e in _struct_edits if not _explicitly_confirmed(e)]
    if _unconfirmed:
        _nr = list(final_changeset.get("needs_review") or []) + list(final_hint.get("needs_review") or [])
        _nr.append({
            "type": "user_edit_confirmation_required", "scope": "intent",
            "edits": [{"type": e.get("type"), "scope": e.get("scope"), "code": e.get("code"),
                       "before": e.get("before"), "after": e.get("after"),
                       "target": e.get("target")} for e in _unconfirmed],
            "message": "检测到用户已调整/删除流程关键内容，但本次未明确要求同步；请先向用户确认是否按线上调整同步更新流程文件，获批前不执行任何写入。",
        })
        _status = "needs_confirmation"
        _entry = append_entry(sd, {
            "kind": _status, "job_id": job_id, "actor": actor,
            "base_revision": prev_snap.get("revision"), "head_revision": final_head.get("revision"),
            "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": final_head.get("content_hash"),
            "model_revision_before": model_rev, "model_revision_after": model_rev,
            "intent": final_hint, "observed_delta": final_changeset.get("observed_delta"),
            "changeset": _changeset_brief(final_changeset), "writes": [], "needs_review": _nr,
            "generator": GENERATOR, "spec_version": SPEC_VERSION,
        })
        stage(_status, unconfirmed=len(_unconfirmed))
        _out = _envelope(ok=False, status=_status, applied=False, no_op=False, write_calls=0,
                         job_id=job_id, actor=actor, tok=tok, model_rev=model_rev, head_snap=final_head,
                         prev_snap=prev_snap, changeset=final_changeset, entry=_entry, chain_order=chain_order,
                         doc_block_diff=final_block_diff,
                         extra={"needs_review": _nr, "confirmation_required": True, "online_authoritative": True,
                                "proposed_edits": _nr[-1]["edits"],
                                "error": {"code": "CONFIRMATION_REQUIRED", "recoverable": True,
                                          "detail": "用户已改/删关键内容但未明确要求同步：先告知并请求确认，获批前零写入"}})
        _maybe_write_result(result_path, _out)
        return _out
    saved_input = save_snapshot(final_head, sd, run_id=f"{job_id}-input")

    # record base model before any write for replay
    state_before = _save_model_state(sd, FlowModel.from_dict(copy.deepcopy(model.to_dict())), model_rev, str(model_path or ""),
                                     history_note="before sync")
    base_model_hash = state_before["model_hash"]
    model_before_path = str(sd / "model_history" / f"rev{model_rev:04d}_{base_model_hash[:12]}.json")

    writes: list[dict[str, Any]] = []
    write_calls_api = 0
    readback_errors: list[str] = []
    doc_result_dict: dict[str, Any] | None = None
    support_result_dict: dict[str, Any] | None = None
    scene_write: dict[str, Any] | None = None
    doc_row_info: dict[str, Any] = {}
    diagram: dict[str, Any] = {"attempted": False, "ok": None}
    final_needs_review = list(final_changeset.get("needs_review") or []) + list(final_hint.get("needs_review") or []) + list(final_merge["needs_review"])
    protected_cells = final_merge.get("protected_scene_cells") or []

    # ---- pre-apply readback for rollback symmetry ---------------------------
    pre_values_doc = read_doc_document(adapter, tok["doc"])
    # doc row reconciliation then doc plan + write
    stage("doc_tables_projection")
    try:
        doc_row_info = _reconcile_doc_rows(adapter, tok["doc"], work, writes=writes, needs_review=final_needs_review,
                                          sleep_fn=sleep_fn)
        if doc_row_info.get("deleted_rows") or doc_row_info.get("inserted_rows"):
            write_calls_api += len(doc_row_info.get("deleted_rows") or []) + len(doc_row_info.get("inserted_rows") or [])
        doc_rb = read_doc_document(adapter, tok["doc"])
        dplan = build_doc_table_plan(work, template_schema, doc_rb)
        dplan_dict = dplan.to_dict()
        stage("doc_plan", status=dplan.status, changed_cells=(dplan.summary or {}).get("changed_cells"),
              needs_review=len(dplan.needs_review or []))
        if dplan.status == "ready":
            backup_path = sd / "backups" / f"{job_id}_doc_backup.json"
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            dres = execute_doc_plan(adapter, tok["doc"], dplan_dict, template_schema, backup_path=backup_path)
            doc_result_dict = dres.to_dict()
            write_calls_api += int((doc_result_dict.get("stats") or {}).get("write_calls") or 0)
            doc_cells = _doc_cell_writes(dplan_dict)
            writes.extend(doc_cells)
            if not dres.ok:
                readback_errors.append(f"doc_writer_not_ok:{doc_result_dict.get('status')}")
        else:
            # still execute if only zero changes and issues are non-blocking? keep honest
            final_needs_review.extend(dplan.needs_review or [])
            readback_errors.append("doc_plan_needs_review:" + ",".join(str(x.get("code")) for x in (dplan.needs_review or [])[:5]))
    except Exception as exc:  # noqa: BLE001
        readback_errors.append(f"doc_write_exception:{type(exc).__name__}:{str(exc)[:200]}")
        doc_result_dict = {"status": "exception", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}

    # ---- document presentation normalization (Round17 UAT-R01/R02/R03/R04/R09) ----
    # Refresh writes must not bring back raw-URL bullets, template instructions, mixed
    # row formatting, light-red KPI rows or static QA blocks. Uses the same product
    # doc_render path as author_or_update; skips gracefully for adapters without the
    # DocxXML docs_ai API (e.g. unit-test fakes).
    doc_presentation: dict[str, Any] = {"ok": True, "skipped": True, "reason": "adapter_without_docx_xml_api"}
    if hasattr(getattr(adapter, "client", None), "api_data"):
        from . import doc_render as _doc_render
        try:
            flow_title = str(getattr(getattr(work, "process", None), "name", "") or "").strip()
            doc_presentation = _doc_render.normalize_document_presentation(
                adapter, tok["doc"], flow_title=flow_title,
                scene_url=_doc_render.platform_url("scene", tok["scene"]),
                support_url=_doc_render.platform_url("support", tok["support"]),
                allow_write=True,
            )
            write_calls_api += int(doc_presentation.get("write_calls") or 0)
            if not doc_presentation.get("ok"):
                readback_errors.append("doc_presentation_not_ok")
        except Exception as exc:  # noqa: BLE001
            doc_presentation = {"ok": False, "stage": "doc_presentation", "reason": type(exc).__name__, "error": str(exc)[:240]}
            readback_errors.append(f"doc_presentation_exception:{type(exc).__name__}:{str(exc)[:160]}")
    if doc_result_dict is not None:
        doc_result_dict["presentation"] = doc_presentation

    # ---- diagram ------------------------------------------------------------
    structural = any(e.get("type") in ("activity_removed", "activity_added", "activity_renamed", "role_renamed")
                     for e in final_merge["edits"])
    if recompile_diagram and structural:
        stage("diagram_compile")
        _deleted_codes = [str(e.get("code")) for e in final_merge["edits"]
                          if e.get("type") == "activity_removed" and e.get("code")]
        _renamed_roles = [(str(e.get("before")), str(e.get("after"))) for e in final_merge["edits"]
                          if e.get("type") == "role_renamed" and e.get("before") and e.get("after")]
        diagram = _diagram_recompile(work, sd / "diagrams" / job_id,
                                     deleted=_deleted_codes[0] if len(_deleted_codes) == 1 else None,
                                     renamed_role=_renamed_roles[0] if len(_renamed_roles) == 1 else None)
        if diagram.get("attempted") and diagram.get("ok") and replace_diagram_image:
            try:
                pngs = diagram.get("pngs") or []
                png = next((p for p in pngs if str(p.get("file", "")).startswith("3.2")), pngs[0] if pngs else None)
                png_path = (Path(diagram.get("outdir") or "") / str(png.get("file"))) if png else None
                if png and png_path and png_path.is_file():
                    blocks_now = adapter.list_doc_blocks(tok["doc"]) or []
                    imgs = [b for b in blocks_now if isinstance(b, Mapping) and b.get("block_type") == 27]
                    for b in imgs:
                        before_tok = str((b.get("image") or {}).get("token") or "")
                        res = adapter.replace_doc_image(tok["doc"], str(b.get("block_id")), str(png.get("file")),
                                                        png_path.read_bytes())
                        write_calls_api += 1
                        blocks_after = adapter.list_doc_blocks(tok["doc"]) or []
                        na = next((x for x in blocks_after if str(x.get("block_id")) == str(b.get("block_id"))), {})
                        after_tok = str((na.get("image") or {}).get("token") or "")
                        writes.append({"kind": "doc_image_replaced", "doc_token": tok["doc"],
                                       "block_id": str(b.get("block_id")), "before_image_token": before_tok,
                                       "after_image_token": after_tok, "png_file": png.get("file"),
                                       "png_sha256": png.get("sha256"), "bytes": png.get("bytes")})
                        diagram.setdefault("image_replaced", []).append(
                            {"block_id": str(b.get("block_id")), "before": before_tok, "after": after_tok,
                             "png_sha256": png.get("sha256")})
                    sleep_fn(1.0)
                else:
                    final_needs_review.append({"type": "diagram_image_missing", "scope": "diagram",
                                               "message": "图审通过但未找到生成 PNG，文档图块未替换"})
            except Exception as exc:  # noqa: BLE001
                final_needs_review.append({"type": "diagram_image_replace_failed", "scope": "diagram",
                                           "message": f"替换文档图块失败：{type(exc).__name__}: {str(exc)[:160]}"})
        if not diagram.get("ok"):
            if diagram.get("attempted"):
                final_needs_review.append({"type": "diagram_needs_recompile", "scope": "diagram",
                                           "message": "流程图重编译/图审未通过（见 diagram 详情）→ NeedsReview，不假称图审通过",
                                           "diagram": {k: diagram.get(k) for k in ("attempted", "ok", "audit_pass", "audit_fail", "error", "flowgen_exit")}})
            else:
                diagram["ok"] = None
                final_needs_review.append({"type": "diagram_needs_recompile", "scope": "diagram",
                                           "message": "当前模型未提供可自动重编译的结构化流程图能力，同步未自动重编译 PNG → NeedsReview"})
    else:
        diagram = {"attempted": False, "ok": None,
                   "reason": "no_structural_change" if not structural else "disabled"}

    # ---- scene derived writes ----------------------------------------------
    stage("scene_projection")
    try:
        scene_write = _apply_scene_derived_writes(adapter, tok["scene"], final_plan, final_head, writes,
                                                  protected_cells=protected_cells, sleep_fn=sleep_fn)
        write_calls_api += 1 if scene_write.get("written_cells") else 0
        if scene_write.get("skipped"):
            final_needs_review.append({"type": "scene_cells_protected", "scope": "scene",
                                       "message": "歧义/受保护场景单元格未改写（保留用户原文）", "cells": scene_write["skipped"]})
    except Exception as exc:  # noqa: BLE001
        readback_errors.append(f"scene_write_exception:{type(exc).__name__}:{str(exc)[:200]}")
        scene_write = {"written_cells": 0, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    # ---- support writes -----------------------------------------------------
    stage("support_projection")
    support_before_snap = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader,
                                           run_id=f"{job_id}-before-support")
    support_format_res: dict[str, Any] | None = None
    try:
        exec_plan = copy.deepcopy(final_plan)
        if isinstance(exec_plan.get("scene"), dict):
            exec_plan["scene"]["row_count"] = None
            exec_plan["scene"]["rows"] = None
            exec_plan["scene"]["writes"] = []
        exec_plan.pop("plan_sha256", None)
        exec_plan["executor_view_note"] = "support-only view; scene derived cells written narrowly; doc via doc_writer"
        exec_plan["plan_sha256"] = _sha({k: v for k, v in exec_plan.items() if k != "plan_sha256"})
        sres = execute_plan(adapter, tok["doc"], tok["support"], tok["scene"], exec_plan, template_schema,
                            dry_run=False, allow_content_write=True, state_dir=sd / "exec_state",
                            policy=pol, run_id=f"{job_id}-support", op_delay=op_delay,
                            pre_snapshot=support_before_snap.get("values"), sleep_fn=sleep_fn)
        support_result_dict = sres.to_dict()
        write_calls_api += int(support_result_dict.get("write_calls") or 0)
        if sres.status not in ("applied", "applied_with_pending", "no_op", "applied_with_unsupported"):
            readback_errors.append(f"support_executor_not_ok:{sres.status}")
        if sres.write_calls and not sres.ok:
            readback_errors.append("support_executor_ok_false")
        # Round17 UAT-R05..R08: after the support projection write succeeds,
        # normalize the four support tabs through the same product formatter
        # used by author/delivery (idempotent; real adapter only).
        if sres.ok and sres.status in ("applied", "applied_with_pending", "no_op", "applied_with_unsupported"):
            if all(callable(getattr(adapter, _m, None)) for _m in
                   ("set_column_width", "set_cell_style", "update_sheet_properties", "delete_dimension")):
                from .support_format import format_support_after_write
                support_format_res = format_support_after_write(adapter, tok, work, allow_write=True)
                write_calls_api += int(support_format_res.get("write_calls") or 0)
                if not support_format_res.get("ok"):
                    readback_errors.append("support_format_not_ok")
            else:
                support_format_res = {"ok": True, "skipped": True,
                                      "reason": "adapter_lacks_support_format_methods",
                                      "write_calls": 0, "content_write_calls": 0}
    except Exception as exc:  # noqa: BLE001
        readback_errors.append(f"support_write_exception:{type(exc).__name__}:{str(exc)[:220]}")
        support_result_dict = {"status": "exception", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    if isinstance(support_result_dict, dict) and support_format_res is not None:
        _sf_verify = support_format_res.get("verify") if isinstance(support_format_res.get("verify"), dict) else {}
        support_result_dict["support_format"] = {
            "ok": bool(support_format_res.get("ok")),
            "skipped": bool(support_format_res.get("skipped")),
            "write_calls": int(support_format_res.get("write_calls") or 0),
            "content_write_calls": int(support_format_res.get("content_write_calls") or 0),
            "verify_ok": bool(_sf_verify.get("ok")) if _sf_verify else None,
            "error": support_format_res.get("error"),
        }

    # ---- post write readback / snapshots -----------------------------------
    stage("invariants_and_readback")
    pre_inv = _run_invariants(model)
    post_inv = _run_invariants(work)
    baseline_violation_ids = {(v.get("rule_id"), v.get("object_code"), v.get("field")) for v in pre_inv.get("violations") or []}
    new_invariants = [v for v in post_inv.get("violations") or []
                      if (v.get("rule_id"), v.get("object_code"), v.get("field")) not in baseline_violation_ids]
    try:
        post_snap = capture_snapshot(adapter, tok, policy=pol, comment_reader=comment_reader, run_id=f"{job_id}-after")
    except Exception as exc:  # noqa: BLE001
        readback_errors.append(f"post_capture_failed:{type(exc).__name__}:{str(exc)[:160]}")
        post_snap = capture_snapshot(adapter, tok, policy=pol, run_id=f"{job_id}-after")
    # support AI-written cells (pre-write snapshot vs post-write snapshot)
    sup_writes = _support_cell_writes(support_before_snap, post_snap)
    # keep only support cells that were not already in the head snapshot difference
    writes.extend(sup_writes["cells"])
    # verify user edits preserved: all user-edited cells recorded in edits still equal post state
    user_preserved, preserved_detail = _verify_user_edits_preserved(final_merge, final_head, post_snap, final_changeset)
    if not user_preserved:
        final_needs_review.append({"type": "user_edit_overwritten", "scope": "sync",
                                   "message": "回读发现用户编辑未被原样保留", "detail": preserved_detail})
    # re-verify no-op: model/hash consistency
    new_model_rev = model_rev + 1
    model_state = _save_model_state(sd, work, new_model_rev, str(model_path or ""), history_note=f"sync {job_id}")
    # save post snapshot + self write event
    saved_post = save_snapshot(post_snap, sd, run_id=job_id)
    self_event = {"run_id": job_id, "actor": "system", "changed_by": "system",
                  "kind": "sync_write", "sync_before_hash": final_head.get("content_hash"),
                  "sync_after_hash": post_snap.get("content_hash"),
                  "before_hash": final_head.get("content_hash"), "after_hash": post_snap.get("content_hash"),
                  "at": _now_iso()}
    # output projections for replay comparison
    outputs = _projection_outputs(final_plan)
    outputs["model_hash"] = _model_hash(work)
    outputs["doc_rows"] = {kind: _expected_doc_field_rows(work, kind)[0] for kind in DOC_KINDS}
    outputs_hash = _sha({"projection": outputs["support"], "scene": outputs["scene"], "doc": outputs["doc"],
                         "model": _model_hash(work)})
    # cascade summary
    cascade_summary = list(final_merge["cascades"])
    consistent = bool(not new_invariants and not readback_errors and not [
        n for n in final_needs_review if n.get("type") not in ("l6_coverage_missing", "placeholder_derived_for_new_activity")
    ])
    # ChangeLog entry
    entry = append_entry(sd, {
        "kind": "sync_applied", "job_id": job_id, "actor": actor,
        "base_revision": prev_snap.get("revision"), "head_revision": final_head.get("revision"),
        "revision_before": final_head.get("revision"), "revision_after": post_snap.get("revision"),
        "base_snapshot_hash": prev_snap.get("content_hash"), "head_snapshot_hash": final_head.get("content_hash"),
        "after_snapshot_hash": post_snap.get("content_hash"),
        "input_snapshot_hash": final_head.get("content_hash"),
        "input_snapshot_path": saved_input.get("path"),
        "before_snapshot_hash": prev_snap.get("content_hash"),
        "before_snapshot_path": ledger.get("latest_snapshot_path"),
        "after_snapshot_path": saved_post.get("path"),
        "model_revision_before": model_rev, "model_revision_after": new_model_rev,
        "model_before_hash": base_model_hash, "model_before_path": model_before_path,
        "model_after_hash": model_state["model_hash"],
        "intent": final_hint, "observed_delta": final_changeset.get("observed_delta"),
        "changeset": _changeset_brief(final_changeset),
        "doc_block_diff": {k: v for k, v in final_block_diff.items() if k not in ("added", "removed", "modified")},
        "merge": {"edit_count": final_merge["edit_count"], "edits": final_merge["edits"],
                  "needs_review": final_needs_review, "cascades": cascade_summary,
                  "protected_scene_cells": protected_cells},
        "writes": writes, "write_count": len(writes),
        "generator": GENERATOR, "spec_version": SPEC_VERSION,
        "write_locations": _write_location_summary(writes),
        "readback": {"snapshot_hash": post_snap.get("content_hash"),
                     "readback_hash": readback_content_hash(post_snap.get("values")),
                     "errors": readback_errors, "user_edits_preserved": user_preserved,
                     "doc": {"status": (doc_result_dict or {}).get("status"),
                             "write_calls": ((doc_result_dict or {}).get("stats") or {}).get("write_calls")},
                     "support": {"status": (support_result_dict or {}).get("status"),
                                 "write_calls": (support_result_dict or {}).get("write_calls")},
                     "scene": {"written_cells": (scene_write or {}).get("written_cells")}},
        "chain_order": chain_order,
        "invariants": {"before_count": pre_inv.get("violation_count"), "after_count": post_inv.get("violation_count"),
                       "new_violations": new_invariants, "ok": not new_invariants},
        "diagram": diagram,
        "consistent": consistent,
        "schema_unchanged": (post_snap.get("schema_fingerprint") == prev_snap.get("schema_fingerprint")),
        "outputs_hash": outputs_hash, "outputs": outputs,
        "rebase_events": rebase_events, "idempotency_key": ik,
    })
    # update ledger: baseline becomes post-write snapshot; keep history
    ledger.setdefault("self_write_events", []).append(self_event)
    ledger["latest_snapshot_hash"] = post_snap.get("content_hash")
    ledger["latest_snapshot_path"] = saved_post["path"]
    ledger["sync_snapshot_hash"] = post_snap.get("content_hash")
    ledger["revision"] = post_snap.get("revision")
    ledger["model_revision"] = new_model_rev
    ledger["model_hash"] = model_state["model_hash"]
    ledger["base_model_hash"] = model_state["model_hash"]
    ledger["last_write"] = {"run_id": job_id, "plan_sha256": (final_plan or {}).get("plan_sha256"),
                            "at": _now_iso(), "change_log_id": entry["id"]}
    ledger["last_check"] = {"run_id": job_id, "at": _now_iso(), "status": "applied",
                            "change_log_id": entry["id"]}
    ledger["updated_at"] = _now_iso()
    save_state(sd, ledger)
    stage("applied", change_log_id=entry["id"], writes=len(writes))
    # store outputs separately for rollback/replay tools
    od = sd / "change_log_outputs"
    od.mkdir(exist_ok=True)
    (od / f"{entry['id']}.json").write_text(json.dumps(outputs, ensure_ascii=False), encoding="utf-8")

    out = _envelope(ok=bool(not readback_errors and user_preserved), status="applied" if (not readback_errors and user_preserved) else "applied_with_errors",
                    applied=True, no_op=False, write_calls=write_calls_api, job_id=job_id, actor=actor, tok=tok,
                    model_rev=new_model_rev, head_snap=post_snap, prev_snap=prev_snap,
                    changeset=final_changeset, entry=entry, chain_order=chain_order, doc_block_diff=final_block_diff,
                    extra={
                        "dry_run": False, "revision": post_snap.get("revision"),
                        "head_snapshot_hash": final_head.get("content_hash"),
                        "readback_snapshot_hash": post_snap.get("content_hash"),
                        "merge": {"edit_count": final_merge["edit_count"], "edits": final_merge["edits"],
                                  "cascades": cascade_summary, "protected_scene_cells": protected_cells},
                        "needs_review": final_needs_review, "hint_conflict": bool(final_hint.get("hint_conflict")),
                        "hint_unmatched": bool(final_hint.get("hint_unmatched")),
                        "online_authoritative": True,
                        "writes": writes, "write_locations": _write_location_summary(writes),
                        "chain_order": chain_order,
                        "readback": {"errors": readback_errors, "user_edits_preserved": user_preserved,
                                     "preserved_detail": preserved_detail,
                                     "doc": {"status": (doc_result_dict or {}).get("status"),
                                             "write_calls": ((doc_result_dict or {}).get("stats") or {}).get("write_calls"),
                                             "stats": (doc_result_dict or {}).get("stats")},
                                     "support": {"status": (support_result_dict or {}).get("status"),
                                                 "write_calls": (support_result_dict or {}).get("write_calls"),
                                                 "ok": (support_result_dict or {}).get("ok")},
                                     "scene": scene_write,
                                     "doc_rows": doc_row_info},
                        "diagram": diagram,
                        "invariants": {"before_count": pre_inv.get("violation_count"),
                                       "after_count": post_inv.get("violation_count"),
                                       "new_violations": new_invariants, "ok": not new_invariants},
                        "consistent": consistent,
                        "schema_unchanged": (post_snap.get("schema_fingerprint") == prev_snap.get("schema_fingerprint")),
                        "rebase_events": rebase_events,
                        "entity_registry": {"active_activities": registry.active_ids("activity"),
                                            "resolved_new": [registry.get(x) for x in
                                                             [e.get("target") for e in final_merge["edits"] if e.get("type") == "activity_added"]]},
                        "outputs_hash": outputs_hash,
                        "outputs": outputs,
                        "reply_md": _render_sync_reply(status="applied", applied=True, nr=final_needs_review,
                                                       hint_result=final_hint, changeset=final_changeset,
                                                       edits=final_merge["edits"], cascade=cascade_summary),
                        "error": ({"code": "READBACK_ERRORS", "errors": readback_errors} if readback_errors else None),
                    })
    _maybe_write_result(result_path, out)
    return out


def _init_ledger(sd: Path, tok: Mapping[str, str], pol: SchemaPolicy, template_schema: Any, model_path: Any,
                 model_rev: int, model_hash: str, head_snap: Mapping[str, Any], saved: Mapping[str, Any], *,
                 actor: str, job_id: str) -> dict[str, Any]:
    from .schema_guard import protected_fingerprint

    exp_fp = protected_fingerprint(template_schema) if isinstance(template_schema, Mapping) else None
    ledger = {
        "schema": "flow-expert.write-executor.state/1.0",
        "tokens": dict(tok), "created_at": _now_iso(), "updated_at": _now_iso(),
        "revision": head_snap.get("revision"), "schema_fingerprint": head_snap.get("schema_fingerprint"),
        "schema_expected_fingerprint": exp_fp,
        "content_hash": readback_content_hash(head_snap.get("values")),
        "delivered_set": [], "delivered_plan_sha256": [], "pending_write": None, "write_history": [],
        "self_write_events": [], "latest_snapshot_hash": saved["content_hash"],
        "latest_snapshot_path": saved["path"], "sync_snapshot_hash": saved["content_hash"],
        "model_revision": int(model_rev), "model_path": str(model_path or ""),
        "base_model_hash": model_hash, "model_hash": model_hash,
        "baseline_created_at": _now_iso(), "baseline_actor": actor, "baseline_job_id": job_id,
    }
    save_state(sd, ledger)
    return ledger


def _find_prior_applied(sd: Path, idempotency_key: str, head_hash: str) -> dict[str, Any] | None:
    for e in reversed(read_entries(sd)):
        if e.get("_corrupt"):
            continue
        if e.get("kind") == "sync_applied" and e.get("idempotency_key") == idempotency_key:
            return {"cached_entry": e.get("id"), "status": "applied", "ok": True, "applied": True,
                    "no_op": False, "write_calls": 0, "change_log": {"id": e.get("id"), "entry_hash": e.get("entry_hash")},
                    "reused_from_entry": e.get("id"), "base_snapshot_hash": e.get("base_snapshot_hash"),
                    "head_snapshot_hash": e.get("head_snapshot_hash"),
                    "after_snapshot_hash": e.get("after_snapshot_hash"),
                    "model_revision": e.get("model_revision_after"),
                    "idempotent_replay": True, "outputs_hash": e.get("outputs_hash")}
    return None


def _noop_receipt(job_id: str, prev: Mapping[str, Any], cur: Mapping[str, Any], changeset: Mapping[str, Any],
                  ledger: Mapping[str, Any]) -> dict[str, Any]:
    er_like = {
        "no_op": True, "write_calls": 0,
        "plan_sha256": (ledger.get("last_write") or {}).get("plan_sha256") if isinstance(ledger.get("last_write"), Mapping) else "",
        "schema_gate": {"pre": {"decision": (changeset.get("schema_check") or {}).get("decision"),
                                "expected_fingerprint": ledger.get("schema_expected_fingerprint"),
                                "violations": (changeset.get("schema_check") or {}).get("violations"),
                                "coverage": None},
                        "post": {"decision": (changeset.get("schema_check") or {}).get("decision")}},
        "pending": [],
    }
    try:
        rec = build_noop_receipt(job_id, prev, cur, er_like,
                                 plan_sha256=str(er_like.get("plan_sha256") or ""),
                                 scope="sync refresh check (no plan apply): doc + support + scene snapshot equality",
                                 expected_fingerprint=ledger.get("schema_expected_fingerprint"))
        rec["self_write_filtered"] = bool(changeset.get("self_write_filtered"))
        rec["receipt_sha256"] = _sha({k: v for k, v in rec.items() if k != "receipt_sha256"})
        return rec
    except Exception as exc:  # noqa: BLE001
        return {"job_id": job_id, "no_op": True, "write_calls": 0, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def _changeset_brief(changeset: Mapping[str, Any]) -> dict[str, Any]:
    keep = ("schema", "no_op", "decision", "change_count", "counts", "truncated", "schema_check",
            "before", "after", "content_changed", "revision_changed", "hint_conflict", "online_authoritative",
            "self_write_filtered", "filtered_change_count")
    out = {k: copy.deepcopy(changeset.get(k)) for k in keep if k in changeset}
    out["changes"] = copy.deepcopy((changeset.get("changes") or [])[:300])
    return out


def _write_location_summary(writes: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    summary: dict[str, int] = {}
    for w in writes or []:
        k = str(w.get("kind") or "other")
        summary[k] = summary.get(k, 0) + 1
    return {"by_kind": summary, "total": sum(summary.values())}


def _verify_user_edits_preserved(merge: Mapping[str, Any], head_snap: Mapping[str, Any],
                                 post_snap: Mapping[str, Any], changeset: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Verify every user-edited cell/block from the observed diff is intact in post snapshot."""
    problems: list[dict[str, Any]] = []
    checked = 0
    av = (head_snap.get("values") or {})
    pv = (post_snap.get("values") or {})
    # scene cells
    asc = av.get("scene") or {}
    psc = pv.get("scene") or {}
    amat = [[_clean(x) for x in (r or [])] for r in (asc.get("values") or [])]
    pmat = [[_clean(x) for x in (r or [])] for r in (psc.get("values") or [])]
    for c in changeset.get("changes") or []:
        if c.get("scope") == "scene" and c.get("row") and c.get("column"):
            r, col = int(c["row"]), int(c["column"])
            before = _cell(amat, r - 1, col - 1)
            after = _cell(pmat, r - 1, col - 1)
            if c.get("type") in ("scenario_renamed", "cell_changed", "checkmark_toggled", "scene_column_renamed",
                                 "scene_role_changed", "scene_column_added"):
                checked += 1
                if before != after:
                    problems.append({"scope": "scene", "row": r, "column": col, "expected": before, "got": after})
    # doc cells
    atabs = {str(t.get("block_id")): t for t in (((av.get("doc") or {}).get("tables")) or [])}
    ptabs = {str(t.get("block_id")): t for t in (((pv.get("doc") or {}).get("tables")) or [])}
    for c in changeset.get("changes") or []:
        if c.get("type") == "doc_cell_changed" and c.get("block_id"):
            bid = str(c["block_id"])
            r, col = int(c.get("row") or 0), int(c.get("column") or 0)
            arows = (atabs.get(bid) or {}).get("rows") or []
            prows = (ptabs.get(bid) or {}).get("rows") or []
            before = _cell(arows, r - 1, col - 1)
            after = _cell(prows, r - 1, col - 1)
            checked += 1
            if before != after:
                problems.append({"scope": "doc", "block_id": bid, "row": r, "column": col,
                                 "expected": before[:60], "got": after[:60]})
    # support cells
    btabs = {str(t.get("title")): t for t in (((av.get("support") or {}).get("tabs")) or [])}
    ptabs2 = {str(t.get("title")): t for t in (((pv.get("support") or {}).get("tabs")) or [])}
    for c in changeset.get("changes") or []:
        if c.get("type") == "cell_changed" and str(c.get("scope") or "").startswith("support."):
            title = str(c.get("sheet") or str(c.get("scope"))[len("support."):])
            r, col = int(c.get("row") or 0), int(c.get("column") or 0)
            bmat = (btabs.get(title) or {}).get("values") or []
            pmat = (ptabs2.get(title) or {}).get("values") or []
            checked += 1
            if _cell(bmat, r - 1, col - 1) != _cell(pmat, r - 1, col - 1):
                problems.append({"scope": "support", "sheet": title, "row": r, "column": col,
                                 "expected": _cell(bmat, r - 1, col - 1)[:60],
                                 "got": _cell(pmat, r - 1, col - 1)[:60]})
    return (not problems), {"checked": checked, "problems": problems}


def _render_sync_reply(*, status: str, applied: bool, nr: Iterable[Mapping[str, Any]],
                       hint_result: Mapping[str, Any], changeset: Mapping[str, Any],
                       edits: Iterable[Mapping[str, Any]] = (), cascade: Iterable[Mapping[str, Any]] = ()) -> str:
    """Plain markdown reply with completed / pending sections (used by entry + handlers)."""
    lines = ["## 协同刷新结果", ""]
    edits_l = list(edits or [])
    cascade_l = list(cascade or [])
    if applied:
        lines.append(f"已完成：已按线上实测证据应用 {len(edits_l)} 项编辑并完成派生联动（状态：{status}）。")
        for e in edits_l[:12]:
            lines.append(f"- {e.get('scope')} / {e.get('type')}：{e.get('target') or e.get('code') or ''}"
                         + (f"（{e.get('before')} → {e.get('after')}）" if (e.get("before") or e.get("after")) else ""))
    elif status == "no_op":
        lines.append("已完成：线上无新编辑（no_op），未写入任何内容。")
    else:
        lines.append(f"已完成：本次未写入（状态：{status}）。")
    for c in cascade_l:
        lines.append(f"- 级联删除活动 {c.get('activity_code')}：KCP {len(c.get('kcps') or [])}、PPI {len(c.get('ppis') or [])}、"
                     f"指标 {len(c.get('metrics') or [])}、L6 {len(c.get('l6_tasks') or [])}、BI {len(c.get('bi_items') or [])}、"
                     f"规则行 {len(c.get('business_rules_removed') or [])}、图节点 {len(c.get('flow_nodes') or [])}、边 {len(c.get('flow_edges') or [])}")
    hc = bool((hint_result or {}).get("hint_conflict"))
    hu = bool((hint_result or {}).get("hint_unmatched"))
    nr_l = list(nr or [])
    lines.append("")
    lines.append("待澄清 / 待确认：")
    if hc:
        lines.append("- 提示与线上事实冲突（hint_conflict）：线上为准，未按提示强改；冲突项见 NeedsReview。")
    if hu:
        lines.append("- 提示中有未获线上证据支持的项（hint_unmatched）：已列待确认，不按提示强改线上。")
    if not nr_l and not hc and not hu:
        lines.append("- 无")
    for n in nr_l[:12]:
        lines.append(f"- [{n.get('type')}] {n.get('message')}")
    lines.append("")
    lines.append("格式自检：证据通道为线上最新快照与自存基线快照 diff；受保护 schema "
                 + ("未变" if (changeset.get("schema_check") or {}).get("decision") != "reject" else "被改动已拒绝") + "。")
    return "\n".join(lines)


def _envelope(*, ok: bool, status: str, applied: bool, no_op: bool, write_calls: int, job_id: str, actor: str,
              tok: Mapping[str, str], model_rev: int, head_snap: Mapping[str, Any],
              prev_snap: Mapping[str, Any] | None, changeset: Mapping[str, Any] | None,
              entry: Mapping[str, Any] | None, chain_order: list[dict[str, Any]],
              doc_block_diff: Mapping[str, Any] | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    cs = changeset or {}
    out: dict[str, Any] = {
        "schema": SYNC_APPLY_SCHEMA,
        "ok": bool(ok), "status": status, "stage": "sync_collaboration",
        "job_id": job_id, "actor": actor, "started_at": None,
        "applied": bool(applied), "no_op": bool(no_op), "dry_run": not bool(applied) and not bool(no_op),
        "write_calls": int(write_calls), "tokens": dict(tok),
        "base_revision": cs.get("before", {}).get("revision") if cs else None,
        "head_revision": cs.get("after", {}).get("revision") if cs else None,
        "revision": head_snap.get("revision"),
        "base_snapshot_hash": cs.get("before", {}).get("content_hash") if cs else None,
        "head_snapshot_hash": cs.get("after", {}).get("content_hash") if cs else None,
        "content_hash": head_snap.get("content_hash"),
        "model_revision": int(model_rev),
        "change_set": cs or None,
        "changes": cs.get("changes") or [],
        "changes_count": int(cs.get("change_count") or 0),
        "needs_review": cs.get("needs_review") or [],
        "hint_conflict": bool(cs.get("hint_conflict")),
        "hint_unmatched": bool(cs.get("hint_unmatched")),
        "intent": cs.get("intent"),
        "schema_unchanged": (cs.get("schema_check") or {}).get("decision") == "pass",
        "schema_check": cs.get("schema_check"),
        "doc_block_diff": {k: v for k, v in (doc_block_diff or {}).items() if k not in ("added", "removed", "modified")},
        "change_log": {"id": entry.get("id"), "seq": entry.get("seq"), "entry_hash": entry.get("entry_hash")} if entry else None,
        "change_log_entry": entry,
        "chain_order": chain_order,
        "finished_at": _now_iso(),
    }
    if extra:
        out.update(extra)
    return out


def _maybe_write_result(path: str | Path | None, out: Mapping[str, Any]) -> None:
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Rollback (AI-derived writes only, new revision) and deterministic replay
# ---------------------------------------------------------------------------


def _doc_cell_current_text(adapter: Any, doc_token: str, cell_block_id: str) -> str | None:
    blocks = adapter.list_doc_blocks(doc_token) or []
    bmap = {str(b.get("block_id")): b for b in blocks if isinstance(b, Mapping)}
    cell = bmap.get(str(cell_block_id))
    if cell is None:
        return None
    parts: list[str] = []
    for cid in cell.get("children") or []:
        child = bmap.get(str(cid))
        if child is not None and int(child.get("block_type") or 0) in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19):
            parts.append(block_text(child))
    return "\n".join(parts) if parts else ""


def _restore_doc_cell_text(adapter: Any, doc_token: str, cell_block_id: str, text: str) -> dict[str, Any]:
    """Make a doc table cell's paragraph children read back exactly ``text``."""
    from .doc_writer import _append_paragraphs, _delete_block_children

    blocks = adapter.list_doc_blocks(doc_token) or []
    bmap = {str(b.get("block_id")): b for b in blocks if isinstance(b, Mapping)}
    cell = bmap.get(str(cell_block_id))
    if cell is None:
        return {"ok": False, "error": "cell_block_missing"}
    kids = []
    for cid in cell.get("children") or []:
        child = bmap.get(str(cid))
        if child is None:
            continue
        bt = int(child.get("block_type") or 0)
        if bt in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19):
            kids.append({"block_id": str(cid), "text": block_text(child)})
    lines = text.split("\n") if text != "" else [""]
    calls = 0
    m = min(len(kids), len(lines))
    for i in range(m):
        if kids[i]["text"] != lines[i]:
            adapter.patch_block_text(doc_token, kids[i]["block_id"], lines[i])
            calls += 1
    if len(lines) > len(kids):
        _append_paragraphs(adapter, doc_token, cell_block_id, lines[len(kids):])
        calls += 1
    if len(kids) > len(lines):
        _delete_block_children(adapter, doc_token, cell_block_id, len(lines), len(kids))
        calls += 1
    return {"ok": True, "calls": calls}


def _rollback_envelope(*, ok: bool, status: str, applied: bool, no_op: bool, job_id: str, actor: str,
                       target_id: str, entry: Mapping[str, Any] | None, write_calls: int,
                       extra: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "schema": "flow-expert.sync.rollback-result/1.0", "ok": bool(ok), "status": status,
        "job_id": job_id, "actor": actor, "rollback_of": target_id, "applied": bool(applied),
        "no_op": bool(no_op), "write_calls": int(write_calls),
        "change_log": {"id": entry.get("id"), "seq": entry.get("seq"), "entry_hash": entry.get("entry_hash")} if entry else None,
        "change_log_entry": entry, "finished_at": _now_iso(),
    }
    if extra:
        out.update(extra)
    return out


def rollback_change(adapter: Any, tokens: Any, *, state_dir: str | Path, change_log_id: Any = "latest",
                    actor: str = "user", job_id: str | None = None, dry_run: bool = False,
                    reason: str = "user requested rollback of AI-derived writes",
                    comment_reader: Callable[..., Any] | None = None,
                    sleep_fn: Callable[[float], Any] = time.sleep) -> dict[str, Any]:
    """Rollback AI-derived writes recorded by one sync ChangeLog entry.

    * Never deletes user original text: only cells/blocks recorded as AI
      writes are reverted, and only when the online value still equals the
      AI-written value (otherwise NeedsReview, no overwrite).
    * Appends a new ChangeLog entry and a new model revision (no history
      rewriting); repeated rollback of the same entry is idempotent no-op.
    """
    sd = Path(state_dir)
    tok = normalize_tokens(tokens)
    job_id = job_id or f"rollback-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    target = find_entry(sd, change_log_id)
    if target is None:
        return _rollback_envelope(ok=False, status="entry_not_found", applied=False, no_op=False, job_id=job_id,
                                  actor=actor, target_id=str(change_log_id), entry=None, write_calls=0,
                                  extra={"error": {"code": "ENTRY_NOT_FOUND"}})
    if target.get("kind") == "rollback_applied":
        target = find_entry(sd, target.get("rollback_of")) or target
    if target.get("kind") != "sync_applied":
        return _rollback_envelope(ok=False, status="not_rollbackable", applied=False, no_op=False, job_id=job_id,
                                  actor=actor, target_id=str(change_log_id), entry=target, write_calls=0,
                                  extra={"error": {"code": "NOT_ROLLBACKABLE", "kind": target.get("kind")}})
    for e in reversed(read_entries(sd)):
        if e.get("kind") == "rollback_applied" and e.get("rollback_of") == target.get("id"):
            return _rollback_envelope(ok=True, status="no_op", applied=False, no_op=True, job_id=job_id,
                                      actor=actor, target_id=str(target.get("id")), entry=e, write_calls=0,
                                      extra={"idempotent_rollback": True, "reused_change_log_id": e.get("id")})
    writes = [w for w in (target.get("writes") or []) if isinstance(w, Mapping)]
    reverse: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    write_calls = 0
    rb_before = capture_snapshot(adapter, tok, comment_reader=comment_reader, run_id=f"{job_id}-before")
    if dry_run:
        return _rollback_envelope(ok=True, status="dry_run", applied=False, no_op=False, job_id=job_id,
                                  actor=actor, target_id=str(target.get("id")), entry=None, write_calls=0,
                                  extra={"planned_reverts": [{"kind": w.get("kind"), "location": _loc(w)} for w in writes]})

    # ---- 1) support cells --------------------------------------------------
    sup_by_sheet: dict[str, list[tuple[str, list[list[Any]]]]] = {}
    for w in writes:
        if w.get("kind") == "support_cell":
            cur = _support_value(rb_before, str(w.get("sheet")), int(w.get("row") or 0), int(w.get("column") or 0))
            if cur != _clean(w.get("after")):
                conflicts.append({"kind": "support_cell_changed_since", "cell": w.get("cell"), "sheet": w.get("sheet"),
                                  "expected_after": w.get("after"), "current": cur})
                continue
            ref = f"{w.get('sheet_id')}!{w.get('cell')}:{w.get('cell')}"
            sup_by_sheet.setdefault(str(w.get("sheet")), []).append((ref, [[w.get("before")]]))
    for sheet, ranges in sup_by_sheet.items():
        if ranges:
            adapter.batch_update_values(tok["support"], ranges)
            write_calls += 1
            for ref, vals in ranges:
                reverse.append({"kind": "rollback_support_cell", "sheet": sheet, "range": ref, "after": vals[0][0]})

    # ---- 2) scene cells ----------------------------------------------------
    sc_ranges: list[tuple[str, list[list[Any]]]] = []
    sc_now = ((rb_before.get("values") or {}).get("scene") or {})
    for w in writes:
        if w.get("kind") == "scene_cell":
            r, c = int(w.get("row") or 0), int(w.get("column") or 0)
            cur = _cell(sc_now.get("values") or [], r - 1, c - 1)
            if cur != _clean(w.get("after")):
                conflicts.append({"kind": "scene_cell_changed_since", "cell": w.get("cell"),
                                  "expected_after": w.get("after"), "current": cur})
                continue
            sc_ranges.append((str(w.get("range")), [[w.get("before")]]))
    if sc_ranges:
        adapter.batch_update_values(tok["scene"], sc_ranges)
        write_calls += 1
        for ref, vals in sc_ranges:
            reverse.append({"kind": "rollback_scene_cell", "range": ref, "after": vals[0][0]})
        if sleep_fn:
            try:
                sleep_fn(0.8)
            except Exception:  # noqa: BLE001
                pass

    # ---- 3) doc structural rows: delete AI-inserted rows -------------------
    for w in reversed(writes):
        if w.get("kind") != "doc_row_inserted":
            continue
        try:
            rb_cur = read_doc_document(adapter, tok["doc"])
            t = next((x for x in rb_cur.get("tables") or [] if str(x.get("block_id")) == str(w.get("table_block_id"))), None)
            if t is None:
                conflicts.append({"kind": "doc_table_missing", "table": w.get("table_kind")})
                continue
            idx = int(w.get("row_index") or 0)
            if idx < 1 or idx >= len(t.get("rows") or []):
                conflicts.append({"kind": "doc_inserted_row_missing", "table": w.get("table_kind"), "row_index": idx})
                continue
            adapter.delete_table_rows(tok["doc"], str(w.get("table_block_id")), idx, idx + 1)
            write_calls += 1
            reverse.append({"kind": "rollback_doc_row_inserted", "table": w.get("table_kind"), "row_index": idx})
            _wait_for_doc_rows(adapter, tok["doc"], str(w.get("table_block_id")), len(t.get("rows") or []) - 1, sleep_fn=sleep_fn)
        except Exception as exc:  # noqa: BLE001
            conflicts.append({"kind": "doc_row_delete_failed", "error": f"{type(exc).__name__}: {str(exc)[:160]}"})

    # ---- 4) doc cells (restore previous text; only AI-written cells) -------
    for w in reversed(writes):
        if w.get("kind") != "doc_cell":
            continue
        cid = str(w.get("cell_block_id") or "")
        if not cid:
            continue
        cur = _doc_cell_current_text(adapter, tok["doc"], cid)
        if cur is None:
            # the row may have been AI-inserted and just deleted -> skip
            continue
        if cur != _clean(w.get("after")):
            conflicts.append({"kind": "doc_cell_changed_since", "cell_block_id": cid, "table": w.get("table"),
                              "expected_after": _clean(w.get("after"))[:80], "current": _clean(cur)[:80]})
            continue
        res = _restore_doc_cell_text(adapter, tok["doc"], cid, _clean(w.get("before")))
        if res.get("ok"):
            write_calls += max(int(res.get("calls") or 0), 1)
            reverse.append({"kind": "rollback_doc_cell", "cell_block_id": cid, "table": w.get("table"),
                            "restored_text": _clean(w.get("before"))[:120]})
        else:
            conflicts.append({"kind": "doc_cell_restore_failed", "cell_block_id": cid, **res})

    # ---- 5) doc structural rows: re-insert AI-deleted rows ------------------
    for w in reversed(writes):
        if w.get("kind") != "doc_row_deleted":
            continue
        try:
            bid = str(w.get("table_block_id"))
            idx = int(w.get("row_index") or 0)
            before_row = [str(x) for x in (w.get("before_row") or [])]
            rb_cur = read_doc_document(adapter, tok["doc"])
            t = next((x for x in rb_cur.get("tables") or [] if str(x.get("block_id")) == bid), None)
            if t is None:
                conflicts.append({"kind": "doc_table_missing", "table": w.get("table_kind")})
                continue
            n_before = len(t.get("rows") or [])
            adapter.insert_table_row(tok["doc"], bid, idx)
            write_calls += 1
            reverse.append({"kind": "rollback_doc_row_deleted", "table": w.get("table_kind"), "row_index": idx,
                            "restored_row": before_row[:6]})
            rb_cur = _wait_for_doc_rows(adapter, tok["doc"], bid, n_before + 1, sleep_fn=sleep_fn)
            t = next((x for x in rb_cur.get("tables") or [] if str(x.get("block_id")) == bid), None) or {}
            cells = t.get("cells") or []
            for c in cells:
                if int(c.get("row") or 0) == idx:
                    col = int(c.get("col") or 0)
                    cid = c.get("block_id")
                    if cid and col < len(before_row) and before_row[col] != "":
                        _restore_doc_cell_text(adapter, tok["doc"], str(cid), before_row[col])
        except Exception as exc:  # noqa: BLE001
            conflicts.append({"kind": "doc_row_restore_failed", "error": f"{type(exc).__name__}: {str(exc)[:160]}"})

    # ---- 6) rebuild model = baseline model + still-present user edits ------
    ledger = load_state(sd) or {}
    prev_snap = None
    if target.get("before_snapshot_path") and Path(str(target["before_snapshot_path"])).is_file():
        prev_snap = json.loads(Path(str(target["before_snapshot_path"])).read_text(encoding="utf-8"))
    post_snap = capture_snapshot(adapter, tok, comment_reader=comment_reader, run_id=f"{job_id}-after")
    model_before = None
    try:
        mbf = Path(str(target.get("model_before_path") or ""))
        if mbf.is_file():
            mdata = json.loads(mbf.read_text(encoding="utf-8"))
            model_before = FlowModel.from_dict(mdata.get("model"))
    except Exception:  # noqa: BLE001
        model_before = None
    new_model_rev = int(target.get("model_revision_after") or 0) + 1
    if model_before is not None and prev_snap is not None:
        try:
            cs = StructuralDiff().diff(prev_snap, post_snap, hint=None)
            reg = EntityRegistryStore(sd)
            reg.sync_from_model(model_before)
            merge = merge_observed_edits(model_before, prev_snap, post_snap, cs, registry=reg,
                                         hint_result={"claims": []}, seed=str(prev_snap.get("content_hash") or ""))
            _save_model_state(sd, model_before, new_model_rev, str(ledger.get("model_path") or ""),
                              history_note=f"rollback of {target.get('id')}")
            model_after_hash = _model_hash(model_before)
            model_restore_detail = {"restored": True, "merge_edit_count": merge["edit_count"],
                                    "needs_review": merge["needs_review"][:10]}
        except Exception as exc:  # noqa: BLE001
            model_after_hash = None
            model_restore_detail = {"restored": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    else:
        model_after_hash = None
        model_restore_detail = {"restored": False, "reason": "missing model_before/history"}

    saved_post = save_snapshot(post_snap, sd, run_id=job_id)
    self_event = {"run_id": job_id, "actor": "system", "changed_by": "system", "kind": "rollback_write",
                  "sync_before_hash": rb_before.get("content_hash"), "sync_after_hash": post_snap.get("content_hash"),
                  "before_hash": rb_before.get("content_hash"), "after_hash": post_snap.get("content_hash"),
                  "at": _now_iso()}
    # verify AI values reverted & user edits kept
    reverted, revert_detail = _verify_rollback(target, post_snap)
    user_ok = True
    user_detail: dict[str, Any] = {"checked": 0, "problems": []}
    try:
        tcs = {"changes": (target.get("changeset") or {}).get("changes") or []}
        user_ok, user_detail = _verify_user_edits_preserved({}, rb_before, post_snap, tcs)
    except Exception:  # noqa: BLE001
        pass
    entry = append_entry(sd, {
        "kind": "rollback_applied", "job_id": job_id, "actor": actor, "rollback_of": target.get("id"),
        "reason": reason, "base_revision": rb_before.get("revision"), "head_revision": post_snap.get("revision"),
        "revision_before": rb_before.get("revision"), "revision_after": post_snap.get("revision"),
        "base_snapshot_hash": rb_before.get("content_hash"), "after_snapshot_hash": post_snap.get("content_hash"),
        "model_revision_before": target.get("model_revision_after"), "model_revision_after": new_model_rev,
        "model_after_hash": model_after_hash,
        "writes": reverse, "write_count": len(reverse),
        "conflicts": conflicts, "ai_reverted": reverted, "revert_detail": revert_detail,
        "user_edits_preserved": user_ok, "user_edits_detail": user_detail,
        "model_restore": model_restore_detail,
        "readback": {"snapshot_hash": post_snap.get("content_hash"),
                     "readback_hash": readback_content_hash(post_snap.get("values"))},
        "generator": GENERATOR, "spec_version": SPEC_VERSION,
    })
    if ledger:
        ledger.setdefault("self_write_events", []).append(self_event)
        ledger["latest_snapshot_hash"] = post_snap.get("content_hash")
        ledger["latest_snapshot_path"] = saved_post["path"]
        ledger["sync_snapshot_hash"] = post_snap.get("content_hash")
        ledger["revision"] = post_snap.get("revision")
        ledger["model_revision"] = new_model_rev
        if model_after_hash:
            ledger["model_hash"] = model_after_hash
            ledger["base_model_hash"] = model_after_hash
        ledger["last_check"] = {"run_id": job_id, "at": _now_iso(), "status": "rollback_applied",
                                "change_log_id": entry["id"]}
        ledger["updated_at"] = _now_iso()
        save_state(sd, ledger)
    return _rollback_envelope(ok=bool(reverted and user_ok and not conflicts),
                              status="rolled_back" if (reverted and user_ok and not conflicts) else "rolled_back_with_conflicts",
                              applied=True, no_op=False, job_id=job_id, actor=actor, target_id=str(target.get("id")),
                              entry=entry, write_calls=write_calls,
                              extra={"conflicts": conflicts, "reverted": reverted, "revert_detail": revert_detail,
                                     "user_edits_preserved": user_ok, "user_edits_detail": user_detail,
                                     "model_restore": model_restore_detail, "reverse_writes": reverse,
                                     "revision": post_snap.get("revision"), "model_revision": new_model_rev,
                                     "after_snapshot_hash": post_snap.get("content_hash")})


def _loc(w: Mapping[str, Any]) -> Any:
    for k in ("range", "cell", "cell_block_id", "row_index", "table"):
        if w.get(k) is not None:
            return w.get(k)
    return None


def _support_value(snap: Mapping[str, Any], sheet: str, row: int, col: int) -> str:
    for t in (((snap.get("values") or {}).get("support") or {}).get("tabs") or []):
        if str(t.get("title")) == sheet:
            return _cell(t.get("values") or [], row - 1, col - 1)
    return ""


def _verify_rollback(target: Mapping[str, Any], post_snap: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Check every AI-written support/scene cell equals its pre-AI 'before' value."""
    checked = 0
    problems: list[dict[str, Any]] = []
    for w in target.get("writes") or []:
        if w.get("kind") == "support_cell":
            cur = _support_value(post_snap, str(w.get("sheet")), int(w.get("row") or 0), int(w.get("column") or 0))
            checked += 1
            if cur != _clean(w.get("before")):
                problems.append({"kind": "support_cell_not_reverted", "sheet": w.get("sheet"), "cell": w.get("cell"),
                                 "expected": w.get("before"), "current": cur})
        elif w.get("kind") == "scene_cell":
            sc = ((post_snap.get("values") or {}).get("scene") or {})
            cur = _cell(sc.get("values") or [], int(w.get("row") or 0) - 1, int(w.get("column") or 0) - 1)
            checked += 1
            if cur != _clean(w.get("before")):
                problems.append({"kind": "scene_cell_not_reverted", "cell": w.get("cell"),
                                 "expected": w.get("before"), "current": cur})
    # cells skipped due to later changes are conflicts, not counted as reverted; target only AI writes
    return (not problems), {"checked": checked, "problems": problems}


def replay_change(*, state_dir: str | Path, change_log_id: Any = "latest",
                  template_schema: Any = None) -> dict[str, Any]:
    """Deterministically replay one ChangeLog entry in a clean environment.

    Rebuilds: baseline snapshot -> observed user-edit snapshot -> same intent
    evaluation -> same merge -> same projection plan -> projection outputs hash.
    Compares with the hashes stored in the original entry.  No online calls.
    """
    sd = Path(state_dir)
    entry = find_entry(sd, change_log_id)
    if entry is None:
        return {"ok": False, "status": "entry_not_found", "change_log_id": str(change_log_id)}
    if entry.get("kind") not in ("sync_applied",):
        return {"ok": False, "status": "not_replayable", "kind": entry.get("kind"), "entry_id": entry.get("id")}
    if isinstance(template_schema, (str, Path)):
        template_schema = json.loads(Path(template_schema).read_text(encoding="utf-8"))
    if template_schema is None:
        tsf = sd / "template_schema.json"
        if tsf.is_file():
            template_schema = json.loads(tsf.read_text(encoding="utf-8"))
    prev_path = Path(str(entry.get("before_snapshot_path") or ""))
    in_path = Path(str(entry.get("input_snapshot_path") or "")) if entry.get("input_snapshot_path") else None
    if not in_path or not in_path.is_file():
        in_path = sd / "snapshots" / f"{entry.get('input_snapshot_hash')}.json"
    mbf = Path(str(entry.get("model_before_path") or ""))
    if not prev_path.is_file() or not in_path.is_file() or not mbf.is_file():
        return {"ok": False, "status": "replay_inputs_missing", "entry_id": entry.get("id"),
                "prev_exists": prev_path.is_file(), "input_exists": in_path.is_file(), "model_before_exists": mbf.is_file()}
    prev_snap = json.loads(prev_path.read_text(encoding="utf-8"))
    input_snap = json.loads(in_path.read_text(encoding="utf-8"))
    model = FlowModel.from_dict(json.loads(mbf.read_text(encoding="utf-8")).get("model"))
    registry = EntityRegistryStore(sd)
    registry.sync_from_model(model)
    # events are wake/attribution only: replay deliberately passes NO events;
    # the same diff must be reconstructed from snapshots alone.
    hint = ((entry.get("intent") or {}).get("hint"))
    cs = StructuralDiff().diff(prev_snap, input_snap, events=None, hint=hint)
    bd = doc_block_diff(prev_snap.get("doc_blocks"), input_snap.get("doc_blocks"))
    claims = parse_hint_claims(hint, model)
    hr = evaluate_claims(claims, cs.get("changes") or [], model, hint)
    cs["intent"] = hr
    cs["hint_conflict"] = bool(hr.get("hint_conflict"))
    cs["hint_unmatched"] = bool(hr.get("hint_unmatched"))
    merge = merge_observed_edits(model, prev_snap, input_snap, cs, registry=registry, hint_result=hr,
                                 block_diff=bd, seed=str(prev_snap.get("content_hash") or ""))
    layout = _scene_layout_from_snapshot(input_snap)
    plan = _build_plan(model, template_schema, layout)
    outputs = _projection_outputs(plan) if plan else {}
    model_hash = _model_hash(model)
    outputs_hash = _sha({"projection": outputs.get("support"), "scene": outputs.get("scene"),
                         "doc": outputs.get("doc"), "model": model_hash}) if outputs else None
    # projection comparison (normalized expected values)
    orig_outputs = entry.get("outputs") or {}
    proj_match = bool(outputs and outputs.get("support") == orig_outputs.get("support")
                      and outputs.get("scene") == orig_outputs.get("scene")
                      and outputs.get("doc") == orig_outputs.get("doc"))
    checks = {
        "outputs_hash_equal": bool(outputs_hash and outputs_hash == entry.get("outputs_hash")),
        "model_hash_equal": bool(model_hash == entry.get("model_after_hash")),
        "projection_equal": proj_match,
        "edits_count_equal": len(merge["edits"]) == len((entry.get("merge") or {}).get("edits") or []),
        "edits_equal": merge["edits"] == (entry.get("merge") or {}).get("edits"),
        "block_diff_sha_equal": (bd.get("diff_sha256") == (entry.get("doc_block_diff") or {}).get("diff_sha256")
                                 if entry.get("doc_block_diff") else None),
        "actor_attribution": {"entry_actor": entry.get("actor"),
                              "self_write_actor": (entry.get("readback") or {}).get("actor", "system"),
                              "intent_source": "user_hint" if hint else "online_evidence_only"},
        "events_role": "wake_and_actor_attribution_only; diff reconstructed from snapshots with events=None",
    }
    ok = all(v is True for k, v in checks.items() if k in ("outputs_hash_equal", "model_hash_equal", "projection_equal",
                                                            "edits_count_equal", "edits_equal"))
    return {
        "ok": bool(ok), "status": "replayed" if ok else "replay_mismatch", "entry_id": entry.get("id"),
        "entry_hash": entry.get("entry_hash"), "job_id": entry.get("job_id"), "actor": entry.get("actor"),
        "base_revision": entry.get("base_revision"), "head_revision": entry.get("head_revision"),
        "generator": entry.get("generator"), "spec_version": entry.get("spec_version"),
        "replay_outputs_hash": outputs_hash, "stored_outputs_hash": entry.get("outputs_hash"),
        "replay_model_hash": model_hash, "stored_model_hash": entry.get("model_after_hash"),
        "replay_block_diff_sha": bd.get("diff_sha256"),
        "checks": checks, "needs_review": merge["needs_review"],
        "readback_result": (entry.get("readback") or {}),
        "note": "replay is pure/offline: baseline + observed snapshot + stored intent + stored model_before; no online write",
    }


__all__ = [
    "SYNC_APPLY_SCHEMA",
    "SYNC_MODEL_STATE_SCHEMA",
    "apply_sync",
    "rollback_change",
    "replay_change",
    "doc_block_diff",
    "parse_hint_claims",
    "evaluate_claims",
    "merge_observed_edits",
    "load_model_file",
]
