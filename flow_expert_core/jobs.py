"""Asynchronous job state with per-step persistence, resume and UTF-8 subprocesses
(PRD v4.3 RULE-OPS-01, TC-D13-10).

Design:
* ``JobManager`` stores each job under ``<state_dir>/jobs/<job_id>/job.json``
  (atomic replace + fsync) plus ``events.jsonl`` and ``logs/run.log`` (UTF-8).
* A job is a list of ordered steps.  Each step transition (running/done/failed)
  is written immediately, so an observer polling the status file sees progress
  while the job is still running (not only at the end).
* When a step fails, the job records ``failed`` with the failing stage / step /
  reason / hint, keeps artifacts and completed steps, and can be resumed from
  the failed step without re-executing already completed steps.
* ``run_subprocess_utf8`` forces UTF-8 on child processes (``PYTHONUTF8=1`` and
  ``PYTHONIOENCODING=utf-8``) and writes/reads logs as UTF-8.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

JOB_SCHEMA = "flow.expert.ops.job/1.0"
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class JobError(Exception):
    def __init__(self, stage: str, reason: str, hint: str):
        super().__init__(f"{stage}: {reason}: {hint}")
        self.stage = stage
        self.reason = reason
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "stage": self.stage, "reason": self.reason, "hint": self.hint}


class JobStepError(Exception):
    def __init__(self, reason: str, hint: str = "", *, recoverable: bool = True):
        super().__init__(reason)
        self.reason = reason
        self.hint = hint or "步骤失败：保留已完成产物与 checkpoint，修复后可 resume 从该步骤继续。"
        self.recoverable = recoverable


class JobManager:
    def __init__(self, state_dir: str | os.PathLike[str]):
        self.state_dir = Path(state_dir)
        self.jobs_dir = self.state_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}

    # -- paths / locks ----------------------------------------------------
    def _job_dir(self, job_id: str) -> Path:
        if not _JOB_ID_RE.match(str(job_id or "")):
            raise JobError("jobs", "INVALID_JOB_ID", "job_id 仅允许字母/数字/._-，长度 1..80。")
        return self.jobs_dir / job_id

    def _lock(self, job_id: str) -> "threading.RLock":
        with self._locks_guard:
            if job_id not in self._locks:
                self._locks[job_id] = threading.RLock()
            return self._locks[job_id]

    def _atomic_write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # unique temp name per writer avoids collisions between threads/processes
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_exc: Exception | None = None
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:  # Windows: transient sharing violation with a reader
                last_exc = exc
                time.sleep(0.004 * (attempt + 1))
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        if last_exc is not None:
            raise last_exc

    def _log(self, job_id: str, line: str) -> None:
        p = self._job_dir(job_id) / "logs" / "run.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(f"{now_iso()} {line}\n")

    def _event(self, job_id: str, event: Mapping[str, Any]) -> None:
        p = self._job_dir(job_id) / "events.jsonl"
        rec = dict(event)
        rec.setdefault("at", now_iso())
        with p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _save(self, job: dict[str, Any]) -> None:
        path = self._job_dir(job["job_id"]) / "job.json"
        self._atomic_write(path, json.dumps(job, ensure_ascii=False, indent=2))

    def load(self, job_id: str) -> dict[str, Any]:
        p = self._job_dir(job_id) / "job.json"
        if not p.is_file():
            raise JobError("jobs", "JOB_NOT_FOUND", f"未找到 job {job_id}；检查 state_dir 与 job_id。")
        last_exc: Exception | None = None
        for attempt in range(6):
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except PermissionError as exc:  # transient Windows sharing violation during replace
                last_exc = exc
                time.sleep(0.005 * (attempt + 1))
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                break
        raise JobError("jobs", "JOB_STATE_CORRUPT", f"job.json 无法解析：{type(last_exc).__name__}") from None

    # -- public API -------------------------------------------------------
    def create(self, job_id: str, intent: str, steps: list[Mapping[str, Any]], *,
               meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
        jdir = self._job_dir(job_id)
        if (jdir / "job.json").is_file():
            existing = self.load(job_id)
            return {"ok": True, "created": False, "job": existing}
        if not steps:
            raise JobError("jobs", "NO_STEPS", "job 至少需要一个步骤。")
        norm_steps = []
        for i, s in enumerate(steps, 1):
            key = str(s.get("key") or f"step-{i}")
            norm_steps.append({
                "index": i, "key": key, "stage": str(s.get("stage") or intent or "job"),
                "title": str(s.get("title") or key), "status": "pending", "attempts": 0,
                "started_at": None, "finished_at": None, "duration_ms": None,
                "reason": None, "hint": None, "result": None,
            })
        job = {
            "schema": JOB_SCHEMA, "job_id": job_id, "intent": intent, "status": "queued",
            "created_at": now_iso(), "started_at": None, "finished_at": None,
            "current_stage": intent, "current_step": norm_steps[0]["key"],
            "run_seq": 0, "resume_count": 0, "steps": norm_steps,
            "artifacts": {}, "reason": None, "hint": None, "meta": dict(meta or {}),
            "history": [],
        }
        with self._lock(job_id):
            self._save(job)
            self._event(job_id, {"event": "job_created", "intent": intent, "steps": [s["key"] for s in norm_steps]})
            self._log(job_id, f"JOB_CREATED intent={intent} steps={len(norm_steps)}")
        return {"ok": True, "created": True, "job": job}

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock(job_id):
            job = self.load(job_id)
        return {
            "ok": True, "job_id": job["job_id"], "intent": job.get("intent"), "status": job["status"],
            "current_stage": job.get("current_stage"), "current_step": job.get("current_step"),
            "reason": job.get("reason"), "hint": job.get("hint"),
            "started_at": job.get("started_at"), "finished_at": job.get("finished_at"),
            "resume_count": job.get("resume_count", 0),
            "steps": [{"index": s["index"], "key": s["key"], "stage": s["stage"], "title": s["title"],
                       "status": s["status"], "attempts": s["attempts"], "reason": s.get("reason"),
                       "hint": s.get("hint"), "duration_ms": s.get("duration_ms"),
                       "result": s.get("result")} for s in job.get("steps") or []],
            "artifacts": job.get("artifacts") or {},
            "job_path": str(self._job_dir(job_id) / "job.json"),
            "log_path": str(self._job_dir(job_id) / "logs" / "run.log"),
        }

    def list_jobs(self) -> list[dict[str, Any]]:
        out = []
        if self.jobs_dir.is_dir():
            for d in sorted(self.jobs_dir.iterdir()):
                f = d / "job.json"
                if f.is_file():
                    try:
                        j = json.loads(f.read_text(encoding="utf-8"))
                        out.append({"job_id": j.get("job_id"), "intent": j.get("intent"), "status": j.get("status"),
                                    "current_step": j.get("current_step"), "created_at": j.get("created_at")})
                    except Exception:  # noqa: BLE001
                        out.append({"job_id": d.name, "status": "corrupt"})
        return out

    def submit(self, job_id: str, step_fn: Callable[[dict[str, Any], dict[str, Any]], Any], *,
               steps: list[Mapping[str, Any]] | None = None, intent: str = "job",
               meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Start a job in a background thread and return immediately."""
        if not (self._job_dir(job_id) / "job.json").is_file():
            self.create(job_id, intent, list(steps or []), meta=meta)
        with self._lock(job_id):
            job = self.load(job_id)
            if job.get("status") == "queued":
                job["status"] = "running"
                job["started_at"] = now_iso()
                self._save(job)
        t = threading.Thread(target=self._run_safe, args=(job_id, step_fn), name=f"job-{job_id}", daemon=True)
        self._threads[job_id] = t
        t.start()
        return {"ok": True, "job_id": job_id, "status": "running", "async": True,
                "job_path": str(self._job_dir(job_id) / "job.json")}

    def wait(self, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
        t = self._threads.get(job_id)
        if t is not None:
            t.join(timeout=timeout)
        return self.status(job_id)

    def _run_safe(self, job_id: str, step_fn: Callable[[dict[str, Any], dict[str, Any]], Any]) -> None:
        try:
            self.run_job(job_id, step_fn)
        except Exception as exc:  # noqa: BLE001 - never leave a job stuck in running
            try:
                with self._lock(job_id):
                    job = self.load(job_id)
                    job["status"] = "failed"
                    job["reason"] = "JOB_RUNNER_ERROR"
                    job["hint"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                    job["finished_at"] = now_iso()
                    self._save(job)
                    self._event(job_id, {"event": "job_failed", "reason": job["reason"]})
            except Exception:  # noqa: BLE001
                pass

    def run_job(self, job_id: str, step_fn: Callable[[dict[str, Any], dict[str, Any]], Any], *,
                resume: bool = False) -> dict[str, Any]:
        """Execute pending/failed steps sequentially; completed steps are kept."""
        lock = self._lock(job_id)
        with lock:
            job = self.load(job_id)
            if job["status"] == "succeeded" and not resume:
                return job
            if resume:
                if job["status"] not in ("failed", "recovered", "queued"):
                    job["resume_count"] = int(job.get("resume_count", 0))
                job["resume_count"] = int(job.get("resume_count", 0)) + 1
                job["history"].append({"at": now_iso(), "event": "resume", "from_step": job.get("current_step"),
                                       "previous_reason": job.get("reason")})
                for s in job["steps"]:
                    if s["status"] in ("failed", "running"):
                        s["status"] = "pending"
                        s["reason"] = None
                job["reason"] = None
                job["hint"] = None
                self._event(job_id, {"event": "job_resume", "resume_count": job["resume_count"]})
                self._log(job_id, f"JOB_RESUME count={job['resume_count']}")
            job["status"] = "running"
            job["started_at"] = job.get("started_at") or now_iso()
            job["finished_at"] = None
            job["run_seq"] = int(job.get("run_seq", 0)) + 1
            self._save(job)
        try:
            while True:
                with lock:
                    job = self.load(job_id)
                    nxt = next((s for s in job["steps"] if s["status"] != "done"), None)
                    if nxt is None:
                        job["status"] = "succeeded"
                        job["current_stage"] = "done"
                        job["current_step"] = None
                        job["finished_at"] = now_iso()
                        job["reason"] = None
                        job["hint"] = None
                        self._save(job)
                        self._event(job_id, {"event": "job_succeeded", "artifacts": sorted(job.get("artifacts", {}).keys())})
                        self._log(job_id, "JOB_SUCCEEDED")
                        return job
                    nxt["status"] = "running"
                    nxt["attempts"] = int(nxt.get("attempts", 0)) + 1
                    nxt["started_at"] = now_iso()
                    nxt["finished_at"] = None
                    nxt["reason"] = None
                    nxt["hint"] = None
                    job["current_stage"] = nxt["stage"]
                    job["current_step"] = nxt["key"]
                    self._save(job)
                    self._event(job_id, {"event": "step_started", "step": nxt["key"], "stage": nxt["stage"],
                                         "attempt": nxt["attempts"]})
                    self._log(job_id, f"STEP_STARTED {nxt['key']} attempt={nxt['attempts']}")
                    step_view = dict(nxt)
                t0 = time.time()
                failure: JobStepError | None = None
                result: Any = None
                try:
                    result = step_fn(job, step_view)
                    if isinstance(result, Mapping) and result.get("ok") is False:
                        failure = JobStepError(str(result.get("reason") or "STEP_FAILED"),
                                               str(result.get("hint") or "步骤返回 ok:false；修复后 resume。"))
                except JobStepError as exc:
                    failure = exc
                except Exception as exc:  # noqa: BLE001
                    failure = JobStepError(type(exc).__name__.upper(), f"步骤抛出异常：{type(exc).__name__}: {str(exc)[:200]}")
                dur = int((time.time() - t0) * 1000)
                with lock:
                    job = self.load(job_id)
                    cur = next(s for s in job["steps"] if s["key"] == step_view["key"])
                    cur["finished_at"] = now_iso()
                    cur["duration_ms"] = dur
                    if failure is not None:
                        cur["status"] = "failed"
                        cur["reason"] = failure.reason
                        cur["hint"] = failure.hint
                        job["status"] = "failed"
                        job["reason"] = failure.reason
                        job["hint"] = failure.hint
                        job["finished_at"] = now_iso()
                        self._save(job)
                        self._event(job_id, {"event": "step_failed", "step": cur["key"], "stage": cur["stage"],
                                             "reason": failure.reason, "hint": failure.hint})
                        self._log(job_id, f"STEP_FAILED {cur['key']} reason={failure.reason} hint={failure.hint}")
                        return job
                    cur["status"] = "done"
                    cur["result"] = result if isinstance(result, (dict, list, str, int, float, bool, type(None))) else str(result)
                    if isinstance(result, Mapping) and isinstance(result.get("artifacts"), Mapping):
                        job["artifacts"].update(dict(result["artifacts"]))
                    self._save(job)
                    self._event(job_id, {"event": "step_done", "step": cur["key"], "stage": cur["stage"],
                                         "duration_ms": dur})
                    self._log(job_id, f"STEP_DONE {cur['key']} duration_ms={dur}")
        except Exception as exc:  # noqa: BLE001
            with lock:
                job = self.load(job_id)
                job["status"] = "failed"
                job["reason"] = "JOB_RUNNER_ERROR"
                job["hint"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                job["finished_at"] = now_iso()
                self._save(job)
            raise


# ---------------------------------------------------------------------------
# UTF-8 subprocess helper
# ---------------------------------------------------------------------------


def utf8_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["LC_ALL"] = env.get("LC_ALL") or "C.UTF-8"
    env["LANG"] = env.get("LANG") or "C.UTF-8"
    return env


def run_subprocess_utf8(cmd: list[str], *, cwd: str | os.PathLike[str] | None = None,
                        env: Mapping[str, str] | None = None, timeout: float = 30,
                        input_text: str | None = None,
                        log_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Run a child process with forced UTF-8 pipes; capture stdout/stderr/log."""
    child_env = utf8_env(env)
    t0 = time.time()
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, env=child_env,
            input=(input_text.encode("utf-8") if input_text is not None else None),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout,
        )
        timed_out = False
        out_bytes, err_bytes, code = proc.stdout or b"", proc.stderr or b"", proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        out_bytes = exc.stdout or b""
        err_bytes = exc.stderr or b""
        code = -1
    decode_errors = 0
    try:
        stdout = out_bytes.decode("utf-8")
    except UnicodeDecodeError:
        stdout = out_bytes.decode("utf-8", errors="replace")
        decode_errors += 1
    try:
        stderr = err_bytes.decode("utf-8")
    except UnicodeDecodeError:
        stderr = err_bytes.decode("utf-8", errors="replace")
        decode_errors += 1
    dur = int((time.time() - t0) * 1000)
    log_file = None
    if log_path is not None:
        lp = Path(log_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(f"[stdout]\n{stdout}\n[stderr]\n{stderr}\n", encoding="utf-8", newline="\n")
        log_file = str(lp)
    replacements = stdout.count("\ufffd") + stderr.count("\ufffd")
    return {
        "ok": (code == 0) and not timed_out and decode_errors == 0 and replacements == 0,
        "returncode": code, "timed_out": timed_out, "duration_ms": dur,
        "stdout": stdout, "stderr": stderr, "decode_errors": decode_errors,
        "replacement_chars": replacements, "log_path": log_file,
        "env": {"PYTHONUTF8": child_env["PYTHONUTF8"], "PYTHONIOENCODING": child_env["PYTHONIOENCODING"]},
    }
