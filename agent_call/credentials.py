"""从环境变量或 pass 读取 Agent 服务凭据。"""

from __future__ import annotations

import os
import subprocess


def read_credential(entry: str, env_name: str) -> str:
    """环境变量优先，否则读取 pass 的第一行；失败时返回空字符串。"""
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    try:
        result = subprocess.run(
            ["pass", "show", entry],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.splitlines()[0].strip() if result.stdout else ""
