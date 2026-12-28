# -*- coding: utf-8 -*-
"""Document asset service: chapter image discovery, real embedding and readback.

Used by formal authoring flows.  Writes are limited to the explicitly supplied
new-copy target document and only touch the diagram image slot (replace an
existing image block, or create one and remove stale placeholder blocks when
explicitly requested).  Every write is preceded/followed by a full block readback; comments are
whole-document comments (is_whole=true, no block anchor), so replacing/removing
image-slot blocks does not detach them; the count and ids are verified before
and after.
"""
from __future__ import annotations

import copy
import io
import json
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from flow_expert_core import diagram_service as ds
from flow_expert_core.feishu_online import (
    FeishuOnlineAdapter,
    block_text,
    blocks_by_id,
    config_from_env,
)

import os as _os
ENV_FILE = (Path(_os.environ["FLOW_EXPERT_ENV_FILE"]).expanduser()
            if _os.environ.get("FLOW_EXPERT_ENV_FILE") else None)


def _default_embed_dir() -> Path:
    base = _os.environ.get("FLOW_EXPERT_STATE_DIR", "").strip()
    root = Path(base).expanduser() if base else Path.home() / ".flow-expert" / "state"
    return root / "diagram_embed"


EMBED_DIR = _default_embed_dir()


def _safe_path_segment(value: Any, fallback: str = "unnamed") -> str:
    text = str(value or "").strip()
    if not text or text in (".", "..") or "/" in text or "\\" in text or Path(text).name != text:
        return fallback
    return text
HEADING_TYPES = (3, 4, 5, 6, 7, 8, 9, 10, 11)


def flow_display_title(flow: str) -> str:
    """Resolve display title from explicit deployment mapping/config; no flow-name table."""
    flow = str(flow)
    raw_map = _os.environ.get("FLOW_EXPERT_FLOW_TITLES", "").strip()
    if raw_map:
        try:
            mapped = json.loads(raw_map)
            if isinstance(mapped, dict) and str(mapped.get(flow) or "").strip():
                return str(mapped[flow]).strip()
        except Exception:
            pass
    bound_root_raw = _os.environ.get("FLOW_EXPERT_FOLDER_BOUND_ROOT", "").strip()
    if bound_root_raw:
        bound_root = Path(bound_root_raw)
        cfg_path = bound_root / flow / "config.json"
        try:
            cfg = ds.read_json(cfg_path)
            title = str(cfg.get("flow_title") or "").strip()
            if title:
                return title
        except Exception:  # noqa: BLE001
            pass
    return str(flow)


def get_adapter(env_file: str | Path | None = None) -> FeishuOnlineAdapter:
    resolved = env_file if env_file is not None else ENV_FILE
    cfg = config_from_env(env_file=str(resolved) if resolved else None)
    return FeishuOnlineAdapter(cfg)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def doc_display_url(doc_token: str) -> str:
    """Masked docs URL only when a deployment web base is explicitly configured."""
    base = _os.environ.get("FLOW_EXPERT_FEISHU_WEB_BASE", "").strip().rstrip("/")
    if not base or not doc_token:
        return ""
    masked = doc_token[:4] + "…" + doc_token[-4:] if len(doc_token) > 8 else doc_token
    return f"{base}/docx/{masked}"


def list_comments(adapter: FeishuOnlineAdapter, doc_token: str) -> dict[str, Any]:
    payload = adapter.client.call(
        "GET", f"/drive/v1/files/{doc_token}/comments",
        params={"page_size": 100, "file_type": "docx"}, what="list comments",
    )
    items = (payload.get("data") or {}).get("items") or []
    out = []
    for it in items:
        replies = (it.get("reply_list") or {}).get("replies") or []
        texts = []
        for r in replies:
            elems = ((r.get("content") or {}).get("elements")) or []
            texts.append("".join(str((e.get("text_run") or {}).get("text") or "") for e in elems))
        out.append({"comment_id": it.get("comment_id"), "is_solved": bool(it.get("is_solved")),
                    "is_whole": bool(it.get("is_whole")), "texts": texts})
    return {"count": len(out), "items": out, "has_more": bool((payload.get("data") or {}).get("has_more"))}


