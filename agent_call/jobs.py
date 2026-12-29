"""原生后台 job：创建、执行、查询、等待、停止与重试。

设计要点：

- 父进程创建 job 后立即返回；worker 在独立会话（``start_new_session``）
  中运行，stdout/stderr 追加到 ``output.log``。
- prompt 通过 stdin 传给 worker，不落盘；``meta.json`` 只记录 sha256。
- 同一 session 的串行由 :class:`~agent_call.store.SessionStore` 的文件锁
  保证；不同 session 的 job 可以并行。
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from .events import format_event
from .runtime import AgentResult, run_agent

TERMINAL_STATES = ("done", "failed", "interrupted")
DEFAULT_JOBS_DIR = Path.home() / ".local" / "state" / "agent-call" / "jobs"
META_FILE = "meta.json"
RESULT_FILE = "result.json"
OUTPUT_FILE = "output.log"
STOP_GRACE_SECONDS = 10.0


def jobs_root() -> Path:
    override = os.environ.get("AC_JOBS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_home / "agent-call" / "jobs"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_job_id() -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


@dataclass(frozen=True)
class JobSpec:
    """一次后台调用的不可变参数（prompt 单独通过 stdin 传递）。"""

    session_id: str
    backend: str
    model: str
    cwd: str
    server_url: str
    timeout: float = 0
    retries: int = 0
    verbose: bool = False
    json_output: bool = False


@dataclass
class RunOptions:
    """前台与 worker 共用的调用参数。"""

    session_id: str | None
    backend: str | None
    model: str | None
    cwd: str | None
    server_url: str | None
    timeout: float = 0
    retries: int = 0


class Job:
    """单个 job 目录的读写句柄。"""

    def __init__(self, job_id: str, root: Path | None = None):
        self.job_id = job_id
        self.dir = (root or jobs_root()) / job_id
        self.meta_path = self.dir / META_FILE
        self.result_path = self.dir / RESULT_FILE
        self.log_path = self.dir / OUTPUT_FILE

    # ---- 元数据 ----

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.dir / ".meta.lock"
        if fcntl is None:  # pragma: no cover - Windows fallback
            yield
            return
        with lock_path.open("a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def read_meta(self) -> dict[str, Any]:
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise FileNotFoundError(f"job 不存在：{self.job_id}") from None
        except ValueError as exc:
            raise ValueError(f"job 元数据损坏：{self.meta_path}：{exc}") from exc
        return data if isinstance(data, dict) else {}

    def update(self, **changes: Any) -> dict[str, Any]:
        with self._locked():
            try:
                meta = self.read_meta()
            except FileNotFoundError:
                meta = {"job_id": self.job_id}
            meta.update(changes)
            meta["job_id"] = self.job_id
            self._write_meta(meta)
            return meta

    def _write_meta(self, meta: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temp = self.meta_path.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(temp, self.meta_path)

    def write_result(self, payload: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temp = self.result_path.with_suffix(".json.tmp")
        temp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(temp, self.result_path)

    def status(self) -> str:
        return str(self.read_meta().get("status") or "unknown")


# ---- 创建与启动 ----


def create_job(spec: JobSpec, prompt: str, root: Path | None = None) -> Job:
    job = Job(new_job_id(), root)
    started = now_iso()
    meta = {
        "job_id": job.job_id,
        "session_id": spec.session_id,
        "backend": spec.backend,
        "model": spec.model,
        "cwd": spec.cwd,
        "server_url": spec.server_url,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "pid": None,
        "status": "queued",
        "exit_code": None,
        "retries": spec.retries,
        "timeout": spec.timeout,
        "verbose": spec.verbose,
        "json": spec.json_output,
        "started_at": started,
        "started_ts": time.time(),
        "ended_at": None,
        "attempts": [],
        "last_error": "",
    }
    job.dir.mkdir(parents=True, exist_ok=True)
    job._write_meta(meta)
    pid = _spawn_worker(job, prompt)
    job.update(pid=pid)
    return job


def _spawn_worker(job: Job, prompt: str) -> int:
    job.dir.mkdir(parents=True, exist_ok=True)
    log = (job.log_path).open("ab", buffering=0)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_call.worker", job.job_id],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(Path.home()),
            close_fds=True,
            env=os.environ.copy(),
        )
    except Exception:
        log.close()
        raise
    log.close()
    assert proc.stdin is not None
    try:
        proc.stdin.write(prompt.encode("utf-8"))
        proc.stdin.close()
    except BrokenPipeError:
        # worker 启动即失败时会由它自己写终态；这里不覆盖。
        pass
    return proc.pid


def create_driver_job(
    *,
    session_id: str,
    backend: str,
    model: str,
    cwd: str,
    server_url: str,
    idle_timeout: float = 3600,
    max_turns: int = 0,
    stop_on_error: bool = False,
    turn_timeout: float = 0,
    verbose: bool = False,
    auto_handoff: bool = False,
    remaining_turns: int | None = None,
    handoff_intent: str = "",
    handoff_doc: str = "",
    handoff_price_mode: str = "",
    handoff_timeout: float = 0,
    root: Path | None = None,
) -> Job:
    """创建常驻会话驱动 job（``ac serve`` 的后台形态）。"""

    job = Job(new_job_id(), root)
    started = now_iso()
    meta = {
        "job_id": job.job_id,
        "kind": "serve",
        "session_id": session_id,
        "backend": backend,
        "model": model,
        "cwd": cwd,
        "server_url": server_url,
        "idle_timeout": idle_timeout,
        "max_turns": max_turns,
        "stop_on_error": stop_on_error,
        "turn_timeout": turn_timeout,
        "verbose": verbose,
        "auto_handoff": auto_handoff,
        "remaining_turns": remaining_turns,
        "handoff_intent": handoff_intent,
        "handoff_doc": handoff_doc,
        "handoff_price_mode": handoff_price_mode,
        "handoff_timeout": handoff_timeout,
        "pid": None,
        "status": "queued",
        "exit_code": None,
        "started_at": started,
        "started_ts": time.time(),
        "ended_at": None,
        "turns_completed": 0,
        "turns_failed": 0,
        "last_error": "",
    }
    job.dir.mkdir(parents=True, exist_ok=True)
    job._write_meta(meta)
    pid = _spawn_driver(job)
    job.update(pid=pid)
    return job


def _spawn_driver(job: Job) -> int:
    job.dir.mkdir(parents=True, exist_ok=True)
    log = job.log_path.open("ab", buffering=0)
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_call.driver", job.job_id],
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            cwd=str(Path.home()),
            close_fds=True,
            env=os.environ.copy(),
        )
    except Exception:
        log.close()
        raise
    log.close()
    return proc.pid


# ---- 重试 ----


def run_with_retry(
    prompt: str,
    options: RunOptions,
    *,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    attempt_hook: Callable[[dict[str, Any]], None] | None = None,
    external_stop: Any | None = None,
) -> AgentResult:
    """执行一次调用；仅对可重试错误重试，复用（必要时切换）会话。"""

    session = options.session_id
    retries = max(0, int(options.retries))
    for index in range(retries + 1):
        started = now_iso()
        try:
            result = run_agent(
                prompt,
                session_id=session,
                backend=options.backend,
                model=options.model,
                cwd=options.cwd,
                server_url=options.server_url,
                timeout=options.timeout,
                on_event=on_event,
                external_stop=external_stop,
            )
        except Exception as exc:
            interrupted = bool(getattr(exc, "interrupted", False))
            # 用户主动中断不是故障，重试会重复副作用，直接结束。
            retryable = bool(getattr(exc, "retryable", False)) and not interrupted
            partial = bool(getattr(exc, "partial", False))
            attempt = {
                "attempt": index + 1,
                "started_at": started,
                "ended_at": now_iso(),
                "session_id": session,
                "status": "interrupted" if interrupted else "failed",
                "error": str(exc),
                "error_type": type(exc).__name__,
                "retryable": retryable,
                "partial": partial,
            }
            next_session = session
            if retryable and partial and index < retries:
                next_session = _derived_session(session, index + 2)
                attempt["session_switched_to"] = next_session
            if attempt_hook is not None:
                attempt_hook(attempt)
            if not retryable or index >= retries:
                raise
            session = next_session
            time.sleep(min(2.0, 0.5 * (index + 1)))
            continue

        if attempt_hook is not None:
            attempt_hook(
                {
                    "attempt": index + 1,
                    "started_at": started,
                    "ended_at": now_iso(),
                    "session_id": result.conversation_id,
                    "status": "done",
                }
            )
        return result
    raise AssertionError("unreachable")


def _derived_session(session: str | None, attempt_number: int) -> str:
    base = session or f"ac_{uuid.uuid4().hex[:24]}"
    suffix = f"-r{attempt_number}"
    return (base[: 128 - len(suffix)] + suffix)[:128]


# ---- worker ----


def worker_main(job_id: str, *, stdin: Any = None) -> int:
    """worker 入口：从 stdin 读 prompt，执行并写入终态。"""

    job = Job(job_id)
    meta = job.read_meta()
    prompt = (stdin or sys.stdin).read()
    job.update(status="running", pid=os.getpid(), ended_at=None)
    retries = int(meta.get("retries") or 0)

    def record(attempt: dict[str, Any]) -> None:
        current = job.read_meta().get("attempts") or []
        current.append(attempt)
        job.update(attempts=current, session_id=attempt.get("session_id"))

    def emit(event: dict[str, Any]) -> None:
        if meta.get("verbose"):
            for line in format_event(event):
                print(line, file=sys.stderr, flush=True)

    options = RunOptions(
        session_id=str(meta.get("session_id") or ""),
        backend=str(meta.get("backend") or ""),
        model=str(meta.get("model") or ""),
        cwd=str(meta.get("cwd") or ""),
        server_url=str(meta.get("server_url") or ""),
        timeout=float(meta.get("timeout") or 0),
        retries=retries,
    )
    try:
        result = run_with_retry(
            prompt,
            options,
            on_event=emit,
            attempt_hook=record,
        )
    except BaseException as exc:  # noqa: BLE001 - 必须落终态再退出
        message = f"ac: {exc}"
        print(message, file=sys.stderr, flush=True)
        if getattr(exc, "interrupted", False):
            job.update(
                status="interrupted",
                exit_code=130,
                ended_at=now_iso(),
                ended_ts=time.time(),
                last_error=str(exc),
            )
            return 130
        job.update(
            status="failed",
            exit_code=1,
            ended_at=now_iso(),
            ended_ts=time.time(),
            last_error=str(exc),
        )
        return 1

    payload = _result_payload(result)
    job.write_result(payload)
    if result.interrupted:
        job.update(
            status="interrupted",
            exit_code=130,
            ended_at=now_iso(),
            ended_ts=time.time(),
            session_id=result.conversation_id,
            last_error="interrupted by user",
        )
        print("[ac] 本轮已被用户中断", file=sys.stderr, flush=True)
        return 130
    finished = job.update(
        status="done",
        exit_code=0,
        ended_at=now_iso(),
        ended_ts=time.time(),
        session_id=result.conversation_id,
        last_error="",
    )
    print(f"[ac] session: {result.conversation_id}", file=sys.stderr, flush=True)
    if finished.get("json"):
        print(json.dumps(payload, ensure_ascii=False), flush=True)
    elif result.text:
        sys.stdout.write(result.text)
        if not result.text.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    return 0


def _result_payload(result: AgentResult) -> dict[str, Any]:
    return {
        "session_id": result.conversation_id,
        "backend_session_id": result.backend_session_id,
        "backend": result.backend,
        "model": result.model,
        "cwd": result.cwd,
        "status": "completed",
        "text": result.text,
    }


# ---- 查询 ----


def all_jobs(root: Path | None = None) -> list[Job]:
    base = root or jobs_root()
    if not base.exists():
        return []
    jobs = [Job(path.name, base) for path in base.iterdir() if path.is_dir()]

    def sort_key(job: Job) -> tuple[float, str]:
        try:
            return (float(job.read_meta().get("started_ts") or 0), job.job_id)
        except (OSError, ValueError):
            return (0.0, job.job_id)

    jobs.sort(key=sort_key, reverse=True)
    return jobs


def resolve_job(ref: str, root: Path | None = None) -> Job:
    """支持完整 id、唯一前缀和 ``last``。"""

    jobs = all_jobs(root)
    if not jobs:
        raise FileNotFoundError("还没有任何 job")
    if ref in ("last", "@last", "-1"):
        return jobs[0]
    exact = [job for job in jobs if job.job_id == ref]
    if exact:
        return exact[0]
    matches = [job for job in jobs if job.job_id.startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise FileNotFoundError(f"找不到 job：{ref}")
    raise ValueError(f"job 前缀不唯一：{ref}（匹配 {len(matches)} 个）")


def reconcile(job: Job, *, grace: float = 10.0) -> dict[str, Any]:
    """对账：worker 已死但没写终态时补一个失败终态。"""

    meta = job.read_meta()
    if meta.get("status") not in ("queued", "running"):
        return meta
    pid = meta.get("pid")
    if pid is None:
        started = float(meta.get("started_ts") or 0)
        if started and time.time() - started > grace:
            return job.update(
                status="failed",
                exit_code=1,
                ended_at=now_iso(),
                ended_ts=time.time(),
                last_error="worker 未启动或未写入 pid",
            )
        return meta
    if _pid_alive(int(pid)):
        return meta
    return job.update(
        status="failed",
        exit_code=1,
        ended_at=now_iso(),
        ended_ts=time.time(),
        last_error="worker 进程已退出但未写入终态（崩溃或被杀）",
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return Path(f"/proc/{pid}").exists() or not Path("/proc").exists()


# ---- 子命令实现 ----


def list_jobs(limit: int = 20, root: Path | None = None) -> list[dict[str, Any]]:
    return [reconcile(job) for job in all_jobs(root)[:limit]]


def status_report(meta: dict[str, Any]) -> dict[str, Any]:
    started = meta.get("started_ts")
    duration = None
    if started:
        ended = meta.get("ended_ts")
        if ended is None and meta.get("status") not in TERMINAL_STATES:
            duration = time.time() - float(started)
        elif ended is not None:
            duration = float(ended) - float(started)
    report = dict(meta)
    report["duration_seconds"] = round(duration, 1) if duration is not None else None
    return report


def _serve_idle_meta(meta: dict[str, Any]) -> dict[str, Any] | None:
    """serve job 队列清空（无 pending/running）时返回 idle 快照。

    serve 驱动是常驻进程：处理完消息后仍保持 running 等下一轮（直到
    idle_timeout 才退出）。``ac wait`` 对它的语义应是「当前队列处理完」，
    而不是一直等到常驻进程退出（此前会白等到 1 小时 idle_timeout）。
    """

    if meta.get("kind") != "serve" or meta.get("status") not in ("queued", "running"):
        return None
    session_id = str(meta.get("current_session_id") or meta.get("session_id") or "")
    if not session_id:
        return None
    try:
        from .inbox import SessionInbox

        inbox = SessionInbox()
        if inbox.active_count(session_id) > 0:
            return None
        latest = inbox.list(session_id, limit=1)
    except Exception:  # noqa: BLE001 - 读不到 inbox 时保持原等待语义
        return None
    result = dict(meta)
    result["status"] = "idle"
    result["wait_result"] = "idle"
    last_status = latest[0].status if latest else None
    result["exit_code"] = 0 if last_status in (None, "done") else 1
    return result


def wait_job(job: Job, poll: float = 0.3, timeout: float = 0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout if timeout and timeout > 0 else None
    while True:
        meta = reconcile(job)
        if meta.get("status") in TERMINAL_STATES:
            return meta
        idle = _serve_idle_meta(meta)
        if idle is not None:
            return idle
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f"等待 job 超时：{job.job_id}")
        time.sleep(poll)


def stop_job(
    job: Job, grace: float = STOP_GRACE_SECONDS, *, force: bool = False
) -> dict[str, Any]:
    meta = reconcile(job)
    if meta.get("status") in TERMINAL_STATES:
        return meta
    pid = meta.get("pid")
    if not pid:
        return job.update(
            status="interrupted",
            exit_code=143,
            ended_at=now_iso(),
            ended_ts=time.time(),
            last_error="worker 尚未启动，已取消",
        )
    pid = int(pid)
    code = 143
    if not force:
        _signal(pid, signal.SIGTERM)
    else:
        code = 137
    deadline = time.monotonic() + (0 if force else grace)
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            break
        time.sleep(0.1)
    if _pid_alive(pid):
        _signal(pid, signal.SIGKILL)
        code = 137
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.1)
    latest = job.read_meta()
    if latest.get("status") in TERMINAL_STATES:
        return latest
    return job.update(
        status="interrupted",
        exit_code=code,
        ended_at=now_iso(),
        ended_ts=time.time(),
        last_error="stopped by ac stop",
    )


def _signal(pid: int, sig: int) -> None:
    try:
        os.killpg(os.getpgid(pid), sig)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def follow_log(job: Job, *, follow: bool = False, poll: float = 0.3) -> int:
    """输出日志；``follow=True`` 时跟随到 job 终态。"""

    while not job.log_path.exists():
        if not follow:
            return 1
        time.sleep(poll)
    with job.log_path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if chunk:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                continue
            if not follow:
                return 0
            if job.status() in TERMINAL_STATES:
                # 终态后再读一次，确保没有尾部缓冲。
                tail = handle.read()
                if tail:
                    sys.stdout.buffer.write(tail)
                    sys.stdout.buffer.flush()
                return 0
            time.sleep(poll)