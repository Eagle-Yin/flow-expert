"""Integrity checks for the original rendered diagram.

The required deliverable is the complete single PNG emitted by the approved
flowchart renderer.  Geometry rules answer whether the process drawing is
valid; this module additionally verifies that the delivered bitmap is a real,
complete, unmodified renderer artifact: readable PNG, registered native scale,
nonblank content, and no ink touching the canvas edge.

Document fit and projected type sizes are recorded as advisory engineering
metrics only.  They are never acceptance failures and never trigger a rewrite,
split, crop, redraw, label-policy change, or multi-view substitute.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Mapping

POLICY_PATH = Path(__file__).resolve().with_name("policies") / "diagram_presentation.json"
SCHEMA = "flow.expert.diagram-presentation/1.0"


class PresentationPolicyError(ValueError):
    """The policy is missing, malformed, or internally inconsistent."""


def load_policy(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else POLICY_PATH
    d = json.loads(p.read_text(encoding="utf-8"))
    if d.get("schema") != "flow.expert.diagram-original-integrity-policy/2.0" or d.get("enforcement") != "artifact_integrity_only":
        raise PresentationPolicyError("diagram presentation policy must use the original-artifact integrity v2 schema")
    fonts = d.get("logical_font_px")
    limits = d.get("min_effective_font_px")
    if not isinstance(fonts, dict) or not isinstance(limits, dict) or not fonts:
        raise PresentationPolicyError("logical_font_px and min_effective_font_px must be non-empty objects")
    if set(fonts) != set(limits):
        raise PresentationPolicyError("logical_font_px and min_effective_font_px must name the same text classes")
    for key in fonts:
        f, m = fonts[key], limits[key]
        if isinstance(f, bool) or isinstance(m, bool) or not isinstance(f, (int, float)) or not isinstance(m, (int, float)) or f <= 0 or m <= 0:
            raise PresentationPolicyError(f"font sizes must be positive numbers: {key}")
    for key in ("reference_viewport_px", "max_aspect_ratio"):
        v = d.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            raise PresentationPolicyError(f"{key} must be a positive number")
    expected_scale = d.get("expected_render_scale")
    if isinstance(expected_scale, bool) or not isinstance(expected_scale, (int, float)) or expected_scale <= 0:
        raise PresentationPolicyError("expected_render_scale must be a positive number")
    node_classes = d.get("text_classes_by_node_type")
    if not isinstance(node_classes, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v in fonts for k, v in node_classes.items()
    ):
        raise PresentationPolicyError("text_classes_by_node_type must map renderer node types to known text classes")
    return d


def present_classes_from_layout(layout: Mapping[str, Any] | None, *,
                               has_edge_annotations: bool = False,
                               policy_path: str | Path | None = None) -> set[str]:
    """Map renderer node types to checked text classes; unknown types block.

    The mapping is versioned policy data.  A renderer upgrade that introduces
    an unchecked node type must fail closed instead of silently omitting its
    text from the document-fit evaluation.
    """
    pol = load_policy(policy_path)
    if not isinstance(layout, Mapping) or not isinstance(layout.get("nodes"), Mapping):
        raise PresentationPolicyError("PRESENTATION_LAYOUT_NODES_MISSING")
    if not layout["nodes"]:
        # An empty map is not evidence of an empty diagram: the renderer may
        # have emitted a partial diagnostics file.  Letting it through makes
        # every font class inapplicable and turns the whole check green.
        raise PresentationPolicyError("PRESENTATION_LAYOUT_NODES_EMPTY")
    mapping = pol["text_classes_by_node_type"]
    classes: set[str] = set()
    unknown: set[str] = set()
    for node in layout["nodes"].values():
        if not isinstance(node, Mapping):
            raise PresentationPolicyError("PRESENTATION_LAYOUT_NODE_INVALID")
        node_type = str(node.get("type") or "")
        if node_type not in mapping:
            unknown.add(node_type or "<missing>")
            continue
        classes.add(mapping[node_type])
        if node.get("lane"):
            classes.add(mapping.get("role", "role"))
        if node.get("doc"):
            classes.add("document")
    if unknown:
        raise PresentationPolicyError("PRESENTATION_UNCLASSIFIED_NODE_TYPE:" + ",".join(sorted(unknown)))
    if has_edge_annotations:
        classes.add("annotation")
    return classes


def has_edge_annotations_from_labels(labels_path: str | Path) -> bool:
    """Read renderer edge annotations, failing closed when evidence is absent.

    A normal diagram with no edge labels emits an empty JSON list.  A missing
    labels.json is a partial/corrupt render, not the same fact as "no labels".
    """
    p = Path(labels_path)
    if not p.is_file():
        raise PresentationPolicyError("PRESENTATION_ANNOTATIONS_UNVERIFIED:labels.json_missing")
    raw_labels = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw_labels, list):
        raise PresentationPolicyError("PRESENTATION_ANNOTATIONS_UNVERIFIED:labels.json_must_be_a_list")
    return bool(raw_labels)


def evaluate_diagram_presentation(
    png_path: str | Path,
    *,
    layout: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    viewport_px: float | None = None,
    present_classes: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Verify the real original PNG and record advisory fit metrics.

    ``layout`` is the engine's ``routes_all.json``.  Font sizes are scaled
    from the actual rendered PNG; without a validated layout the verdict is
    explicitly unverified and fails closed.  ``present_classes`` limits the
    diagnostic text-class inventory; unknown classes fail closed and absent
    known classes are reported as not applicable.  Projected type size and
    aspect ratio are advisory only and do not affect ``ok``.
    """
    from PIL import Image

    pol = dict(policy) if policy is not None else load_policy()
    # Validate thresholds even when a caller supplies a custom policy.
    fonts = pol.get("logical_font_px")
    limits = pol.get("min_effective_font_px")
    if not isinstance(fonts, dict) or not isinstance(limits, dict) or not fonts or set(fonts) != set(limits):
        raise PresentationPolicyError("font classes and thresholds must match and be non-empty")
    raw_ref = pol["reference_viewport_px"]
    raw_view = raw_ref if viewport_px is None else viewport_px
    if (isinstance(raw_ref, bool) or not isinstance(raw_ref, (int, float))
            or isinstance(raw_view, bool) or not isinstance(raw_view, (int, float))):
        raise PresentationPolicyError("viewport widths must be finite positive numbers")
    ref = float(raw_ref)
    view = float(raw_view)
    if not math.isfinite(ref) or not math.isfinite(view) or ref <= 0 or view <= 0:
        raise PresentationPolicyError("viewport widths must be finite positive numbers")
    expected_scale = pol.get("expected_render_scale")
    if isinstance(expected_scale, bool) or not isinstance(expected_scale, (int, float)) or expected_scale <= 0:
        raise PresentationPolicyError("expected_render_scale must be a positive number")

    p = Path(png_path)
    errors: list[str] = []
    warnings: list[str] = []
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "policy_id": pol.get("policy_id"),
        "policy_sha256": hashlib.sha256(json.dumps(pol, ensure_ascii=False, sort_keys=True,
                                                   separators=(",", ":"), default=str).encode("utf-8")).hexdigest(),
        "ok": False,
        "errors": errors,
        "warnings": warnings,
        "statement": pol.get("statement"),
        "remediation": pol.get("remediation"),
        "metrics": {},
    }
    if not p.is_file():
        errors.append("PRESENTATION_PNG_MISSING")
        return result
    if present_classes is not None:
        present_list = list(present_classes)
        if not present_list:
            errors.append("PRESENTATION_TEXT_CLASSES_EMPTY")
        unknown_classes = sorted(str(c) for c in present_list if str(c) not in fonts)
        if unknown_classes:
            errors.append("PRESENTATION_UNCLASSIFIED_TEXT_CLASS:" + ",".join(unknown_classes))
    try:
        with Image.open(p) as im:
            if str(im.format).upper() != "PNG":
                errors.append("PRESENTATION_FORMAT_NOT_PNG")
                return result
            im.load()
            width, height = im.size
            mode = im.mode
            gray = im.convert("L")
    except Exception as exc:  # corrupt/truncated image is a blocking artifact failure
        errors.append(f"PRESENTATION_PNG_UNREADABLE:{type(exc).__name__}")
        return result
    if width <= 0 or height <= 0:
        errors.append("PRESENTATION_PNG_EMPTY_CANVAS")
        return result
    if mode not in ("RGB", "RGBA", "L", "LA", "P"):
        errors.append(f"PRESENTATION_PNG_MODE_UNSUPPORTED:{mode}")

    if layout is not None:
        canvas = layout.get("canvas") if isinstance(layout, Mapping) else None
        cw = canvas.get("w") if isinstance(canvas, Mapping) else None
        ch = canvas.get("h") if isinstance(canvas, Mapping) else None
        if isinstance(cw, (int, float)) and not isinstance(cw, bool) and cw > 0:
            scale_x = width / float(cw)
            scale_y = height / float(ch) if isinstance(ch, (int, float)) and not isinstance(ch, bool) and ch > 0 else scale_x
            if abs(scale_x - scale_y) > max(scale_x, scale_y) * 0.01:
                errors.append(f"PRESENTATION_CANVAS_ASPECT_MISMATCH:png={width}x{height},layout={cw}x{ch}")
            # A proportional upscale of a bitmap (or a shrunk/fabricated logical
            # canvas) can preserve the aspect ratio and inflate the fit-width
            # font estimate without changing the actual rendered glyphs.  Bind
            # the PNG pixel dimensions to the renderer's registered native
            # scale, rather than trusting whichever canvas a caller supplies.
            # The registered renderer emits integral pixel dimensions
            # (int(W*SCALE), int(H*SCALE)).  Do not admit a tolerance window
            # that would let a fabricated canvas differ by a pixel.
            _canvas_h_ok = isinstance(ch, (int, float)) and not isinstance(ch, bool) and ch > 0
            if (width != round(float(cw) * expected_scale)
                    or (_canvas_h_ok and height != round(float(ch) * expected_scale))):
                errors.append(
                    f"PRESENTATION_RENDER_SCALE_UNEXPECTED:png={width}x{height},layout={cw}x{ch},"
                    f"scale={scale_x:.4f}x{scale_y:.4f},expected={float(expected_scale):g}"
                )
            scale_source = "layout"
        else:
            errors.append("PRESENTATION_LAYOUT_CANVAS_MISSING")
            errors.append("PRESENTATION_SCALE_UNVERIFIED:renderer_layout_required")
            scale_x = scale_y = float(pol.get("fallback_render_scale", 2.0))
            scale_source = "unverified_fallback"
    else:
        errors.append("PRESENTATION_SCALE_UNVERIFIED:renderer_layout_required")
        scale_x = scale_y = float(pol.get("fallback_render_scale", 2.0))
        scale_source = "unverified_fallback"
    if scale_x <= 0 or scale_y <= 0:
        errors.append("PRESENTATION_INVALID_RENDER_SCALE")
        return result

    fit = view / float(width)
    font_metrics: dict[str, Any] = {}
    for key in fonts:
        logical = float(fonts[key])
        native = logical * scale_x
        effective = native * fit
        minimum = float(limits[key])
        need_width = minimum * width / native
        applicable = present_classes is None or key in present_classes
        font_metrics[key] = {
            "native_logical_px": logical,
            "native_png_px": round(native, 3),
            "effective_at_viewport_px": round(effective, 3),
            "minimum_effective_px": minimum,
            "required_viewport_px": round(need_width, 1),
            "applicable": applicable,
            "passes": (effective + 1e-9 >= minimum) if applicable else None,
            "enforcement": "advisory_only",
        }

    # Pixel-level diagnostics of the original artifact.  Non-white bounds show
    # whether content touches an edge (possible clipping); they are diagnostics,
    # not a semantic completeness proof.
    hist = gray.histogram()
    total = max(1, width * height)
    nonwhite = sum(hist[:245])
    dark = sum(hist[:200])
    mask = gray.point(lambda v: 0 if v >= 245 else 255)
    bbox = mask.getbbox()
    margin = pol.get("max_content_edge_margin_px", 0)
    clipped_edges: list[str] = []
    bbox_ratio = None
    if bbox is None:
        errors.append("PRESENTATION_CANVAS_BLANK")
    else:
        x0, y0, x1, y1 = bbox
        bbox_ratio = round(((x1 - x0) * (y1 - y0)) / total, 6)
        if x0 <= margin:
            clipped_edges.append("left")
        if y0 <= margin:
            clipped_edges.append("top")
        if x1 >= width - margin:
            clipped_edges.append("right")
        if y1 >= height - margin:
            clipped_edges.append("bottom")
        if clipped_edges:
            errors.append("PRESENTATION_CONTENT_MAY_BE_CLIPPED:" + ",".join(clipped_edges))
    aspect = round(width / float(height), 4)
    # Advisory only: a wide complete original is still the required artifact.
    max_aspect = float(pol.get("max_aspect_ratio", 6.0))
    if dark / total < 0.0005:
        warnings.append("PRESENTATION_LOW_INK_DENSITY:inspect for empty or nearly invisible content")

    result["ok"] = not errors
    result["metrics"] = {
        "png": {"path": str(p), "width_px": width, "height_px": height, "mode": mode, "bytes": p.stat().st_size},
        "layout_scale": {"x": round(scale_x, 6), "y": round(scale_y, 6), "source": scale_source},
        "expected_render_scale": float(expected_scale),
        "reference_viewport_px": ref,
        "evaluated_viewport_px": view,
        "fit_scale": round(fit, 8),
        "fonts": font_metrics,
        "content_bbox_px": list(bbox) if bbox else None,
        "content_bbox_area_ratio": bbox_ratio,
        "nonwhite_pixel_ratio": round(nonwhite / total, 6),
        "dark_pixel_ratio": round(dark / total, 6),
        "aspect_ratio": aspect,
        "aspect_ratio_reference_max": max_aspect,
        "aspect_ratio_advisory_exceeded": bool(aspect > max_aspect),
        "clipped_edges": clipped_edges,
    }
    return result


# ---------------------------------------------------------------------------
# Single render only: no typography-driven policy switch or re-generation.
# ---------------------------------------------------------------------------


def render_original_once(render_once: Callable[[dict[str, Any], Path], Mapping[str, Any]],
                         model: Mapping[str, Any], outdir: str | Path) -> Mapping[str, Any]:
    """Render the caller's model exactly once and preserve its true verdict.

    The earlier bounded repair changed ``activity_label_policy`` to
    ``name_only`` when fit-width typography failed.  That is no longer allowed:
    the approved deliverable is the complete original from the caller's model,
    not a presentation-driven variant.  Temporary infrastructure failures are
    handled by their own outer workflow, never by silently rewriting labels.
    """
    final = render_once(copy.deepcopy(dict(model)), Path(outdir))
    if not isinstance(final, Mapping):
        return {"auto_policy": {"strategy": "none", "attempts_used": 1,
                                "outcome": "invalid_renderer_result"}}
    annotated = dict(final)
    annotated["auto_policy"] = {"strategy": "none", "attempts_used": 1,
                                "outcome": "passed" if final.get("ready_for_embed") is True else "rejected"}
    return annotated
