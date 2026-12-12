#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP 连接器探针：按客户端真实启动参数做 stdio 握手 + 任务型取证。

为什么不用「读源码」「看进程在跑」当验收：
  * 进程起来 ≠ 工具可用；工具列出来 ≠ 数据根接对。
  * 本探针走完整的 initialize → tools/list → tools/call，并用业务指纹
    （库根路径、库文件数、库指纹、server.py sha256、工具面 sha256）判定。

用法（库）：
    from probe import run_probe
    res = run_probe(command, args, env={"PROCESS_ROOT": r"C:\\...\\flow-expert"},
                    expected={"tool_count": 14, "surface_sha256": "...",
                              "root": r"C:\\...\\flow-expert"},
                    mutate=True)

用法（CLI）：
    python common/mcp-server/probe.py --command <python.exe> --arg <server.py> \
        --env PROCESS_ROOT=<root> --mutate --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

PROTOCOL = "2025-06-18"
DEFAULT_TIMEOUT = 60
ENV_KEEP = (
    "SystemRoot", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH",
    "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOME",
)


class ProbeError(RuntimeError):
    pass


class Stdio:
    """极简 MCP stdio 客户端：一行一条 JSON-RPC。"""

    def __init__(self, command: str, args: list[str], env: dict, cwd: str,
                 timeout: int = DEFAULT_TIMEOUT):
        self.timeout = timeout
        self.proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=cwd, env=env, bufsize=0,
        )
        self.q: queue.Queue = queue.Queue()
        self.err: list[str] = []
        self._id = 0
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_out(self) -> None:
        for line in self.proc.stdout:
            if line:
                self.q.put(line)
        self.q.put(None)

    def _read_err(self) -> None:
        for line in self.proc.stderr:
            try:
                self.err.append(line.decode("utf-8", "replace"))
            except Exception:
                pass

    def _send(self, obj: dict) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def notify(self, method: str, params: dict | None = None) -> None:
        obj = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            obj["params"] = params
        self._send(obj)

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        rid = self._id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method,
                    "params": params or {}})
        deadline = time.time() + self.timeout
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                raise ProbeError("等待 %s 超时；stderr=%s" % (method, self.stderr_tail()))
            try:
                raw = self.q.get(timeout=min(remain, 5))
            except queue.Empty:
                if self.proc.poll() is not None:
                    raise ProbeError("服务进程已退出 rc=%s；stderr=%s" % (
                        self.proc.returncode, self.stderr_tail()))
                continue
            if raw is None:
                raise ProbeError("stdout 关闭 rc=%s；stderr=%s" % (
                    self.proc.returncode, self.stderr_tail()))
            try:
                msg = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                continue
            if msg.get("id") != rid:
                continue  # 通知或别的响应
            if "error" in msg:
                raise ProbeError("%s 返回错误: %s" % (method, msg["error"]))
            return msg.get("result") or {}

    def stderr_tail(self, n: int = 1500) -> str:
        return "".join(self.err)[-n:].strip()

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                self.proc.wait(timeout=10)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except Exception:
                pass


