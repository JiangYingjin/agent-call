"""常驻会话驱动：按顺序消费收件箱，在上一轮结束后启动下一轮。

驱动本身不持有所在会话的 ``SessionStore`` 每轮锁；它只在真正调用
``run_agent`` 时由后者加锁，因此与外部 ``ac -s`` 调用天然串行。驱动自身
用独立文件锁保证"一个会话只有一个驱动"。

进程入口：``python -m agent_call.driver <job_id>``。job 由
``ac serve`` 创建，日志与状态复用 ``ac jobs/status/log/stop``。
"""

from __future__ import annotations

import os
import signal
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any, Callable

from .control import SessionControl
from .events import format_event
from .inbox import (
    DONE,
    FAILED,
    INTERRUPTED,
    PENDING,
    RUNNING,
    InboxMessage,
    SessionInbox,
    driver_lock,
)
from .jobs import Job, now_iso, reconcile
from .runtime import prepare_session, run_agent

Runner = Callable[[str], Any]
EventSink = Callable[[str], None]


@dataclass
class DriveStats:
    turns_completed: int = 0
    turns_failed: int = 0
    turns_interrupted: int = 0
    last_message_id: str | None = None
    session_id: str = ""

    @property
    def attempts(self) -> int:
        """已开始的回合数（完成 + 失败 + 中断），用于日志编号。"""

        return self.turns_completed + self.turns_failed + self.turns_interrupted


# 边界回调：拿到 (当前会话, 统计, 下一条 pending) 后，返回切换信号或 None。
Boundary = Callable[[str, DriveStats, InboxMessage], Any | None]


def _noop(_: str) -> None:
    pass


def drive(
    session_id: str,
    runner: Runner,
    *,
    inbox: SessionInbox | None = None,
    idle_timeout: float = 3600,
    max_turns: int = 0,
    stop_on_error: bool = False,
    poll: float = 0.5,
    should_stop: Callable[[], bool] | None = None,
    log: EventSink = _noop,
    on_turn_done: Callable[[DriveStats, InboxMessage], None] | None = None,
    boundary: Boundary | None = None,
    runner_for: Callable[[str], Runner] | None = None,
    runner_for_message: Callable[[str, InboxMessage], Runner] | None = None,
    on_switch: Callable[[str], None] | None = None,
    control: SessionControl | None = None,
) -> tuple[int, int, str]:
    """消费队列直到空闲超时 / 达到轮次上限 / 收到停止信号。

    返回 ``(退出码, 完成轮数, 结束原因)``。``runner`` 接收消息文本并返回
    带 ``text`` 属性的结果；测试可注入假 runner。

    ``boundary`` 在“已有下一条 pending、尚未标记 running”时调用；返回带
    ``new_session_id`` 的对象即切换会话（handoff），随后用 ``runner_for``
    为新会话构造 runner 并继续消费。返回 None 表示继续当前会话。
    """

    inbox = inbox or SessionInbox()
    control = control or SessionControl(inbox.db_path)
    stopping = should_stop or (lambda: False)
    # 每个会话第一次被驱动时记下 stop_seq 基线：迟到的停止请求（例如上一个
    # 驱动已经退出的遗留值）不会误停新驱动。
    stop_baselines: dict[str, int] = {}

    def stop_requested(current: str) -> bool:
        if current not in stop_baselines:
            stop_baselines[current] = control.state(current).stop_seq
        return control.state(current).stop_seq > stop_baselines[current]

    stale = inbox.fail_stale_running(
        session_id, reason="驱动上次退出时该消息仍在执行；未自动重跑，请用 ac requeue"
    )
    if stale:
        log(f"[ac] 结算了 {stale} 条上次异常退出遗留的 running 消息")

    stats = DriveStats(session_id=session_id)
    last_activity = time.monotonic()
    while True:
        if stopping():
            return 143, stats.turns_completed, "stopped"
        if stop_requested(session_id):
            return 143, stats.turns_completed, "stop_requested"
        message = inbox.next_pending(session_id)
        if message is None:
            if max_turns and stats.turns_completed >= max_turns:
                return 0, stats.turns_completed, "max_turns"
            idle_for = time.monotonic() - last_activity
            if idle_timeout > 0 and idle_for >= idle_timeout:
                return 0, stats.turns_completed, "idle_timeout"
            time.sleep(poll)
            continue

        if boundary is not None:
            switch = boundary(session_id, stats, message)
            if switch is not None:
                previous = session_id
                session_id = str(getattr(switch, "new_session_id", ""))
                if not session_id:
                    raise ValueError("boundary 返回的 new_session_id 为空")
                stats.session_id = session_id
                if on_switch is not None:
                    # 驱动需要同时持有新会话的驱动锁，否则 ac send/--wait 会
                    # 误判“没有驱动”并重复拉起第二个驱动。
                    on_switch(session_id)
                if runner_for is not None:
                    runner = runner_for(session_id)
                log(
                    f"[ac] handoff {previous} -> {session_id} "
                    f"({getattr(switch, 'reason', '')})"
                )
                continue

        # 在标记 running 之前取基线：中断请求只有在“本轮开始后”才归属本轮。
        turn_baseline = control.state(session_id)
        if not inbox.mark_running(message.id):
            # 另一路径抢先处理了同一条（正常不会发生），跳过。
            continue
        control.set_active(session_id, message.id, os.getpid())
        log(
            f"[ac] turn#{stats.attempts + 1} start seq={message.seq} "
            f"msg={message.id} kind={message.kind} chars={len(message.text)}"
        )
        try:
            turn_runner = (
                runner_for_message(session_id, message)
                if runner_for_message is not None
                else runner
            )
            result = turn_runner(message.text)
        except BaseException as exc:  # noqa: BLE001 - 必须落消息终态
            state = control.state(session_id)
            error = f"{type(exc).__name__}: {exc}"
            if control.interrupted_since(
                state, turn_baseline, message.id
            ) or getattr(exc, "interrupted", False):
                inbox.mark_interrupted(message.id, error)
                stats.turns_interrupted += 1
                stats.last_message_id = message.id
                last_activity = time.monotonic()
                log(
                    f"[ac] turn#{stats.attempts} interrupted "
                    f"msg={message.id} reason={state.interrupt_reason}: {error}"
                )
                if on_turn_done is not None:
                    on_turn_done(stats, message)
                continue
            inbox.mark_failed(message.id, error)
            stats.turns_failed += 1
            stats.last_message_id = message.id
            last_activity = time.monotonic()
            log(f"[ac] turn#{stats.attempts} failed msg={message.id}: {error}")
            if on_turn_done is not None:
                on_turn_done(stats, message)
            if stop_on_error:
                return 1, stats.turns_completed, "turn_error"
            continue
        finally:
            control.clear_active(session_id, message.id)

        if getattr(result, "interrupted", False):
            # 后端软停：中断了当前步骤，却仍返回了一句收尾文本。用户意图
            # 是停掉这一轮，不能把收尾文本当正常答案写进队列结果。
            inbox.mark_interrupted(message.id, "用户中断（已丢弃后端收尾文本）")
            stats.turns_interrupted += 1
            stats.last_message_id = message.id
            last_activity = time.monotonic()
            log(
                f"[ac] turn#{stats.attempts} interrupted msg={message.id} "
                "(backend returned trailing text after stop)"
            )
            if on_turn_done is not None:
                on_turn_done(stats, message)
            continue

        text = getattr(result, "text", "")
        inbox.mark_done(message.id, str(text or ""))
        stats.turns_completed += 1
        stats.last_message_id = message.id
        last_activity = time.monotonic()
        log(
            f"[ac] turn#{stats.attempts} done msg={message.id} "
            f"chars={len(str(text or ''))}"
        )
        if on_turn_done is not None:
            on_turn_done(stats, message)
        if max_turns and stats.turns_completed >= max_turns:
            return 0, stats.turns_completed, "max_turns"


