"""后台 job worker 入口：由 ``ac --detach`` 拉起，不面向用户直接调用。"""

from __future__ import annotations

import sys

from .jobs import worker_main


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("用法：python -m agent_call.worker <job_id>", file=sys.stderr)
        return 2
    return worker_main(args[0])


if __name__ == "__main__":
    raise SystemExit(main())