"""Bounded, in-memory background process jobs for the agent harness.

Jobs are scoped to the lifetime of one gateway process.  Running children are
terminated when the module closes; job metadata and bounded output live only in
memory, so a gateway restart loses old job handles instead of reviving stale
process identifiers.  The gateway journal still makes completed tool responses
replayable as usual.
"""
from __future__ import annotations

from collections import OrderedDict
import os
import signal
import subprocess
import threading
import time
import uuid

from ..core import ToolError

MAX_JOBS = 500
DEFAULT_MAX_JOBS = 100
MAX_WAIT_SECONDS = 20
EXEC_OUTPUT_LIMIT = 32000  # first page returned by agent.exec (4x the old 8 kB)
JOB_OUTPUT_DEFAULT = 16000
JOB_OUTPUT_MAX = 64000
JOB_ID = r"j[0-9a-f]{32}"

_ENV_DENY_TOKENS = frozenset({
    "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "CREDENTIALS",
    "APIKEY", "AUTHORIZATION", "COOKIE", "SESSION",
})
_ENV_DENY_EXACT = frozenset({
    "XAUTHORITY", "SSH_AUTH_SOCK", "GNUPGHOME",
})
_ENV_DENY_PREFIXES = ("PRIMUS_GATEWAY_", "PRIMUS_AGENT_HARNESS_")


def _safe_env():
    """Inherit PATH and ordinary variables while stripping likely secrets."""
    result = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(upper.startswith(prefix) for prefix in _ENV_DENY_PREFIXES):
            continue
        if upper in _ENV_DENY_EXACT:
            continue
        tokens = {token for token in upper.replace("-", "_").split("_") if token}
        if tokens & _ENV_DENY_TOKENS:
            continue
        if upper.endswith("_KEY") or upper.endswith("_KEY_ID"):
            continue
        result[key] = value
    result.setdefault("PYTHONIOENCODING", "utf-8")
    return result


