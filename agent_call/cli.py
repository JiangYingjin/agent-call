"""ac CLI：一个位置参数 + 一个可选会话句柄。

是否后台执行、任务状态查看与停止通过子命令完成；``ac "prompt"`` 的前台
行为与输出格式保持不变。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import replace
from typing import Any

from .codex_rpc import CodexRpcClient, CodexRpcError
from .codex_threads import format_thread_item, format_thread_summary
from .config import load_config
from .continuation import DEFAULT_HANDOFF_TOKENS, continue_session
from .control import INTERRUPT, STEER, SessionControl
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
from .inbox import STEER as STEER_KIND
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
from .runtime import AgentResult, _resolve_server, _resolve_session_id, prepare_session
from .store import SessionStore

# 与真实子命令形近、最容易误当 prompt 的单词；仅用于提示。
_SUGGESTED_COMMANDS = {
    "list": "jobs",
    "ls": "jobs",
    "ps": "jobs",
    "alive": "jobs",
    "state": "status",
    "tail": "log",
    "kill": "stop",
}

# 裸单词（纯小写字母/连字符）且不是已知子命令时，判定为「疑似打错的子命令」。
_BARE_WORD_RE = re.compile(r"^[a-z][a-z-]{1,20}$")


JOB_COMMANDS = ("jobs", "status", "log", "wait", "stop", "bg")
CONTROL_COMMANDS = (
    "serve",
    "send",
    "queue",
    "inbox",
    "discard",
    "requeue",
    "should-handoff",
    "handoff",
    "interrupt",
    "steer",
    "continue",
    "next",
    "session",
    "rename",
    "busy",
    "thread",
)
DEFAULT_BACKEND = "zcode"
# 后端入口只通过命令行、环境变量或配置文件提供；不在代码里写死本机地址。
_SERVER_ENV = {
    "kilo": "AC_KILO_SERVER",
    "opencode": "AC_OPENCODE_SERVER",
    "codex": "AC_CODEX_SERVER",
    "zcode": "AC_ZCODE_SERVER",
}
_MODEL_ENV = {"codex": "AC_CODEX_MODEL", "zcode": "AC_ZCODE_MODEL"}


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
    parser.add_argument(
        "--event-json",
        action="store_true",
        help="将结构化事件以 AC_EVENT <json> 行输出到 stderr（仅前台，供编排器消费）",
    )
    return parser


def _is_unknown_subcommand(args_list: list[str]) -> bool:
    """裸单词 + 无有效 prompt 内容时，视为疑似打错的子命令。

    只拦「第一个词是纯小写单词」且「后面没有非选项参数」的情形：
    `ac list`、`ac ls --json` 会被拦；`ac check this repo` 仍按 prompt 正常执行。
    """
    first = args_list[0]
    if first in JOB_COMMANDS or first in CONTROL_COMMANDS:
        return False
    if not _BARE_WORD_RE.match(first):
        return False
    for arg in args_list[1:]:
        if not arg.startswith("-"):
            return False
    return True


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
        except (
            FileNotFoundError,
            ValueError,
            TimeoutError,
            DriverAlreadyRunning,
            CodexRpcError,
        ) as exc:
            print(f"ac: {exc}", file=sys.stderr)
            return 1
    elif args_list and _is_unknown_subcommand(args_list):
        # 典型翻车：`ac list` / `ac ls` 会把单词当成 prompt 真去调 agent，
        # 表现为「卡住」并消耗额度。这里拦住裸单词并提示用 `--` 显式转义。
        print(
            f"ac: 未识别的子命令 {args_list[0]!r}（已拦住，不会当成 prompt 发送）",
            file=sys.stderr,
        )
        hint = _SUGGESTED_COMMANDS.get(args_list[0])
        if hint:
            print(f"ac: 你想找的是不是 `ac {hint}`？", file=sys.stderr)
        print(
            "ac: 可用子命令：" + "、".join((*JOB_COMMANDS, *CONTROL_COMMANDS)),
            file=sys.stderr,
        )
        print(
            f"ac: 若确实要把 {args_list[0]!r} 当 prompt，请写 `ac -- {args_list[0]}`",
            file=sys.stderr,
        )
        return 2
    return _run_agent_command(args_list)


# ---- 前台 / 后台调用 ----


def _run_agent_command(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    prompt = _read_prompt(args)
    config = load_config()
    backend = _pick(args.backend, "AC_BACKEND", config.backend)
    effective_backend = backend or DEFAULT_BACKEND
    cwd = _pick(args.cwd, "AC_CWD", config.cwd)
    model = _pick_model(args.model, effective_backend, config)
    server = _pick_server(args.server, effective_backend, config)
    retries = max(0, args.retry or 0)
    detach = config.detach_default if args.detach is None else args.detach

    if detach:
        if args.event_json:
            print("ac: --event-json 仅支持前台执行（不要与 -d/--detach 同用）", file=sys.stderr)
            return 2
        return _start_detached(
            args, prompt, backend=backend, model=model, cwd=cwd, server=server, retries=retries
        )

    options = RunOptions(
        session_id=args.session_id,
        backend=backend,
        model=model,
        cwd=cwd,
        server_url=server,
        timeout=args.timeout,
        retries=retries,
    )
    try:
        result = run_with_retry(
            prompt,
            options,
            on_event=_print_event_json if args.event_json else (
                _print_event if args.verbose else None
            ),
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


def _pick_model(cli_value: str | None, backend: str, config: Any) -> str | None:
    """解析默认模型；运行时自己会读取后端专属环境变量，这里只补配置文件层。"""

    if cli_value:
        return cli_value
    specific = _MODEL_ENV.get(backend)
    if specific and os.environ.get(specific, "").strip():
        return None
    if os.environ.get("AC_MODEL", "").strip():
        return None
    return config.model


def _pick_server(cli_value: str | None, backend: str, config: Any) -> str | None:
    """解析后端服务地址；环境变量优先于配置文件，未设置时返回 None 交给运行时默认值。"""

    if cli_value:
        return cli_value
    env_name = _SERVER_ENV.get(backend)
    if env_name and os.environ.get(env_name, "").strip():
        return None
    return config.servers.get(backend)


def _start_detached(
    args: argparse.Namespace,
    prompt: str,
    *,
    backend: str | None,
    model: str | None,
    cwd: str | None,
    server: str | None,
    retries: int,
) -> int:
    session_id = _resolve_session_id(args.session_id)
    spec = JobSpec(
        session_id=session_id,
        backend=backend or DEFAULT_BACKEND,
        model=model or "",
        cwd=cwd or "",
        server_url=server or "",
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


def _print_event_json(event: dict) -> None:
    """把结构化事件写成单行 JSON，供 Sortie 等编排器逐行消费。"""
    print(
        "AC_EVENT " + json.dumps(event, ensure_ascii=False, separators=(",", ":")),
        file=sys.stderr,
        flush=True,
    )


# ---- job 子命令 ----


def _run_job_command(command: str, rest: list[str]) -> int:
    parser = _job_parser(command)
    args = parser.parse_args(rest)
    if command == "jobs":
        return _cmd_jobs(args)
    if command == "stop" and not args.job:
        if not (args.session_id or os.environ.get("AC_SESSION_ID", "").strip()):
            raise ValueError("ac stop 需要 job id，或 -s/--session 按会话停止")
        return _cmd_stop_session(args)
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
    if command == "discard":
        return _cmd_discard(args)
    if command == "requeue":
        return _cmd_requeue(args)
    if command == "interrupt":
        return _cmd_interrupt(args)
    if command == "steer":
        return _cmd_steer(args)
    if command == "should-handoff":
        return _cmd_should_handoff(args)
    if command == "handoff":
        return _cmd_handoff(args)
    if command in ("continue", "next"):
        return _cmd_continue(args)
    if command == "session":
        return _cmd_session(args)
    if command == "rename":
        return _cmd_rename(args)
    if command == "busy":
        return _cmd_busy(args)
    if command == "thread":
        return _cmd_thread(args)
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
        parser.add_argument("--goal", help="目标模式的不透明 goal_id；随会话链复制")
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
        parser.add_argument("--goal", help="绑定/切换该会话的 goal_id")
        parser.add_argument(
            "--auto-handoff",
            action="store_true",
            help="自动拉起的 driver 在轮次边界按上下文成本决定继续或交接（仅 ZCode 有数据）",
        )
        parser.add_argument(
            "--remaining-turns",
            type=int,
            default=None,
            help="auto-handoff 的成本模型预计剩余轮次 R；省略时按队列深度估计",
        )
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "inbox":
        parser = argparse.ArgumentParser(prog="ac inbox")
        parser.add_argument("-s", "--session", dest="session_id", help="ac 外层会话 ID")
        parser.add_argument("--limit", type=int, default=20)
        parser.add_argument(
            "--status",
            choices=("pending", "running", "done", "failed", "interrupted", "cancelled"),
        )
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "discard":
        parser = argparse.ArgumentParser(
            prog="ac discard",
            description="取消会话中排队（pending）的消息，不影响正在执行的回合",
        )
        parser.add_argument("-s", "--session", dest="session_id", help="ac 外层会话 ID")
        parser.add_argument("--reason", default="discarded by ac discard")
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "requeue":
        parser = argparse.ArgumentParser(prog="ac requeue")
        parser.add_argument("message", help="消息 ID")
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "interrupt":
        parser = argparse.ArgumentParser(
            prog="ac interrupt", description="停止会话当前正在执行的回合"
        )
        parser.add_argument("-s", "--session", dest="session_id", help="ac 外层会话 ID")
        parser.add_argument(
            "--wait", action="store_true", help="等待当前回合真正退出（最多 --timeout 秒）"
        )
        parser.add_argument("--timeout", type=float, default=30)
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "steer":
        parser = argparse.ArgumentParser(
            prog="ac steer",
            description="插队：中断当前回合并让这条消息成为下一条执行（类似 ZCode 引导模式）",
        )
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
        parser.add_argument("--goal", help="目标模式 goal_id；交接时复制到新会话")
        parser.add_argument("--json", action="store_true")
        return parser
    if command in ("continue", "next"):
        parser = argparse.ArgumentParser(
            prog="ac continue",
            description="任务未完成时继续：ac 决定同会话还是新会话，并启动下一次执行",
        )
        parser.add_argument("instruction", nargs="?", help="下一步指令；省略时从 stdin 读取")
        parser.add_argument("-s", "--session", dest="session_id", required=True)
        parser.add_argument(
            "--handoff-tokens",
            type=int,
            default=DEFAULT_HANDOFF_TOKENS,
            help=f"上下文超过多少 token 时切换新会话（默认 {DEFAULT_HANDOFF_TOKENS}；0 关闭）",
        )
        parser.add_argument("--intent", help="切换新会话时要求读取的 INTENT 绝对路径")
        parser.add_argument("--handoff-doc", help="切换新会话时要求读取的 HANDOFF 绝对路径")
        parser.add_argument("--goal", help="目标模式 goal_id；随会话链复制")
        parser.add_argument("--price-mode", default=None)
        parser.add_argument(
            "--timeout",
            type=float,
            default=DEFAULT_TIMEOUT,
            help="zusage/zhandoff 观测超时秒数",
        )
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "rename":
        parser = argparse.ArgumentParser(
            prog="ac rename",
            description="重命名 ZCode 会话标题（显示层；ac 直接写会话库与任务索引，桌面端刷新后可见）",
        )
        parser.add_argument("title", nargs="?", help="新标题；省略时从 stdin 读取")
        parser.add_argument("-s", "--session", dest="session_id", required=True)
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "session":
        parser = argparse.ArgumentParser(prog="ac session")
        sub = parser.add_subparsers(dest="session_command", required=True)
        show = sub.add_parser("show")
        show.add_argument("-s", "--session", dest="session_id", required=True)
        show.add_argument("--json", action="store_true")
        find = sub.add_parser("find")
        find.add_argument("--backend-session", required=True)
        find.add_argument("--json", action="store_true")
        cur = sub.add_parser("current")
        cur.add_argument("--cwd")
        cur.add_argument("--goal")
        cur.add_argument("--json", action="store_true")
        return parser
    if command == "busy":
        parser = argparse.ArgumentParser(prog="ac busy")
        parser.add_argument("-s", "--session", dest="session_id", required=True)
        parser.add_argument("--json", action="store_true")
        return parser
    if command == "thread":
        parser = argparse.ArgumentParser(
            prog="ac thread",
            description="读取 Codex 线程与子 agent 记录（app-server thread/items/list）",
        )
        sub = parser.add_subparsers(dest="thread_command", required=True)
        list_parser = sub.add_parser("list", help="列出某线程的直接子线程（如子 agent）")
        list_parser.add_argument("parent_thread_id", nargs="?", help="父 Codex 线程 ID")
        list_parser.add_argument("-s", "--session", dest="session_id", help="从 ac 会话解析父线程 ID")
        list_parser.add_argument("--limit", type=int, default=20, help="返回条数（1-100）")
        list_parser.add_argument("--cursor", help="分页 cursor")
        list_parser.add_argument("--server", help="Codex app-server 地址")
        list_parser.add_argument("--json", action="store_true")
        items_parser = sub.add_parser("items", help="读取线程最新记录（默认倒序）")
        items_parser.add_argument("thread_id", nargs="?", help="Codex 线程 ID")
        items_parser.add_argument("-s", "--session", dest="session_id", help="从 ac 会话解析线程 ID")
        items_parser.add_argument("--turn", help="只读某一 turn")
        items_parser.add_argument("--limit", type=int, default=20, help="返回条数（1-100）")
        items_parser.add_argument("--cursor", help="分页 cursor")
        items_parser.add_argument("--asc", action="store_true", help="按时间正序（默认倒序，最新在前）")
        items_parser.add_argument("--server", help="Codex app-server 地址")
        items_parser.add_argument("--json", action="store_true")
        return parser
    raise ValueError(f"未知子命令：{command}")


def _cmd_serve(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args.session_id)
    config = load_config()
    backend = _pick(args.backend, "AC_BACKEND", config.backend)
    effective_backend = backend or DEFAULT_BACKEND
    cwd = _pick(args.cwd, "AC_CWD", config.cwd)
    model = _pick_model(args.model, effective_backend, config)
    server = _pick_server(args.server, effective_backend, config)
    record = prepare_session(
        session_id,
        backend=backend,
        model=model,
        cwd=cwd,
        server_url=server,
        goal_id=getattr(args, "goal", None),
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


def _start_driver(record: Any, idle_timeout: float, *,
                  auto_handoff: bool = False,
                  remaining_turns: int | None = None) -> Job:
    job = create_driver_job(
        session_id=record.conversation_id,
        backend=record.backend,
        model=record.model,
        cwd=record.cwd,
        server_url=record.server_url,
        idle_timeout=idle_timeout,
        auto_handoff=auto_handoff,
        remaining_turns=remaining_turns,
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
    if getattr(args, "goal", None) and record.goal_id != args.goal:
        record = SessionStore().update(session_id, goal_id=args.goal)

    inbox = SessionInbox()
    message = inbox.enqueue(session_id, text)
    job = _ensure_driver_after_enqueue(
        record, inbox, message, no_start=args.no_start, idle_timeout=args.idle_timeout,
        auto_handoff=bool(getattr(args, "auto_handoff", False)),
        remaining_turns=getattr(args, "remaining_turns", None),
    )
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


def _ensure_driver_after_enqueue(
    record: Any,
    inbox: SessionInbox,
    message: InboxMessage,
    *,
    no_start: bool,
    idle_timeout: float,
    auto_handoff: bool = False,
    remaining_turns: int | None = None,
) -> Job | None:
    """入队后确保有驱动消费；返回本次自动拉起的 job（没有则为 None）。

    ``auto_handoff`` 只在**本次拉起驱动**时生效：常驻 driver 在轮次边界按上下文
    成本决定继续或交接（仅 ZCode 有数据）。已有 driver 的会话不会被改配置。
    """

    if no_start:
        return None
    if not driver_alive(record.conversation_id):
        return _start_driver(record, idle_timeout, auto_handoff=auto_handoff,
                             remaining_turns=remaining_turns)
    # 驱动可能恰好在这条消息入队前后空闲退出；短暂复核一次，
    # 避免消息卡在 pending 却没有人消费。
    time.sleep(0.15)
    current = inbox.get(message.id)
    if (
        current is not None
        and current.status == "pending"
        and not driver_alive(record.conversation_id)
    ):
        return _start_driver(record, idle_timeout, auto_handoff=auto_handoff,
                             remaining_turns=remaining_turns)
    return None


def _active_process_alive(state: Any) -> bool:
    """活动回合的 PID 是否还活着；用于崩溃后避免无意义等待。"""

    if not state.active:
        return False
    try:
        os.kill(state.active_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _require_session(session_id: str) -> Any:
    record = SessionStore().get(session_id)
    if record is None:
        raise ValueError(
            f"会话不存在：{session_id}；先用 ac serve -s {session_id} -b <backend> --cwd <dir> 初始化"
        )
    return record


def _cmd_interrupt(args: argparse.Namespace) -> int:
    if not (args.session_id or os.environ.get("AC_SESSION_ID", "").strip()):
        raise ValueError("ac interrupt 需要 -s/--session（或设置 AC_SESSION_ID）")
    session_id = _resolve_session_id(args.session_id)
    _require_session(session_id)
    control = SessionControl()
    before = control.state(session_id)
    if before.active and not _active_process_alive(before):
        control.clear_active(session_id)
        before = control.state(session_id)
    state = control.request_interrupt(session_id, INTERRUPT)
    if args.wait:
        deadline = time.monotonic() + (args.timeout or 30)
        while time.monotonic() < deadline:
            state = control.state(session_id)
            if not state.active:
                break
            time.sleep(0.2)
    active = state.active
    if args.json:
        print(
            json.dumps(
                {
                    "session_id": session_id,
                    "status": "interrupt_timeout" if active else "interrupt_requested",
                    "was_active": before.active,
                    "target_message_id": state.interrupt_message_id or None,
                    "active": active,
                },
                ensure_ascii=False,
            )
        )
        return 1 if active else 0
    if not before.active:
        print(
            f"[ac] 会话 {session_id} 当前没有运行中的回合；中断请求已记录，"
            "不会影响下一轮"
        )
        return 0
    print(
        f"[ac] 已请求中断 session={session_id} "
        f"target={state.interrupt_message_id or '-'}"
    )
    if active:
        print("[ac] 当前回合仍在退出中；可加 --wait 或增大 --timeout 等待确认")
        return 1 if args.wait else 0
    return 0


def _cmd_steer(args: argparse.Namespace) -> int:
    if not (args.session_id or os.environ.get("AC_SESSION_ID", "").strip()):
        raise ValueError("ac steer 需要 -s/--session（或设置 AC_SESSION_ID）")
    session_id = _resolve_session_id(args.session_id)
    text = args.text
    if text is None:
        if sys.stdin.isatty():
            raise ValueError("缺少消息内容；请直接传入或通过 stdin 管道输入")
        text = sys.stdin.read()
    if not text.strip():
        raise ValueError("消息内容不能为空")

    record = _require_session(session_id)
    if record.status == "handoff":
        target = HandoffLog().latest_target(session_id)
        hint = f"；请改用 ac steer -s {target}" if target else ""
        raise ValueError(f"会话 {session_id} 已交接{hint}")

    control = SessionControl()
    inbox = SessionInbox()
    # 先入队再请求中断：即使中断没来得及生效，这条消息也不会丢，
    # 并且以 steer 优先级排在所有普通 pending 之前。
    message = inbox.enqueue(session_id, text, kind=STEER_KIND)
    state = control.state(session_id)
    interrupted = bool(state.active)
    if interrupted:
        state = control.request_interrupt(session_id, STEER)
    job = _ensure_driver_after_enqueue(
        record, inbox, message, no_start=args.no_start, idle_timeout=args.idle_timeout,
        auto_handoff=bool(getattr(args, "auto_handoff", False)),
        remaining_turns=getattr(args, "remaining_turns", None),
    )
    print(
        f"[ac] steer queued msg={message.id} seq={message.seq} session={session_id} "
        f"interrupted={str(interrupted).lower()}",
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
                        "kind": message.kind,
                        "interrupted": interrupted,
                        "target_message_id": state.interrupt_message_id or None,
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
                    "kind": final.kind,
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


def _cmd_stop_session(args: argparse.Namespace) -> int:
    session_id = _resolve_session_id(args.session_id)
    _require_session(session_id)
    control = SessionControl()
    inbox = SessionInbox()
    before = control.state(session_id)
    if before.active and not _active_process_alive(before):
        control.clear_active(session_id)
        before = control.state(session_id)
    running = driver_alive(session_id) or before.active
    if not running:
        # 没有驱动/活动回合：清掉可能残留的停止请求，避免下次 serve 立刻退出。
        control.clear_stop(session_id)
        if args.json:
            print(
                json.dumps(
                    {"session_id": session_id, "status": "idle", "discarded": 0},
                    ensure_ascii=False,
                )
            )
        else:
            print(f"[ac] 会话 {session_id} 未在运行")
        return 0

    control.request_stop(session_id)
    discarded = inbox.cancel_pending(session_id) if args.discard_pending else 0
    deadline = time.monotonic() + (args.timeout or 30)
    stopped = False
    while time.monotonic() < deadline:
        state = control.state(session_id)
        if not driver_alive(session_id) and not state.active:
            stopped = True
            break
        time.sleep(0.2)
    status = "stopped" if stopped else "stop_timeout"
    if args.json:
        print(
            json.dumps(
                {
                    "session_id": session_id,
                    "status": status,
                    "discarded": discarded,
                },
                ensure_ascii=False,
            )
        )
    elif stopped:
        extra = f"，已取消 {discarded} 条排队消息" if discarded else ""
        print(f"[ac] 已停止会话 {session_id}{extra}")
    else:
        print(
            f"ac: 已请求停止会话 {session_id}，但 {args.timeout:g}s 内仍未退出",
            file=sys.stderr,
        )
    return 0 if stopped else 1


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


def _record_dict(record) -> dict:
    return {
        "session_id": record.conversation_id,
        "backend_session_id": record.backend_session_id,
        "backend": record.backend,
        "model": record.model,
        "cwd": record.cwd,
        "status": record.status,
        "goal_id": record.goal_id,
        "root_session_id": record.root_session_id,
        "updated_at": record.updated_at,
    }


def _driver_auto_handoff(session_id: str) -> bool | None:
    """当前 serve 驱动是否带 auto-handoff；无驱动或读不到返回 None。"""
    try:
        for meta in list_jobs(limit=200):
            if (
                meta.get("kind") == "serve"
                and meta.get("session_id") == session_id
                and meta.get("status") in ("queued", "running")
            ):
                return bool(meta.get("auto_handoff"))
    except Exception:  # noqa: BLE001 - 观测信息缺失不影响主流程
        return None
    return None


def _cmd_session(args: argparse.Namespace) -> int:
    store = SessionStore()
    records = []
    if args.session_command == "show":
        record = store.get(args.session_id)
        if record is None:
            raise ValueError(f"会话不存在：{args.session_id}")
        records = [record]
    elif args.session_command == "find":
        records = [
            record
            for record in store.find_by_backend_session(args.backend_session)
            if record.status != "handoff"
        ]
        if not records:
            records = store.find_by_backend_session(args.backend_session)
    else:  # current
        if getattr(args, "goal", None):
            record = store.latest_in_goal(args.goal)
            records = [record] if record else []
        elif getattr(args, "cwd", None):
            record = store.current_for_cwd(args.cwd)
            records = [record] if record else []
        else:
            raise ValueError("ac session current 需要 --goal 或 --cwd")
    if args.json:
        payload = [_record_dict(record) for record in records]
        if args.session_command == "show" and payload:
            # 交接链与驱动存活：Tower 等外部调度据此跟随 handoff target、
            # 判断能否安全做空闲交接（driver 活着时交给轮次边界自己处理）。
            target = HandoffLog().latest_target(records[0].conversation_id)
            payload[0]["handoff_target"] = target
            alive = driver_alive(records[0].conversation_id, db_path=store.db_path)
            payload[0]["driver_alive"] = alive
            payload[0]["driver_auto_handoff"] = (
                _driver_auto_handoff(records[0].conversation_id) if alive else None
            )
        print(json.dumps(payload[0] if args.session_command != "find" and payload else payload,
                         ensure_ascii=False))
        return 0 if records else 1
    if not records:
        print("(no session)")
        return 1
    for record in records:
        print(
            f"{record.conversation_id}\t{record.backend}\t{record.status}\t"
            f"goal={record.goal_id or '-'}\troot={record.root_session_id or '-'}\t"
            f"backend_session={record.backend_session_id or '-'}"
        )
    return 0


def _cmd_rename(args: argparse.Namespace) -> int:
    from .session_rename import rename_session_title

    raw = (args.session_id or "").strip()
    if not raw:
        raise ValueError("ac rename 需要 -s/--session")
    store = SessionStore()
    record = store.get(raw)
    if record is not None:
        if record.backend != "zcode":
            raise ValueError(f"ac rename 目前只支持 zcode 后端（当前 {record.backend}）")
        sid = record.backend_session_id or raw
    else:
        sid = raw
    if not sid.startswith(("sess_", "session_")):
        raise ValueError(
            f"找不到 ac 会话 {raw!r}；也可直接传 ZCode session id（sess_...）"
        )
    title = args.title if args.title is not None else sys.stdin.read()
    result = rename_session_title(sid, title)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"renamed {sid} -> {result['title']}")
    return 0


def _cmd_thread(args: argparse.Namespace) -> int:
    if args.thread_command == "list":
        return _cmd_thread_list(args)
    if args.thread_command == "items":
        return _cmd_thread_items(args)
    raise ValueError(f"未知 thread 子命令：{args.thread_command}")


def _cmd_thread_list(args: argparse.Namespace) -> int:
    parent_thread_id = _resolve_thread_id(args.parent_thread_id, args.session_id)
    limit = _validate_thread_limit(args.limit)
    server = _codex_thread_server(args.server)
    with CodexRpcClient(server) as client:
        result = client.thread_list(
            parent_thread_id=parent_thread_id,
            limit=limit,
            cursor=args.cursor,
        )
    if args.json:
        print(json.dumps({"parent_thread_id": parent_thread_id, **result}, ensure_ascii=False))
        return 0
    threads = result.get("data") or []
    if not threads:
        print("(no threads)")
    else:
        for thread in threads:
            print(format_thread_summary(thread))
    if result.get("nextCursor"):
        print(f"[ac] next_cursor={result['nextCursor']}", file=sys.stderr)
    return 0


def _cmd_thread_items(args: argparse.Namespace) -> int:
    thread_id = _resolve_thread_id(args.thread_id, args.session_id)
    limit = _validate_thread_limit(args.limit)
    direction = "asc" if args.asc else "desc"
    server = _codex_thread_server(args.server)
    with CodexRpcClient(server) as client:
        result = client.thread_items(
            thread_id,
            limit=limit,
            turn_id=args.turn,
            cursor=args.cursor,
            sort_direction=direction,
        )
    if args.json:
        print(json.dumps({"thread_id": thread_id, **result}, ensure_ascii=False))
        return 0
    entries = result.get("data") or []
    if not entries:
        print("(no items)")
    else:
        blocks = [format_thread_item(entry) for entry in entries]
        print("\n".join(block for block in blocks if block))
    if result.get("nextCursor"):
        print(f"[ac] next_cursor={result['nextCursor']}", file=sys.stderr)
    return 0


def _resolve_thread_id(thread_id: str | None, session_id: str | None) -> str:
    explicit = (thread_id or "").strip()
    explicit_sid = (session_id or "").strip()
    if explicit and explicit_sid:
        raise ValueError("线程 ID 与 -s/--session 只能指定一个")
    if explicit:
        return explicit
    sid = explicit_sid or os.environ.get("AC_SESSION_ID", "").strip()
    if not sid:
        raise ValueError("需要 Codex 线程 ID 或 -s/--session")
    record = SessionStore().get(sid)
    if record is None:
        raise ValueError(f"会话不存在：{sid}")
    if record.backend != "codex":
        raise ValueError(f"会话 {sid} 的后端是 {record.backend}，不是 codex")
    if not record.backend_session_id:
        raise ValueError(f"会话 {sid} 还没有 Codex 线程 ID（尚未执行过）")
    return record.backend_session_id


def _validate_thread_limit(limit: int) -> int:
    if limit < 1 or limit > 100:
        raise ValueError("--limit 必须在 1 到 100 之间")
    return limit


def _codex_thread_server(cli_server: str | None) -> str:
    config = load_config()
    picked = _pick_server(cli_server, "codex", config)
    return _resolve_server("codex", picked, None)


def _cmd_busy(args: argparse.Namespace) -> int:
    """一次进程内查询 pending/running，供 Tower 替代两次 ac inbox 子进程。"""
    session_id = _resolve_session_id(args.session_id)
    inbox = SessionInbox()
    pending = inbox.pending_count(session_id)
    running = len(inbox.list(session_id, limit=50, statuses=("running",)))
    payload = {
        "session_id": session_id,
        "busy": bool(pending or running),
        "pending": pending,
        "running": running,
    }
    print(json.dumps(payload, ensure_ascii=False) if args.json else str(payload["busy"]).lower())
    return 0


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
                        "kind": message.kind,
                        "priority": message.priority,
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
        print(f"{'SEQ':<5}{'KIND':<7}{'STATUS':<12}{'MSG':<32}{'CREATED':<22}PREVIEW")
        for message in reversed(messages):
            preview = " ".join(message.text.split())[:50]
            print(
                f"{message.seq:<5}{message.kind:<7}{message.status:<12}{message.id:<32}"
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


def _cmd_discard(args: argparse.Namespace) -> int:
    """取消排队消息。与 `ac stop --discard-pending` 的区别：不碰正在跑的回合。

    控制面 hold 用的是这个语义：冻结后不该再有新回合被拉起，但已经开跑的
    那一轮让它自然结束，避免中途打断留下半截状态。
    """
    session_id = _resolve_session_id(args.session_id)
    inbox = SessionInbox()
    discarded = inbox.cancel_pending(session_id, reason=args.reason)
    if args.json:
        print(json.dumps({"session_id": session_id, "discarded": discarded}))
    else:
        print(f"[ac] 已取消 {discarded} 条排队消息（会话 {session_id}）")
    return 0


def _cmd_requeue(args: argparse.Namespace) -> int:
    inbox = SessionInbox()
    message = inbox.requeue(args.message)
    if args.json:
        print(json.dumps({"id": message.id, "seq": message.seq, "status": message.status}))
    else:
        print(f"[ac] requeued msg={message.id} seq={message.seq}")
    return 0


def _cmd_continue(args: argparse.Namespace) -> int:
    instruction = args.instruction
    if instruction is None:
        if sys.stdin.isatty():
            raise ValueError("缺少下一步指令；请直接传入或通过 stdin 管道输入")
        instruction = sys.stdin.read()
    if not instruction.strip():
        raise ValueError("下一步指令不能为空")

    store = SessionStore()
    record = store.get(args.session_id)
    if record is None:
        raise ValueError(f"会话不存在：{args.session_id}")
    outcome = continue_session(
        record,
        instruction,
        store=store,
        handoff_tokens=args.handoff_tokens,
        intent_path=args.intent,
        handoff_doc=args.handoff_doc,
        goal_id=getattr(args, "goal", None),
        timeout=args.timeout,
        price_mode=args.price_mode,
        continue_gate=load_config().continue_gate,
    )
    if args.json:
        print(json.dumps(outcome.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(
        f"[ac] continue session={outcome.session_id} "
        f"action={outcome.action} job={outcome.job_id}"
    )
    if outcome.context is not None:
        print(
            f"[ac] context={outcome.context} "
            f"hard_guard={outcome.hard_guard} threshold={outcome.handoff_tokens}"
        )
    if outcome.action == "handoff":
        print(f"[ac] handoff {outcome.requested_session_id} -> {outcome.session_id}")
    print(f"[ac] job: {outcome.job_id}")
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
    if record.status == "handoff":
        target = HandoffLog().latest_target(record.conversation_id)
        hint = f"；请改用 ac handoff -s {target}" if target else ""
        raise ValueError(f"会话 {record.conversation_id} 已交接{hint}")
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
        goal_id=getattr(args, "goal", None),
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
    if command == "stop":
        parser.add_argument(
            "job", nargs="?", help="job id（支持唯一前缀、last）；省略时用 -s 停止会话"
        )
        parser.add_argument("--force", action="store_true", help="立即 SIGKILL")
        parser.add_argument("-s", "--session", dest="session_id", help="按会话停止驱动")
        parser.add_argument("--timeout", type=float, default=30, help="等待停止的超时秒数")
        parser.add_argument(
            "--discard-pending", action="store_true", help="同时取消所有排队中的消息"
        )
        parser.add_argument("--json", action="store_true")
        return parser
    parser.add_argument("job", help="job id（支持唯一前缀、last）")
    if command == "status":
        parser.add_argument("--json", action="store_true", help="输出 JSON")
    elif command == "log":
        parser.add_argument("-f", "--follow", action="store_true", help="跟随到 job 结束")
    elif command == "wait":
        parser.add_argument("--timeout", type=float, default=0, help="等待超时秒数，0 表示不限制")
        parser.add_argument("-q", "--quiet", action="store_true", help="不输出状态行")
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