def root_children(blocks: list[Mapping[str, Any]], doc_token: str) -> list[dict[str, Any]]:
    B = blocks_by_id(blocks)
    root = B.get(doc_token) or {}
    out: list[dict[str, Any]] = []
    for idx, cid in enumerate(root.get("children") or []):
        b = B.get(str(cid)) or {}
        bt = b.get("block_type")
        img = b.get("image") if isinstance(b.get("image"), dict) else None
        out.append({
            "index": idx, "block_id": str(cid), "block_type": bt,
            "text": block_text(b), "image": img,
            "image_token": (img or {}).get("token"), "width": (img or {}).get("width"), "height": (img or {}).get("height"),
        })
    return out


def chapter_slot(children: list[Mapping[str, Any]], chapter_prefix: str = "3.2") -> dict[str, Any]:
    """Locate the image slot blocks directly under the given chapter heading."""
    start = None
    for ch in children:
        if ch["block_type"] in HEADING_TYPES and str(ch["text"]).strip().startswith(chapter_prefix):
            start = ch["index"]
            break
    if start is None:
        return {"found": False, "chapter_prefix": chapter_prefix, "heading": None, "images": [], "old_boards": [], "placeholders": [], "slot_blocks": []}
    slot: list[Mapping[str, Any]] = []
    for ch in children:
        if ch["index"] <= start:
            continue
        if ch["block_type"] in HEADING_TYPES:
            break
        slot.append(ch)
    images = [c for c in slot if c["block_type"] == 27]
    boards = [c for c in slot if c["block_type"] == 43]
    placeholders = [c for c in slot if c["block_type"] == 2 and any(k in str(c["text"]) for k in ("占位", "旧流程画板", "尚未替换"))]
    return {
        "found": True, "chapter_prefix": chapter_prefix,
        "heading": {"index": children[start]["index"], "block_id": children[start]["block_id"], "text": children[start]["text"]},
        "images": images, "old_boards": boards, "placeholders": placeholders, "slot_blocks": slot,
    }


def doc_state(adapter: FeishuOnlineAdapter, doc_token: str, chapter_prefix: str = "3.2") -> dict[str, Any]:
    meta = adapter.get_doc_meta(doc_token)
    blocks = adapter.list_doc_blocks(doc_token)
    children = root_children(blocks, doc_token)
    chapter = chapter_slot(children, chapter_prefix)
    comments = list_comments(adapter, doc_token)
    return {
        "captured_at": _now(),
        "doc_token_prefix": doc_token[:6],
        "title": meta.get("title"),
        "revision_id": meta.get("revision_id"),
        "blocks_total": len(blocks),
        "root_children": len(children),
        "chapter": {
            "found": chapter["found"], "heading": chapter.get("heading"),
            "images": [{"block_id": i["block_id"], "image_token": i["image_token"], "width": i["width"], "height": i["height"], "index": i["index"]} for i in chapter["images"]],
            "old_boards": [{"block_id": b["block_id"], "index": b["index"]} for b in chapter["old_boards"]],
            "placeholders": [{"block_id": p["block_id"], "index": p["index"], "text": p["text"][:120]} for p in chapter["placeholders"]],
            "slot_block_ids": [c["block_id"] for c in chapter["slot_blocks"]],
            "slot_block_types": [c["block_type"] for c in chapter["slot_blocks"]],
        },
        "comments": {"count": comments["count"], "ids": [c["comment_id"] for c in comments["items"]],
                     "solved": sum(1 for c in comments["items"] if c["is_solved"]),
                     "whole": sum(1 for c in comments["items"] if c["is_whole"])},
    }


def _fresh_chapter(adapter: FeishuOnlineAdapter, doc_token: str, chapter_prefix: str = "3.2") -> dict[str, Any]:
    blocks = adapter.list_doc_blocks(doc_token)
    children = root_children(blocks, doc_token)
    return {"blocks": blocks, "children": children, "chapter": chapter_slot(children, chapter_prefix)}