def _driver_runner(
    session_id: str, turn_timeout: float, verbose: bool, message_id: str = ""
) -> Runner:
    def run(text: str) -> Any:
        on_event = None
        if verbose:

            def on_event(event: dict[str, Any]) -> None:  # noqa: F811
                for line in format_event(event):
                    print(line, file=sys.stderr, flush=True)

        return run_agent(
            text,
            session_id=session_id,
            timeout=turn_timeout,
            on_event=on_event,
            message_id=message_id or None,
        )

    return run


def _boundary_from_meta(
    meta: dict[str, Any], *, log: EventSink = _noop
) -> Boundary | None:
    """从 serve job 的 meta 构造 auto-handoff 边界回调。"""

    if not meta.get("auto_handoff"):
        return None
    from .handoff import DEFAULT_TIMEOUT, make_boundary

    remaining = meta.get("remaining_turns")
    return make_boundary(
        remaining_turns=int(remaining) if remaining is not None else None,
        max_turns=int(meta.get("max_turns") or 0),
        intent_path=meta.get("handoff_intent") or None,
        handoff_doc=meta.get("handoff_doc") or None,
        price_mode=meta.get("handoff_price_mode") or None,
        timeout=float(meta.get("handoff_timeout") or DEFAULT_TIMEOUT),
        log=log,
    )


