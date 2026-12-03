"""用户级配置文件：`~/.config/agent-call/config.json`。

配置文件只提供默认值，优先级低于命令行参数与环境变量；文件不存在或
内容损坏时保持原有行为（损坏时向 stderr 给一行警告）。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    backend: str | None = None
    cwd: str | None = None
    detach_default: bool = False


def config_path() -> Path:
    override = os.environ.get("AC_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "agent-call" / "config.json"


def load_config(path: str | Path | None = None) -> Config:
    file = Path(path) if path is not None else config_path()
    if not file.exists():
        return Config()
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"ac: 忽略无法解析的配置文件 {file}：{exc}", file=sys.stderr)
        return Config()
    if not isinstance(data, dict):
        print(f"ac: 忽略格式错误的配置文件 {file}：顶层必须是对象", file=sys.stderr)
        return Config()
    backend = data.get("backend")
    cwd = data.get("cwd")
    return Config(
        backend=str(backend) if isinstance(backend, str) and backend.strip() else None,
        cwd=str(cwd) if isinstance(cwd, str) and cwd.strip() else None,
        detach_default=bool(data.get("detach_default", False)),
    )