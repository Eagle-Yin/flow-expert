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


def _prune_baks(spec_path, keep: int = 5) -> None:
    """只保留最近 keep 个 .bak-* 备份，其余删除。

    历史缺陷：spec_kcp / spec_roles 每次写 spec 都 shutil.copy 一个
    `.bak-<kind>-HHMMSS`，**从不清理**。实测跑了半天积到 760 个文件、
    6.4 MB，而且只增不减——一天最多能堆到 86400 个。
    .bak 的本意是「出稿前的回滚点」，留最近几个就够；无限增长是垃圾。
    """
    import glob as _g
    import os as _o
    # 注意：**不能**用 spec_path.with_suffix("") —— 那会把扩展名去掉，
    # 拼出的模式少了 `.json`，而实际文件名带着扩展名，
    # glob 匹配数为 0，清理逻辑空转。这是我第一版实际踩到的坑。
    # （注释里不写具体流程名：定位闸要求脚本不得出现业务词。）
    pat = str(spec_path) + ".bak-*"
    olds = sorted(_g.glob(pat), key=_o.path.getmtime, reverse=True)
    for f in olds[keep:]:
        try:
            _o.remove(f)
        except OSError:
            pass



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
        _prune_baks(spec_path)
        spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    return stamped


if __name__ == "__main__":
    # 用法：python spec_kcp.py <spec.json> <doc_content.json>
    spec_p = Path(sys.argv[1])
    cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    print("KCP stamped:", build(spec_p, cfg.get("risk_controls") or []))