def _write_embed_image(adapter: FeishuOnlineAdapter, doc_token: str, chapter: Mapping[str, Any],
                       blob: bytes, png_name: str, info: Mapping[str, Any], actions: list[dict[str, Any]]) -> None:
    """Write the 3.2 image, rebuilding the image block when its aspect/size changes.

    Feishu's replace-image API swaps the media token only; a block keeps its original
    width/height, which distorts/letterboxes a newer diagram with different dimensions.
    Rebuild only the root image block in place when the PNG dimensions differ.
    """
    if chapter["images"]:
        target = chapter["images"][0]
        dims_match = (target.get("width") == info.get("width")
                      and target.get("height") == info.get("height"))
        if dims_match:
            res = adapter.replace_doc_image(doc_token, target["block_id"], png_name, blob)
            actions.append({"op": "replace_doc_image", "block_id": res["block_id"],
                            "new_media_token": res["file_token"], "old_media_token": target["image_token"]})
            return
        idx = int(target["index"])
        adapter.delete_root_children(doc_token, idx, idx + 1)
        actions.append({"op": "delete_image_block_for_rebuild", "index": idx,
                        "old_block_id": target["block_id"], "old_dimensions": [target.get("width"), target.get("height")],
                        "new_dimensions": [info.get("width"), info.get("height")]})
        created = adapter.create_root_image_block(doc_token, idx)
        block_id = created["block_id"]
        actions.append({"op": "create_root_image_block", "index": idx, "block_id": block_id})
        res = adapter.replace_doc_image(doc_token, block_id, png_name, blob)
        actions.append({"op": "replace_doc_image", "block_id": block_id, "new_media_token": res["file_token"]})
        return
    heading = chapter["heading"]
    created = adapter.create_root_image_block(doc_token, int(heading["index"]) + 1)
    block_id = created["block_id"]
    actions.append({"op": "create_root_image_block", "index": int(heading["index"]) + 1, "block_id": block_id})
    res = adapter.replace_doc_image(doc_token, block_id, png_name, blob)
    actions.append({"op": "replace_doc_image", "block_id": block_id, "new_media_token": res["file_token"]})


