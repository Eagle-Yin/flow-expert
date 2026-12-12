# -*- coding: utf-8 -*-
"""出图像素自检：出图后像素探针——规范元素是否真实渲染进 PNG。

教训 L5（2026-12-09 飞书实测复盘）：判据只守「数据/结构」，没守「最终 PNG 图片内容」。
引擎侧 OR 异或符 / 下游 hex 中转 / KCP 红框浅红底 / 活动编号四项全部实现、判据全绿，
但飞书图板里仍是上一版旧图（sync_images 删块建块秒级延迟 → images_err → 图没换成），
用户连续两次反馈「根因没找到」。根因 = 缺「交付前回读图片内容」这一步。

本闸补上最后一步：对 figures/ 里的 3.2*.png 做像素探针。探针断言**只按 spec 数据需求来**：
  - spec 里有 kcp:true 的活动 → 图里必须同时命中 KCP 红框（kcp_s）+ 浅红底（kcp_f）
  - spec 里有 type=and/gate 的汇合符 → 图里必须命中汇合符紫（gate_s/gate_f）
  - spec 里有 type=hex/evt 的场景 → 图里必须命中场景绿（evt_s）
  - 无对应节点的流程，跳过该探针（不误判）

颜色值动态读引擎常量（pelint-flow/fg_common.py 的 C dict），不在这里硬编码。
红框是 3px 细线，全图占比极小，采样步长按面积自适应收紧，避免漏检。

用法：python scripts/fig_pixel_check.py [--png <path>] [--spec <spec.json>]
退出码：0 全过；1 有规范元素未渲染（spec 声明了但图里没有）。
"""
import os as _os_boot, sys as _sys_boot
_d = _os_boot.path.dirname(_os_boot.path.abspath(__file__))
if _d not in _sys_boot.path: _sys_boot.path.insert(0, _d)
from host_paths import skill_home, env_candidates  # noqa: E402
import json
import os
import re
import sys
from pathlib import Path

os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(errors="replace")
    except Exception:
        pass

from _paths import data_dir
PKG = Path(__file__).resolve().parents[1]
HOME = Path(skill_home())
# 引擎位置：仓库布局 common/engine/pelint-flow 为准（自脚本向上搜），
# 迁移前布局 tools/pelint-flow 作兜底。
# 历史缺陷：只写 HOME/"tools"/"pelint-flow"，迁移后不存在，
# 于是本脚本永远报「读不到引擎颜色常量」，而它不在任何验收判据里。
def _find_engine():
    here = Path(__file__).resolve().parent
    for up in [here] + list(here.parents):
        c = up / "common" / "engine" / "pelint-flow"
        if (c / "fg_common.py").exists():
            return c
    return HOME / "tools" / "pelint-flow"   # 迁移前布局（兜底）


ENG = _find_engine()


def _load_colors():
    cols = {}
    src = (ENG / "fg_common.py").read_text(encoding="utf-8", errors="replace")
    for m in re.finditer(r'([a-z_]+)="#([0-9A-Fa-f]{6})"', src):
        cols[m.group(1)] = tuple(int(m.group(2)[i:i + 2], 16) for i in (0, 2, 4))
    return cols


def _near(px, ref, tol=22):
    return all(abs(px[i] - ref[i]) <= tol for i in range(3))


def _spec_requires(spec_p):
    """从 spec 数据推出「图上必须画出的元素」，返回 {key: bool}。"""
    req = {"kcp": False, "gate": False, "hex": False}
    if not spec_p or not Path(spec_p).exists():
        return req
    spec = json.loads(Path(spec_p).read_text(encoding="utf-8"))
    for n in spec.get("nodes", []):
        t = n.get("type")
        if n.get("kcp"):
            req["kcp"] = True
        if t in ("and", "gate"):
            req["gate"] = True
        if t in ("hex", "evt"):
            req["hex"] = True
    return req


def _probe(png, cols, want):
    from PIL import Image
    img = Image.open(png).convert("RGB")
    w, h = img.size
    hit = {k: 0 for k in want}
    # 采样步长：KCP 红框是 3px 细线，需更密；其余大面积填充可稀疏。
    # 按「最细要素」定步长：红框宽度 3px，步长取 2 保证不跳过。
    step = 2 if "kcp红框" in want else max(1, (w * h // 2_000_000))
    # 大图全扫描代价高，红框细线用「网格+行优先」：横向 step=2、纵向可略大
    step_y = max(1, min(step, h // 2000))
    for y in range(0, h, step_y):
        for x in range(0, w, step):
            px = img.getpixel((x, y))
            for k, ref in want.items():
                if hit[k] == 0 and _near(px, ref, tol=cols.get(k + "_tol", 24)):
                    hit[k] += 1
            # 一旦全部命中可提前退出
            if all(hit[k] > 0 for k in want):
                return hit, (w, h)
    return hit, (w, h)


def main():
    png_arg = spec_arg = None
    if "--png" in sys.argv:
        png_arg = sys.argv[sys.argv.index("--png") + 1]
    if "--spec" in sys.argv:
        spec_arg = sys.argv[sys.argv.index("--spec") + 1]

    figs = [Path(png_arg)] if png_arg else sorted((data_dir("figures")).glob("3.2*.png"))
    if not figs:
        print("FIGPX FAIL 无 3.2*.png 可探针")
        return 1
    cols = _load_colors()
    if not cols:
        print("FIGPX FAIL 读不到引擎颜色常量 %s/fg_common.py" % ENG)
        return 1

    # 每张图对位 spec：3.2-<名>.png → spec/3.2-<名>.json（或 --spec 指定）
    bad = []
    for f in figs:
        spec_p = Path(spec_arg) if spec_arg else None
        if not spec_p:
            for cand in (PKG / "spec").glob("*.json"):
                stem = f.stem
                # 引擎产物名来自 meta.name，可能与文件名差「流程」等后缀；用前缀匹配
                if cand.stem in stem or stem.startswith(cand.stem) or cand.stem.startswith(stem):
                    spec_p = cand
                    break
        req = _spec_requires(spec_p)
        # 要探针的颜色（键 → 引擎色值），只有 spec 声明了才要求
        want = {}
        if req["kcp"]:
            want["kcp红框"] = cols.get("kcp_s")
            want["kcp浅红底"] = cols.get("kcp_f")
        if req["gate"]:
            want["汇合符紫"] = cols.get("gate_s") or cols.get("gate_f")
        if req["hex"]:
            want["场景绿"] = cols.get("evt_s")

        if not want:
            print("FIGPX SKIP %s: spec 无 KCP/汇合符/场景，无需探针" % f.name)
            continue

        hit, (w, h) = _probe(f, cols, {k: v for k, v in want.items() if v})
        detail = " ".join("%s=%d" % (k, hit.get(k, 0)) for k in want)
        print("FIGPX %s %dx%d %s" % (f.name, w, h, detail))
        for k in want:
            if hit.get(k, 0) == 0:
                bad.append("%s: %s 未渲染（spec 声明了但图里没有）" % (f.name, k))

    if bad:
        print("FIGPX FAIL %s" % "; ".join(bad))
        return 1
    print("FIGPX PASS 规范元素已按 spec 需求真实渲染")
    return 0


if __name__ == "__main__":
    sys.exit(main())
