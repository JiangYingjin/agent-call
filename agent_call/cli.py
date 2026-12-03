"""ac CLI：一个位置参数 + 一个可选会话句柄。

是否后台执行、任务状态查看与停止通过子命令完成；``ac "prompt"`` 的前台
行为与输出格式保持不变。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from .config import load_config
from .events import format_event
from .jobs import (
    Job,
    JobSpec,
    RunOptions,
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
from .runtime import AgentResult, _resolve_session_id, run_agent

JOB_COMMANDS = ("jobs", "status", "log", "wait", "stop", "bg")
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
            f"{str(meta.get('job_id')):<29}"
            f"{str(meta.get('session_id'))[:23]:<24}"
            f"{str(meta.get('backend')):<10}"
            f"{str(meta.get('status')):<12}"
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