def _resolve_executable(name, env):
    """Resolve PATH names without implicitly searching the workspace cwd."""
    if not isinstance(name, str) or not name:
        return None
    if "/" in name or "\\" in name:
        if not os.path.isabs(name) or not os.path.isfile(name):
            return None
        if os.name != "nt" and not os.access(name, os.X_OK):
            return None
        return name
    path = env.get("PATH", "")
    directories = [item for item in path.split(os.pathsep)
                   if item and os.path.isabs(item)]
    names = [name]
    if os.name == "nt":
        extensions = (env.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
        extensions = [extension for extension in extensions if extension]
        if not any(name.upper().endswith(extension.upper()) for extension in extensions):
            names = [name + extension for extension in extensions]
    for directory in directories:
        for candidate in names:
            full = os.path.join(directory, candidate)
            if os.path.isfile(full) and (os.name == "nt" or os.access(full, os.X_OK)):
                return full
    return None


def _kill_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10, creationflags=flags,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.kill()
        except OSError:
            pass
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


class JobManager:
    """Owns running children and bounded job history for one module instance."""

    def __init__(self, *, max_jobs=DEFAULT_MAX_JOBS):
        if type(max_jobs) is not int or not 1 <= max_jobs <= MAX_JOBS:
            raise ValueError("invalid max_jobs")
        self.max_jobs = max_jobs
        self._lock = threading.RLock()
        self._jobs = OrderedDict()
        self._closed = False

    # -- lifecycle -------------------------------------------------------

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            jobs = list(self._jobs.values())
            for job in jobs:
                if job["status"] == "running":
                    job["cancel_requested"] = True
            # Release the lock before killing/waiting on worker threads.
            active = [job["proc"] for job in jobs
                      if job["status"] == "running" and job["proc"] is not None]
            workers = [job["worker"] for job in jobs if job.get("worker") is not None]
        for proc in active:
            _kill_tree(proc)
        for worker in workers:
            worker.join(timeout=3)
        with self._lock:
            self._jobs.clear()

    # -- internal helpers ------------------------------------------------

    def _prune_locked(self):
        finished = [(job["created_at"], job_id) for job_id, job in self._jobs.items()
                    if job["status"] != "running"]
        finished.sort()
        while len(self._jobs) >= self.max_jobs and finished:
            _, job_id = finished.pop(0)
            self._jobs.pop(job_id, None)

    def _snapshot_locked(self, job, *, include_output=False, offset=0, limit=4000,
                         tail=None):
        result = {
            "job_id": job["job_id"],
            "workspace": job["workspace"],
            "status": job["status"],
            "exit_code": job["exit_code"],
            "created_at": job["created_at"],
            "finished_at": job["finished_at"],
            "timeout": job["timeout"],
            "output_bytes": job["output_total"],
            "output_truncated": job["output_truncated"],
        }
        if include_output:
            text = bytes(job["output"]).decode("utf-8", "replace")
            if tail is not None:
                offset, limit = max(0, len(text) - tail), tail
            chunk = text[offset:offset + limit]
            following = offset + len(chunk)
            if job["status"] == "running":
                next_offset = following
            else:
                next_offset = following if following < len(text) else None
            result["output"] = chunk
            result["offset"] = offset
            result["next"] = next_offset
        return result

    def _get(self, job_id):
        if not isinstance(job_id, str):
            raise ToolError("invalid_arguments")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ToolError("job_not_found")
            return job

    @staticmethod
    def _validate_job_id(job_id):
        if (not isinstance(job_id, str) or len(job_id) != 33
                or not job_id.startswith("j")
                or any(char not in "0123456789abcdef" for char in job_id[1:])):
            raise ToolError("invalid_arguments")

    def _read_output(self, job, proc, max_output):
        try:
            descriptor = proc.stdout.fileno()
            while True:
                chunk = os.read(descriptor, 8192)
                if not chunk:
                    break
                with self._lock:
                    job["output_total"] += len(chunk)
                    if job["tail"]:
                        # Test runners print the verdict last: keep the end instead.
                        job["output"].extend(chunk)
                        if len(job["output"]) > max_output:
                            del job["output"][:-max_output]
                            job["output_truncated"] = True
                        continue
                    room = max_output - len(job["output"])
                    if room > 0:
                        job["output"].extend(chunk[:room])
                    if len(chunk) > room:
                        job["output_truncated"] = True
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    def _worker(self, job, proc, reader, timeout):
        try:
            reason = "exited"
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                with self._lock:
                    reason = "cancelled" if job["cancel_requested"] else "timeout"
                _kill_tree(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            else:
                with self._lock:
                    reason = "cancelled" if job["cancel_requested"] else "exited"
            reader.join(timeout=5)
            with self._lock:
                job["status"] = reason
                job["exit_code"] = proc.returncode
                job["finished_at"] = time.time()
                job["proc"] = None
        finally:
            # Waiters block on this event; always wake them, even on errors.
            job["done"].set()

    # -- public API ------------------------------------------------------

    def start(self, workspace, argv, cwd, *, timeout, max_output, env=None, tail=False):
        """Start one job. ``env`` adds operator variables; ``tail`` keeps the last output."""
        extra_env = env
        if not isinstance(argv, (list, tuple)) or not argv:
            raise ToolError("invalid_arguments")
        if type(timeout) is not int or timeout < 1:
            raise ToolError("invalid_arguments")
        if type(max_output) is not int or max_output < 1:
            raise ToolError("invalid_arguments")
        with self._lock:
            if self._closed:
                raise ToolError("harness_closed")
            self._prune_locked()
            if len(self._jobs) >= self.max_jobs:
                raise ToolError("job_limit_reached")
        env = _safe_env()
        env.update(extra_env or {})
        executable = _resolve_executable(argv[0], env)
        if executable is None:
            raise ToolError("command_not_found")
        creationflags = 0
        start_new_session = False
        if os.name == "nt":
            creationflags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                             | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            start_new_session = True
        try:
            proc = subprocess.Popen(
                [executable, *list(argv)[1:]], cwd=str(cwd), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                shell=False, bufsize=0, creationflags=creationflags,
                start_new_session=start_new_session, close_fds=True,
            )
        except FileNotFoundError:
            raise ToolError("command_not_found") from None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ToolError("job_start_failed") from None
        job_id = "j" + uuid.uuid4().hex
        job = {
            "job_id": job_id,
            "workspace": workspace,
            "status": "running",
            "exit_code": None,
            "created_at": time.time(),
            "finished_at": None,
            "timeout": timeout,
            "max_output": max_output,
            "output": bytearray(),
            "output_total": 0,
            "output_truncated": False,
            "tail": tail,
            "cancel_requested": False,
            "done": threading.Event(),
            "proc": proc,
            "reader": None,
            "worker": None,
        }
        failure = None
        with self._lock:
            if self._closed:
                failure = "harness_closed"
            else:
                self._prune_locked()
                if len(self._jobs) >= self.max_jobs:
                    failure = "job_limit_reached"
                else:
                    self._jobs[job_id] = job
        if failure is not None:
            _kill_tree(proc)
            try:
                proc.wait(timeout=3)
            except (OSError, subprocess.SubprocessError):
                pass
            raise ToolError(failure)
        reader = threading.Thread(target=self._read_output,
                                  args=(job, proc, max_output), daemon=True,
                                  name="agent-harness-output-" + job_id[1:9])
        worker = threading.Thread(target=self._worker,
                                  args=(job, proc, reader, timeout), daemon=True,
                                  name="agent-harness-job-" + job_id[1:9])
        with self._lock:
            job["reader"] = reader
            job["worker"] = worker
        try:
            reader.start()
            worker.start()
        except RuntimeError:
            _kill_tree(proc)
            with self._lock:
                self._jobs.pop(job_id, None)
            raise ToolError("job_start_failed") from None
        return job_id

    def wait(self, job_id, seconds):
        if type(seconds) is not int or not 0 <= seconds <= MAX_WAIT_SECONDS:
            raise ToolError("invalid_arguments")
        job = self._get(job_id)
        deadline = time.monotonic() + seconds
        while True:
            with self._lock:
                status = job["status"]
            if status != "running" or time.monotonic() >= deadline:
                return
            job["done"].wait(deadline - time.monotonic())

    def status(self, job_id, *, offset=0, limit=JOB_OUTPUT_DEFAULT, tail=None):
        self._validate_job_id(job_id)
        job = self._get(job_id)
        with self._lock:
            return self._snapshot_locked(job, include_output=True,
                                         offset=offset, limit=limit, tail=tail)

    def list(self, *, workspace=None, limit=20):
        with self._lock:
            jobs = [job for job in self._jobs.values()
                    if workspace is None or job["workspace"] == workspace]
            jobs.sort(key=lambda job: job["created_at"], reverse=True)
            selected = jobs[:limit]
            return {
                "jobs": [self._snapshot_locked(job) for job in selected],
                "total": len(jobs),
            }

    def cancel(self, job_id):
        self._validate_job_id(job_id)
        job = self._get(job_id)
        with self._lock:
            if job["status"] != "running":
                return self._snapshot_locked(job)
            job["cancel_requested"] = True
            proc = job["proc"]
            worker = job["worker"]
        if proc is not None:
            _kill_tree(proc)
        if worker is not None:
            worker.join(timeout=5)
        with self._lock:
            return self._snapshot_locked(job)
