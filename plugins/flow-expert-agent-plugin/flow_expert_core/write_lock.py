"""Cross-process per-copy write lock for formal author/apply operations.

Prevents two sessions (even with different state_dir values) from writing the
same document concurrently and double-expanding tables.  Locks are keyed by
the doc token and stored in a shared temp directory so separate CLI processes
observe the same lock.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import socket
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

DEFAULT_TTL_SECONDS = 1800


class ConcurrentWriteError(RuntimeError):
    def __init__(self, message: str, info: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.info = dict(info or {})


def copy_lock_key(tokens: Mapping[str, Any]) -> str:
    doc = str(tokens.get("doc") or "").strip()
    if not doc:
        raise ValueError("write lock requires doc token")
    return "doc-" + hashlib.sha256(doc.encode("utf-8")).hexdigest()[:40]


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


class WriteLock:
    def __init__(self, key: str, *, owner: str = "", ttl_seconds: int = DEFAULT_TTL_SECONDS,
                 lock_dir: str | os.PathLike[str] | None = None):
        self.key = key
        self.owner = owner or f"{os.getpid()}-{uuid.uuid4().hex}"
        self.token = uuid.uuid4().hex
        self.ttl_seconds = int(ttl_seconds)
        base = lock_dir or os.environ.get("FLOW_EXPERT_LOCK_DIR") or (
            Path(tempfile.gettempdir()) / "flow-expert-write-locks"
        )
        self.dir = Path(base)
        self.path = self.dir / f"{key}.lock"
        self.acquired = False

    def _is_stale(self, info: dict[str, Any] | None) -> bool:
        if info is None:
            try:
                return (time.time() - self.path.stat().st_mtime) > self.ttl_seconds
            except FileNotFoundError:
                return True
        started = float(info.get("started_at") or 0)
        pid = info.get("pid")
        if time.time() - started > self.ttl_seconds:
            return True
        if isinstance(pid, int) and not _pid_alive(pid):
            return True
        return False

    def acquire(self) -> "WriteLock":
        self.dir.mkdir(parents=True, exist_ok=True)
        for attempt in (0, 1):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                info = _read_lock(self.path)
                if attempt == 0 and self._is_stale(info):
                    try:
                        self.path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                holder = dict(info or {})
                holder.setdefault("lock_path", str(self.path))
                raise ConcurrentWriteError(
                    "同一副本已有写入作业持有锁，拒绝并发写入", holder
                )
            payload = {
                "schema": "flow-expert.write-lock/1.0", "key": self.key,
                "owner": self.owner, "token": self.token, "pid": os.getpid(),
                "host": socket.gethostname(), "started_at": time.time(),
                "ttl_seconds": self.ttl_seconds,
            }
            try:
                os.write(fd, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            finally:
                os.close(fd)
            self.acquired = True
            return self
        raise ConcurrentWriteError("无法获取副本写锁", {"lock_path": str(self.path)})

    def release(self) -> None:
        if not self.acquired:
            return
        info = _read_lock(self.path)
        if info is None or info.get("token") == self.token:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        self.acquired = False

    def __enter__(self) -> "WriteLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
