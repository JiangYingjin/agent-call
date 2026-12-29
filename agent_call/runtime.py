"""Agent 原语：外层会话解析、持久化和后端调用。"""

from __future__ import annotations

import os
import re
import signal
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backends import EventCallback, KiloBackend, OpenCodeBackend
from .codex_backend import CodexBackend
from .control import SessionControl
from .observability import log_path_for_run_id, make_run_id
from .store import SessionRecord, SessionStore
from .zcode_backend import ZCodeBackend

DEFAULT_BACKEND = "zcode"
DEFAULT_MODEL = "gateway/kilo"
DEFAULT_CODEX_MODEL = "default"
DEFAULT_ZCODE_MODEL = "main"
BACKENDS = {
    "kilo": KiloBackend,
    "opencode": OpenCodeBackend,
    "codex": CodexBackend,
    "zcode": ZCodeBackend,
}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


@dataclass(frozen=True)
class AgentResult:
    conversation_id: str
    backend_session_id: str
    backend: str
    model: str
    cwd: str
    server_url: str
    text: str
    events: list[dict[str, Any]]
    # 本轮执行期间是否真的触发了用户中断请求。部分后端的 stop 是"软停"：
    # 中断当前步骤后 agent 仍可能补一句收尾文本，调用方不应把它当正常答案。
    interrupted: bool = False


class AgentError(RuntimeError):
    """包含外层会话 ID 的可诊断调用错误。"""

    def __init__(self, conversation_id: str, cause: Exception):
        super().__init__(f"会话 {conversation_id}：{cause}")
        self.conversation_id = conversation_id
        self.cause = cause
        # 保留错误分类，供后台 job 判断是否重试。
        self.retryable = bool(getattr(cause, "retryable", False))
        self.kind = str(getattr(cause, "kind", "error"))
        self.partial = bool(getattr(cause, "partial", False))
        # 本轮是否收到过用户中断请求（watchdog 实际调用过后端中断）。
        self.interrupted = False


class _InterruptWatchdog(threading.Thread):
    """在回合执行期间轮询控制面，并触发后端原生中断。

    watchdog 与后端 run 同进程，因此不需要跨进程定位后端会话：后端在
    创建/恢复会话后把活动 ID 记在实例上，``interrupt()`` 直接用。首轮
    新会话在 createSession 完成前调用 interrupt 会返回 False，watchdog
    保持 pending 并在下个 tick 重试。
    """

    def __init__(
        self,
        control: SessionControl,
        conversation_id: str,
        backend_runner: Any,
        *,
        poll: float = 0.5,
        external_stop: threading.Event | None = None,
    ):
        super().__init__(name="ac-interrupt-watchdog", daemon=True)
        self._control = control
        self._conversation_id = conversation_id
        self._backend = backend_runner
        self._poll = poll
        self._stop_event = threading.Event()
        # 进程收到 SIGTERM/SIGINT 时由 worker 置位：必须像控制面 stop 一样
        # 调用后端原生中断，否则 kill worker 后 ZCode/Codex 的远端回合仍在跑。
        self._external_stop = external_stop
        self._external_handled = False
        state = control.state(conversation_id)
        self._seen_interrupt = state.interrupt_seq
        self._seen_stop = state.stop_seq
        self.calls = 0
        self.handled = False
        self.error = ""

    def run(self) -> None:
        while not self._stop_event.wait(self._poll):
            try:
                state = self._control.state(self._conversation_id)
            except Exception:  # noqa: BLE001 - 控制面读取失败不能影响任务
                continue
            external_pending = bool(
                self._external_stop is not None
                and self._external_stop.is_set()
                and not self._external_handled
            )
            pending = (
                state.interrupt_seq > self._seen_interrupt
                or state.stop_seq > self._seen_stop
                or external_pending
            )
            if not pending:
                continue
            try:
                handled = bool(self._backend.interrupt())
            except Exception as exc:  # noqa: BLE001 - 记录后下个 tick 重试
                self.error = str(exc)
                handled = False
            self.calls += 1
            if handled:
                self.handled = True
                self._seen_interrupt = state.interrupt_seq
                self._seen_stop = state.stop_seq
                if external_pending:
                    self._external_handled = True

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=2)


