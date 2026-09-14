"""Agent 调用的轻量可观测性辅助。"""

from __future__ import annotations

import time
from pathlib import Path

LOG_BASE = Path.home() / "log" / "agent_call"


def make_run_id() -> str:
    """生成适合日志文件名和 Flow run_id 的短时间 ID。"""
    timestamp = time.time()
    date = time.strftime("%Y%m%d_%H%M%S", time.localtime(timestamp))
    milliseconds = int((timestamp % 1) * 1000)
    return f"{date}_{milliseconds:03d}"


def log_path_for_run_id(run_id: str) -> Path:
    """将 run_id 映射到按日期分层的日志文件。"""
    parts = run_id.split("_", 2)
    if len(parts) >= 2 and len(parts[0]) == 8 and parts[0].isdigit():
        year, month, day = parts[0][:4], parts[0][4:6], parts[0][6:8]
        time_part = "_".join(parts[1:])
        path = LOG_BASE / year / month / day / f"{time_part}.log"
    else:
        path = LOG_BASE / f"{run_id}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
