"""用户级配置文件：`~/.config/agent-call/config.json`。

配置文件只提供默认值，优先级低于命令行参数与环境变量；文件不存在或
内容损坏时保持原有行为（损坏时向 stderr 给一行警告）。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

KNOWN_BACKENDS = ("kilo", "opencode", "codex", "zcode")


@dataclass(frozen=True)
class Config:
    backend: str | None = None
    model: str | None = None
    cwd: str | None = None
    detach_default: bool = False
    # 每个后端一个服务地址；命令行 --server 与环境变量优先于这里。
    servers: dict[str, str] = field(default_factory=dict)
    # 自动续跑闸门命令：`ac continue` 前执行，非零退出即拒绝续跑（0/2 放行）。
    # 用于把「暂停控制面」这类外部状态接入续跑链路；不配置则行为不变。
    continue_gate: str | None = None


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
    model = data.get("model")
    cwd = data.get("cwd")
    servers: dict[str, str] = {}
    raw_servers = data.get("servers")
    if isinstance(raw_servers, dict):
        for name, url in raw_servers.items():
            if name not in KNOWN_BACKENDS:
                print(
                    f"ac: 忽略配置文件 {file} 中未知后端 servers.{name}",
                    file=sys.stderr,
                )
                continue
            if isinstance(url, str) and url.strip():
                servers[name] = url.strip()
    gate = data.get("continue_gate")
    return Config(
        backend=str(backend) if isinstance(backend, str) and backend.strip() else None,
        model=str(model) if isinstance(model, str) and model.strip() else None,
        cwd=str(cwd) if isinstance(cwd, str) and cwd.strip() else None,
        detach_default=bool(data.get("detach_default", False)),
        servers=servers,
        continue_gate=str(gate).strip() if isinstance(gate, str) and gate.strip() else None,
    )