def embed_image(flow: str, png_path: str | Path, *, dry_run: bool = False,
                env_file: str | Path | None = None, evidence_dir: str | Path | None = None,
                doc_token: str | None = None) -> dict[str, Any]:
    """Embed the design PNG into the flow's canonical 3.2 chapter; full readback."""
    if flow not in ds.FLOW_DOC_TOKENS:
        raise ValueError("unknown flow %r" % (flow,))
    png = Path(png_path)
    blob = png.read_bytes()
    info = ds.png_info(png)
    doc_token = doc_token or ds.FLOW_DOC_TOKENS[flow]
    ev_dir = Path(evidence_dir) if evidence_dir else _default_embed_dir() / _safe_path_segment(flow)
    ev_dir.mkdir(parents=True, exist_ok=True)
    adapter = get_adapter(env_file)
    before = doc_state(adapter, doc_token)
    initial_path = ev_dir / "before_initial.json"
    if not initial_path.is_file():
        ds.write_json(initial_path, before)
    ds.write_json(ev_dir / "before_latest.json", before)

    chapter = before["chapter"]
    if not chapter["found"]:
        raise RuntimeError("3.2 chapter heading not found in doc %s" % before["doc_token_prefix"])
    actions: list[dict[str, Any]] = []
    if not dry_run:
        _write_embed_image(adapter, doc_token, chapter, blob, "3.2-%s.png" % flow_display_title(flow), info, actions)
        # Clean stale board / placeholder blocks left in the 3.2 slot (contiguous range only).
        fresh = _fresh_chapter(adapter, doc_token)
        stale = [c for c in fresh["chapter"]["old_boards"] + fresh["chapter"]["placeholders"] if c["block_type"] in (43, 2)]
        if stale:
            idxs = sorted(int(c["index"]) for c in stale)
            lo, hi = idxs[0], idxs[-1]
            if idxs != list(range(lo, hi + 1)):
                actions.append({"op": "cleanup_skipped_non_contiguous", "indices": idxs})
            else:
                adapter.delete_root_children(doc_token, lo, hi + 1)
                actions.append({"op": "delete_root_children", "start_index": lo, "end_index": hi + 1,
                                "block_ids": [c["block_id"] for c in stale], "kinds": [c["block_type"] for c in stale]})
    after = doc_state(adapter, doc_token)
    images_after = after["chapter"]["images"]
    target_block = None
    if chapter["images"]:
        target_block = next((i for i in images_after if i["block_id"] == chapter["images"][0]["block_id"]), None)
    if target_block is None and images_after:
        target_block = images_after[0]
    downloaded_sha = None
    downloaded_bytes = None
    downloaded_width = None
    downloaded_height = None
    download_error = None
    if target_block and target_block.get("image_token") and not dry_run:
        try:
            raw = adapter.download_media(str(target_block["image_token"]))
            downloaded_bytes = len(raw)
            downloaded_sha = ds.sha256_bytes(raw)
            try:
                import io as _io
                from PIL import Image as _Image
                with _Image.open(_io.BytesIO(raw)) as _im:
                    downloaded_width, downloaded_height = int(_im.width), int(_im.height)
            except Exception:  # noqa: BLE001
                pass
            (ev_dir / "downloaded_after.png").write_bytes(raw)
        except Exception as exc:  # noqa: BLE001
            download_error = "%s: %s" % (type(exc).__name__, exc)
    before_tokens = [i["image_token"] for i in chapter["images"]]
    after_tokens = [i["image_token"] for i in images_after]
    result = {
        "schema": "flow-expert.diagram.embed/v1",
        "generated_at": _now(),
        "flow": flow,
        "doc_token_prefix": doc_token[:6],
        "doc_url": doc_display_url(doc_token),
        "dry_run": dry_run,
        "png": {"file": png.name, "sha256": info["sha256"], "bytes": info["bytes"], "width": info.get("width"), "height": info.get("height")},
        "actions": actions,
        "before": {"revision_id": before["revision_id"], "image_tokens": before_tokens, "chapter": {k: chapter[k] for k in ("heading", "images", "old_boards", "placeholders")},
                   "comments_count": before["comments"]["count"], "comments_ids": before["comments"]["ids"]},
        "after": {"revision_id": after["revision_id"], "image_tokens": after_tokens, "images": images_after,
                  "chapter": {k: after["chapter"][k] for k in ("heading", "images", "old_boards", "placeholders")},
                  "comments_count": after["comments"]["count"], "comments_ids": after["comments"]["ids"],
                  "slot_block_types": after["chapter"]["slot_block_types"]},
        "target_block": target_block,
        "download": {"sha256": downloaded_sha, "bytes": downloaded_bytes, "error": download_error},
        "verdict": {
            "image_present_in_3_2": bool(target_block),
            "sha256_equal": bool(downloaded_sha and downloaded_sha == info["sha256"]),
            "media_token_changed": bool(after_tokens and all(t not in before_tokens for t in after_tokens)),
            "no_old_board": not after["chapter"]["old_boards"],
            "no_placeholder": not after["chapter"]["placeholders"],
            "comments_preserved": after["comments"]["count"] == before["comments"]["count"] and after["comments"]["ids"] == before["comments"]["ids"],
        # The doc blocks API reports placeholder dimensions (e.g. 100x100) for
        # uploaded media. Verify dimensions against the actually downloaded bytes.
        "size_matches_png": bool(downloaded_width == info.get("width") and downloaded_height == info.get("height")),
        },
    }
    result["verdict"]["ok"] = all(result["verdict"].values())
    if not dry_run:
        ds.write_json(ev_dir / "result.json", result)
        if not (ev_dir / png.name).exists() or ds.sha256_file(ev_dir / png.name) != info["sha256"]:
            shutil.copyfile(png, ev_dir / png.name)
    return result


