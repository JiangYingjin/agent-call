"""ac CLI：一个位置参数 + 一个可选会话句柄。

是否后台执行、任务状态查看与停止通过子命令完成；``ac "prompt"`` 的前台
行为与输出格式保持不变。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import replace
from typing import Any

from .config import load_config
from .events import format_event
from .handoff import (
    CONTINUE,
    DEFAULT_TIMEOUT,
    HANDOFF,
    HandoffLog,
    decide,
    perform_handoff,
    resolve_remaining_turns,
)
from .inbox import (
    TERMINAL,
    DriverAlreadyRunning,
    InboxMessage,
    SessionInbox,
    driver_alive,
)
from .jobs import (
    Job,
    JobSpec,
    RunOptions,
    create_driver_job,
    create_job,
    follow_log,
    list_jobs,
    reconcile,
    resolve_job,
    run_with_retry,
    status_report,
    stop_job,
    wait_job,
)
from .runtime import AgentResult, _resolve_session_id, prepare_session
from .store import SessionStore

JOB_COMMANDS = ("jobs", "status", "log", "wait", "stop", "bg")
CONTROL_COMMANDS = (
    "serve",
    "send",
    "queue",
    "inbox",
    "requeue",
    "should-handoff",
    "handoff",
)
DEFAULT_BACKEND = "opencode"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ac",
        description="调用有状态 Agent；无 session 创建新会话，有 session 继续上下文",
    )
    parser.add_argument("prompt", nargs="?", help="Agent 指令；省略时从 stdin 读取")
    parser.add_argument("-s", "--session", dest="session_id", help="ac 外层逻辑会话 ID")
    parser.add_argument(
        "-b",
        "--backend",
        choices=("kilo", "opencode", "codex", "zcode"),
        help="Agent 后端",
    )
    parser.add_argument(
        "-m",
        "--model",
        help="模型名；Codex 后端省略时使用 app-server 默认模型",
    )
    parser.add_argument("--cwd", help="Agent 工作目录，首次创建会话时绑定")
    parser.add_argument("--server", help="后端服务地址；会话首次创建时绑定")
    parser.add_argument("--timeout", type=float, default=0, help="执行超时秒数，0 表示不限制")
    parser.add_argument(
        "--retry",
        type=int,
        default=None,
        help="可重试错误（流式中断/超时/连接失败）的重试次数，默认 0",
    )
    parser.add_argument(
        "-d",
        "--detach",
        dest="detach",
        action="store_true",
        default=None,
        help="后台执行并立即返回 job id（别名：ac bg）",
    )
    parser.add_argument(
        "--no-detach",
        dest="detach",
        action="store_false",
        help="强制前台执行（覆盖 config 的 detach_default）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="将 reasoning、工具调用和进度输出到 stderr")
    parser.add_argument("--json", action="store_true", help="以单个 JSON 对象输出结果")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        print("ac: 已中断", file=sys.stderr)
        return 130


def _main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "--":
        args_list = args_list[1:]
    elif args_list and args_list[0] in JOB_COMMANDS:
        command, rest = args_list[0], args_list[1:]
        try:
            if command == "bg":
                return _run_agent_command(["--detach", *rest])
            return _run_job_command(command, rest)
        except (FileNotFoundError, ValueError, TimeoutError) as exc:
            print(f"ac: {exc}", file=sys.stderr)
            return 1
    elif args_list and args_list[0] in CONTROL_COMMANDS:
        command, rest = args_list[0], args_list[1:]
        try:
            return _run_control_command(command, rest)
        except (FileNotFoundError, ValueError, TimeoutError, DriverAlreadyRunning) as exc:
            print(f"ac: {exc}", file=sys.stderr)
            return 1
    return _run_agent_command(args_list)


# ---- 前台 / 后台调用 ----


def _run_agent_command(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    prompt = _read_prompt(args)
    config = load_config()
    backend = _pick(args.backend, "AC_BACKEND", config.backend)
    cwd = _pick(args.cwd, "AC_CWD", config.cwd)
    retries = max(0, args.retry or 0)
    detach = config.detach_default if args.detach is None else args.detach

    if detach:
        return _start_detached(args, prompt, backend=backend, cwd=cwd, retries=retries)

    options = RunOptions(
        session_id=args.session_id,
        backend=backend,
        model=args.model,
        cwd=cwd,
        server_url=args.server,
        timeout=args.timeout,
        retries=retries,
    )
    try:
        result = run_with_retry(
            prompt,
            options,
            on_event=_print_event if args.verbose else None,
            attempt_hook=_print_attempt if retries else None,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 统一转成非零退出码
        print(f"ac: {exc}", file=sys.stderr)
        return 1
    _print_result(result, args.json)
    return 0


def _read_prompt(args: argparse.Namespace) -> str:
    prompt = args.prompt
    if prompt is None:
        if sys.stdin.isatty():
            build_parser().error("缺少 prompt；请直接传入指令或通过 stdin 管道输入")
        prompt = sys.stdin.read()
    if not prompt.strip():
        build_parser().error("prompt 不能为空")
    return prompt


def _pick(cli_value: str | None, env_name: str, config_value: str | None) -> str | None:
    """优先级：命令行 > 环境变量 > 配置文件。"""

    if cli_value:
        return cli_value
    env_value = os.environ.get(env_name, "").strip()
    if env_value:
        return env_value
    return config_value


def _start_detached(
    args: argparse.Namespace,
    prompt: str,
    *,
    backend: str | None,
    cwd: str | None,
    retries: int,
) -> int:
    session_id = _resolve_session_id(args.session_id)
    spec = JobSpec(
        session_id=session_id,
        backend=backend or DEFAULT_BACKEND,
        model=args.model or "",
        cwd=cwd or "",
        server_url=args.server or "",
        timeout=args.timeout,
        retries=retries,
        verbose=args.verbose,
        json_output=args.json,
    )
    try:
        job = create_job(spec, prompt)
    except Exception as exc:  # noqa: BLE001
        print(f"ac: 创建后台任务失败：{exc}", file=sys.stderr)
        return 1
    print(f"[ac] job: {job.job_id} (session: {session_id})", file=sys.stderr)
    if args.json:
        print(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "session_id": session_id,
                    "backend": spec.backend,
                    "cwd": spec.cwd,
                    "status": "queued",
                },
                ensure_ascii=False,
            )
        )
    else:
        print(job.job_id)
    return 0


def _print_result(result: AgentResult, json_output: bool) -> None:
    print(f"[ac] session: {result.conversation_id}", file=sys.stderr)
    if json_output:
        print(
            json.dumps(
                {
                    "session_id": result.conversation_id,
                    "backend_session_id": result.backend_session_id,
                    "backend": result.backend,
                    "model": result.model,
                    "cwd": result.cwd,
                    "status": "completed",
                    "text": result.text,
                },
                ensure_ascii=False,
            )
        )
    elif result.text:
        sys.stdout.write(result.text)
        if not result.text.endswith("\n"):
            sys.stdout.write("\n")


def _print_attempt(attempt: dict[str, Any]) -> None:
    if attempt.get("status") != "failed":
        return
    error = str(attempt.get("error") or "").splitlines()[0][:300]
    retryable = "可重试" if attempt.get("retryable") else "不可重试"
    print(f"[ac] attempt {attempt.get('attempt')} 失败（{retryable}）：{error}", file=sys.stderr)


def _print_event(event: dict) -> None:
    for line in format_event(event):
        print(line, file=sys.stderr, flush=True)


# ---- job 子命令 ----


def _run_job_command(command: str, rest: list[str]) -> int:
    parser = _job_parser(command)
    args = parser.parse_args(rest)
    if command == "jobs":
        return _cmd_jobs(args)
    job = resolve_job(args.job)
    if command == "status":
        return _cmd_status(job, args)
    if command == "log":
        return follow_log(job, follow=args.follow)
    if command == "wait":
        meta = wait_job(job, timeout=args.timeout)
        if not args.quiet:
            print(
                f"[ac] job {job.job_id} {meta.get('status')} "
                f"exit={meta.get('exit_code')} session={meta.get('session_id')}",
                file=sys.stderr,
            )
        return _exit_code(meta)
    if command == "stop":
        meta = stop_job(job, force=args.force)
        print(
            f"[ac] job {job.job_id} {meta.get('status')} exit={meta.get('exit_code')}",
            file=sys.stderr,
        )
        return 0
    raise ValueError(f"未知子命令：{command}")


# ---- 会话队列：serve / send / inbox ----


def _run_control_command(command: str, rest: list[str]) -> int:
    parser = _control_parser(command)
    args = parser.parse_args(rest)
    if command == "serve":
        return _cmd_serve(args)
    if command in ("send", "queue"):
        return _cmd_send(args)
    if command == "inbox":
        return _cmd_inbox(args)
    if command == "requeue":
        return _cmd_requeue(args)
    if command == "should-handoff":
        return _cmd_should_handoff(args)
    if command == "handoff":
        return _cmd_handoff(args)
    raise ValueError(f"未知子命令：{command}")


def _control_parser(command: str) -> argparse.ArgumentParser:
    if command == "serve":
        parser = argparse.ArgumentParser(prog="ac serve")
        parser.add_argument("-s", "--session", dest="session_id", help="ac 外层会话 ID")
        parser.add_argument(
            "-b", "--backend", choices=("kilo", "opencode", "codex", "zcode")
        )
        parser.add_argument("-m", "--model")
        parser.add_argument("--cwd")
        parser.add_argument("--server")
        parser.add_argument("--turn-timeout", type=float, default=0)
        parser.add_argument(
            "--idle-timeout",
            type=float,
            default=3600,
            help="空闲多少秒后退出；0 表示常驻",
        )
        parser.add_argument("--max-turns", type=int, default=0, help="处理多少轮后退出；0 表示不限")
        parser.add_argument("--stop-on-error", action="store_true", help="某轮失败后停止")
        parser.add_argument(
            "--auto-handoff",
            action="store_true",
            help="轮次边界按上下文成本自动决定继续或交接（仅 ZCode 有数据）",
        )
        parser.add_argument(
            "--remaining-turns",
            type=int,
            default=None,
            help="预计剩余轮次 R；省略时按 max-turns 剩余或队列深度估计",
        )
        parser.add_argument("--handoff-intent", help="交接时要求新会话读取的 INTENT 绝对路径")
        parser.add_argument("--handoff-doc", help="交接时要求新会话读取的 HANDOFF 绝对路径")
        parser.add_argument(
            "--handoff-price-mode",
            help="传给 zhandoff 的 --price-mode（actual_peak/actual_offpeak/official_*）",
        )
        parser.add_argument(
            "--handoff-timeout",
            type=float,
            default=0,
            help="单次 zusage/zhandoff 观测超时秒数；0 使用默认 5 秒",
        )
        parser.add_argument("--foreground", action="store_true", help="前台运行（调试用）")
        parser.add_argument("--json", action="store_true")
        return parser
    if command in ("send", "queue"):
        parser = argparse.ArgumentParser(prog="ac send")
        parser.add_argument("text", nargs="?", help="消息内容；省略时从 stdin 读取")
        parser.add_argument("-s", "--session", dest="session_id", help="ac 外层会话 ID")
        parser.add_argument("--wait", action="store_true", help="等待本条消息执行完并输出结果")
        parser.add_argument("--timeout", type=float, default=0, help="--wait 的超时秒数，0 表示不限制")
        parser.add_argument("--no-start", action="store_true", help="没有驱动时不自动启动")
        parser.add_argument(
            "--idle-timeout",
            type=float,
            default=3600,
            help="自动启动驱动时的空闲退出秒数；0 表示常驻",
        )
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "inbox":
        parser = argparse.ArgumentParser(prog="ac inbox")
        parser.add_argument("-s", "--session", dest="session_id", help="ac 外层会话 ID")
        parser.add_argument("--limit", type=int, default=20)
        parser.add_argument(
            "--status",
            choices=("pending", "running", "done", "failed", "cancelled"),
        )
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "requeue":
        parser = argparse.ArgumentParser(prog="ac requeue")
        parser.add_argument("message", help="消息 ID")
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "should-handoff":
        parser = argparse.ArgumentParser(prog="ac should-handoff")
        parser.add_argument("-s", "--session", dest="session_id", required=True)
        parser.add_argument("--remaining-turns", type=int, default=None)
        parser.add_argument("--price-mode", default=None)
        parser.add_argument(
            "--timeout",
            type=float,
            default=DEFAULT_TIMEOUT,
            help="zusage/zhandoff 观测超时秒数",
        )
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "handoff":
        parser = argparse.ArgumentParser(prog="ac handoff")
        parser.add_argument("-s", "--session", dest="session_id", required=True)
        parser.add_argument("--remaining-turns", type=int, default=None)
        parser.add_argument("--price-mode", default=None)
        parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
        parser.add_argument("--intent", help="INTENT 绝对路径")
        parser.add_argument("--handoff-doc", help="HANDOFF 绝对路径")
        parser.add_argument("--json", action="store_true")
        return parser
    raise ValueError(f"未知子命令：{command}")


def _cmd_serve(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args.session_id)
    config = load_config()
    backend = _pick(args.backend, "AC_BACKEND", config.backend)
    cwd = _pick(args.cwd, "AC_CWD", config.cwd)
    record = prepare_session(
        session_id,
        backend=backend,
        model=args.model,
        cwd=cwd,
        server_url=args.server,
    )
    if driver_alive(session_id):
        raise DriverAlreadyRunning(f"会话已有常驻驱动：{session_id}")

    if args.foreground:
        from .driver import run_foreground

        return run_foreground(
            session_id,
            idle_timeout=args.idle_timeout,
            max_turns=args.max_turns,
            stop_on_error=args.stop_on_error,
            turn_timeout=args.turn_timeout,
            auto_handoff=args.auto_handoff,
            remaining_turns=args.remaining_turns,
            handoff_intent=args.handoff_intent,
            handoff_doc=args.handoff_doc,
            handoff_price_mode=args.handoff_price_mode,
            handoff_timeout=args.handoff_timeout,
        )

    job = create_driver_job(
        session_id=session_id,
        backend=record.backend,
        model=record.model,
        cwd=record.cwd,
        server_url=record.server_url,
        idle_timeout=args.idle_timeout,
        max_turns=args.max_turns,
        stop_on_error=args.stop_on_error,
        turn_timeout=args.turn_timeout,
        auto_handoff=args.auto_handoff,
        remaining_turns=args.remaining_turns,
        handoff_intent=args.handoff_intent or "",
        handoff_doc=args.handoff_doc or "",
        handoff_price_mode=args.handoff_price_mode or "",
        handoff_timeout=args.handoff_timeout,
    )
    print(f"[ac] serve job: {job.job_id} (session: {session_id})", file=sys.stderr)
    if args.json:
        print(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "session_id": session_id,
                    "backend": record.backend,
                    "model": record.model,
                    "cwd": record.cwd,
                    "status": "queued",
                    "kind": "serve",
                    "auto_handoff": bool(args.auto_handoff),
                },
                ensure_ascii=False,
            )
        )
    else:
        print(job.job_id)
    return 0


def _start_driver(record: Any, idle_timeout: float) -> Job:
    job = create_driver_job(
        session_id=record.conversation_id,
        backend=record.backend,
        model=record.model,
        cwd=record.cwd,
        server_url=record.server_url,
        idle_timeout=idle_timeout,
    )
    print(f"[ac] 已自动启动 serve job: {job.job_id}", file=sys.stderr)
    return job


def _cmd_send(args: argparse.Namespace) -> int:
    if not (args.session_id or os.environ.get("AC_SESSION_ID", "").strip()):
        raise ValueError("ac send 需要 -s/--session（或设置 AC_SESSION_ID）")
    session_id = _resolve_session_id(args.session_id)
    text = args.text
    if text is None:
        if sys.stdin.isatty():
            raise ValueError("缺少消息内容；请直接传入或通过 stdin 管道输入")
        text = sys.stdin.read()
    if not text.strip():
        raise ValueError("消息内容不能为空")

    record = SessionStore().get(session_id)
    if record is None:
        raise ValueError(
            f"会话不存在：{session_id}；先用 ac serve -s {session_id} -b <backend> --cwd <dir> 初始化"
        )
    if record.status == "handoff":
        target = HandoffLog().latest_target(session_id)
        hint = f"；请改用 ac send -s {target}" if target else ""
        raise ValueError(f"会话 {session_id} 已交接{hint}")

    inbox = SessionInbox()
    message = inbox.enqueue(session_id, text)
    job = None
    if not args.no_start:
        if not driver_alive(session_id):
            job = _start_driver(record, args.idle_timeout)
        else:
            # 驱动可能恰好在这条消息入队前后空闲退出；短暂复核一次，
            # 避免消息卡在 pending 却没有人消费。
            time.sleep(0.15)
            current = inbox.get(message.id)
            if (
                current is not None
                and current.status == "pending"
                and not driver_alive(session_id)
            ):
                job = _start_driver(record, args.idle_timeout)
    print(
        f"[ac] queued msg={message.id} seq={message.seq} session={session_id}",
        file=sys.stderr,
    )
    if not args.wait:
        if args.json:
            print(
                json.dumps(
                    {
                        "message_id": message.id,
                        "session_id": session_id,
                        "seq": message.seq,
                        "status": message.status,
                        "driver_job_id": job.job_id if job else None,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            print(message.id)
        return 0

    final = _wait_message(inbox, message, timeout=args.timeout)
    if args.json:
        print(
            json.dumps(
                {
                    "message_id": final.id,
                    "session_id": session_id,
                    "seq": final.seq,
                    "status": final.status,
                    "text": final.result_text,
                    "error": final.error,
                    "driver_job_id": job.job_id if job else None,
                },
                ensure_ascii=False,
            )
        )
    elif final.status == "done":
        text_out = final.result_text or ""
        if text_out:
            sys.stdout.write(text_out)
            if not text_out.endswith("\n"):
                sys.stdout.write("\n")
    if final.status != "done":
        print(f"ac: 消息 {final.id} {final.status}：{final.error or ''}", file=sys.stderr)
        return 1
    return 0


def _wait_message(
    inbox: SessionInbox, message: InboxMessage, *, timeout: float = 0
) -> InboxMessage:
    deadline = time.monotonic() + timeout if timeout and timeout > 0 else None
    missing_driver_since: float | None = None
    while True:
        current = inbox.get(message.id)
        if current is None:
            raise ValueError(f"消息不存在：{message.id}")
        if current.status in TERMINAL:
            return current
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError(f"等待消息超时：{message.id}")
        if not driver_alive(current.conversation_id):
            if missing_driver_since is None:
                missing_driver_since = time.monotonic()
            elif time.monotonic() - missing_driver_since >= 3.0:
                if current.status == "running":
                    inbox.mark_failed(current.id, "驱动已退出但消息未结算")
                    latest = inbox.get(current.id)
                    if latest is not None:
                        return latest
                raise RuntimeError(
                    f"驱动未运行，消息仍在队列：{current.id}；用 ac serve 启动驱动"
                )
        else:
            missing_driver_since = None
        time.sleep(0.3)


def _cmd_inbox(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args.session_id)
    inbox = SessionInbox()
    if args.status:
        messages = inbox.list(
            session_id, limit=args.limit, statuses=(args.status,)
        )
    else:
        messages = inbox.list(session_id, limit=args.limit)
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "id": message.id,
                        "seq": message.seq,
                        "status": message.status,
                        "created_at": message.created_at,
                        "started_at": message.started_at,
                        "ended_at": message.ended_at,
                        "text": message.text,
                        "result_text": message.result_text,
                        "error": message.error,
                    }
                    for message in reversed(messages)
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not messages:
        print(f"会话 {session_id} 的收件箱为空")
    else:
        print(f"{'SEQ':<5}{'STATUS':<11}{'MSG':<32}{'CREATED':<22}PREVIEW")
        for message in reversed(messages):
            preview = " ".join(message.text.split())[:50]
            print(
                f"{message.seq:<5}{message.status:<11}{message.id:<32}"
                f"{message.created_at:<22}{preview}"
            )
    events = HandoffLog(inbox.db_path).for_session(session_id)
    if events:
        print()
        for event in events:
            if event.get("old_session_id") == session_id:
                flow = f"→ {event.get('new_session_id')}"
            else:
                flow = f"← {event.get('old_session_id')}"
            print(
                f"handoff {flow} at {event.get('created_at')} "
                f"moved={event.get('pending_moved')} "
                f"src={event.get('zhandoff_bin') or '-'} reason={event.get('reason')}"
            )
    return 0


def _cmd_requeue(args: argparse.Namespace) -> int:
    inbox = SessionInbox()
    message = inbox.requeue(args.message)
    if args.json:
        print(json.dumps({"id": message.id, "seq": message.seq, "status": message.status}))
    else:
        print(f"[ac] requeued msg={message.id} seq={message.seq}")
    return 0


# ---- handoff 决策与执行 ----


def _decision_for(
    record: Any,
    args: argparse.Namespace,
    *,
    pending: int = 0,
    max_turns: int = 0,
    turns_completed: int = 0,
):
    remaining, r_source = resolve_remaining_turns(
        args.remaining_turns, pending, max_turns, turns_completed
    )
    return decide(
        record.conversation_id,
        backend=record.backend,
        backend_session_id=record.backend_session_id,
        remaining_turns=remaining,
        r_source=r_source,
        timeout=getattr(args, "timeout", DEFAULT_TIMEOUT) or DEFAULT_TIMEOUT,
        price_mode=getattr(args, "price_mode", None),
    )


def _cmd_should_handoff(args: argparse.Namespace) -> int:
    record = SessionStore().get(args.session_id)
    if record is None:
        raise ValueError(f"会话不存在：{args.session_id}")
    inbox = SessionInbox()
    pending = inbox.pending_count(args.session_id)
    decision = _decision_for(record, args, pending=pending)
    if args.json:
        print(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(
        f"session: {decision.conversation_id} "
        f"({record.backend} {record.backend_session_id or '-'})"
    )
    print(f"action:  {decision.action}")
    print(f"reason:  {decision.reason}")
    print(
        f"context: {decision.context if decision.context is not None else '-'} tokens"
    )
    print(f"turns:   R={decision.remaining_turns} ({decision.r_source})")
    if decision.requests_per_turn is not None:
        hit = (
            f" · 缓存命中 {decision.cache_hit_rate:.1%}"
            if decision.cache_hit_rate is not None
            else ""
        )
        print(f"rate:    q={decision.requests_per_turn:.1f} 请求/轮{hit}")
    print(
        f"limits:  C*={decision.threshold if decision.threshold is not None else '-'}"
        f" · 硬护栏={decision.hard_guard if decision.hard_guard is not None else '-'}"
    )
    if decision.savings is not None:
        print(f"savings: ${decision.savings:.3f}")
    if decision.zhandoff_verdict:
        print(f"zhandoff: {decision.zhandoff_verdict}")
    if decision.zhandoff_bin:
        suffix = (
            "（AC_ZHANDOFF_BIN 覆盖，可能是测试替身，数字不代表真实会话）"
            if decision.zhandoff_overridden
            else ""
        )
        print(f"source:  {decision.zhandoff_bin}{suffix}")
    if decision.degraded:
        print("degraded: true（观测不可用，降级为继续）")
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    store = SessionStore()
    record = store.get(args.session_id)
    if record is None:
        raise ValueError(f"会话不存在：{args.session_id}")
    inbox = SessionInbox()
    pending = inbox.pending_count(args.session_id)
    decision = _decision_for(record, args, pending=pending)
    if decision.action == CONTINUE:
        decision = replace(decision, action=HANDOFF, reason=f"manual：{decision.reason}")
    previous = inbox.list(args.session_id, limit=1, statuses=("done",))
    last_result = (previous[0].result_text or "") if previous else ""
    outcome = perform_handoff(
        record,
        decision,
        store=store,
        inbox=inbox,
        intent_path=args.intent,
        handoff_doc=args.handoff_doc,
        last_result=last_result,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "old_session_id": outcome.old_session_id,
                    "new_session_id": outcome.new_session_id,
                    "moved_messages": outcome.moved_messages,
                    "prompt_message_id": outcome.prompt_message_id,
                    "decision": decision.to_dict(),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(
        f"[ac] handoff {outcome.old_session_id} -> {outcome.new_session_id} "
        f"moved={outcome.moved_messages}"
    )
    print(f"[ac] 交接提示 msg={outcome.prompt_message_id}（新会话首条）")
    print(f"[ac] 继续投递：ac send -s {outcome.new_session_id} \"...\"")
    return 0


def _job_parser(command: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"ac {command}")
    if command == "jobs":
        parser.add_argument("--limit", type=int, default=20, help="最多显示条数")
        parser.add_argument("--json", action="store_true", help="输出 JSON")
        return parser
    parser.add_argument("job", help="job id（支持唯一前缀、last）")
    if command == "status":
        parser.add_argument("--json", action="store_true", help="输出 JSON")
    elif command == "log":
        parser.add_argument("-f", "--follow", action="store_true", help="跟随到 job 结束")
    elif command == "wait":
        parser.add_argument("--timeout", type=float, default=0, help="等待超时秒数，0 表示不限制")
        parser.add_argument("-q", "--quiet", action="store_true", help="不输出状态行")
    elif command == "stop":
        parser.add_argument("--force", action="store_true", help="立即 SIGKILL")
    return parser


def _cmd_jobs(args: argparse.Namespace) -> int:
    metas = list_jobs(args.limit)
    if args.json:
        print(json.dumps(metas, ensure_ascii=False, indent=2))
        return 0
    if not metas:
        print("还没有任何 job")
        return 0
    header = f"{'JOB':<29}{'SESSION':<24}{'BACKEND':<10}{'STATUS':<12}{'DURATION'}"
    print(header)
    for meta in metas:
        report = status_report(meta)
        print(
            f"{meta.get('job_id')!s:<29}"
            f"{str(meta.get('session_id'))[:23]:<24}"
            f"{meta.get('backend')!s:<10}"
            f"{meta.get('status')!s:<12}"
            f"{_duration(report.get('duration_seconds'))}"
        )
    return 0


def _cmd_status(job: Job, args: argparse.Namespace) -> int:
    meta = reconcile(job)
    report = status_report(meta)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    keys = (
        "job_id",
        "kind",
        "session_id",
        "backend",
        "model",
        "cwd",
        "status",
        "exit_code",
        "pid",
        "started_at",
        "ended_at",
        "duration_seconds",
        "turns_completed",
        "turns_failed",
        "idle_timeout",
        "last_activity_at",
        "retries",
        "prompt_sha256",
        "last_error",
    )
    for key in keys:
        value = report.get(key)
        if value in (None, "", []):
            continue
        print(f"{key}: {value}")
    attempts = report.get("attempts") or []
    if attempts:
        print("attempts:")
        for attempt in attempts:
            print(
                f"  #{attempt.get('attempt')} {attempt.get('status')} "
                f"session={attempt.get('session_id')} "
                f"({str(attempt.get('error') or '')[:120]})"
            )
    if job.result_path.exists():
        print(f"result: {job.result_path}")
    print(f"log: {job.log_path}")
    return 0


def _exit_code(meta: dict[str, Any]) -> int:
    code = meta.get("exit_code")
    if isinstance(code, int):
        return code
    return 0 if meta.get("status") == "done" else 1


def _duration(seconds: Any) -> str:
    if seconds is None:
        return "-"
    value = float(seconds)
    if value < 60:
        return f"{value:.1f}s"
    minutes, rest = divmod(int(value), 60)
    if minutes < 60:
        return f"{minutes}m{rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


if __name__ == "__main__":
    raise SystemExit(main())