def run_agent(
    prompt: str,
    *,
    session_id: str | None = None,
    backend: str | None = None,
    model: str | None = None,
    cwd: str | None = None,
    server_url: str | None = None,
    timeout: float = 0,
    store: SessionStore | None = None,
    on_event: EventCallback | None = None,
    message_id: str | None = None,
    control: SessionControl | None = None,
    external_stop: threading.Event | None = None,
) -> AgentResult:
    store = store or SessionStore()
    control = control or SessionControl(store.db_path)
    conversation_id = _resolve_session_id(session_id)
    _validate_id(conversation_id)

    with store.lock(conversation_id):
        record = store.get(conversation_id)
        watchdog: _InterruptWatchdog | None = None
        active_id = ""
        # ac stop / 进程 SIGTERM 时，worker 不能直接退出：远端 ZCode/Codex 回合
        # 会继续在 core 里跑（ZCode 桌面端仍显示 running）。把信号转成
        # external_stop 事件，由 watchdog 调后端原生中断（ZCode stopGeneration /
        # Codex turn/interrupt），等 run 返回后落 interrupted 终态。
        stop_event = external_stop or threading.Event()
        old_term = old_int = None
        try:
            old_term = signal.signal(signal.SIGTERM, lambda *_: stop_event.set())
            old_int = signal.signal(signal.SIGINT, lambda *_: stop_event.set())
        except (ValueError, OSError):
            pass
        try:
            if record is not None and record.status == "handoff":
                from .handoff import HandoffLog

                target = HandoffLog(store.db_path).latest_target(conversation_id)
                hint = f"；请改用 {target}" if target else ""
                raise ValueError(
                    f"会话 {conversation_id} 已交接{hint}；不要继续调用旧会话"
                )
            record = _ensure_record(
                store,
                conversation_id,
                backend=backend,
                model=model,
                cwd=cwd,
                server_url=server_url,
                record=record,
            )
            store.update(conversation_id, status="running", last_error="")
            backend_impl = BACKENDS.get(record.backend)
            if backend_impl is None:
                raise ValueError(f"不支持的 Agent 后端：{record.backend}")
            # 让模型在无头会话里知道自己属于哪个 ac 会话/目标；hook 也会注入同一组身份。
            identity = (
                f"[ac-identity] ac_session={conversation_id} "
                f"goal={record.goal_id or '-'}\n"
            )
            prompt = identity + prompt
            backend_session_id = record.backend_session_id
            backend_runner = backend_impl(record.server_url, timeout=timeout)
            run_kwargs = {
                "backend_session_id": backend_session_id,
                "cwd": record.cwd,
                "model": record.model,
            }
            if on_event is not None:
                run_kwargs["on_event"] = on_event
            active_id = message_id or f"turn:{os.getpid()}"
            control.set_active(conversation_id, active_id, os.getpid())
            watchdog = _InterruptWatchdog(
                control,
                conversation_id,
                backend_runner,
                external_stop=stop_event,
            )
            watchdog.start()
            result = backend_runner.run(
                prompt,
                **run_kwargs,
            )
        except Exception as exc:
            error = AgentError(conversation_id, exc)
            if watchdog is not None:
                error.interrupted = bool(watchdog.handled)
            current = store.get(conversation_id)
            failed_status = (
                "handoff" if current is not None and current.status == "handoff" else "failed"
            )
            store.update(
                conversation_id,
                status=failed_status,
                last_error=str(exc),
                backend_session_id=getattr(exc, "backend_session_id", None),
            )
            raise error from exc
        finally:
            if watchdog is not None:
                watchdog.stop()
            if active_id:
                control.clear_active(conversation_id, active_id)
            if old_term is not None:
                signal.signal(signal.SIGTERM, old_term)
            if old_int is not None:
                signal.signal(signal.SIGINT, old_int)
        # handoff 是粘滞状态：在途回合结束时不能把它覆盖回 ready，否则旧会话会被再次投递。
        current = store.get(conversation_id)
        final_status = "handoff" if current is not None and current.status == "handoff" else "ready"
        store.update(
            conversation_id,
            backend_session_id=result.backend_session_id,
            status=final_status,
            last_error="",
        )

    return AgentResult(
        conversation_id=conversation_id,
        backend_session_id=result.backend_session_id,
        backend=record.backend,
        model=record.model,
        cwd=record.cwd,
        server_url=record.server_url,
        text=result.text,
        events=result.events,
        interrupted=bool(watchdog is not None and watchdog.handled),
    )