def embed_image_file(adapter: FeishuOnlineAdapter, doc_token: str, png_path: str | Path, *,
                     flow_title: str = "", evidence_dir: str | Path | None = None,
                     expected_sha256: str | Path | None = None) -> dict[str, Any]:
    """Generic product entry for embedding a generated diagram PNG into a document's 3.2 slot.

    Unlike the legacy ``embed_image(flow, ...)`` PoC helper, this takes an explicit
    adapter/doc token and never requires a flow key or hardcoded token mapping.
    """
    png = Path(png_path)
    # Bind hash, dimensions and uploaded bytes to ONE immutable read.  Reading
    # the path a second time for png_info() leaves a TOCTOU window in which a
    # swapped file could pass the expected-hash check while other bytes are
    # uploaded/recorded as evidence.
    blob = png.read_bytes()
    info: dict[str, Any] = {
        "file": png.name, "bytes": len(blob), "sha256": ds.sha256_bytes(blob),
    }
    try:
        import warnings
        from PIL import Image
        old_max_pixels = getattr(Image, "MAX_IMAGE_PIXELS", None)
        try:
            Image.MAX_IMAGE_PIXELS = None
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with Image.open(io.BytesIO(blob)) as im:
                    info["width"], info["height"] = int(im.size[0]), int(im.size[1])
                    info["format"] = im.format
                    info["mode"] = im.mode
        finally:
            Image.MAX_IMAGE_PIXELS = old_max_pixels
    except Exception as exc:  # noqa: BLE001
        info["image_error"] = f"{type(exc).__name__}: {exc}"
    # The embedding step must present the exact artifact that passed the
    # renderer/presentation gate.  Check before any document mutation; a file
    # swapped between review and embed is a hard refusal, not a readback warning.
    if expected_sha256 is not None and str(info["sha256"]).lower() != str(expected_sha256).strip().lower():
        raise ValueError(
            "DIAGRAM_PNG_SHA256_MISMATCH:expected=%s,actual=%s" % (expected_sha256, info["sha256"])
        )
    ev_dir = Path(evidence_dir) if evidence_dir else (_default_embed_dir() / "generic")
    ev_dir.mkdir(parents=True, exist_ok=True)
    if flow_title:
        ev_dir = ev_dir / _safe_path_segment(flow_title)
    ev_dir.mkdir(parents=True, exist_ok=True)
    before = doc_state(adapter, doc_token)
    ds.write_json(ev_dir / "before_latest.json", before)
    chapter = before["chapter"]
    if not chapter["found"]:
        raise RuntimeError("3.2 chapter heading not found in doc %s" % before["doc_token_prefix"])
    actions: list[dict[str, Any]] = []
    _write_embed_image(adapter, doc_token, chapter, blob, png.name, info, actions)
    fresh = _fresh_chapter(adapter, doc_token)
    stale = [c for c in fresh["chapter"]["old_boards"] + fresh["chapter"]["placeholders"] if c["block_type"] in (43, 2)]
    if stale:
        idxs = sorted(int(c["index"]) for c in stale)
        lo, hi = idxs[0], idxs[-1]
        if idxs == list(range(lo, hi + 1)):
            adapter.delete_root_children(doc_token, lo, hi + 1)
            actions.append({"op": "delete_root_children", "start_index": lo, "end_index": hi + 1})
    after = doc_state(adapter, doc_token)
    images_after = after["chapter"]["images"]
    target_block = next((i for i in images_after if chapter["images"] and i["block_id"] == chapter["images"][0]["block_id"]), None)
    if target_block is None and images_after:
        target_block = images_after[0]
    downloaded_sha = downloaded_bytes = download_error = None
    downloaded_width = downloaded_height = None
    if target_block and target_block.get("image_token"):
        try:
            raw = adapter.download_media(str(target_block["image_token"]))
            downloaded_bytes = len(raw)
            downloaded_sha = ds.sha256_bytes(raw)
            # The doc blocks API reports placeholder dimensions (e.g. 100x100)
            # for uploaded media; judge the real readback bytes instead.
            try:
                from PIL import Image

                Image.MAX_IMAGE_PIXELS = None
                with Image.open(io.BytesIO(raw)) as im:
                    downloaded_width, downloaded_height = int(im.size[0]), int(im.size[1])
            except Exception as exc:  # noqa: BLE001
                download_error = "%s: %s" % (type(exc).__name__, exc)
            (ev_dir / "downloaded_after.png").write_bytes(raw)
        except Exception as exc:  # noqa: BLE001
            download_error = "%s: %s" % (type(exc).__name__, exc)
    before_tokens = [i["image_token"] for i in chapter["images"]]
    after_tokens = [i["image_token"] for i in images_after]
    result = {
        "schema": "flow-expert.diagram.embed-file/v1", "generated_at": _now(), "flow_title": flow_title,
        "doc_token_prefix": doc_token[:6], "png": {"file": png.name, "sha256": info["sha256"], "bytes": info["bytes"], "width": info.get("width"), "height": info.get("height")},
        "actions": actions,
        "before": {"revision_id": before["revision_id"], "image_tokens": before_tokens},
        "after": {"revision_id": after["revision_id"], "image_tokens": after_tokens, "images": images_after,
                  "comments_count": after["comments"]["count"], "comments_ids": after["comments"]["ids"]},
        "target_block": target_block, "download": {"sha256": downloaded_sha, "bytes": downloaded_bytes,
                                                   "width": downloaded_width, "height": downloaded_height,
                                                   "error": download_error},
        "verdict": {
            "image_present_in_3_2": bool(target_block),
            "sha256_equal": bool(downloaded_sha and downloaded_sha == info["sha256"]),
            "media_token_changed": bool(after_tokens and all(t not in before_tokens for t in after_tokens)),
            "no_old_board": not after["chapter"]["old_boards"],
            "no_placeholder": not after["chapter"]["placeholders"],
            "comments_preserved": after["comments"]["count"] == before["comments"]["count"] and after["comments"]["ids"] == before["comments"]["ids"],
            "size_matches_png": bool(downloaded_width == info.get("width") and downloaded_height == info.get("height")),
        },
    }
    result["verdict"]["ok"] = all(result["verdict"].values())
    result["ok"] = result["verdict"]["ok"]
    ds.write_json(ev_dir / "result.json", result)
    (ev_dir / png.name).write_bytes(blob)
    return result


