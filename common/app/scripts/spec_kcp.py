# -*- coding: utf-8 -*-
"""按风险控制清单（KCP）给流程图活动节点打 KCP 标记：活动框红边框 + 浅红底色。

引擎不认识任何具体流程：编号、风险控制点全部来自数据（doc_content.json 的 risk_controls）。
每跑一次先按当前数据重建 kcp 标记（命中则置 True、未命中则清除），所以可重复执行，
不会累积上一轮的残留标记。渲染端只认 `nodes[act].kcp` 选配色，见 fg_render.py。
"""
import json
import shutil
import sys
import time
from pathlib import Path


def _code_of(node):
    """活动编号：取 label 开头的数字（与 fig_spec.py 第 40 行口径一致）。"""
    import re
    m = re.match(r"\s*(\d{2,4})", node.get("label") or "")
    return m.group(1) if m else None


def build(spec_path, risk_controls, write=True):
    """spec_path: 流程图 JSON；risk_controls: [{code,...}] 关键风险控制点。

    命中 risk_controls 里的 code 的活动节点置 kcp=True，其余活动节点清除 kcp 字段。
    返回被标记的活动编号列表（按 risk_controls 顺序，去重）。
    """
    spec_path = Path(spec_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    kcp_codes = {str(r.get("code") or "").strip() for r in risk_controls}

    stamped = []
    for n in spec["nodes"]:
        if n.get("type") != "act":
            continue
        code = _code_of(n)
        if code in kcp_codes:
            n["kcp"] = True
            if code not in stamped:
                stamped.append(code)
        else:
            n.pop("kcp", None)

    if write:
        shutil.copy(spec_path, spec_path.with_suffix(".json.bak-kcp-%s" % time.strftime("%H%M%S")))
        spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    return stamped


if __name__ == "__main__":
    # 用法：python spec_kcp.py <spec.json> <doc_content.json>
    spec_p = Path(sys.argv[1])
    cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    print("KCP stamped:", build(spec_p, cfg.get("risk_controls") or []))
