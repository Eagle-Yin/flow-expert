"""Explicit opt-in wiring of real source callbacks for CLI/MCP preview."""
from __future__ import annotations
import os
from typing import Any, Mapping

from .source_intake import LocalTextSourceReader, FeishuSourceAdapter, feishu_doc_reader_from_adapter


def _resolve_env_file(env_file: Any = None) -> Any:
    """Resolve the same default credential file used by EntryService."""
    if env_file is not None:
        return env_file
    override = os.environ.get("FLOW_EXPERT_ENV_FILE") or os.environ.get("FLOW_EXPERT_HOME")
    if override:
        p = os.path.expanduser(override)
        if os.environ.get("FLOW_EXPERT_HOME") and not os.environ.get("FLOW_EXPERT_ENV_FILE"):
            p = os.path.join(p, ".env")
        if os.path.isfile(p):
            return p
    default = os.path.join(os.path.expanduser("~"), ".flow-expert", ".env")
    return default if os.path.isfile(default) else None


def _read_feishu_sheet(adapter: Any, token: str) -> Mapping[str, Any]:
    """Read real spreadsheet tabs through a ReadOnlyAdapter into text blocks."""
    info = adapter.get_spreadsheet_info(token) or {}
    sheets = adapter.get_sheets(token) or []
    blocks: list[dict[str, Any]] = []
    for sh in sheets:
        if not isinstance(sh, Mapping):
            continue
        sid = str(sh.get("sheet_id") or "")
        title = str(sh.get("title") or sid or "sheet")
        if not sid:
            continue
        rows = adapter.get_values(token, sid, "A1:AZ500") or []
        for r_idx, row in enumerate(rows, start=1):
            if not isinstance(row, (list, tuple)):
                continue
            cells = [str(v) for v in row if v is not None and str(v).strip()]
            if not cells:
                continue
            content = f"[{title}] R{r_idx}: " + " | ".join(cells)
            blocks.append({
                "block_id": f"sheet:{sid}:row:{r_idx}",
                "block_type": 2,
                "text": {"elements": [{"text_run": {"content": content}}]},
            })
    return {
        "title": str(info.get("title") or ""),
        "meta": {"revision_id": info.get("revision_id")},
        "blocks": blocks,
    }


def build_source_callbacks(env_file: Any = None) -> tuple[Any, Any]:
    """Return ``(reader, None)`` — read-only source reading only.

    The core is a pure-tool package: it never builds a model client, never
    reads model environment/config and never invokes a model.  Local text is
    always read-only; Feishu online reads are attempted lazily only for Feishu
    source kinds using existing explicit credentials.  The second element is
    always ``None``: any business-content/FlowModel input must be supplied
    directly by the caller (host model outside the plugin), never via an
    implicit model-generation fallback here.
    """
    if str(os.environ.get("FLOW_EXPERT_SOURCE_RUNTIME") or "") != "1":
        return None, None
    local = LocalTextSourceReader()
    feishu_adapter_cache: list[Any] = []

    def reader(request: Any) -> Mapping[str, Any]:
        if str(getattr(request, "kind", "")).lower() == "local_text":
            return local(request)
        if not feishu_adapter_cache:
            from .feishu_online import config_from_env, FeishuOnlineAdapter, ReadOnlyAdapter
            fcfg = config_from_env(env=os.environ, env_file=_resolve_env_file(env_file))
            feishu_adapter_cache.append(ReadOnlyAdapter(FeishuOnlineAdapter(fcfg)))
        adapter = feishu_adapter_cache[0]
        return FeishuSourceAdapter(feishu_doc_reader_from_adapter(adapter),
                                   read_sheet=lambda token: _read_feishu_sheet(adapter, token))(request)

    # Pure tool: no model builder, no model env/config, no implicit model call.
    # Callers must supply completed content/FlowModel directly.
    return (reader, None)


def build_source_write_callbacks(env_file: Any = None) -> tuple[Any, Any]:
    """Build real Feishu new-copy callbacks only when source runtime is opted in.

    Returns (None, None) when disabled; configuration errors propagate rather
    than silently downgrading a write request to a fake preview.
    """
    if str(os.environ.get("FLOW_EXPERT_SOURCE_RUNTIME") or "") != "1":
        return None, None
    from .feishu_online import config_from_env, FeishuOnlineAdapter
    from .source_new_copy_runtime import new_copy_callbacks
    cfg = config_from_env(env=os.environ, env_file=_resolve_env_file(env_file))
    callbacks = new_copy_callbacks(FeishuOnlineAdapter(cfg))
    return callbacks["create_folder"], callbacks["copy_file"]