def prepare_session(
    session_id: str | None,
    *,
    backend: str | None = None,
    model: str | None = None,
    cwd: str | None = None,
    server_url: str | None = None,
    goal_id: str | None = None,
    root_session_id: str | None = None,
    store: SessionStore | None = None,
) -> SessionRecord:
    """创建或校验会话记录，不执行任何回合。

    供 ``ac serve`` 在拉起常驻驱动前使用：先把 backend/cwd/model 绑定
    固定下来，之后 ``ac send`` 只投递消息，不会因为不同调用方传入不同
    参数而改变会话。
    """

    store = store or SessionStore()
    conversation_id = _resolve_session_id(session_id)
    _validate_id(conversation_id)
    with store.lock(conversation_id):
        record = store.get(conversation_id)
        created = record is None
        record = _ensure_record(
            store,
            conversation_id,
            backend=backend,
            model=model,
            cwd=cwd,
            server_url=server_url,
            record=record,
            goal_id=goal_id,
            root_session_id=root_session_id,
        )
        if created:
            record = store.update(conversation_id, status="ready", last_error="")
    return record


def _ensure_record(
    store: SessionStore,
    conversation_id: str,
    *,
    backend: str | None,
    model: str | None,
    cwd: str | None,
    server_url: str | None,
    record: SessionRecord | None,
    goal_id: str | None = None,
    root_session_id: str | None = None,
) -> SessionRecord:
    """在已持有会话锁的前提下，创建记录或校验既有绑定。"""

    if record is None:
        backend_name = backend or os.environ.get("AC_BACKEND", DEFAULT_BACKEND)
        model_name = _normalize_model(
            model or _default_model(backend_name),
            backend_name,
        )
        cwd_name = _resolve_cwd(cwd, None, backend_name)
        server = _resolve_server(backend_name, server_url, None)
        return store.create(
            conversation_id,
            backend=backend_name,
            cwd=cwd_name,
            model=model_name,
            server_url=server,
            goal_id=goal_id,
            root_session_id=root_session_id,
        )

    if goal_id and record.goal_id != goal_id:
        record = store.update(conversation_id, goal_id=goal_id)
    if backend and backend != record.backend:
        raise ValueError(
            f"会话已绑定 backend={record.backend}，不能改为 {backend}；请创建新会话"
        )
    if model and _normalize_model(model, record.backend) != record.model:
        raise ValueError(
            f"会话已绑定 model={record.model}，不能改为 {_normalize_model(model, record.backend)}；请创建新会话"
        )
    if cwd and _resolve_cwd(cwd, None, record.backend) != record.cwd:
        raise ValueError(
            f"会话已绑定 cwd={record.cwd}，不能改为 {_resolve_cwd(cwd, None, record.backend)}；请创建新会话"
        )
    if server_url and _normalize_server_value(server_url, record.backend) != record.server_url:
        raise ValueError(
            f"会话已绑定 server={record.server_url}，不能改为 {server_url}；请创建新会话"
        )
    return record


class Agent:
    """有状态 Agent 对象；`session_id` 保存的是 ac 外层会话 ID。"""

    DEFAULT_MODEL = DEFAULT_MODEL

    def __init__(
        self,
        *,
        model: str = "",
        backend: str = "",
        cwd: str = "",
        workspace: str = "",
        session_id: str = "",
        server_url: str = "",
        timeout: float = 0,
    ):
        self.backend = backend
        self.model = _normalize_model(model, backend) if model else ""
        self.cwd = cwd or workspace
        self.workspace = self.cwd
        self.session_id = session_id
        self.backend_session_id = ""
        self.server_url = server_url
        self.timeout = timeout
        self.last_log_path: Path | None = None

    def run(self, prompt: str, prompt_file: str = "") -> str:
        if prompt_file:
            prompt = Path(prompt_file).read_text(encoding="utf-8")
        run_id = make_run_id()
        self.last_log_path = log_path_for_run_id(run_id)
        print(f"[agent-call] log: {self.last_log_path}", file=sys.stderr)
        try:
            result = run_agent(
                prompt,
                session_id=self.session_id or None,
                backend=self.backend or None,
                model=self.model or None,
                cwd=self.cwd or None,
                server_url=self.server_url or None,
                timeout=self.timeout,
            )
        except Exception as exc:
            _append_log(self.last_log_path, prompt, error=str(exc))
            raise
        self.session_id = result.conversation_id
        self.backend_session_id = result.backend_session_id
        self.backend = result.backend
        self.model = result.model
        self.cwd = result.cwd
        self.workspace = result.cwd
        self.server_url = result.server_url
        _append_log(self.last_log_path, prompt, result=result)
        return result.text

    def __call__(self, prompt: str = "", prompt_file: str = "") -> str:
        return self.run(prompt, prompt_file)