def readback_download(flow: str, *, env_file: str | Path | None = None, doc_token: str | None = None) -> dict[str, Any]:
    """Live readback of the 3.2 chapter image and its downloaded bytes/hash."""
    doc_token = doc_token or ds.FLOW_DOC_TOKENS[flow]
    adapter = get_adapter(env_file)
    meta = adapter.get_doc_meta(doc_token)
    fresh = _fresh_chapter(adapter, doc_token)
    chapter = fresh["chapter"]
    image = chapter["images"][0] if chapter["images"] else None
    downloaded = None
    dl_error = None
    if image and image.get("image_token"):
        try:
            raw = adapter.download_media(str(image["image_token"]))
            downloaded = {"sha256": ds.sha256_bytes(raw), "bytes": len(raw)}
            try:
                from PIL import Image

                Image.MAX_IMAGE_PIXELS = None
                with Image.open(io.BytesIO(raw)) as im:
                    downloaded["width"], downloaded["height"] = int(im.size[0]), int(im.size[1])
                    downloaded["format"] = im.format
            except Exception as exc:  # noqa: BLE001
                downloaded["image_error"] = "%s: %s" % (type(exc).__name__, exc)
        except Exception as exc:  # noqa: BLE001
            dl_error = "%s: %s" % (type(exc).__name__, exc)
    comments = list_comments(adapter, doc_token)
    slot_texts = [str(c["text"]) for c in chapter.get("slot_blocks") or [] if c["block_type"] == 2]
    return {
        "captured_at": _now(), "flow": flow, "doc_token_prefix": doc_token[:6],
        "title": meta.get("title"), "revision_id": meta.get("revision_id"),
        "chapter_heading": chapter.get("heading"), "image": image,
        "images": chapter["images"], "old_boards": chapter["old_boards"], "placeholders": chapter["placeholders"],
        "slot_block_types": [c["block_type"] for c in chapter.get("slot_blocks") or []],
        "slot_texts": slot_texts, "downloaded": downloaded, "download_error": dl_error,
        "comments": {"count": comments["count"], "ids": [c["comment_id"] for c in comments["items"]],
                     "solved": sum(1 for c in comments["items"] if c["is_solved"]),
                     "whole": sum(1 for c in comments["items"] if c["is_whole"]),
                     "texts": [" ".join(c["texts"])[:160] for c in comments["items"]]},
    }


