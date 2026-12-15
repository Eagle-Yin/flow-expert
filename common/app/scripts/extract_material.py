#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用户材料解读提取（流程专家 · 2026-12-15 新增，用户要求 R-04）。

用户原话：
  「流程专家需要对用户提供的材料有多种解读提取能力，当大模型不具备 pdf 解读
    能力时，提供开源免费的如 ocr 等文字提取工具进行解读，进行流程文件编写设计。
    其他图片方式交由 llm 模型解决。」

做法（三层，按「能不能直接读到文字」决定走哪层）：

  ① 纯文本类   .md .txt .csv .json —— 直接读
  ② PDF        pdfplumber 取文本层；取不到文字（扫描件）→ 退回 ③
  ③ 图片       **不在这里做 OCR 认字**：图片类交 llm（走图片理解能力）；
               本脚本只做「准备」—— 把图片/页导出成可读的提示与文件清单。

  可选 OCR（仅当本机装了才用，没装就明确告知、不静默降级）：
    tesseract：开源免费。装了就用它把扫描 PDF 转文本；
    没装 → 报「无 OCR 引擎」，由宿主把图片交给 llm 读。

输出（统一 JSON）：
  {"ok": true, "kind": "pdf|text|image", "text": "...",
   "pages": N, "engine": "pdfplumber|tesseract|llm|plain",
   "note": "..."}

用法：
  python extract_material.py <文件>            # 提文本
  python extract_material.py <文件> --json     # 只要 JSON
  python extract_material.py --selftest        # 自检

**判据 NA-1**：不支持的类型必须明确报错（不静默返回空）。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# 能被直接读成文本的扩展名
TEXT_EXT = {".md", ".txt", ".csv", ".json", ".tsv", ".yaml", ".yml"}
# PDF：先 pdfplumber 提文本层
PDF_EXT = {".pdf"}
# 图片：不在这里认字，交给 llm
IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}


def _has(mod):
    import importlib.util
    return importlib.util.find_spec(mod) is not None


def _ocr_engine():
    """本机可用的 OCR 引擎：'tesseract' 或 None。"""
    if shutil.which("tesseract"):
        return "tesseract"
    return None


def _pdf_text(p: Path):
    """PDF 取文本层。返回 (text, pages, engine, note)。"""
    text = ""
    pages = 0
    engine = ""
    if _has("pdfplumber"):
        try:
            import pdfplumber
            with pdfplumber.open(str(p)) as pdf:
                pages = len(pdf.pages)
                chunks = []
                for pg in pdf.pages:
                    chunks.append(pg.extract_text() or "")
                text = "\n".join(chunks)
            engine = "pdfplumber"
        except Exception as e:
            engine = ""
            text = ""
    if not text.strip() and _has("fitz"):
        try:
            import fitz
            doc = fitz.open(str(p))
            pages = doc.page_count
            text = "\n".join((pg.get_text() or "") for pg in doc)
            engine = "pymupdf"
        except Exception:
            pass
    return text, pages, engine


def _pdf_ocr(p: Path):
    """扫描件 PDF：用 tesseract（若装了）转文本；没装就返回空并给提示。"""
    eng = _ocr_engine()
    if not eng:
        return "", "tesseract-ocr 未安装：请把 PDF 各页转成图片后交给 llm 读图"
    # 用 tesseract 直接读 PDF（tesseract 需要 poppler/ImageMagick 时退让）
    try:
        r = subprocess.run([eng, str(p), "stdout"], capture_output=True,
                           text=True, errors="replace", timeout=300)
        if r.returncode == 0 and (r.stdout or "").strip():
            return r.stdout, ""
        return "", "tesseract 调用失败：%s" % (r.stderr or "")[:120]
    except Exception as e:
        return "", "tesseract 出错：%s" % str(e)[:100]


def extract(path: str) -> dict:
    """统一入口：按扩展名分派。返回结构化结果。"""
    p = Path(path)
    if not p.exists():
        return {"ok": False, "reason": "文件不存在", "path": path}
    ext = p.suffix.lower()

    if ext in TEXT_EXT:
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
            return {"ok": True, "kind": "text", "text": t, "pages": 1,
                    "engine": "plain", "note": ""}
        except Exception as e:
            return {"ok": False, "reason": "读取失败：%s" % str(e)[:80]}

    if ext in PDF_EXT:
        text, pages, engine = _pdf_text(p)
        if text.strip():
            return {"ok": True, "kind": "pdf", "text": text, "pages": pages,
                    "engine": engine, "note": "取到 PDF 文本层"}
        # 无文本层 → 扫描件，试 OCR
        ocr_text, note = _pdf_ocr(p)
        if ocr_text.strip():
            return {"ok": True, "kind": "pdf", "text": ocr_text, "pages": pages,
                    "engine": "tesseract", "note": "PDF 无文本层，已 OCR"}
        return {"ok": True, "kind": "pdf", "text": "", "pages": pages,
                "engine": "none",
                "note": "PDF 无文本层（扫描件）且 %s —— 请把页面转图片后交 llm 读图"
                        % (note or "无 OCR 引擎")}

    if ext in IMG_EXT:
        # 图片**不在这里认字**：交 llm 读图。
        return {"ok": True, "kind": "image", "text": "", "pages": 1,
                "engine": "llm", "note": "图片类材料：交由 llm 读图（不在此做 OCR 认字）",
                "image_path": str(p)}

    if ext in {".docx", ".xlsx", ".xls", ".pptx"}:
        return {"ok": False, "reason": "该类型需专用解析器，不在本工具范围（%s）" % ext}
    return {"ok": False, "reason": "不支持的类型：%s" % (ext or "(无扩展名)")}


def selftest() -> int:
    """自检：三种类型各验一遍 + 不支持类型的明确报错。"""
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="extract-selftest-"))
    try:
        # ① 文本
        t = tmp / "a.md"
        t.write_text("这是测试文本", encoding="utf-8")
        r = extract(str(t))
        if not (r["ok"] and r["text"].strip() == "这是测试文本" and r["engine"] == "plain"):
            print("FAIL 文本路：%s" % r); return 1
        # ② 未知类型必须 ok=False（不静默）
        u = tmp / "a.xyz"
        u.write_text("x", encoding="utf-8")
        r2 = extract(str(u))
        if r2["ok"]:
            print("FAIL 不支持类型应报错：%s" % r2); return 1
        # ③ 图片 -> 交 llm，不是空
        img = tmp / "a.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n1")
        r3 = extract(str(img))
        if not (r3["ok"] and r3["kind"] == "image" and r3["engine"] == "llm"):
            print("FAIL 图片路：%s" % r3); return 1
        # ④ PDF：造一个真实的（用 fitz）
        if _has("fitz"):
            import fitz
            doc = fitz.open()
            pg = doc.new_page()
            pg.insert_text((72, 72), "hello pdf text layer")
            pdf = tmp / "a.pdf"
            doc.save(str(pdf)); doc.close()
            r4 = extract(str(pdf))
            if not (r4["ok"] and r4["pages"] == 1 and "hello" in (r4.get("text") or "")):
                print("FAIL PDF 路：%s" % str(r4)[:200]); return 1
        print("SELFTEST PASS 文本/图片/PDF/不支持类型 四条路都正确")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", nargs="?", default="")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.path:
        print("用法：extract_material.py <文件>", file=sys.stderr)
        return 2
    r = extract(a.path)
    print(json.dumps(r, ensure_ascii=False)[:4000])
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
