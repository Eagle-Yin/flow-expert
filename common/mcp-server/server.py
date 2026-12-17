#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""流程专家 MCP 服务（跨平台包）。

职责边界：只做参数校验与调度，不承载流程方法论。
方法论在 common/skill/process-expert，判据与生成器在 common/app/，图形引擎在 common/engine/pelint-flow。

传输：
    stdio（默认）       MCP_TRANSPORT=stdio
    streamable-http     MCP_TRANSPORT=http，MCP_PORT（默认 8787）

环境变量：
    PROCESS_ROOT  代码/安装根目录（含 common/app common/engine common/skill），默认本文件上两级
    DATA_ROOT     数据/产物根目录（含 library/ output/ figures/ 及数据目录），
                  缺省等于 PROCESS_ROOT（向后兼容）；跨平台部署时由宿主单独
                  指到平台工作区，实现「产品（代码）与生产（数据）分离」。
"""
from __future__ import annotations

import hashlib
from typing import Annotated
from pydantic import Field
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# ---- MCP 双版本兼容：mcp>=2 叫 MCPServer，mcp<2 叫 FastMCP -------------------
try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _MCPServer
    _MCP_MAJOR = 2
except Exception:  # pragma: no cover - mcp 1.x
    try:
        from mcp.server.fastmcp import FastMCP as _MCPServer
        _MCP_MAJOR = 1
    except Exception as e:  # pragma: no cover
        sys.stderr.write("缺少 MCP 依赖：pip install \"mcp>=2\"\n原始错误：%s\n" % e)
        raise

ROOT = Path(os.environ.get("PLUGIN_ROOT") or os.environ.get("PROCESS_ROOT")
            or Path(__file__).resolve().parents[2])
# 数据根：唯一事实源在 common/app/scripts/_paths.py（与底层脚本共用），缺省回退 ROOT。
# DATA_ROOT 环境变量由宿主单独指到平台工作区，实现「产品（代码）与生产（数据）分离」。
# 包级数据根（library/ output/ 所在层）：设了 DATA_ROOT 就指平台工作区，否则=仓库根 ROOT。
# 数据根解析顺序（与 Agent Plugins 标准对齐）：
#   1) PLUGIN_DATA —— 标准变量，客户端管理的持久可写目录，**跨插件更新保留**
#   2) DATA_ROOT   —— 历史变量（向后兼容）
#   3) 缺省 = 代码根（本地开发/单机部署）
DATA = Path(os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT")
            or ROOT)
sys.path.insert(0, str(ROOT / "common" / "app" / "scripts"))
try:
    from _paths import data_dir  # noqa: E402
except Exception:  # pragma: no cover - 极端兜底：_paths.py 缺失时退回旧行为
    def data_dir(name: str):  # type: ignore[no-redef]
        return DATA / (name if name in ("library", "output") else Path("common") / "app" / name)
APP = ROOT / "common" / "app"          # 代码目录（scripts/assets/docs/iron）
DAPP = data_dir("data").parent   # 数据目录的父目录（未设 DATA_ROOT=common/app，设了=平台工作区）
ENGINE = ROOT / "common" / "engine" / "pelint-flow"
LIBRARY = DATA / "library"
SKILL = ROOT / "common" / "skill" / "process-expert"
PY = sys.executable
SUBENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

sys.path.insert(0, str(ROOT))
try:
    from adapters.delivery import DEFAULT_BACKEND, get_backend, read_registry
except Exception:  # pragma: no cover
    get_backend = None
    read_registry = None
    # 交付层不可用时留空串；调用点会因 get_backend is None 先行返回错误。
    # **不在这里写具体渠道名** —— 渠道只许住在 adapters，
    # common/mcp-server 出现渠道名会被 P-5 判红（实测踩过）。
    DEFAULT_BACKEND = ""

mcp = _MCPServer(
    "flow_expert",
    instructions="流程专家：诊断、编写、审视流程文件；出稿/校验/出图/交付。",
)

# ---- 工具面：唯一事实源是 MCP 注册表，不手写第二份清单 ------------------------
def _tool_manager():
    return getattr(mcp, "_tool_manager", None)


def _tool_names() -> list[str]:
    tm = _tool_manager()
    if tm is not None:
        try:
            return sorted(t.name for t in tm.list_tools())
        except Exception:
            pass
    text = Path(__file__).read_text(encoding="utf-8", errors="replace")
    return sorted(re.findall(r"@mcp\.tool\(\)\s*\n\s*def\s+([a-zA-Z_][\w]*)\s*\(", text))


def tool_surface() -> dict:
    """从注册表导出工具面（名称 + 描述 + 入参 schema）与内容指纹。"""
    items = []
    tm = _tool_manager()
    if tm is not None:
        for t in tm.list_tools():
            # MCP 2.x 把入参 schema 放在 `parameters`，1.x 放在
            # `input_schema`/`inputSchema`；三种属性名都要兜住，否则模型
            # 看到的入参 schema 是空 {}，会退化成「脑补参数与回复」。
            schema = getattr(t, "parameters", None)
            if schema in (None, {}):
                schema = getattr(t, "input_schema", None)
            if schema in (None, {}):
                schema = getattr(t, "inputSchema", None) or {}
            # parameters 可能是 pydantic 模型对象或 dict，统一转 dict
            if schema is not None and not isinstance(schema, dict):
                try:
                    schema = schema.model_json_schema() if hasattr(schema, "model_json_schema") else dict(schema)
                except Exception:
                    schema = dict(schema) if isinstance(schema, (dict,)) else {}
            items.append({
                "name": t.name,
                "description": t.description or "",
                "input_schema": schema,
            })
    else:  # pragma: no cover - 旧 SDK 兜底：只有名字
        items = [{"name": n, "description": "", "input_schema": {}} for n in _tool_names()]
    items.sort(key=lambda x: x["name"])
    canon = "\n".join(
        json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for x in items
    )
    return {
        "name": "flow_expert",
        "tool_count": len(items),
        "surface_sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
        "tools": items,
    }


# ---- 公共工具 ---------------------------------------------------------------
def _fail(error: str, stage: str = "", hint: str = "") -> dict:
    """统一的失败返回：任何工具失败都必须给 stage / reason / hint。

    历史问题：doc_publish 的说明承诺了这三个字段（且 4 条失败路径只有 1 条兑现），
    而其他工具的失败返回只给一个 error。同一个产品里两套失败形状，
    模型只能用两套逻辑判错 —— 于是「ok=false 就猜是权限问题」的老毛病反复出现。
    """
    return {
        "ok": False,
        "error": error,
        "stage": stage or "failed",
        "reason": str(error)[:500],
        "hint": hint or ("按 reason 修正后重试；可用 prepare_status 看前置条件。"
                         "不要归因为沙箱权限或文件只读，除非 reason 明说。"),
    }


def _run(script: Path, args: list[str], cwd: Path, extra_env: dict | None = None) -> dict:
    if not script.exists():
        return {"ok": False, "error": "脚本不存在: %s" % script}
    env = dict(SUBENV)
    if extra_env:
        env.update(extra_env)
    r = subprocess.run(
        [PY, "-X", "utf8", str(script), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(cwd), env=env,
    )
    out = (r.stdout or "").strip()
    parsed = None
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
                break
            except Exception:
                continue
    res = {"ok": r.returncode == 0, "exit_code": r.returncode}
    if parsed is not None:
        res["data"] = parsed
        # 退出码 0 不等于业务成功：脚本可以正常退出却在 JSON 里报 ok:false
        # （典型：出稿被人工确认闸拦下、结构校验不通过）。必须把脚本自己的判决
        # 带上来，否则上层只看 exit code 会把「被闸门拦住」当成「出稿成功」。
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            res["ok"] = False
            res["business_ok"] = False
    if out and parsed is None:
        res["stdout"] = out[-4000:]
    if r.stderr:
        res["stderr"] = (r.stderr or "")[-4000:]

    # 统一失败契约：**所有**走 _run 的脚本类工具，失败时都要给
    # stage / reason / hint 三字段。
    # 历史问题：doc_publish 在说明里承诺了这三个字段（4 条失败路径只有 1 条兑现，已修），
    # 但其他工具失败时只给一个 error —— 同一个产品里失败处理方式不一致，
    # 模型只能用两套逻辑判错。在这里统一兜住，一处改动全局生效。
    if not res.get("ok") and "stage" not in res:
        _d = res.get("data") or {}
        if script.exists():
            _name = script.stem
        else:
            _name = "unknown"
        res["stage"] = str(_d.get("stage") or "script-failed")[:60]
        _reason = (_d.get("reason") or _d.get("error") or res.get("error")
                   or (res.get("stderr") or "")[-300:] or "脚本未给出原因")
        res["reason"] = str(_reason)[:500]
        # 区分「脚本跑不起来」与「业务不合格」——两者处置完全不同
        if res.get("exit_code") not in (0, None) and not _d:
            res["hint"] = ("脚本 %s 本身没跑通（退出码 %s）。先看 stderr，"
                           "多为数据缺件或参数错，**不是**沙箱权限问题。"
                           % (_name, res.get("exit_code")))
        elif _d.get("issues"):
            res["hint"] = ("数据不合格（%d 条）：按 data.issues 逐条修数据后重跑，"
                           "不要为刷绿放宽判据。" % len(_d.get("issues") or []))
        else:
            res["hint"] = ("按 reason 修正后重试；可用 prepare_status 看前置条件。"
                           "不要归因为沙箱权限或文件只读，除非 reason 明说。")
    return res


def _app_script(name: str) -> Path:
    return APP / "scripts" / name


def _safe(base: Path, rel: str) -> Path:
    base = base.resolve()
    p = (base / (rel or ".")).resolve()
    if p != base and base not in p.parents:
        raise ValueError("路径越界: %s" % rel)
    return p


def _flow_name(flow: str) -> str:
    if flow:
        return flow
    dc = DAPP / "data" / "doc_content.json"
    if dc.exists():
        try:
            return json.loads(dc.read_text(encoding="utf-8")).get("l4_name") or "流程"
        except Exception:
            pass
    return "流程"


def _flow_version(version: str) -> str:
    if version:
        return version
    dc = DAPP / "data" / "doc_content.json"
    if dc.exists():
        try:
            return json.loads(dc.read_text(encoding="utf-8")).get("doc_version") or ""
        except Exception:
            pass
    return ""


def _engine_version() -> str:
    try:
        return (ENGINE / "VERSION").read_text(encoding="utf-8").strip()
    except Exception:
        return ""


# ---- 流程库（5 工具） --------------------------------------------------------
@mcp.tool()
def list_process_docs(
    subdir: Annotated[str, Field(description="只看某个子目录，如 \"reviews\"；留空列整个流程库")] = "",
) -> dict:
    """列出流程库（library/）下的文件。

    什么时候用：用户问「流程库里有哪些东西」「上次审视报告在哪」，
    或需要确认某个文件是否已落库时。**不要凭记忆回答库里的内容。**

    subdir 可选，默认整个库；给 "reviews" 只看审视报告。

    返回：{ok, root, count, files:[{path, size, mtime}]}。
      count=0 表示库是空的（不是出错）——如实说「库里还没有文件」，
      不要编造内容。"""
    LIBRARY.mkdir(parents=True, exist_ok=True)
    try:
        base = _safe(LIBRARY, subdir)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    items = []
    for p in sorted(base.rglob("*")):
        if p.is_file():
            st = p.stat()
            items.append({
                "path": str(p.relative_to(LIBRARY)).replace("\\", "/"),
                "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            })
    return {"ok": True, "root": str(LIBRARY), "count": len(items), "files": items}


@mcp.tool()
def search_process_docs(
    query: Annotated[str, Field(description="要检索的子串（区分大小写）")],
    subdir: Annotated[str, Field(description="限定在某个子目录里搜；留空搜整个流程库")] = "",
    limit: Annotated[int, Field(description="最多返回多少条命中", ge=1, le=500)] = 50,
) -> dict:
    """在流程库（library/）的文本文件里做子串检索。

    什么时候用：用户问「流程库里有没有提到 X」，或要在落库资料里找依据时。
    比 read 全文再肉眼找可靠，也不会漏文件。

    query 必填；subdir 可限定子目录；limit 默认 50。
    返回：{ok, count, hits:[{path, line, text}], truncated}。
      count=0 表示确实没有命中（不是工具坏了）——如实回答没找到。
      truncated=true 表示命中过多被截断，需要收窄 query。"""
    LIBRARY.mkdir(parents=True, exist_ok=True)
    if not query:
        return _fail("query 不能为空", "bad-arg", "query 必填；给一个具体的子串。")
    try:
        base = _safe(LIBRARY, subdir)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    q = query.lower()
    hits = []
    for p in sorted(base.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in (".md", ".txt", ".json", ".yaml", ".yml", ".csv"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if q in line.lower():
                hits.append({"path": str(p.relative_to(LIBRARY)).replace("\\", "/"),
                             "line": i, "text": line[:300]})
                if len(hits) >= max(1, min(limit, 500)):
                    return {"ok": True, "count": len(hits), "hits": hits, "truncated": True}
    return {"ok": True, "count": len(hits), "hits": hits, "truncated": False}


@mcp.tool()
def read_process_doc(
    path: Annotated[str, Field(description="相对流程库根（library/）的文件路径，如 \"员工调动流程/README.md\"")],
) -> dict:
    """读取流程库（library/）里的一个文本文件。

    什么时候用：拿到 `list_process_docs` 或 `search_process_docs` 给出的路径后，
    取全文。**先列/搜、再读**，不要猜路径。

    path 是相对 library/ 的路径（如 "员工调动流程/README.md"）。
    返回：{ok, path, content}。content 为空字符串表示文件是空文件，
    与「文件不存在」（ok=false）是两回事，别混为一谈。"""
    try:
        p = _safe(LIBRARY, path)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if not p.is_file():
        return _fail("文件不存在: %s" % path, "not-found",
                     "先跑 list_process_docs 或 search_process_docs 拿准确路径，不要猜。")
    if p.stat().st_size > 1 << 20:
        return _fail("文件超过 1 MiB，请分片读取", "too-large",
                     "文件过大；请用 search_process_docs 定位片段，或让用户提供更小的文件。")
    return {"ok": True, "path": path,
            "content": p.read_text(encoding="utf-8", errors="replace")}


@mcp.tool()
def write_process_doc(
    path: Annotated[str, Field(description="相对流程库根（library/）的路径；父目录会自动创建")],
    content: Annotated[str, Field(description="文件正文（UTF-8 文本）")],
    overwrite: Annotated[bool, Field(description="目标已存在时是否覆盖；默认 false 拒绝，防止误覆盖")] = False,
) -> dict:
    """写入流程库（library/）的文本文件。

    什么时候用：把方法论、索引、复盘结论等**长期有用**的内容落库。
    **不要**用它写临时文件或一次性脚本。

    path 是相对 library/ 的路径，父目录会自动创建。
    overwrite 默认 false：目标已存在则拒绝，防止误覆盖；
    确需覆盖时显式传 overwrite=true。

    返回：{ok, path, bytes}。"""
    try:
        p = _safe(LIBRARY, path)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if p.exists() and not overwrite:
        return _fail("文件已存在（需 overwrite=true）: %s" % path, "exists",
                     "确需覆盖请显式传 overwrite=true；要留历史可在 name 里带日期。")
    p.parent.mkdir(parents=True, exist_ok=True)
    # newline="" 保证落盘字节与入参一致（不被 Windows 改成 CRLF），跨平台可复现
    p.write_text(content, encoding="utf-8", newline="")
    return {"ok": True, "path": path, "bytes": p.stat().st_size}


@mcp.tool()
def save_review_report(
    name: Annotated[str, Field(description="报告文件名（不含 .md 也可）；同名覆盖，建议带日期以留历史")],
    content: Annotated[str, Field(description="报告正文 markdown")],
) -> dict:
    """保存审视报告到 library/reviews/<name>.md（同名覆盖）。

    什么时候用：做完流程审视（诊断 / 编写 / 审视三项能力中的「审视」）后，
    把结论落库，便于下次对比与追溯。

    name 是文件名（不含 .md，也允许带）。content 是 markdown 正文。
    同名直接覆盖 —— 要留历史请在 name 里带日期，如 "员工调动流程-20261213"。

    返回：{ok, path, bytes}。"""
    safe = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "_", name or "review").strip(" .") or "review"
    p = LIBRARY / "reviews" / (safe if safe.endswith(".md") else safe + ".md")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="")
    return {"ok": True, "path": str(p.relative_to(LIBRARY)).replace("\\", "/"),
            "bytes": p.stat().st_size}


# ---- 出稿流水线（6 工具） ----------------------------------------------------
@mcp.tool()
def doc_build(
    output: Annotated[str, Field(description="产物 docx 的完整路径；留空则写到数据根 output/ 下的默认文件名")] = "",
    doc_version: Annotated[str, Field(description="文首版本号，如 V1.4；留空取 doc_content 里登记的值")] = "",
) -> dict:
    """按固定七段结构生成流程文件 docx。

    **能出就出，问题随稿走**：本工具不会因数据不一致而拒绝产出。
    数据有问题时照常出稿，并把问题写进交付回复的「待澄清／确认」段，
    同时在返回值的 `advisory` 里逐条列出。理由：文档是可供评审、
    可供修订的载体；拒绝出稿等于让人无法开展工作。

    返回：{ok, docx, data:{counts:{场景,角色,L5,KPI}}, advisory_count, advisory[], note}。
      **产物路径字段是 `docx`，不是 output。**（说明曾写成 output，模型照说明去取
      会取到 None，进而误判「没产出」——实测踩过一次。）
      ok=true 一定已产出 docx，且 docx 指向的文件确实存在；
      advisory 非空表示数据有问题但稿已出，按提示修数据。

    output 缺省写到 output/<流程名>流程文件.docx（**文件名带流程名**）。
    """
    out = output or str(DATA / "output" / ("%s流程文件.docx" % _flow_name("")))
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    res = _run(_app_script("render_docx.py"), ["-o", out], cwd=APP)
    data = res.get("data") or {}
    res["docx"] = out if res.get("ok") else ""
    # 提示条目已由 render_docx 写入文档；这里透传给上层如实报告
    n = data.get("advisory_count") or 0
    res["advisory_count"] = n
    res["advisory"] = data.get("advisory") or []
    res["note"] = ("稿件已生成%s" % ("；有 %d 条质量提示，已放进交付回复的「待澄清／确认」段" % n if n else ""))
    return res


@mcp.tool()
def doc_validate() -> dict:
    """校验四张内容表与支撑文件的结构签名与跨表勾连。

    什么时候用：改完源表数据、或 `doc_build` 报结构类问题后，先跑本工具定位，
    不要直接改 docx —— 产物是渲染出来的，改产物下次重出就没了。

    查什么：
      四张表（场景清单 / 角色职责 / L5 活动说明 / 绩效指标）的表头签名
      跨表勾连：3.1 列头活动编号 与 5 章 L5 编号双向齐全；
                6 章 KPI 的责任角色必须出现在 4 章角色表

    返回：{ok, exit_code, data:{pass, issues[]}}。
      **pass=false 只代表数据有问题，不代表工具坏了** —— 按 issues 改数据再重跑。
      判据报红先分三类：脚本跑不起来（先看退出码与 stderr）、口径冲突（登记后
      统一）、真不合格（按 issues 修）。不要为了刷绿去放宽判据。"""
    return _run(_app_script("validate_structure.py"), [], cwd=APP)


@mcp.tool()
def link_check(
    support_xlsx: Annotated[str, Field(description="支撑文件 xlsx 路径；留空用数据根 assets 下的默认模板")] = "",
) -> dict:
    """校验 links.json 记录的版本 与 源表（支撑 xlsx）最新版本是否漂移。

    什么时候用：出稿前、或怀疑「正文引用的表格版本和实际表格对不上」时。
    典型症状：文档里写的 V1.4，而表格已经改到 V1.5 —— 用户看到的是旧口径。

    返回：{ok, data:{pass, drift[], l4{}, excel_latest{}}}。
      pass=false 表示确有漂移，按 drift 里的条目更新 links.json 或重跑同步；
      不是权限问题，也不要归因为「文件只读」。"""
    args = ["check"]
    if support_xlsx:
        args += ["--xlsx", support_xlsx]
    return _run(_app_script("support_links.py"), args, cwd=APP)


@mcp.tool()
def link_render(
    part: Annotated[str, Field(description="渲染哪一段：\"3.1\" 场景清单 / \"7\" 支撑文件 / \"all\" 两段都渲染")] = "7",
) -> dict:
    """渲染正文里的「引用段落」markdown（带超链接）。

    什么时候用：需要把流程支撑文件 / 场景清单的链接放进正文或回复时。
    这些链接来自 links.json，不要在正文里手写 URL —— 手写会与登记脱节。

    part 取值：
      3.1  → 3.1 流程场景清单 那一段
      7    → 7.1 流程支撑文件 那一段
      all  → 两段都渲染

    返回：{ok, stdout}，stdout 就是可直接插入正文的 markdown。"""
    return _run(_app_script("support_links.py"), ["render", "--part", part], cwd=APP)


@mcp.tool()
def figure_status(
    flow: Annotated[str, Field(description="流程名，按名精确匹配规范图 3.2-<流程>.png；留空取当前流程")] = "",
) -> dict:
    """3.2 流程图插槽状态：当前流程的规范图是否就位。

    **按流程名精确匹配，不取「字典序第一张」。**
    历史缺陷：此函数曾对 figures/3.2*.png 排序取 [0]，同目录有多条流程的图时
    会拿到**别的流程**的图（实测：活动流程是「员工调动」，返回的却是
    「内部荣誉评选」），于是出稿插图错、图注错，判据全绿也拦不住。

    返回：{ok, flow, bound, file, files[], hint}。
      bound=false 表示该流程的规范图还没就位，按 hint 先跑 figure_build。
    """
    name = _flow_name(flow)
    figdir = DAPP / "figures"
    files = []
    if figdir.exists():
        files = sorted(p for p in figdir.glob("3.2*.png") if p.is_file())

    # **只认规范名** `3.2-<流程名>.png`，不做任何模糊匹配。
    # 历史缺陷（两次）：① 早期 `sorted(...)[0]` 取字典序第一张；
    #                   ② 后来改成 `name in p.stem` 子串匹配，仍会张冠李戴——
    #                      流程名「荣誉评选」会命中「3.2-内部荣誉评选流程.png」，
    #                      流程名「调动」会命中「3.2-员工调动流程.png」，
    #                      且返回 hint「已绑定当前流程」= 明确的错误声明。
    # 模糊匹配一律不允：图与流程必须一一对应，宁可报「未绑定」让人补规范名。
    chosen = None
    if name:
        want = figdir / ("3.2-%s.png" % name)
        if want.is_file():
            chosen = want

    if chosen is None:
        return {"ok": True, "bound": False, "file": "",
                "files": [p.name for p in files], "flow": name,
                "hint": ("当前流程「%s」还没有规范图 3.2-%s.png；"
                         "先 figure_build 出图（audit PASS 会自动绑定规范名）"
                         % (name, name))}

    return {"ok": True, "bound": True, "file": str(chosen),
            "files": [p.name for p in files], "flow": name,
            "hint": "已绑定当前流程的规范图"}


@mcp.tool()
def doc_publish(
    docx: Annotated[str, Field(description="要发布的 docx 路径；留空则现场出稿再发")] = "",
    flow: Annotated[str, Field(description="流程名；留空取数据里登记的当前流程")] = "",
    version: Annotated[str, Field(description="交付版本号，如 V1.4；留空沿用上次")] = "",
    backend: Annotated[str, Field(description="交付后端名：在线文档后端（唯一形态）。留空沿用注册表已绑定的后端")] = "",
    rebind: Annotated[bool, Field(description="一条流程只绑一个后端；要换后端必须置 true 并在留痕里说明，否则返回错误")] = False,
) -> dict:
    """发交付：一条流程绑定一个渠道。docx 留空则现场出稿。

    backend 留空＝沿用注册表已绑定渠道；尚未绑定则用在线文档后端。
    同一流程再次发布就地更新（在线文档逐块更新），注册表仍 1 条。
    **交付形态只有在线文档一种**（2026-12-14 按用户指令删除本地文件后端）。

    **失败时先读 stage / reason / hint 三个字段，再判断原因，禁止自行推测。**
    常见的 stage：
      · advisory   —— 稿件已产出但有质量提示（数据不一致等），提示已放进交付回复的「待澄清／确认」段。
                      这不是失败，照常用稿即可；按提示修数据后重出更干净。
                      要由**人**把 data/hitl_state.json 的 step3_confirmed 置 true。
      · figure     —— 图与活动说明对不上（编号/泳道/下游出处），按 issues 修数据
      · structure  —— 四张内容表的表头或主键不符，先跑 doc_validate
    返回 ok=false 时，**不要把失败归因于沙箱权限/文件只读**——除非 reason 明说。

    返回值的 url 字段是该流程在线文档链接（托管短链）。
    交付回复由本工具程序化拼装成 reply_md（四段 md，唯一事实源
    references/reply-template.md），模型把 reply_md 原文照发给用户即可，不增
    删改一个字、不自编散文。
    """
    if get_backend is None:
        return {"ok": False, "error": "交付层不可用（adapters 导入失败）"}
    flow = _flow_name(flow)
    version = _flow_version(version)

    _want_mode = (os.environ.get("PE_DOC_WANT") or "template").strip().lower()
    if not docx and _want_mode not in ("model", "template"):
        tmp = DATA / "output" / ".build" / ("%s流程文件.docx" % flow)
        tmp.parent.mkdir(parents=True, exist_ok=True)
        built = _run(_app_script("render_docx.py"), ["-o", str(tmp)], cwd=APP)
        if not built.get("ok"):
            # 出稿失败要**把上游闸门的原话带出来**（如人工确认闸、结构闸），
            # 否则上层只能看到「出稿失败，未发布」，看不出到底卡在哪一关。
            bd = built.get("data") or {}
            reason = bd.get("msg") or bd.get("error") or built.get("stderr") or ""
            stage = bd.get("stage") or ""
            if stage == "hitl-gate":
                hint = ("这是人工确认闸：需由业务定稿人把 data/hitl_state.json 的 "
                        "step3_confirmed 置 true 并填全确认人/时间/范围后重跑。"
                        "引擎不代签，属设计的防自欺卡点，不是缺陷。")
            else:
                hint = bd.get("hint") or "先按 build.data 里的 issues/msg 修正数据再重跑"
            return {"ok": False, "error": "出稿失败，未发布",
                    "stage": stage, "reason": str(reason)[:500],
                    "hint": hint, "build": built}
        docx = str(tmp)
        if not Path(docx).exists():
            return {"ok": False, "error": "出稿脚本返回成功但没有产出文件",
                    "docx": docx, "build": built}
    # M3.2 在线直出：PE_DOC_WANT=model 且调用方没给 docx → 不出本地 docx，
    # 由在线文档后端读在线模型 + 数据模型直接生成 want（后端调用不传 --docx）。

    if not backend:
        reg = read_registry(DAPP) if read_registry else {"flows": {}}
        ent = (reg.get("flows") or {}).get(flow) or {}
        backend = ent.get("backend") or DEFAULT_BACKEND

    try:
        # 第 1 参数是**代码根**（后端要在这里找自己的脚本），第 2 是**数据根**。
        # 历史缺陷：曾传 (DATA, DAPP) —— 两个都是数据根，
        # 于是后端拼出 <数据根>/common/app/scripts/xxx_sync.py，永远找不到。
        be = get_backend(backend, ROOT, DAPP)
    except Exception as e:
        # **失败必须给 stage/reason/hint 三字段**（P-28 守的就是这条）。
        # 原来这里只给 error，于是「未知后端」这一路的失败形状和其他工具不一致，
        # 模型只能按两套逻辑判错。
        return {"ok": False, "error": str(e),
                "stage": "backend",
                "reason": "取不到交付后端 %r：%s" % (backend, str(e)[:160]),
                "hint": ("交付形态只有在线文档一种；确认 backend 留空或填在线后端名，"
                         "并检查 adapters/delivery 下该后端模块是否可导入")}
    res = be.publish(docx=docx, flow=flow, version=version, rebind=rebind)

    # **发布后清掉 .build/ 里的临时 Word 稿**。
    # 用户实测：要的是在线文档，却额外收到一份离线 Word。
    # 根因：IM 渠道给 agent 挂了「登记文件即投递」的工具，本地只要还留着 docx，
    # 模型一旦调用它，回合结束就会把文件发出去。
    # 只清 doc_publish **自己现出的临时稿**，不动 output/ 下的产物 ——
    # 那是 doc_build 的正式产出，也是 P-18/P-32/P-33 的检查对象
    # （我第一版把 output/ 也删了，结果四条判据因「无产出 docx」而跳过或红）。
    try:
        _tmpdir = DATA / "output" / ".build"
        _p = Path(docx) if docx else None
        if _p is None:
            res["local_docx"] = "none(model)"
        elif _p.exists() and _p.is_file() and _tmpdir in _p.parents:
            _p.unlink()
            res["local_docx"] = "deleted"
        else:
            res["local_docx"] = "kept(caller-supplied)"
        try:
            if _tmpdir.exists() and not any(_tmpdir.iterdir()):
                _tmpdir.rmdir()
        except Exception:
            pass
    except Exception as _e:
        res["local_docx"] = "keep(%s)" % str(_e)[:40]
    res.setdefault("flow", flow)
    res.setdefault("version", version)

    # 说明里承诺「失败时先读 stage / reason / hint 三个字段」，
    # 但后端返回的失败形状五花八门（只有 error / 只有 bound_backend …）。
    # 这里统一补齐，让承诺在所有失败路径上都成立 —— 否则模型读到 ok=false
    # 却找不到 stage/reason/hint，只能回到「自行推测」的老路。
    if not res.get("ok"):
        if not res.get("stage"):
            if res.get("bound_backend"):
                res["stage"] = "channel-conflict"
                res["reason"] = "该流程已绑定后端 %r，本次要求换到 %r" % (
                    res.get("bound_backend"), backend)
                res["hint"] = ("一条流程只绑一个交付后端。确要换后端，请置 rebind=true "
                               "并在留痕里说明原因；否则沿用已绑定的后端（backend 留空）。")
            else:
                res["stage"] = "publish-failed"
                res["reason"] = str(res.get("error") or "")[:500]
                res["hint"] = ("按 reason 修正后重试；不要归因为沙箱权限或文件只读，"
                               "除非 reason 明说。可用 prepare_status 看前置条件。")
    # 交付成功后**冻结事实**（一次实跑，落库），再程序化拼装回复。
    # 顺序不能反：先冻结后渲染，渲染期不再重测（R-02 ①）。
    if res.get("ok"):
        fr = freeze_facts(flow)
        res["facts_frozen"] = bool(fr.get("ok"))
        if not fr.get("ok"):
            res["facts_error"] = fr.get("error")
        try:
            md, meta = _render_reply_md(flow)
            res["reply_md"] = md
            res["reply_md_sha256"] = hashlib.sha256(md.encode("utf-8")).hexdigest()
            res["must_send_verbatim"] = True
            if meta.get("shape_issues"):
                res["shape_issues"] = meta["shape_issues"]
        except Exception as e:
            res["reply_md_error"] = str(e)
    return res


# ---- 图形引擎（2 工具） ------------------------------------------------------
@mcp.tool()
def figure_build(
    spec: Annotated[str, Field(description="流程图 spec JSON 的路径（定义节点、泳道、连线与分支）")],
    outdir: Annotated[str, Field(description="图形输出目录；留空写到数据根 figures/")] = "",
) -> dict:
    """由流程 spec 生成泳道图与 routes/audit 中间件（flowgen）。

    返回：{ok, outdir, pass, fail, files[], bound}。
      pass/fail 是随出图立刻跑的判据结果；bound=false 表示规范图未绑定
      （常见原因是外部程序占用了 PNG 文件），重跑一次通常就好。

    出图后跑 figure_audit；审计 PASS 会把规范图 3.2-<L4>.png 绑到
    app/figures/ 并落库到 library/<L4>/figures/，出稿与文件库都认这个名。
    """
    spec_p = Path(spec)
    if not spec_p.is_absolute():
        try:
            spec_p = _safe(LIBRARY, spec)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
    if not spec_p.exists():
        return _fail("spec 不存在: %s" % spec, "not-found",
                     "先确认 spec 路径；规范 spec 由 figure_build 前的出图准备生成。")
    try:
        _spec = json.loads(spec_p.read_text(encoding="utf-8"))
    except Exception as e:
        return _fail("spec 无法解析: %s" % e, "bad-spec",
                     "spec 必须是合法 JSON，含 nodes/edges/groups；按报错位置修。")
    l4 = ((_spec.get("meta") or {}).get("name") or "").strip()

    out = Path(outdir) if outdir else (DATA / "output" / "figure")
    out.mkdir(parents=True, exist_ok=True)
    res = _run(ENGINE / "flowgen.py", [str(spec_p), str(out)], cwd=ENGINE)

    canon = "3.2-%s.png" % (l4 or "")
    canon_src = out / ("3.2-%s.png" % l4) if l4 else None
    if not canon_src or not canon_src.exists():
        canon_src = out / "preview.png"

    # 审计 + 绑定
    bound = ""
    audited = {}
    if res.get("ok") and canon_src and canon_src.exists():
        aud = _run(ENGINE / "flowaudit.py", [str(out)], cwd=ENGINE)
        audited = aud
        text = (aud.get("stdout") or "") + "\n" + (aud.get("stderr") or "")
        m = re.search(r"PASS\s+(\d+)\s*/\s*FAIL\s+(\d+)", text)
        pass_n = int(m.group(1)) if m else -1
        fail_n = int(m.group(2)) if m else -1
        if fail_n == 0 and l4:
            # 绑到 app/figures/（出稿插图锚点）
            fig_dir = DAPP / "figures"
            fig_dir.mkdir(parents=True, exist_ok=True)
            dst = fig_dir / canon
            try:
                shutil.copy2(canon_src, dst)
                bound = str(dst)
            except Exception as e:
                return {"ok": False, "error": "绑定规范图失败: %s" % e,
                        "pass": pass_n, "fail": fail_n, "outdir": str(out)}
            # 落库到 library/<L4>/figures/
            lib_fig = LIBRARY / l4 / "figures"
            lib_fig.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(canon_src, lib_fig / canon)
            except Exception as e:
                pass  # 落库失败不阻断出图，仅告警
        res["audit_pass"] = pass_n
        res["audit_fail"] = fail_n

    res["outdir"] = str(out)
    res["files"] = sorted(p.name for p in out.glob("*") if p.is_file())
    res["bound"] = bound
    res["canonical_name"] = canon
    res["l4"] = l4
    res["ok"] = bool(res.get("ok")) and bool(bound)
    return res


@mcp.tool()
def figure_audit(
    outdir: Annotated[str, Field(description="图形目录（含 3.2*.png 与 routes/audit 中间件）")],
) -> dict:
    """跑图形判据，返回 pass/fail 两整数与判据明细。

    返回：{ok, pass, fail, outdir, issues[]}。
      ok=false 但带 pass/fail 字段 = 判据跑出了结论、且有不合格项，
      按 issues 改 spec 或图，**不要**因为红就跳过出图。

    判据条数以实跑为准（不写死数字，见 capabilities 返回值）。
    """
    d = Path(outdir)
    if not d.exists():
        d = DATA / "output" / "figure"
    if not d.exists():
        return {"ok": False, "error": "outdir 不存在: %s" % outdir}
    res = _run(ENGINE / "flowaudit.py", [str(d)], cwd=ENGINE)
    text = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
    m = re.search(r"PASS\s+(\d+)\s*/\s*FAIL\s+(\d+)", text)
    if m:
        res["pass"] = int(m.group(1))
        res["fail"] = int(m.group(2))
        res["ok"] = res["fail"] == 0
    res["lines"] = [ln for ln in text.splitlines() if ln.strip()][-60:]
    return res


# ---- 交付回复渲染（四段 md，唯一事实源 = references/reply-template.md） --------
REPLY_NOTE = DAPP / "data" / "publish_note.json"


def _load_reply_note() -> dict:
    if REPLY_NOTE.exists():
        try:
            return json.loads(REPLY_NOTE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _note_for(flow: str) -> dict:
    """交付回复的「已完成 / 待澄清」两段内容。

    **用户原始要求**（2026-12-14 定，覆盖此前所有版本）：
      已完成 —— 按章节罗列（AI 写的、人改后 AI 调整的）
      待澄清 —— 按章节罗列（人在对话中要求的、直接动手改后 AI 调整的、
                AI 建议的、不清楚/不确认的、检查出前后歧义需调整的）

    **不许留空**：note 为空时，自动从本轮真实数据里生成章节级完成项，
    而不是给一句「本次已按现有数据重新产出流程文件」的兜底话 ——
    用户明确说那属于「内容不合格」。
    """
    note = _load_reply_note()
    base = {}
    if isinstance(note, dict) and flow in note and isinstance(note[flow], dict):
        base = dict(note[flow])
    elif isinstance(note, dict) and ("summary" in note or "pending" in note):
        base = dict(note)

    def _astext(x):
        return "" if x is None else str(x).strip()

    # ---- 已完成：note 空时按真实章节自动生成 ----
    if not (base.get("completed") or base.get("summary")):
        try:
            base["completed"] = _auto_completed(flow)
        except Exception as _e:
            base["_completed_error"] = "%s: %s" % (type(_e).__name__, str(_e)[:80])

    # ---- 待澄清：接 prepare_status 里 owner=human 的事项 ----
    # **只接一句话**（章节 + 问题），不展开「确认标准/注意事项」那类长文本 ——
    # 那是 AI 对用户说话时的结构，不是产品交付回复的结构。
    try:
        st = prepare_status()
        pend = list(base.get("pending") or [])
        have = {(p.get("chapter") if isinstance(p, dict) else str(p)) for p in pend}
        for b in ((st.get("advisories") or []) + (st.get("blockers") or [])):
            if not isinstance(b, dict) or b.get("owner") != "human":
                continue
            ch = _astext(b.get("step")) or "需人工确认"
            if ch in have:
                continue
            pend.append({"chapter": ch,
                         "confirm": _astext(b.get("what")) or "需要人工确认"})
            have.add(ch)
        base["pending"] = pend
    except Exception as _e:
        base["_pending_error"] = "%s: %s" % (type(_e).__name__, str(_e)[:80])
    return base


def _auto_completed(flow: str) -> list:
    """按章节生成本轮「已完成」项（note 为空时的兜底，不是兜底话）。

    数据源是本轮的 doc_content.json + links.json + 产物形态，都是**真的**：
      1 业务定义        —— 引言首段前 N 字
      2 关键风险控制点   —— risk_controls 条数
      3 业务流程设计     —— 场景数 + 图在位
      4 流程角色职责     —— roles 条数
      5 L5活动说明      —— activities 条数
      6 流程绩效指标     —— kpi 条数
      7 支撑文件        —— links 里登记的几个在线表
    量不到的章节不写（不编数字）。
    """
    out = []
    try:
        dc = json.loads((DAPP / "data" / "doc_content.json").read_text(encoding="utf-8"))
    except Exception:
        return out

    # **场景/角色/活动/KPI 不在 doc_content.json 里，在资产模板的四个页签**。
    # 我第一版去 doc_content 找这几个键，结果只生成出 3 条（1/2/7），
    # 中间四章全空 —— 数据源找错了。
    _tpl_counts = {}
    try:
        from openpyxl import load_workbook as _lw
        _wb = _lw(str(APP / "assets" / "流程文件模版.xlsx"), data_only=True)
        for _nm in ("流程场景清单", "流程角色职责", "L5活动说明", "流程绩效指标"):
            if _nm in _wb.sheetnames:
                _ws = _wb[_nm]
                _tpl_counts[_nm] = sum(
                    1 for _r in range(2, _ws.max_row + 1)
                    if any(_ws.cell(_r, _c).value for _c in range(1, _ws.max_column + 1)))
    except Exception:
        pass

    def _n(key, path=None):
        v = dc.get(key)
        if isinstance(v, list):
            return len(v)
        if path and isinstance(v, dict):
            return len(v.get(path) or [])
        return 0

    intro = _as_txt(dc.get("biz_definition")) if "_as_txt" in globals() else str(dc.get("biz_definition") or "")
    if intro:
        out.append({"chapter": "1、业务定义与适用范围",
                    "content": intro.replace("\n", " ")[:60] + ("…" if len(intro) > 60 else "")})
    nk = _n("risk_controls")
    if nk:
        out.append({"chapter": "2、关键风险控制点", "content": "共 %d 个控制点" % nk})
    ns = _tpl_counts.get("流程场景清单", 0)
    if ns:
        out.append({"chapter": "3.1 流程场景清单", "content": "共 %d 个场景，明细见在线表" % ns})
    nr = _tpl_counts.get("流程角色职责", 0)
    if nr:
        out.append({"chapter": "4、流程角色职责", "content": "共 %d 个角色" % nr})
    na = _tpl_counts.get("L5活动说明", 0)
    if na:
        out.append({"chapter": "5、L5活动说明", "content": "共 %d 个活动" % na})
    ni = _tpl_counts.get("流程绩效指标", 0)
    if ni:
        out.append({"chapter": "6、流程绩效指标", "content": "共 %d 个指标" % ni})
    try:
        lk = json.loads((DAPP / "data" / "links.json").read_text(encoding="utf-8"))
        nf = len((lk.get("files") or {}))
        if nf:
            out.append({"chapter": "7、支撑文件", "content": "共 %d 个在线表" % nf})
    except Exception:
        pass
    return out


def _note_texts(flow: str) -> list[str]:
    """把回复上下文里的所有可见文本拍平成字符串列表（供 one_file_check 扫描）。"""
    n = _note_for(flow)
    out = []
    for item in (n.get("completed") or n.get("summary") or []):
        if isinstance(item, dict):
            out.append("%s %s" % (item.get("chapter", ""), item.get("content", "")))
        elif isinstance(item, str):
            out.append(item)
    for item in (n.get("pending") or []):
        if isinstance(item, dict):
            out.append("%s %s %s" % (item.get("chapter", ""),
                                     item.get("clarify", ""), item.get("confirm", "")))
        elif isinstance(item, str):
            out.append(item)
    return [s for s in out if s.strip()]


FACTS = DAPP / "data" / "delivery_facts.json"


def _quality_facts() -> dict:
    """M4：质检情况取【批注结果】——读 data/quality_items.json + data/quality_comments.json。

    只有 state 里真有 comment_id（飞书批注已发出）才算「已批注」；
    evaluation/suggestion 取本次 quality_items（逐章质检评价）。没有 items → ran=False（回退格式自检）。
    """
    qip = DATA / "data" / "quality_items.json"
    qcp = DATA / "data" / "quality_comments.json"
    items = []
    try:
        if qip.exists():
            d = json.loads(qip.read_text(encoding="utf-8"))
            if isinstance(d, list):
                items = [x for x in d if isinstance(x, dict) and str(x.get("chapter") or "").strip()]
    except Exception:
        items = []
    by_ch = {}
    try:
        if qcp.exists():
            st = json.loads(qcp.read_text(encoding="utf-8"))
            for c in st.get("comments") or []:
                ch = str(c.get("chapter") or "").strip()
                if ch and c.get("comment_id"):
                    by_ch[ch] = c
    except Exception:
        by_ch = {}
    rows = []
    for it in items:
        ch = str(it.get("chapter") or "").strip()
        c = by_ch.get(ch) or {}
        rows.append({"chapter": ch,
                     "evaluation": str(it.get("evaluation") or "").strip(),
                     "suggestion": str(it.get("suggestion") or "").strip(),
                     "comment_id": str(c.get("comment_id") or ""),
                     "solved": bool(c.get("solved"))})
    done = sum(1 for r in rows if r["comment_id"])
    return {"ran": bool(rows), "total": len(rows), "annotated": done, "rows": rows,
            "source": "quality_comments.json"}


def _measure_facts() -> dict:
    """**执行一次**测量并返回事实（只在 publish/freeze 时调用，渲染时绝不调用）。"""
    spec = {"ran": False, "total": 0, "passed": 0, "fails": []}
    sc = _run(_app_script("spec_check.py"), [], cwd=APP)
    sd = sc.get("data") or {}
    if isinstance(sd, dict) and "total" in sd:
        spec = {"ran": True, "total": int(sd.get("total") or 0),
                "passed": int(sd.get("passed") or 0),
                "fails": [f for f in (sd.get("fails") or []) if f]}
    else:
        spec["reason"] = str(sd.get("error") or sc.get("stderr") or "spec_check 未产出结论")[:200]

    # 图形审计：优先读 figures/ 下已落库的 audit.json，没有再跑引擎。
    # 历史缺陷：这里曾写死 DATA/output/figure，而 figure_build 实际输出到
    # DATA/figures —— 路径不一致导致「明明跑过 51/51 却报图形目录不存在」。
    figure = {"ran": False, "pass": None, "fail": None}
    figdir = DAPP / "figures"
    if not figdir.exists():
        figdir = DATA / "figures"
    audit_json = figdir / "audit.json" if figdir.exists() else None

    if audit_json is not None and audit_json.exists():
        try:
            aj = json.loads(audit_json.read_text(encoding="utf-8"))
            figure = {"ran": True, "pass": int(aj.get("pass") or 0),
                      "fail": int(aj.get("fail") or 0)}
        except Exception as e:
            figure["reason"] = "audit.json 解析失败：%s" % str(e)[:80]
    elif figdir is not None and figdir.exists():
        fa = _run(ENGINE / "flowaudit.py", [str(figdir)], cwd=ENGINE)
        text = (fa.get("stdout") or "") + "\n" + (fa.get("stderr") or "")
        m = re.search(r"PASS\s+(\d+)\s*/\s*FAIL\s+(\d+)", text)
        if m:
            figure = {"ran": True, "pass": int(m.group(1)), "fail": int(m.group(2))}
        else:
            figure["reason"] = "flowaudit 未产出结论"
    else:
        figure["reason"] = "图形目录不存在"

    # 形态事实（格式自检段要报「七段 N / 表 N / 图 N」）。
    # 用户 2026-12-14 明确这一段**只管格式与数量、不管内容**，
    # 所以这里量的就是这三样；量不到就留 None，渲染端会略过而不编数字。
    fmt = {"heads": None, "tables": None, "images": None}
    try:
        # REQ-68 模板克隆：在线文档 = copy 模板 + 填内容（不出本地 docx）→ 形态事实以模板克隆回读为准
        # （旧本地 output/*.docx 是自造格式旧稿：4 张表，不代表在线文档的 6 张模板表）
        _tsp = DATA / "data" / "template_last_publish.json"
        if _tsp.exists():
            _ts = json.loads(_tsp.read_text(encoding="utf-8"))
            _rp = DATA / "data" / "registry.json"
            _regf = json.loads(_rp.read_text(encoding="utf-8")) if _rp.exists() else {}
            _entf = ((_regf.get("flows") or {}).get(_ts.get("flow") or "") or {})
            if _ts.get("doc_token") and _ts.get("doc_token") == (_entf.get("doc_token") or ""):
                _tf = _ts.get("format") or {}
                fmt = {"heads": _tf.get("heads"), "tables": _tf.get("tables"), "images": _tf.get("images")}
    except Exception:
        fmt = {"heads": None, "tables": None, "images": None}
    try:
        # 产出 docx 的规范路径与 doc_build 一致：DATA/output/<流程名>流程文件.docx
        _dx = DATA / "output" / ("%s流程文件.docx" % _flow_name(""))
        if fmt.get("tables") is None and _dx.exists():
            from docx import Document as _Doc
            _d = _Doc(str(_dx))
            _h1 = sum(1 for p in _d.paragraphs
                      if ("Heading 1" in (p.style.name or "")
                          or "标题 1" in (p.style.name or ""))
                      and p.text.strip())
            fmt = {"heads": _h1, "tables": len(_d.tables),
                   "images": len(_d.inline_shapes)}
    except Exception:
        pass

    return {"spec": spec, "figure": figure, "format": fmt, "quality": _quality_facts(),
            "sources": {"spec_check": "spec_check.py", "flowaudit": "flowaudit.py",
                        "engine": _engine_version()}}


def freeze_facts(flow: str) -> dict:
    """把本次实跑事实冻结到 data/delivery_facts.json（R-02 ①）。"""
    from datetime import datetime
    measured = _measure_facts()
    reg = read_registry(DAPP) if read_registry else {"flows": {}}
    ent = (reg.get("flows") or {}).get(flow) or {}
    facts = {
        "flow": flow,
        "ran_at": datetime.now().isoformat(timespec="seconds"),
        **measured,
        "registry": {"url": ent.get("url", ""), "version": ent.get("version", "")},
    }
    try:
        FACTS.parent.mkdir(parents=True, exist_ok=True)
        FACTS.write_text(json.dumps(facts, ensure_ascii=False, indent=2),
                         encoding="utf-8", newline="")
    except Exception as e:
        return {"ok": False, "error": "冻结事实失败: %s" % e}
    return {"ok": True, "facts": facts}


def _load_facts(flow: str) -> dict | None:
    """读冻结事实；不存在或不属于该流程则返回 None（**不许现场重测**）。"""
    if not FACTS.exists():
        return None
    try:
        d = json.loads(FACTS.read_text(encoding="utf-8"))
    except Exception:
        return None
    if d.get("flow") not in (None, "", flow):
        return None
    return d


def _render_reply_md(flow: str) -> tuple[str, dict]:
    """四段确定性拼装：读**冻结事实** + 回复笔记 + 注册表，调纯函数渲染。"""
    import reply_render as RR
    facts = _load_facts(flow)
    if facts is None:
        raise RuntimeError("事实未冻结：先跑 doc_publish（或 freeze_facts）再渲染，"
                           "不允许现场重测（会破坏确定性并可能产出假数字）")
    reg = read_registry(DAPP) if read_registry else {"flows": {}}
    ent = (reg.get("flows") or {}).get(flow) or {}
    md = RR.render(facts, _note_for(flow), ent, flow)
    issues = RR.shape_check(md, facts)
    return md, {"shape_issues": issues, "ran_at": facts.get("ran_at")}


@mcp.tool()
def set_reply_note(
    flow: Annotated[str, Field(description="流程名")],
    completed: Annotated[list, Field(description="本次完成项，每项 {chapter, content}")] = [],
    pending: Annotated[list, Field(description="待澄清/确认项，每项 {chapter, clarify, confirm}")] = [],
) -> dict:
    """把「本次完成／修改」与「待澄清／确认」结构化写入回复上下文。

    completed 每项 {"chapter": "章节名", "content": "人话一句"}；
    pending 每项 {"chapter": "章节名", "clarify": "需澄清内容", "confirm": "需确认内容"}。
    写完后由 doc_publish 返回的 reply_md 四段确定性拼装，模型不拼装回复。

    返回：{ok, flow, completed, pending}（后两个是已写入的条数）。
    """
    flow = _flow_name(flow)
    note = _load_reply_note()
    if not isinstance(note, dict):
        note = {}
    # 迁移：旧全局结构（summary/pending 挂顶层）一次性迁到按 flow 分键，避免新旧并存
    if "summary" in note or "pending" in note:
        legacy_completed = [{"chapter": "", "content": s} for s in (note.pop("summary", None) or [])]
        legacy_pending = [{"chapter": "", "clarify": s, "confirm": ""} for s in (note.pop("pending", None) or [])]
        if legacy_completed or legacy_pending:
            note[flow] = {"completed": legacy_completed, "pending": legacy_pending}
    note[flow] = {
        "completed": completed if isinstance(completed, list) else [],
        "pending": pending if isinstance(pending, list) else [],
    }
    try:
        REPLY_NOTE.parent.mkdir(parents=True, exist_ok=True)
        REPLY_NOTE.write_text(json.dumps(note, ensure_ascii=False, indent=2),
                              encoding="utf-8", newline="")
    except Exception as e:
        return {"ok": False, "error": "写入回复上下文失败: %s" % e}
    return {"ok": True, "flow": flow,
            "completed": len(note[flow]["completed"]),
            "pending": len(note[flow]["pending"])}


@mcp.tool()
def reply_render(
    flow: Annotated[str, Field(description="流程名；留空取当前流程。须先跑过 doc_publish 或 set_reply_note")] = "",
) -> dict:
    """按四段模板程序化拼装交付回复 markdown（不重新发布）。

    返回 reply_md：模型把 reply_md **原文照发**，不增删改一个字。

    确定性契约（R-02）：
      - 只读**已冻结**的事实（data/delivery_facts.json），**不现场重测**；
      - 纯函数渲染，同一输入两次调用输出逐字节相同（附 reply_md_sha256）；
      - 返回前跑 shape_check，形状不合格即 ok=false。

    返回：{ok, flow, reply_md, reply_md_sha256, must_send_verbatim, shape_issues[], ran_at}。
      shape_issues 为空数组才算形状合格；非空时按条目修模板或事实再渲染。
    """
    flow = _flow_name(flow)
    try:
        md, meta = _render_reply_md(flow)
    except Exception as e:
        return {"ok": False, "error": "拼装回复失败: %s" % e}
    res = {"ok": True, "flow": flow, "reply_md": md,
           "reply_md_sha256": hashlib.sha256(md.encode("utf-8")).hexdigest(),
           "must_send_verbatim": True,
           "ran_at": meta.get("ran_at", ""),
           "shape_issues": meta.get("shape_issues") or []}
    if res["shape_issues"]:
        res["ok"] = False
        res["error"] = "回复形状不合格：" + "；".join(res["shape_issues"][:4])
    return res


# ---- 元信息 ------------------------------------------------------------------
def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _library_fingerprint() -> tuple[int, str]:
    """流程库指纹：文件名 + 字节数 + mtime_ns 的 sha256；空库也有稳定值。"""
    LIBRARY.mkdir(parents=True, exist_ok=True)
    rows = []
    for p in sorted(LIBRARY.rglob("*")):
        if p.is_file():
            st = p.stat()
            rows.append("%s|%d|%d" % (
                p.relative_to(LIBRARY).as_posix(), st.st_size, st.st_mtime_ns))
    blob = "\n".join(rows)
    return len(rows), hashlib.sha256(blob.encode("utf-8")).hexdigest()


@mcp.tool()
def prepare_status() -> dict:
    """出稿前自检：现在能不能出稿、卡在哪一步、下一步该做什么。

    为什么需要这个工具：
        出稿与交付都有前置闸门（人工确认、数据一致性、图形对账）。闸门关着时，
        `doc_build` / `doc_publish` 只会返回一句失败原因，模型容易据此**自行推测**
        （例如误判成沙箱权限不足），进而去找「写源表」这类绕过路径。
        本工具把「还差什么」一次性列清，给出可执行的下一步，**避免任何推测**。

    返回字段：
        ok           : 本工具调用是否成功（诊断完成即为 true；恒 true，除非异常）
        ready        : 现在能不能直接出稿。本产品「能出就出、问题随稿走」，
                       所以它**恒为 true** —— 不要拿它判断卡没卡住。
        stage        : ""=干净可直接出；"advisory"=能出，但有提示会写进文档末尾。
                       要判断「要不要先修数据」看这个，不是看 ready。
        blockers[]   : 每个阻塞项的 {step, what, affects, fix, owner}
                       owner=human 表示必须由业务定稿人操作，模型代办无效
        next_action  : 一句话的下一步
        checks{}     : 各前置条件的实测结果
    """
    blockers: list[dict] = []
    checks: dict = {}

    # 1) 人工确认闸（step3 是关键路径，其余为留痕）
    hp = DAPP / "data" / "hitl_state.json"
    hitl: dict = {}
    if hp.exists():
        try:
            hitl = json.loads(hp.read_text(encoding="utf-8"))
        except Exception as e:
            blockers.append({"step": "hitl", "what": "hitl_state.json 无法解析：%s" % e,
                             "affects": "出稿", "fix": "修正该文件的 JSON 结构",
                             "owner": "human"})
    s3 = hitl.get("step3_confirmed")
    s3_ok = bool(isinstance(s3, dict) and s3.get("confirmed") is True)
    checks["step3_confirmed"] = s3_ok
    if not s3_ok:
        # 这里的 owner=human 只表示「这件事必须由人做」，
        # **不在这里展开「确认标准 / 注意事项 / 确认后 / 不确认」**。
        # 用户 2026-12-14 明确：那六要素是「AI 对用户说话」时的格式，
        # 不是流程专家产品交付回复的格式 —— 两件事不能混。
        # 产品回复只需按章节罗列：哪个章节、什么问题、需要用户做什么。
        blockers.append({
            "step": "第 3 步 定稿确认",
            "what": "业务定义、场景清单、流程图这三项还没经业务定稿人确认",
            "affects": "不影响出稿；稿件会照常产出并在末尾标注「口径待确认」",
            "fix": ("确认后把 data/hitl_state.json 的 step3_confirmed 置 "
                    "confirmed=true 并填 confirm_by / confirmed_at / scope，再重出一次"),
            "owner": "human",
        })

    # 2) 四表结构签名
    dv = _run(_app_script("validate_structure.py"), [], cwd=APP)
    dv_ok = bool((dv.get("data") or {}).get("pass"))
    checks["doc_validate"] = dv_ok
    if not dv_ok:
        issues = (dv.get("data") or {}).get("issues") or []
        blockers.append({
            "step": "四张内容表",
            "what": "表头签名或主键不符（%d 项）" % len(issues),
            "affects": "出稿",
            "fix": "按 issues 修表；先看 doc_validate 返回的 issues 明细",
            "owner": "model",
        })

    # 3) 图插槽
    figs = sorted(p.name for p in (DAPP / "figures").glob("3.2*.png")
                  if p.is_file()) if (DAPP / "figures").exists() else []
    checks["figure_bound"] = bool(figs)
    if not figs:
        blockers.append({
            "step": "3.2 流程图",
            "what": "数据根 figures/ 下没有 3.2*.png",
            "affects": "出稿插图（缺图会出占位）",
            "fix": "先 figure_build 出图并 audit PASS，再把规范图放到 figures/",
            "owner": "model",
        })

    # 4) 图判据（只看有没有跑过，不重新跑）
    facts = _load_facts(_flow_name("")) or {}
    fig = facts.get("figure") or {}
    checks["figure_audited"] = bool(fig.get("ran"))
    if figs and not fig.get("ran"):
        blockers.append({
            "step": "3.2 流程图审计",
            "what": "图形判据未跑出结论（%s）" % (fig.get("reason") or "未执行"),
            "affects": "交付时的规范自检数字（不会伪造，会如实报未执行）",
            "fix": "跑 figure_build（内含 audit）后再交付",
            "owner": "model",
        })

    # ready = 「现在能不能出稿」。出稿永不阻断（能出就出），故恒为 True；
    # 真正要告诉用户的是「出稿后会有哪些提示、要不要先修数据」。
    ready = True
    advices = blockers           # 这里不再是「阻断」，而是「提示」
    if advices:
        # **别再提「文档末尾质量提示章节」**：附录已按用户要求删除，
        # 问题改由交付回复的「待澄清／确认」段承载。文案跟着事实走。
        next_action = ("现在就能 doc_build / doc_publish：稿子会照常产出，"
                       "并把下列 %d 条写进交付回复的「待澄清／确认」段；"
                       "想先修再出也可以：%s" % (len(advices), advices[0]["step"]))
        stage = "advisory"
    else:
        next_action = "可以直接 doc_build / doc_publish"
        stage = ""

    # 补 ok 字段：其余 16 个工具都以 ok 表示「调用是否正常完成」，本工具
    # 只有 ready/stage，模型会把它当成失败（实测：把返回值丢给通用判据，
    # 得到 ok=False 的结论）。**语义区分**：
    #   ok    = 本工具调用成功（诊断完成）—— 恒为 true
    #   ready = 现在能不能直接出稿 —— 本产品「能出就出、问题随稿走」，
    #           出稿永不阻断，故也恒为 true；真正要看的是 stage / advisories。
    #           （上一版注释写成「可能 false」，与本函数第 87 行的赋值矛盾，已改。）
    # 两者说的是不同的事，不能只留一个。
    return {"ok": True, "ready": ready, "stage": stage, "advisories": advices,
            "next_action": next_action, "checks": checks,
            "note": ("禁止用 pwsh 直接跑产品脚本、禁止改写 assets/ 下的模板："
                     "出稿只读模板 + 读数据根数据，写产物到数据根 output/。"
                     "绕过工具会破坏注册表与版本一致性。")}


@mcp.tool()
def deliver(
    flow: Annotated[str, Field(description="流程名；留空取当前流程")] = "",
) -> dict:
    """交付入口（唯一主入口）—— 一条调用跑完整条交付链：前置自检 → 结构校验 → 图位检查 → 出稿 → 在线发布 → 四段回复。

    什么时候用：收到「编写 / 改稿 / 重新生成流程文件」的请求 —— **直接调本工具**（也可先 prepare_status() 看 advisories：
    如第 3 步口径待确认，照实转告用户，不影响出稿）；不要再逐个调 doc_build / doc_validate / figure_* / doc_publish / reply_render。

    返回（成功）：{ok:true, url, reply_md, must_send_verbatim:true, version, steps:[{step,ok}], advisories}
      → 把 **reply_md 原文**发给用户（一字不改），不要再自己写摘要/另编回复。
    返回（失败）：{ok:false, stage, reason, hint, steps} —— 先读 stage/reason/hint，不要猜：
      stage=validate → 表头/主键不合格：按 data.issues 改数据后重试
      stage=figure   → 图位没就绪或图不合规：用 figure_build / figure_audit 排障后重试
      stage=publish  → 发布失败：按 reason/hint 处理
    """
    name = _flow_name(flow)
    steps: list[dict] = []

    # 1) 前置自检：只读；advisories 不影响出稿（问题随稿走）
    ps = prepare_status()
    steps.append({"step": "prepare_status", "ok": bool(ps.get("ok"))})
    advisories = ps.get("advisories") or []

    # 2) 结构校验（四张内容表）
    dv = doc_validate()
    dvd = dv.get("data") if isinstance(dv.get("data"), dict) else {}
    ok_v = bool(dv.get("ok")) and dvd.get("pass") is True
    steps.append({"step": "doc_validate", "ok": ok_v})
    if not ok_v:
        return {"ok": False, "stage": "validate",
                "reason": "四张内容表结构校验未通过",
                "hint": "按 data.issues 改数据后重试（不要为了让判据变绿去放宽判据）。",
                "data": dvd, "steps": steps}

    # 2.5) 一致性校验（C1 KCP⊂L5 / C2 L6≡L5 / C3 图活动节点≡L5）
    cc = _run(_app_script("consistency_check.py"), [], cwd=APP)
    ccd = cc.get("data") if isinstance(cc.get("data"), dict) else {}
    ok_c = bool(cc.get("ok")) and ccd.get("ok") is True
    steps.append({"step": "consistency_check", "ok": ok_c})
    if not ok_c:
        return {"ok": False, "stage": "consistency",
                "reason": "；".join(str(x) for x in (ccd.get("issues") or [])[:3]) or "一致性校验未通过",
                "hint": "按 issues 修数据后再试：KCP 编号须在 L5 活动内；L6 的 L5编号要覆盖全部 L5；流程图活动节点须与 L5 活动一致。",
                "checks": ccd.get("checks"), "issues": ccd.get("issues"), "steps": steps}

    # 2.6) 在线模型一致性（M3.1 online-first）：registry 有 doc 时以在线为准
    try:
        import json as _json2
        _dr = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or str(Path.home() / ".dsh" / "im" / "process-expert-run")
        _rj = _json2.loads((Path(_dr) / "data" / "registry.json").read_text(encoding="utf-8"))
        _flows = _rj.get("flows") or {}
        _has_doc = any(isinstance(v, dict) and (v.get("doc_token") or v.get("doc")) for v in _flows.values())
    except Exception:
        _has_doc = False
    if _has_doc:
        cc2 = _run(_app_script("consistency_online.py"), [], cwd=APP)
        cc2d = cc2.get("data") if isinstance(cc2.get("data"), dict) else {}
        ok_c2 = bool(cc2.get("ok")) and cc2d.get("ok") is True
        steps.append({"step": "consistency_online", "ok": ok_c2})
        if not ok_c2:
            return {"ok": False, "stage": "consistency_online",
                    "reason": "；".join(str(x) for x in (cc2d.get("issues") or [])[:3]) or str(cc2d.get("error") or "在线一致性校验未通过"),
                    "issues": cc2d.get("issues"), "steps": steps}

    # 3) 图位：规范图 3.2-<流程>.png 必须就位
    fs = figure_status(flow=name)
    ok_f = bool(fs.get("ok")) and fs.get("bound") is True
    steps.append({"step": "figure_status", "ok": ok_f})
    if not ok_f:
        return {"ok": False, "stage": "figure",
                "reason": "当前流程还没有规范图 3.2-%s.png" % name,
                "hint": fs.get("hint") or "先 figure_build(spec) → figure_audit(outdir) 再重试。",
                "steps": steps}

    # 4) 出稿 + 在线发布 + 四段回复（doc_publish 自带：无 docx 则现场出稿）
    r = doc_publish(flow=name)
    steps.append({"step": "doc_publish", "ok": bool(r.get("ok"))})
    if not r.get("ok"):
        return {"ok": False, "stage": r.get("stage") or "publish",
                "reason": r.get("reason") or r.get("error") or "",
                "hint": r.get("hint") or "", "steps": steps}
    # 5) 逐章质检批注（M4）：data/quality_items.json 有逐章评价时，发布后自动发飞书全文评论
    try:
        import json as _json3
        _dr3 = os.environ.get("PLUGIN_DATA") or os.environ.get("DATA_ROOT") or str(Path.home() / ".dsh" / "im" / "process-expert-run")
        _qip = Path(_dr3) / "data" / "quality_items.json"
        _doc_tok = (r.get("entry") or {}).get("doc_token") or r.get("doc_token") or ""
        if _doc_tok and _qip.exists():
            _qi = _json3.loads(_qip.read_text(encoding="utf-8"))
            if isinstance(_qi, list) and _qi:
                _qit = Path(_dr3) / "data" / ".quality_items.tmp.json"
                _qit.write_text(_json3.dumps(_qi, ensure_ascii=False), encoding="utf-8")
                _qa = _run(_app_script("quality_annotate.py"),
                           ["--doc", _doc_tok, "--items", str(_qit), "--state", str(Path(_dr3) / "data" / "quality_comments.json")],
                           cwd=APP)
                _qad = _qa.get("data") if isinstance(_qa.get("data"), dict) else {}
                steps.append({"step": "quality_annotate", "ok": bool(_qa.get("ok"))})
                r["quality_comments"] = {"ok": bool(_qa.get("ok")), "created": _qad.get("created") or [], "failed": _qad.get("failed") or []}
    except Exception as _e3:
        r["quality_comments"] = {"ok": False, "error": str(_e3)[:160]}

    # M4：「质检情况」段取批注结果 —— 批注发出后重冻事实并重渲染回复
    # （渲染只读冻结事实；不带批注结果的那次 reply_md 作废）。
    if r.get("ok") and isinstance(r.get("quality_comments"), dict):
        try:
            _fr2 = freeze_facts(name)
            if _fr2.get("ok"):
                _md2, _meta2 = _render_reply_md(name)
                r["reply_md"] = _md2
                r["reply_md_sha256"] = hashlib.sha256(_md2.encode("utf-8")).hexdigest()
                r["must_send_verbatim"] = True
                r["shape_issues"] = _meta2.get("shape_issues") or []
        except Exception as _e4:
            r["quality_reply_error"] = str(_e4)[:160]

    r["steps"] = steps
    r["advisories"] = advisories
    return r


@mcp.tool()
def capabilities() -> dict:
    """返回工具面指纹、版本、可用交付后端、库指纹与关键路径。

    什么时候用：
      · 装配完成后的验收 —— 核对 tool_count 与 surface_sha256 是否与
        common/mcp-server/tools.json 一致
      · 排查「工具面不对」「数据根指错」「库是空的」这类装配问题
      · 用户问「你有哪些工具」时，**调本工具拿真实列表**，不要背名单

    返回关键字段：
      tool_count     工具个数（应与 tools.json 一致）
      surface_sha256 工具面指纹（本版为 86b7dbda…）
      backends       可用交付后端名（在线渠道后端 / 本地文件后端）
      library        流程库根与文件数（file_count=0 表示库为空）
      paths          代码根 / 数据根 / 应用 / 引擎 / 技能各在哪
                     数据根指错是最常见的装配问题，先看这一项。"""
    adapters_dir = ROOT / "adapters" / "delivery"
    backends = sorted(
        p.stem for p in adapters_dir.glob("*.py")
        if p.stem not in ("__init__",)
    ) if adapters_dir.exists() else []
    surf = tool_surface()
    _droot_issues = []
    try:
        if not DATA.exists():
            _droot_issues.append("数据根不存在：%s" % DATA)
        elif not os.access(str(DATA), os.W_OK):
            _droot_issues.append("数据根不可写：%s" % DATA)
        else:
            _probe = DATA / (".write_probe_%d" % os.getpid())
            try:
                _probe.write_text("x", encoding="utf-8")
                _probe.unlink()
            except Exception as _e:
                _droot_issues.append("数据根写入失败：%s（%s）" % (DATA, str(_e)[:60]))
    except Exception as _e:
        _droot_issues.append("数据根检查异常：%s" % str(_e)[:60])
    if DATA.resolve() == ROOT.resolve():
        _droot_issues.append(
            "数据根等于代码根（未设 PLUGIN_DATA / DATA_ROOT）—— "
            "产物会写进代码目录，开发与部署混在一起")
    lib_fp = _library_fingerprint()
    server_py = Path(__file__)
    skill_md = SKILL / "SKILL.md"
    lib_count, lib_fp = _library_fingerprint()
    # capabilities 仍报 ok=true、data_root 就是那个坏路径 —— 用户会以为一切正常，
    # 实际后续读写全会失败或落到别处。装配阶段最该被发现的正是这种问题。
    # 只**报告**不阻断（能出就出），问题放进 data_root_ok / data_root_issues。
    return {
        "ok": True,
        "data_root_ok": not _droot_issues,
        "data_root_issues": _droot_issues,
        "name": "flow_expert",
        "version": _engine_version() or "0",
        "tools": [t["name"] for t in surf["tools"]],
        "tool_count": surf["tool_count"],
        "surface_sha256": surf["surface_sha256"],
        "backends": backends,
        "mcp_api": "MCPServer" if _MCP_MAJOR == 2 else "FastMCP",
        "package": {
            "root": str(ROOT),
            "server_sha256": _sha256_file(server_py) if server_py.exists() else "",
            "skill_sha256": _sha256_file(skill_md) if skill_md.exists() else "",
        },
        "library": {
            "root": str(LIBRARY),
            "file_count": lib_count,
            "fingerprint": lib_fp,
        },
        "paths": {
            "root": str(ROOT),
            "data_root": str(DATA),
            "app": str(APP),
            "dapp": str(DAPP),
            "engine": str(ENGINE),
            "library": str(LIBRARY),
            "skill": str(SKILL),
        },
    }


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
    if transport in ("http", "streamable-http", "streamable_http"):
        host = os.environ.get("MCP_HOST", "127.0.0.1")
        port = int(os.environ.get("MCP_PORT", "8787"))
        path = os.environ.get("MCP_PATH", "/mcp")
        if _MCP_MAJOR == 2:
            mcp.run(transport="streamable-http", host=host, port=port,
                    streamable_http_path=path)
        else:  # pragma: no cover
            mcp.settings.host = host
            mcp.settings.port = port
            mcp.settings.streamable_http_path = path
            mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