Call = Agent


def _resolve_session_id(explicit: str | None) -> str:
    inherited = os.environ.get("AC_SESSION_ID", "").strip()
    explicit = (explicit or "").strip()
    if explicit and inherited and explicit != inherited:
        raise ValueError("-s/--session 与 AC_SESSION_ID 不一致")
    return explicit or inherited or f"ac_{uuid.uuid4().hex[:24]}"


def _resolve_cwd(requested: str | None, stored: str | None, backend: str | None = None) -> str:
    if requested or stored:
        return str(Path(requested or stored).expanduser().resolve())
    # AC_CWD 是用户级默认工作目录；命令行 --cwd 与已绑定会话仍然优先。
    env_cwd = os.environ.get("AC_CWD", "").strip()
    if env_cwd:
        return str(Path(env_cwd).expanduser().resolve())
    if backend == "zcode":
        # ZCode 会话要落在桌面端已注册项目里才能实时可见。默认沿用作者环境的
        # ~/.agents，可用 AC_ZCODE_DEFAULT_CWD 改成任意项目目录。
        configured = os.environ.get("AC_ZCODE_DEFAULT_CWD", "").strip()
        default = Path(configured or "~/.agents")
    elif backend == "codex":
        default = Path.home() / "work"
    else:
        default = Path.cwd()
    return str(default.expanduser().resolve())


def _resolve_server(backend: str, requested: str | None, stored: str | None) -> str:
    if requested:
        return _normalize_server_value(requested, backend)
    if stored:
        return _normalize_server_value(stored, backend)
    if backend == "codex":
        value = os.environ.get("AC_CODEX_SERVER", "unix://")
        # `unix://` is the sentinel for Codex's default control socket. A
        # generic trailing-slash normalization would turn it into `unix:`.
        return value if value == "unix://" else value.rstrip("/")
    if backend == "zcode":
        # `ws://` 是哨兵：从 ~/.zcode/server/run/status.json 自动探测 core 端口。
        value = os.environ.get("AC_ZCODE_SERVER", "ws://")
        return value if value == "ws://" else value.rstrip("/")
    env_name = "AC_OPENCODE_SERVER" if backend == "opencode" else "AC_KILO_SERVER"
    default = "http://127.0.0.1:8036" if backend == "opencode" else "http://127.0.0.1:8038"
    return os.environ.get(env_name, default).rstrip("/")


def _normalize_server_value(value: str, backend: str) -> str:
    if backend == "codex" and value == "unix://":
        return value
    if backend == "zcode" and value == "ws://":
        return value
    return value.rstrip("/")


def _default_model(backend: str) -> str:
    if backend == "codex":
        return os.environ.get("AC_CODEX_MODEL", DEFAULT_CODEX_MODEL)
    if backend == "zcode":
        return os.environ.get("AC_ZCODE_MODEL", DEFAULT_ZCODE_MODEL)
    return os.environ.get("AC_MODEL", DEFAULT_MODEL)


def _normalize_model(model: str | None, backend: str | None = None) -> str:
    value = (model or "").strip()
    if backend == "zcode":
        return value
    if not value:
        if backend == "codex":
            return DEFAULT_CODEX_MODEL
        return DEFAULT_MODEL
    if backend == "codex":
        return value
    value = value.removeprefix("kilo/")
    return value if "/" in value else f"gateway/{value}"


def _validate_id(value: str) -> None:
    if not _ID_RE.fullmatch(value):
        raise ValueError("session ID 只能包含字母、数字、点、下划线、冒号和短横线，长度不超过 128")


def _append_log(path: Path | None, prompt: str, *, result: AgentResult | None = None, error: str = "") -> None:
    if path is None:
        return
    with path.open("a", encoding="utf-8") as log_file:
        log_file.write(f"prompt: {prompt.strip()}\n")
        if result is not None:
            log_file.write(f"session: {result.conversation_id}\n")
            log_file.write(f"backend_session: {result.backend_session_id}\n")
            log_file.write(f"model: {result.model}\n")
            log_file.write(f"text:\n{result.text}\n")
            if result.events:
                log_file.write(f"events: {result.events!r}\n")
        if error:
            log_file.write(f"error: {error}\n")
        log_file.write("\n")
