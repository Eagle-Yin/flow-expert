"""Cross-platform CJK font discovery for diagram rendering.

Order: explicit env -> OS-native common CJK fonts -> user font dirs.
Never silently falls back to Pillow's Latin default, which drops CJK glyphs.
"""
from __future__ import annotations
import os
from pathlib import Path
from PIL import ImageFont


class FontUnavailableError(RuntimeError):
    pass


def _candidates(bold: bool) -> list[Path]:
    out: list[Path] = []
    envp = os.environ.get("PELINT_FONT_BOLD" if bold else "PELINT_FONT")
    if envp:
        out.append(Path(envp).expanduser())
    if os.name == "nt":
        windir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        out += [windir / ("msyhbd.ttc" if bold else "msyh.ttc"), windir / "msyh.ttc",
                windir / "simhei.ttf", windir / "simsun.ttc"]
    elif os.uname().sysname == "Darwin":
        out += [Path("/System/Library/Fonts/PingFang.ttc"),
                Path("/System/Library/Fonts/STHeiti Medium.ttc"),
                Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
                Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
                Path.home() / "Library/Fonts/NotoSansCJKsc-Regular.otf"]
    else:
        out += [Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
                Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
                Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
    return out


_cache: dict[bool, str] = {}


def font_path(bold: bool = False) -> str:
    key = bool(bold)
    if key in _cache:
        return _cache[key]
    env_key = "PELINT_FONT_BOLD" if key else "PELINT_FONT"
    explicit = os.environ.get(env_key)
    candidates = [Path(explicit).expanduser()] if explicit else _candidates(key)
    for p in candidates:
        if not p.is_file():
            continue
        try:
            probe = ImageFont.truetype(str(p), 20)
            # Require the expected CJK glyph to have a real, non-empty mask.
            if probe.getmask("流").getbbox() is None:
                continue
        except Exception:
            continue
        _cache[key] = str(p)
        return _cache[key]
    if explicit:
        raise FontUnavailableError(f"{env_key} does not point to a readable CJK font: {explicit}")
    raise FontUnavailableError("No readable CJK font found; set PELINT_FONT/PELINT_FONT_BOLD to a .ttf/.ttc/.otf font")


def load_font(size: int, bold: bool = False):
    return ImageFont.truetype(font_path(bold), size)
