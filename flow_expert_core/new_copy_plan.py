"""Generic new-copy plan orchestration for the Flow Expert formal product.

FB-0007 phase 3: turn read-only template sources into a brand-new, isolated
copy and return a config draft that the existing formal entry guard accepts.

Design boundaries
-----------------
* Pure orchestration only: no network calls, no filesystem reads/writes and no
  hidden module-level state.  Every remote side effect goes through the two
  caller-injected callbacks, which follow the existing product adapter shapes:

      create_folder(name, parent_token) -> {"token": "...", "url": "...", ...}
      copy_file(src_token, kind, name, folder_token) -> {"token": "...", ...}

* Template sources are generic.  ``sources`` may contain the conventional
  ``doc`` / ``support`` / ``scene`` tokens, arbitrary flat names, or grouped
  ``folders`` / ``files`` mappings.  Nothing here is bound to a specific flow
  name, template token or data root.
* Failures raise :class:`NewCopyError` with a machine-readable ``code``.  A
  failed call never returns or memoizes a config draft.
* Idempotency is opt-in through a caller-owned in-memory ``memo`` mapping.
  Repeated calls with the same request fingerprint return the completed draft
  without invoking the callbacks again.  Failed calls are never memoized.
* The config draft carries the existing new-copy proof flags
  (``copy_tokens_differ_from_sources`` and
  ``copy_fidelity.new_token_differs_from_sources``) plus the explicit
  ``source_tokens``, ``copy_evidence`` and ``new_copy_proven`` fields.
"""
from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any

NEW_COPY_PLAN_SCHEMA = "flow.expert.new-copy-plan/1.0"

# Conventional Feishu copy types for the standard three resource names.
_STANDARD_DEFAULT_KINDS = {"doc": "docx", "support": "sheet", "scene": "sheet"}
_GROUP_KEYS = ("folders", "files")
_GROUP_ROLE = {"folders": "folder", "files": "file"}
_GROUP_DEFAULT_KIND = {"folders": "folder", "files": "file"}

# Flat source names that would collide with draft metadata / protected-token
# containers understood by entry_service._collect_protected_tokens.
_RESERVED_FLAT_KEYS = frozenset({
    "schema", "folder", "folders", "files", "token", "url", "name", "kind",
    "sources", "source_tokens", "template_originals", "template_origins",
    "template_original_tokens", "flow2_bed", "flow2_bed_tokens",
    "existing_copies_readonly", "existing_copies", "readonly_copies",
    "protected_tokens", "copy_evidence", "copy_fidelity", "new_copy_proven",
    "copy_tokens_differ_from_sources", "run_id_name", "run_id", "created_at",
    "note", "permissions",
})
_RESERVED_FLAT_PREFIXES = (
    "source_", "template_", "flow2_", "existing_copy", "readonly_",
    "protected_", "round4_", "old_copy", "legacy_",
)
_MEMO_NAMESPACE = "flow_expert.new_copy_plan:"


class NewCopyError(Exception):
    """Typed failure with a stable error code and optional target/detail."""

    def __init__(self, code: str, message: str, *,
                 target: str | None = None, detail: str | None = None):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.target = target
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "code": self.code, "message": self.message}
        if self.target is not None:
            out["target"] = self.target
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass(frozen=True)
class _SourceSpec:
    key: str          # "doc" / "policy" / "folders.shared" / "files.policy"
    leaf: str         # name inside its group (or the flat key itself)
    group: str        # "" | "folders" | "files"
    role: str         # "folder" | "file"
    source_token: str
    kind: str         # type passed to copy_file
    name: str         # target copy name passed to copy_file