def evaluate_embedding(expected: Mapping[str, Any], live: Mapping[str, Any], *, min_width: int = 3000, min_height: int = 1000) -> dict[str, Any]:
    """Pure verifier for D10-05 assertions (A1 block+token change, A2 sha+size, A3 no residue)."""
    issues: list[str] = []
    img = live.get("image") or {}
    dl = live.get("downloaded") or {}
    exp_images = (expected.get("before") or {}).get("image_tokens") or []
    if not img or not img.get("block_id"):
        issues.append("no image block under 3.2 chapter")
    if not img.get("image_token"):
        issues.append("image block has no media token")
    if img.get("image_token") and img.get("image_token") in exp_images:
        issues.append("media token not changed vs before: %s" % img.get("image_token"))
    if not dl.get("sha256"):
        issues.append("media download missing/failed: %s" % (live.get("download_error"),))
    elif dl["sha256"] != expected.get("png", {}).get("sha256"):
        issues.append("downloaded sha256 %s != generated png sha256 %s" % (dl["sha256"], expected.get("png", {}).get("sha256")))
    if not dl.get("width") or not dl.get("height"):
        issues.append("downloaded image dimensions unreadable")
    elif dl["width"] < min_width or dl["height"] < min_height:
        issues.append("downloaded image too small (thumbnail?): %sx%s" % (dl["width"], dl["height"]))
    if img.get("width") != dl.get("width") or img.get("height") != dl.get("height"):
        issues.append("block dimensions %sx%s != downloaded %sx%s" % (img.get("width"), img.get("height"), dl.get("width"), dl.get("height")))
    if live.get("old_boards"):
        issues.append("old board block still in 3.2 chapter: %s" % [b.get("block_id") for b in live["old_boards"]])
    if live.get("placeholders"):
        issues.append("placeholder paragraph still in 3.2 chapter")
    heading = live.get("chapter_heading") or {}
    if not str(heading.get("text") or "").startswith("3.2"):
        issues.append("chapter heading mismatch: %r" % (heading.get("text"),))
    for t in live.get("slot_texts") or []:
        if any(k in t for k in ("占位", "旧流程画板", "http://", "https://", "C:\\", "base64", "file://")):
            issues.append("forbidden placeholder/link text in 3.2 slot: %r" % t[:60])
    exp_comments = expected.get("before") or {}
    if ("comments_count" in exp_comments
            and (live.get("comments") or {}).get("count") != exp_comments.get("comments_count")):
        issues.append("comments count changed: %s -> %s" % (exp_comments.get("comments_count"), (live.get("comments") or {}).get("count")))
    return {"ok": not issues, "issues": issues,
            "sha_match": bool(dl.get("sha256") and dl["sha256"] == (expected.get("png") or {}).get("sha256")),
            "downloaded_sha256": dl.get("sha256"), "expected_sha256": (expected.get("png") or {}).get("sha256"),
            "media_token": img.get("image_token"), "block_id": img.get("block_id"),
            "block_dimensions": [img.get("width"), img.get("height")], "downloaded_dimensions": [dl.get("width"), dl.get("height")],
            "old_boards": len(live.get("old_boards") or []), "placeholders": len(live.get("placeholders") or [])}


def make_thumbnail_bytes(png_path: str | Path, width: int = 1200) -> bytes:
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = None
    with Image.open(png_path) as im:
        h = max(1, int(im.size[1] * width / im.size[0]))
        buf = io.BytesIO()
        im.convert("RGB").resize((width, h)).save(buf, format="PNG")
    return buf.getvalue()


def negative_control(expected_png: str | Path, live: Mapping[str, Any], evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Negative: pretend the embedded media is a thumbnail/stale PNG -> verifier must FAIL with sha issue."""
    thumb = make_thumbnail_bytes(expected_png)
    fake = copy.deepcopy(dict(live))
    fake["downloaded"] = dict(fake.get("downloaded") or {})
    fake["downloaded"]["sha256"] = ds.sha256_bytes(thumb)
    fake["downloaded"]["width"] = 1200
    res = evaluate_embedding(evidence, fake)
    return {"executed": True, "red": not res["ok"], "issues": res["issues"][:3],
            "detail": "negative: substitute thumbnail bytes (sha=%s, 1200px) for embedded media -> verifier must fail" % ds.sha256_bytes(thumb)[:12]}


__all__ = [
    "ENV_FILE", "EMBED_DIR", "get_adapter", "list_comments", "root_children", "chapter_slot", "doc_state",
    "embed_image", "readback_download", "evaluate_embedding", "make_thumbnail_bytes", "negative_control",
]
