"""ac CLI：一个位置参数 + 一个可选会话句柄。"""

from __future__ import annotations

import argparse
import json
import sys

from .events import format_event
from .runtime import run_agent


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
    parser.add_argument("-v", "--verbose", action="store_true", help="将 reasoning、工具调用和进度输出到 stderr")
    parser.add_argument("--json", action="store_true", help="以单个 JSON 对象输出结果")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    prompt = args.prompt
    if prompt is None:
        if sys.stdin.isatty():
            build_parser().error("缺少 prompt；请直接传入指令或通过 stdin 管道输入")
        prompt = sys.stdin.read()
    if not prompt.strip():
        build_parser().error("prompt 不能为空")

    try:
        result = run_agent(
            prompt,
            session_id=args.session_id,
            backend=args.backend,
            model=args.model,
            cwd=args.cwd,
            server_url=args.server,
            timeout=args.timeout,
            on_event=_print_event if args.verbose else None,
        )
    except Exception as exc:
        print(f"ac: {exc}", file=sys.stderr)
        return 1

    print(f"[ac] session: {result.conversation_id}", file=sys.stderr)
    if args.json:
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
    return 0


def _print_event(event: dict) -> None:
    for line in format_event(event):
        print(line, file=sys.stderr, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