def _opt_text(value: Any, code: str, what: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise NewCopyError(code, f"{what} 必须是字符串", target=what)
    return value.strip()


def _source_token(raw: Any, key: str) -> str:
    if isinstance(raw, Mapping):
        token_raw = raw.get("token")
        if token_raw is None:
            token_raw = raw.get("source_token")
    else:
        token_raw = raw
    if token_raw is None:
        raise NewCopyError("SOURCE_TOKEN_EMPTY", f"来源 {key} 缺少模板 token；拒绝空来源", target=key)
    if not isinstance(token_raw, str):
        raise NewCopyError("SOURCE_TOKEN_INVALID", f"来源 {key} 的模板 token 必须是字符串", target=key,
                           detail=f"got {type(token_raw).__name__}")
    token = token_raw.strip()
    if not token:
        raise NewCopyError("SOURCE_TOKEN_EMPTY", f"来源 {key} 的模板 token 为空；拒绝空来源", target=key)
    return token


def _parse_source(key: str, leaf: str, group: str, role: str, default_kind: str,
                  raw: Any, run_name: str, target_names: Mapping[str, Any] | None) -> _SourceSpec:
    if isinstance(raw, str):
        source_token = _source_token(raw, key)
        kind_raw = None
        desc_name = ""
    elif isinstance(raw, Mapping):
        source_token = _source_token(raw, key)
        kind_raw = raw.get("kind")
        desc_name = raw.get("name") if isinstance(raw.get("name"), str) else ""
    elif raw is None:
        raise NewCopyError("SOURCE_TOKEN_EMPTY", f"来源 {key} 缺少模板 token；拒绝空来源", target=key)
    else:
        raise NewCopyError(
            "SOURCE_TOKEN_INVALID",
            f"来源 {key} 必须是 token 字符串或含 token 的对象",
            target=key, detail=f"got {type(raw).__name__}",
        )
    if kind_raw is None:
        kind = default_kind
    elif not isinstance(kind_raw, str) or not kind_raw.strip():
        raise NewCopyError("SOURCE_KIND_INVALID", f"来源 {key} 的 kind 必须是非空字符串", target=key)
    else:
        kind = kind_raw.strip()

    name = ""
    if target_names:
        for lookup in (key, leaf):
            candidate = target_names.get(lookup)
            if isinstance(candidate, str) and candidate.strip():
                name = candidate.strip()
                break
    if not name and desc_name.strip():
        name = desc_name.strip()
    if not name:
        name = f"{run_name}-{leaf}" if run_name else leaf
    return _SourceSpec(key=key, leaf=leaf, group=group, role=role,
                       source_token=source_token, kind=kind, name=name)


def _clean_key(raw_key: Any, *, target: str) -> str:
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise NewCopyError("SOURCE_KEY_INVALID", "来源名称必须是非空字符串", target=target)
    key = raw_key.strip()
    if "." in key or any(ch.isspace() for ch in key):
        raise NewCopyError("SOURCE_KEY_INVALID", f"来源名称无效：{raw_key!r}（不能含点号或空白）",
                           target=target)
    return key


def _normalize_sources(sources: Any, *, run_name: str,
                       target_names: Mapping[str, Any] | None) -> list[_SourceSpec]:
    if sources is None:
        raise NewCopyError("SOURCES_EMPTY", "模板来源为空：至少需要一个来源 token")
    if isinstance(sources, Mapping):
        if not sources:
            raise NewCopyError("SOURCES_EMPTY", "模板来源为空：至少需要一个来源 token")
        items = list(sources.items())
    elif isinstance(sources, (list, tuple, set, frozenset)):
        if not sources:
            raise NewCopyError("SOURCES_EMPTY", "模板来源为空：至少需要一个来源 token")
        raise NewCopyError("SOURCES_INVALID", "sources 必须是 名称->token/描述 的对象映射")
    elif isinstance(sources, str):
        if not sources.strip():
            raise NewCopyError("SOURCES_EMPTY", "模板来源为空：至少需要一个来源 token")
        raise NewCopyError("SOURCES_INVALID", "sources 必须是对象映射，不能是单个字符串")
    else:
        raise NewCopyError("SOURCES_INVALID", "sources 格式无效：需要对象映射",
                           detail=f"got {type(sources).__name__}")

    specs: list[_SourceSpec] = []
    seen_keys: set[str] = set()
    for raw_key, raw_value in items:
        key = _clean_key(raw_key, target="sources")
        if key in _GROUP_KEYS:
            if not isinstance(raw_value, Mapping):
                raise NewCopyError("SOURCES_INVALID",
                                   f"来源分组 {key} 必须是 名称->token/描述 的对象映射", target=key)
            group_seen: set[str] = set()
            for raw_leaf, raw_entry in raw_value.items():
                leaf = _clean_key(raw_leaf, target=key)
                full_key = f"{key}.{leaf}"
                if leaf in group_seen or full_key in seen_keys:
                    raise NewCopyError("SOURCE_KEY_INVALID", f"来源名称重复：{full_key}", target=full_key)
                group_seen.add(leaf)
                seen_keys.add(full_key)
                specs.append(_parse_source(
                    full_key, leaf, key, _GROUP_ROLE[key], _GROUP_DEFAULT_KIND[key],
                    raw_entry, run_name, target_names,
                ))
            continue
        if key in _RESERVED_FLAT_KEYS or key.startswith(_RESERVED_FLAT_PREFIXES):
            raise NewCopyError(
                "SOURCE_KEY_RESERVED",
                f"来源名称 {key} 与 config 元数据或受保护 token 容器冲突；请改用其他平铺名称或放入 files/folders 分组",
                target=key,
            )
        if key in seen_keys:
            raise NewCopyError("SOURCE_KEY_INVALID", f"来源名称重复：{key}", target=key)
        seen_keys.add(key)
        specs.append(_parse_source(
            key, key, "", "file", _STANDARD_DEFAULT_KINDS.get(key, "file"),
            raw_value, run_name, target_names,
        ))

    if not specs:
        raise NewCopyError("SOURCES_EMPTY", "模板来源为空：至少需要一个来源 token")

    seen_tokens: dict[str, str] = {}
    for spec in specs:
        previous = seen_tokens.get(spec.source_token)
        if previous is not None:
            raise NewCopyError(
                "SOURCE_TOKEN_CONFLICT",
                f"模板来源 token 冲突：{previous} 与 {spec.key} 使用了同一个 token；各来源必须互不冲突",
                target=spec.key, detail=f"conflicts_with={previous}",
            )
        seen_tokens[spec.source_token] = spec.key
    return specs


def _request_fingerprint(*, folder_name: str, parent_token: str, run_name: str,
                         request_id: str, specs: list[_SourceSpec]) -> str:
    payload = {
        "schema": NEW_COPY_PLAN_SCHEMA,
        "request_id": request_id,
        "run_name": run_name,
        "folder": {"name": folder_name, "parent_token": parent_token},
        "sources": [
            {"key": s.key, "role": s.role, "kind": s.kind, "name": s.name,
             "source_token": s.source_token}
            for s in sorted(specs, key=lambda item: item.key)
        ],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _redact(text: Any, secrets: set[str]) -> str:
    out = str(text)
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        out = out.replace(secret, "[redacted]")
    return out


def _result_failure(resp: Any) -> str:
    """Return a non-empty failure description when a callback reports failure."""
    if not isinstance(resp, Mapping):
        return ""
    if resp.get("ok") is False:
        return str(resp.get("message") or resp.get("error") or "ok=false")
    if resp.get("success") is False:
        return str(resp.get("message") or resp.get("error") or "success=false")
    err = resp.get("error")
    if err not in (None, "", False, {}, []):
        if isinstance(err, Mapping):
            return json.dumps(dict(err), ensure_ascii=False, sort_keys=True, default=str)
        return str(err)
    status = resp.get("status")
    if isinstance(status, str) and status.strip().lower() in ("error", "failed", "fail"):
        msg = resp.get("message") or resp.get("msg") or ""
        return f"status={status}" + (f" message={msg}" if msg else "")
    if "code" in resp:
        code = resp.get("code")
        if code not in (None, 0, "0", 200, "200", "ok", "OK", "success"):
            msg = resp.get("msg") or resp.get("message") or ""
            return f"code={code}" + (f" msg={msg}" if msg else "")
    return ""


def _result_copy(resp: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return copy.deepcopy(dict(resp))
    except Exception:  # noqa: BLE001 - evidence must never block a valid receipt
        return {str(k): str(v) for k, v in resp.items()}


def _extract_new_token(resp: Any, *, target: str, callback_name: str) -> str:
    if not isinstance(resp, Mapping):
        raise NewCopyError(
            "CALLBACK_RESPONSE_INVALID",
            f"{callback_name} 回调返回格式无效：需要包含 token 的对象",
            target=target, detail=f"got {type(resp).__name__}",
        )
    raw = resp.get("token")
    if raw is None:
        raise NewCopyError("NEW_TOKEN_EMPTY", f"{callback_name} 返回的新 token 为空；拒绝生成 config",
                           target=target)
    if not isinstance(raw, str):
        raise NewCopyError("NEW_TOKEN_INVALID", f"{callback_name} 返回的新 token 必须是字符串；拒绝生成 config",
                           target=target, detail=f"got {type(raw).__name__}")
    token = raw.strip()
    if not token:
        raise NewCopyError("NEW_TOKEN_EMPTY", f"{callback_name} 返回的新 token 为空；拒绝生成 config",
                           target=target)
    return token


def _check_new_token(token: str, *, target: str, source_token: str | None,
                     source_tokens: set[str], parent_token: str,
                     seen_new: dict[str, str]) -> None:
    if source_token is not None and token == source_token:
        raise NewCopyError(
            "NEW_TOKEN_SAME_AS_SOURCE",
            f"{target} 返回的新 token 与对应模板来源 token 相同；拒绝把源当副本",
            target=target,
        )
    if token in source_tokens:
        raise NewCopyError(
            "NEW_TOKEN_CONFLICTS_WITH_SOURCE",
            f"{target} 返回的新 token 与模板来源 token 冲突；新副本必须使用全新 token",
            target=target,
        )
    if token == parent_token:
        raise NewCopyError(
            "NEW_TOKEN_CONFLICTS_WITH_PARENT",
            f"{target} 返回的新 token 与目标父文件夹 token 相同；拒绝写入既有父目录",
            target=target,
        )
    previous = seen_new.get(token)
    if previous is not None:
        raise NewCopyError(
            "NEW_TOKEN_DUPLICATE",
            f"{target} 返回的新 token 与 {previous} 重复；各新副本 token 必须互不重复",
            target=target, detail=f"duplicate_of={previous}",
        )


def _resp_text(resp: Mapping[str, Any], key: str) -> str:
    value = resp.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else ""


def plan_new_copy(
    sources: Any,
    *,
    create_folder: Callable[[str, str], Any] | None = None,
    copy_file: Callable[[str, str, str, str], Any] | None = None,
    parent_token: str = "",
    folder_name: str = "",
    run_name: str = "",
    target_names: Mapping[str, Any] | None = None,
    request_id: str = "",
    memo: MutableMapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create isolated copies from template sources and return a config draft.

    Parameters
    ----------
    sources:
        Mapping of template sources.  Accepted shapes:

        * conventional flat tokens: ``{"doc": "SRC1", "support": "SRC2", "scene": "SRC3"}``
        * arbitrary flat names: ``{"policy": "SRC4", "roster": {"token": "SRC5", "kind": "sheet"}}``
        * grouped sources: ``{"folders": {"shared": "SRC6"}, "files": {"policy": "SRC4"}}``

        A source value is either the token string or a mapping with ``token``
        (or ``source_token``) and optional ``kind`` / ``name``.  Default copy
        kinds: doc -> docx, support/scene -> sheet, folders group -> folder,
        files group and arbitrary flat names -> file.
    create_folder:
        Injected ``create_folder(name, parent_token)`` callback; must return a
        mapping with a non-empty ``token``.  It creates the isolated
        destination folder; silent root fallback is rejected.
    copy_file:
        Injected ``copy_file(src_token, kind, name, folder_token)`` callback;
        must return a mapping with a non-empty ``token``.  It is called once
        per template source, into the newly created folder.
    parent_token:
        Explicit non-empty parent folder token for ``create_folder``; must not
        equal any template source token.
    folder_name:
        New folder name; defaults to ``run_name`` when omitted.
    run_name:
        Optional run prefix for generated copy names (``<run_name>-<leaf>``)
        and stored as ``run_id_name`` in the draft.
    target_names:
        Optional mapping overriding copy names by full source key or leaf name.
    request_id:
        Optional caller request id included in the idempotency fingerprint.
    memo:
        Optional caller-owned in-memory mapping.  Completed drafts are stored
        keyed by a deterministic request fingerprint; repeated identical calls
        return an independent copy without invoking callbacks again.

    Returns
    -------
    dict
        Config draft with ``folder.token``, per-target ``token`` objects,
        ``source_tokens``, ``copy_evidence``, ``new_copy_proven`` and the
        formal-entry proof flags ``copy_tokens_differ_from_sources`` /
        ``copy_fidelity.new_token_differs_from_sources``.

    Raises
    ------
    NewCopyError
        With an explicit ``code`` on any validation, callback or token-proof
        failure.  No config is returned or memoized on failure.
    """
    run_name = _opt_text(run_name, "RUN_NAME_INVALID", "run_name")
    request_id = _opt_text(request_id, "REQUEST_ID_INVALID", "request_id")
    parent_token = _opt_text(parent_token, "PARENT_TOKEN_INVALID", "parent_token")
    raw_folder_name = _opt_text(folder_name, "FOLDER_NAME_INVALID", "folder_name")
    if target_names is not None and not isinstance(target_names, Mapping):
        raise NewCopyError("TARGET_NAMES_INVALID", "target_names 必须是 名称->新副本名称 的对象映射")
    if memo is not None and not isinstance(memo, MutableMapping):
        raise NewCopyError("MEMO_INVALID", "memo 必须是调用方持有的可变映射（如 dict）")

    # ---- pre-flight validation: nothing is invoked before all of this passes.
    specs = _normalize_sources(sources, run_name=run_name, target_names=target_names)
    source_token_set = {spec.source_token for spec in specs}
    if not parent_token:
        raise NewCopyError("PARENT_TOKEN_REQUIRED", "必须显式提供 parent_token，禁止静默回退到根目录",
                           target="parent_token")
    if parent_token in source_token_set:
        raise NewCopyError("PARENT_TOKEN_CONFLICTS_WITH_SOURCE",
                           "parent_token 与某个模板来源 token 相同；禁止在只读来源上创建新副本",
                           target="parent_token")
    folder_name = raw_folder_name or run_name
    if not folder_name:
        raise NewCopyError("FOLDER_NAME_REQUIRED", "必须提供非空 folder_name（或 run_name）用于新文件夹")

    fingerprint = _request_fingerprint(
        folder_name=folder_name, parent_token=parent_token,
        run_name=run_name, request_id=request_id, specs=specs,
    )
    memo_key = _MEMO_NAMESPACE + fingerprint
    if memo is not None and memo_key in memo:
        return copy.deepcopy(memo[memo_key])

    if not callable(create_folder):
        raise NewCopyError("CALLBACK_MISSING", "缺少可调用的 create_folder 回调，无法创建独立新文件夹",
                           target="create_folder")
    if not callable(copy_file):
        raise NewCopyError("CALLBACK_MISSING", "缺少可调用的 copy_file 回调，无法复制模板来源",
                           target="copy_file")

    secrets: set[str] = set(source_token_set) | {parent_token}

    # ---- create destination folder and verify its returned token is new.
    try:
        folder_resp = create_folder(folder_name, parent_token)
    except Exception as exc:  # noqa: BLE001 - mapped to a typed error
        raise NewCopyError(
            "FOLDER_CREATE_FAILED", "create_folder 回调失败，未创建新副本 config",
            target="folder", detail=_redact(f"{type(exc).__name__}: {str(exc)[:200]}", secrets),
        ) from exc
    failure = _result_failure(folder_resp)
    if failure:
        raise NewCopyError("FOLDER_CREATE_FAILED", "create_folder 回调报告失败，未创建新副本 config",
                           target="folder", detail=_redact(failure, secrets))
    if isinstance(folder_resp, Mapping) and folder_resp.get("fallback") is True:
        raise NewCopyError("FOLDER_FALLBACK_FORBIDDEN",
                           "create_folder 回调报告回退到根目录；拒绝把未隔离的目录作为新副本目标",
                           target="folder")
    new_folder_token = _extract_new_token(folder_resp, target="folder", callback_name="create_folder")
    secrets.add(new_folder_token)
    _check_new_token(new_folder_token, target="folder", source_token=None,
                     source_tokens=source_token_set, parent_token=parent_token, seen_new={})
    seen_new: dict[str, str] = {new_folder_token: "folder"}
    folder_url = _resp_text(folder_resp, "url")

    # ---- copy every template source once and verify every returned token.
    entries: dict[str, dict[str, Any]] = {}
    copies_evidence: list[dict[str, Any]] = []
    for spec in specs:
        try:
            resp = copy_file(spec.source_token, spec.kind, spec.name, new_folder_token)
        except Exception as exc:  # noqa: BLE001 - mapped to a typed error
            raise NewCopyError(
                "COPY_FAILED", f"copy_file 回调失败：来源 {spec.key} 未完成复制，未创建新副本 config",
                target=spec.key, detail=_redact(f"{type(exc).__name__}: {str(exc)[:200]}", secrets),
            ) from exc
        failure = _result_failure(resp)
        if failure:
            raise NewCopyError(
                "COPY_FAILED", f"copy_file 回调报告失败：来源 {spec.key} 未完成复制，未创建新副本 config",
                target=spec.key, detail=_redact(failure, secrets),
            )
        new_token = _extract_new_token(resp, target=spec.key, callback_name="copy_file")
        secrets.add(new_token)
        _check_new_token(new_token, target=spec.key, source_token=spec.source_token,
                         source_tokens=source_token_set, parent_token=parent_token,
                         seen_new=seen_new)
        seen_new[new_token] = spec.key
        actual_name = _resp_text(resp, "name") or spec.name
        target_url = _resp_text(resp, "url")
        entry: dict[str, Any] = {
            "token": new_token,
            "url": target_url,
            "name": actual_name,
            "kind": spec.kind,
            "source_token": spec.source_token,
        }
        entries[spec.key] = entry
        copies_evidence.append({
            "key": spec.key,
            "role": spec.role,
            "kind": spec.kind,
            "name": spec.name,
            "callback": "copy_file",
            "source_token": spec.source_token,
            "token": new_token,
            "url": target_url,
            "result": _result_copy(resp),
        })

    # ---- assemble the formal-entry-compatible config draft.
    source_tokens = {spec.key: spec.source_token for spec in specs}
    copy_evidence: dict[str, Any] = {
        "ok": True,
        "new_copy_proven": True,
        "request_fingerprint": fingerprint,
        "folder": {
            "callback": "create_folder",
            "name": folder_name,
            "parent_token": parent_token,
            "source_token": "",
            "token": new_folder_token,
            "url": folder_url,
            "fallback": False,
            "result": _result_copy(folder_resp),
        },
        "copies": copies_evidence,
        "checks": {
            "sources_non_empty": True,
            "source_tokens_distinct": True,
            "new_tokens_non_empty": True,
            "new_tokens_differ_from_all_sources": True,
            "new_tokens_unique": True,
        },
    }
    draft: dict[str, Any] = {
        "schema": NEW_COPY_PLAN_SCHEMA,
        "folder": {
            "token": new_folder_token,
            "url": folder_url,
            "name": folder_name,
            "parent_token": parent_token,
            "fallback": False,
        },
    }
    if run_name:
        draft["run_id_name"] = run_name
    for spec in specs:
        if spec.group:
            draft.setdefault(spec.group, {})[spec.leaf] = copy.deepcopy(entries[spec.key])
        else:
            draft[spec.key] = copy.deepcopy(entries[spec.key])
    draft["source_tokens"] = copy.deepcopy(source_tokens)
    draft["sources"] = {
        spec.key: {"token": spec.source_token, "role": spec.role, "readonly": True}
        for spec in specs
    }
    draft["copy_tokens_differ_from_sources"] = True
    draft["copy_fidelity"] = {
        "new_token_differs_from_sources": True,
        "source_tokens": copy.deepcopy(source_tokens),
        "method": "injected create_folder/copy_file callbacks",
        "plan_schema": NEW_COPY_PLAN_SCHEMA,
    }
    draft["copy_evidence"] = copy_evidence
    draft["new_copy_proven"] = True

    if memo is not None:
        memo[memo_key] = copy.deepcopy(draft)
    return draft


__all__ = [
    "NEW_COPY_PLAN_SCHEMA",
    "NewCopyError",
    "plan_new_copy",
]