def _tool_payload(result: dict) -> dict:
    """tools/call 的返回可能是 structuredContent，也可能是 JSON 文本。"""
    sc = result.get("structuredContent")
    if isinstance(sc, dict) and sc:
        return sc
    for item in result.get("content") or []:
        if item.get("type") == "text":
            text = item.get("text") or ""
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    return data
            except Exception:
                return {"ok": False, "error": text[:500]}
    return {"ok": False, "error": "空响应"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _library_fingerprint(root: Path) -> tuple[int, str]:
    rows = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            st = p.stat()
            rows.append("%s|%d|%d" % (
                p.relative_to(root).as_posix(), st.st_size, st.st_mtime_ns))
    return len(rows), _sha256_bytes("\n".join(rows).encode("utf-8"))


def _base_env(extra: dict | None) -> dict:
    env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
    for k, v in (extra or {}).items():
        if v is None:
            continue
        env[str(k)] = str(v)
    return env


def run_probe(command: str, args: list[str], env: dict | None = None,
              cwd: str | None = None, timeout: int = DEFAULT_TIMEOUT,
              mutate: bool = False, expected: dict | None = None) -> dict:
    """跑一轮真实握手并返回可失败明细。

    expected 支持：tool_count / tools / surface_sha256 / root / engine_version。
    mutate=True 时额外验证中文往返、拒绝覆盖、两类路径穿越与落盘。
    """
    expected = expected or {}
    workdir = cwd or tempfile.gettempdir()
    checks: list[dict] = []
    problems: list[str] = []
    info: dict = {}

    def ck(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            problems.append("%s: %s" % (name, detail))
        return bool(ok)

    client = None
    probe_path = None
    lib_root = None
    try:
        client = Stdio(command, args, _base_env(env), workdir, timeout=timeout)
        init = client.request("initialize", {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "flow-expert-probe", "version": "1.0"},
        })
        server_info = init.get("serverInfo") or {}
        ck("initialize", bool(server_info.get("name")),
           "server=%s version=%s protocol=%s" % (
               server_info.get("name"), server_info.get("version"),
               init.get("protocolVersion")))
        client.notify("notifications/initialized")

        listed = client.request("tools/list", {})
        tools = listed.get("tools") or []
        names = sorted(t.get("name") for t in tools if t.get("name"))
        info["tools"] = names
        info["tool_count"] = len(names)

        exp_count = expected.get("tool_count")
        exp_tools = expected.get("tools")
        ck("tools/list", bool(names), "count=%d" % len(names))
        if exp_count is not None:
            ck("tool_count", len(names) == int(exp_count),
               "live=%d expected=%s" % (len(names), exp_count))
        if exp_tools:
            missing = sorted(set(exp_tools) - set(names))
            extra = sorted(set(names) - set(exp_tools))
            ck("tool_names", not missing and not extra,
               "missing=%s extra=%s" % (missing, extra))

        bad_schema = []
        for t in tools:
            schema = t.get("inputSchema") or {}
            if not isinstance(schema, dict) or schema.get("type") != "object":
                bad_schema.append(t.get("name"))
        ck("tool_schema", not bad_schema,
           "非 object schema: %s" % (bad_schema or "无"))

        caps = _tool_payload(client.request("tools/call", {
            "name": "capabilities", "arguments": {},
        }))
        info["capabilities"] = caps
        ck("capabilities", bool(caps.get("ok")),
           "tool_count=%s version=%s" % (caps.get("tool_count"), caps.get("version")))
        ck("surface_sha256",
           bool(caps.get("surface_sha256"))
           and (not expected.get("surface_sha256")
                or caps.get("surface_sha256") == expected["surface_sha256"]),
           "live=%s expected=%s" % (
               str(caps.get("surface_sha256"))[:16],
               str(expected.get("surface_sha256"))[:16]))
        ck("tool_count_consistent", caps.get("tool_count") == len(names),
           "capabilities=%s tools/list=%s" % (caps.get("tool_count"), len(names)))
        if expected.get("engine_version"):
            ck("engine_version", caps.get("version") == expected["engine_version"],
               "live=%s expected=%s" % (caps.get("version"), expected["engine_version"]))

        exp_root = expected.get("root")
        live_root = ((caps.get("package") or {}).get("root")
                     or (caps.get("paths") or {}).get("root") or "")
        if exp_root:
            same = os.path.normcase(os.path.abspath(live_root)) == \
                os.path.normcase(os.path.abspath(str(exp_root)))
            ck("process_root", same, "live=%s expected=%s" % (live_root, exp_root))
        server_sha = (caps.get("package") or {}).get("server_sha256") or ""
        if exp_root:
            local_server = Path(exp_root) / "common" / "mcp-server" / "server.py"
            if local_server.exists():
                ck("server_sha256", server_sha == _sha256_bytes(local_server.read_bytes()),
                   "live=%s local=%s" % (server_sha[:16],
                                         _sha256_bytes(local_server.read_bytes())[:16]))

        lib = caps.get("library") or {}
        lib_root = Path(lib.get("root") or ((caps.get("paths") or {}).get("library") or ""))
        if str(lib_root):
            lib_root.mkdir(parents=True, exist_ok=True)
            local_count, local_fp = _library_fingerprint(lib_root)
            ck("library_fingerprint",
               lib.get("file_count") == local_count and lib.get("fingerprint") == local_fp,
               "live=%s/%s local=%d/%s" % (
                   lib.get("file_count"), str(lib.get("fingerprint"))[:16],
                   local_count, local_fp[:16]))

        listed_docs = _tool_payload(client.request("tools/call", {
            "name": "list_process_docs", "arguments": {},
        }))
        if str(lib_root):
            ck("list_process_docs",
               listed_docs.get("ok") and listed_docs.get("count") == local_count,
               "tool=%s local=%d" % (listed_docs.get("count"), local_count))

        if mutate and str(lib_root):
            rel = ".probe/%s.md" % uuid.uuid4().hex
            probe_path = lib_root / rel
            text = "中文往返测试：流程专家 ✅\n第二行：图与文同源。"
            w = _tool_payload(client.request("tools/call", {
                "name": "write_process_doc",
                "arguments": {"path": rel, "content": text},
            }))
            ck("write_chinese", bool(w.get("ok")) and w.get("bytes") == len(text.encode("utf-8")),
               "bytes=%s expected=%d" % (w.get("bytes"), len(text.encode("utf-8"))))
            ck("write_on_disk", probe_path.is_file()
               and probe_path.read_bytes() == text.encode("utf-8"),
               "path=%s" % probe_path)

            r = _tool_payload(client.request("tools/call", {
                "name": "read_process_doc", "arguments": {"path": rel},
            }))
            ck("read_chinese", r.get("ok") and r.get("content") == text,
               "bytes=%s" % (len((r.get("content") or "").encode("utf-8"))))

            again = _tool_payload(client.request("tools/call", {
                "name": "write_process_doc",
                "arguments": {"path": rel, "content": "x"},
            }))
            ck("refuse_overwrite", not again.get("ok") and "已存在" in str(again.get("error")),
               str(again.get("error"))[:120])

            rel_escape = _tool_payload(client.request("tools/call", {
                "name": "read_process_doc", "arguments": {"path": "../../../../etc/passwd"},
            }))
            ck("reject_relative_escape", not rel_escape.get("ok"),
               str(rel_escape.get("error"))[:120])

            abs_path = "C:/Windows/win.ini" if os.name == "nt" else "/etc/passwd"
            abs_escape = _tool_payload(client.request("tools/call", {
                "name": "read_process_doc", "arguments": {"path": abs_path},
            }))
            ck("reject_absolute_escape", not abs_escape.get("ok"),
               str(abs_escape.get("error"))[:120])

            # 出图绑定：审计 PASS 后必须产出规范文件 figures/3.2-<L4>.png
            try:
                sample_spec = Path(cwd) / "tests" / "probes" / "sample_flow.json"
                if sample_spec.exists():
                    fig_out = lib_root / ".probe_fig"
                    fb = _tool_payload(client.request("tools/call", {
                        "name": "figure_build",
                        "arguments": {"spec": str(sample_spec), "outdir": str(fig_out)},
                    }))
                    canon = fb.get("canonical_name") or "3.2-示例流程.png"
                    bound = Path(fb.get("bound") or "")
                    ck("figure_bind", bool(fb.get("ok")) and bound.is_file()
                       and bound.stat().st_size > 10000,
                       "bound=%s pass=%s fail=%s" % (
                           canon, fb.get("audit_pass"), fb.get("audit_fail")))
                    # 规范文件必须在 outdir 下、是文件不是目录
                    canon_out = fig_out / canon
                    ck("figure_canonical", canon_out.is_file(),
                       "outdir=%s" % canon_out)
                    # 收尾：清掉本次出图产生的 common/app/figures 与 library/<L4> 残留
                    app_dir = Path((caps.get("paths") or {}).get("app") or (Path(cwd) / "common" / "app"))
                    try:
                        (app_dir / "figures" / canon).unlink(missing_ok=True)
                    except Exception:
                        pass
                    try:
                        shutil.rmtree(lib_root / fb.get("l4"), ignore_errors=True)
                    except Exception:
                        pass
                    try:
                        shutil.rmtree(fig_out, ignore_errors=True)
                    except Exception:
                        pass
            except Exception as e:
                ck("figure_bind", False, "%s: %s" % (type(e).__name__, e))

            try:
                probe_path.unlink()
                probe_path.parent.rmdir()
            except Exception:
                pass
            ck("probe_cleaned", not probe_path.exists(), str(probe_path))
    except Exception as e:
        import traceback
        detail = "%s: %s" % (type(e).__name__, e)
        if os.environ.get("FLOW_PROBE_DEBUG"):
            detail += "\n" + traceback.format_exc()
        problems.append(detail)
        checks.append({"name": "probe", "ok": False, "detail": detail})
    finally:
        if client is not None:
            info["stderr"] = client.stderr_tail()
            client.close()
        if probe_path is not None and probe_path.exists():
            try:
                probe_path.unlink()
                probe_path.parent.rmdir()
            except Exception:
                pass

    return {
        "ok": not problems,
        "checks": checks,
        "problems": problems,
        "tool_count": info.get("tool_count"),
        "tools": info.get("tools") or [],
        "capabilities": info.get("capabilities") or {},
        "stderr": info.get("stderr", ""),
    }


def probe_data_root(command: str, args: list[str], env: dict | None,
                    cwd: str | None = None,
                    expected_tools: list[str] | None = None) -> dict:
    """反向测试：把 PROCESS_ROOT 指到空目录，工具面不变但库计数必须归零。"""
    import shutil
    empty = Path(tempfile.mkdtemp(prefix="flow-probe-empty-"))
    try:
        e = dict(env or {})
        e["PROCESS_ROOT"] = str(empty)
        res = run_probe(command, args, e, cwd=cwd, mutate=False, expected={
            "root": str(empty),
            "tool_count": len(expected_tools) if expected_tools else None,
            "tools": expected_tools or None,
        })
        caps = res.get("capabilities") or {}
        count = (caps.get("library") or {}).get("file_count")
        live_root = ((caps.get("package") or {}).get("root")
                     or (caps.get("paths") or {}).get("root") or "")
        same_root = os.path.normcase(os.path.abspath(live_root)) == \
            os.path.normcase(os.path.abspath(str(empty)))
        ok = bool(res.get("ok")) and count == 0 and same_root
        return {"ok": ok, "library_file_count": count, "root": str(empty),
                "tool_count": res.get("tool_count"),
                "detail": res.get("problems") or []}
    finally:
        shutil.rmtree(empty, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="流程专家 MCP 连接器探针")
    ap.add_argument("--command", required=True)
    ap.add_argument("--arg", action="append", default=[])
    ap.add_argument("--env", action="append", default=[], metavar="K=V")
    ap.add_argument("--cwd", default=None)
    ap.add_argument("--manifest", default=None, help="common/mcp-server/tools.json，用于比对工具面")
    ap.add_argument("--mutate", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    env = {}
    for item in a.env:
        if "=" in item:
            k, v = item.split("=", 1)
            env[k.strip()] = v
    expected = {}
    if a.manifest:
        m = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
        expected = {
            "tool_count": m.get("tool_count"),
            "tools": [t["name"] for t in m.get("tools") or []],
            "surface_sha256": m.get("surface_sha256"),
            "engine_version": m.get("engine_version"),
        }
        root = env.get("PROCESS_ROOT")
        if root:
            expected["root"] = root
    res = run_probe(a.command, a.arg, env, cwd=a.cwd, mutate=a.mutate,
                    expected=expected)
    if a.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        for c in res["checks"]:
            print("%s %s — %s" % ("PASS" if c["ok"] else "FAIL", c["name"], c["detail"]))
        print("SUMMARY %s（%d 项，FAIL %d）" % (
            "PASS" if res["ok"] else "FAIL", len(res["checks"]),
            sum(1 for c in res["checks"] if not c["ok"])))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