def main(job_id: str) -> int:
    job = Job(job_id)
    meta = job.read_meta()
    if meta.get("kind") != "serve":
        print(f"[ac] job {job_id} 不是 serve 驱动", file=sys.stderr)
        return 2
    session_id = str(meta.get("session_id") or "")
    if not session_id:
        job.update(status="failed", exit_code=2, last_error="serve job 缺少 session_id")
        return 2

    turn_timeout = float(meta.get("turn_timeout") or 0)
    idle_timeout = float(meta.get("idle_timeout") or 0)
    max_turns = int(meta.get("max_turns") or 0)
    stop_on_error = bool(meta.get("stop_on_error"))
    verbose = bool(meta.get("verbose"))
    boundary = _boundary_from_meta(meta, log=lambda line: print(line, file=sys.stderr, flush=True))

    # 幂等：会话记录应已由 ac serve 创建；这里兜底并校验绑定。
    prepare_session(session_id, store=None)

    stopping = {"value": False}

    def handle_signal(signum: int, _frame: Any) -> None:
        stopping["value"] = True
        print(f"[ac] 收到信号 {signum}，当前轮结束后退出", file=sys.stderr, flush=True)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    job.update(
        status="running",
        pid=os.getpid(),
        kind="serve",
        started_at=meta.get("started_at") or now_iso(),
        started_ts=meta.get("started_ts") or time.time(),
        ended_at=None,
        last_error="",
    )
    print(
        f"[ac] serve start session={session_id} job={job_id} "
        f"idle_timeout={idle_timeout or 'off'} max_turns={max_turns or 'off'}",
        file=sys.stderr,
        flush=True,
    )

    def persist_turn(current: DriveStats, message: InboxMessage) -> None:
        job.update(
            turns_completed=current.turns_completed,
            turns_failed=current.turns_failed,
            turns_interrupted=current.turns_interrupted,
            last_message_id=current.last_message_id,
            current_session_id=current.session_id,
            last_activity_at=now_iso(),
            last_activity_ts=time.time(),
        )

    control = SessionControl()
    try:
        with ExitStack() as stack:
            stack.enter_context(driver_lock(session_id))
            code, turns, reason = drive(
                session_id,
                _driver_runner(session_id, turn_timeout, verbose),
                idle_timeout=idle_timeout,
                max_turns=max_turns,
                stop_on_error=stop_on_error,
                should_stop=lambda: stopping["value"],
                log=lambda line: print(line, file=sys.stderr, flush=True),
                on_turn_done=persist_turn,
                boundary=boundary,
                runner_for=lambda current: _driver_runner(
                    current, turn_timeout, verbose
                ),
                runner_for_message=lambda current, message: _driver_runner(
                    current, turn_timeout, verbose, message.id
                ),
                on_switch=lambda current: stack.enter_context(
                    driver_lock(current)
                ),
                control=control,
            )
    except Exception as exc:  # noqa: BLE001 - 驱动异常必须落 job 终态
        job.update(
            status="failed",
            exit_code=1,
            ended_at=now_iso(),
            ended_ts=time.time(),
            last_error=str(exc)[:2000],
        )
        print(f"[ac] serve failed: {exc}", file=sys.stderr, flush=True)
        return 1

    final = job.update(
        status="interrupted" if reason in ("stopped", "stop_requested") else "done",
        exit_code=code,
        ended_at=now_iso(),
        ended_ts=time.time(),
        turns_completed=turns,
        last_error=(
            ""
            if code == 0
            else "stopped by ac stop" if reason == "stop_requested" else "stopped by signal"
        ),
    )
    print(
        f"[ac] serve end session={session_id} reason={reason} turns={turns} "
        f"status={final.get('status')}",
        file=sys.stderr,
        flush=True,
    )
    return code


def run_foreground(
    session_id: str,
    *,
    idle_timeout: float = 3600,
    max_turns: int = 0,
    stop_on_error: bool = False,
    turn_timeout: float = 0,
    verbose: bool = False,
    auto_handoff: bool = False,
    remaining_turns: int | None = None,
    handoff_intent: str | None = None,
    handoff_doc: str | None = None,
    handoff_price_mode: str | None = None,
    handoff_timeout: float = 0,
) -> int:
    """前台运行驱动（``ac serve --foreground``，调试用）。"""

    prepare_session(session_id)
    stopping = {"value": False}

    def handle_signal(signum: int, _frame: Any) -> None:
        stopping["value"] = True
        print(f"[ac] 收到信号 {signum}，当前轮结束后退出", file=sys.stderr, flush=True)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    print(
        f"[ac] serve start (foreground) session={session_id} "
        f"idle_timeout={idle_timeout or 'off'} max_turns={max_turns or 'off'}",
        file=sys.stderr,
        flush=True,
    )
    boundary = _boundary_from_meta(
        {
            "auto_handoff": auto_handoff,
            "remaining_turns": remaining_turns,
            "max_turns": max_turns,
            "handoff_intent": handoff_intent,
            "handoff_doc": handoff_doc,
            "handoff_price_mode": handoff_price_mode,
            "handoff_timeout": handoff_timeout,
        },
        log=lambda line: print(line, file=sys.stderr, flush=True),
    )
    with ExitStack() as stack:
        stack.enter_context(driver_lock(session_id))
        code, turns, reason = drive(
            session_id,
            _driver_runner(session_id, turn_timeout, verbose),
            idle_timeout=idle_timeout,
            max_turns=max_turns,
            stop_on_error=stop_on_error,
            should_stop=lambda: stopping["value"],
            log=lambda line: print(line, file=sys.stderr, flush=True),
            boundary=boundary,
            runner_for=lambda current: _driver_runner(current, turn_timeout, verbose),
            runner_for_message=lambda current, message: _driver_runner(
                current, turn_timeout, verbose, message.id
            ),
            on_switch=lambda current: stack.enter_context(driver_lock(current)),
            control=SessionControl(),
        )
    print(
        f"[ac] serve end session={session_id} reason={reason} turns={turns}",
        file=sys.stderr,
        flush=True,
    )
    return code


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("usage: python -m agent_call.driver <job_id>", file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1]))