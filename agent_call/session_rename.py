"""ZCode 会话标题重命名（ac rename 的实现）。

ac 连的是 core 的 ``zcode-agent`` 通道；该通道没有 ``renameSession``
（4.1.2 实测 Method not found）。rename 属于 app-control / v4 命令，
需要桌面端 owner 或 presentation rowId，ac 侧不可达。这里直接改两处持久化：

- ``~/.zcode/cli/db/db.sqlite`` → ``session`` 表（title/title_source）
- ``~/.zcode/v2/tasks-index.sqlite`` → ``tasks`` 表（title/title_overridden）

只改标题，不动消息与运行状态；桌面端任务列表需刷新后才能看到新标题。
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_SESSION_DB = "~/.zcode/cli/db/db.sqlite"
DEFAULT_TASKS_INDEX = "~/.zcode/v2/tasks-index.sqlite"
MAX_TITLE_LENGTH = 1024


def rename_session_title(session_id: str, title: str) -> dict[str, Any]:
    """把 ZCode 会话标题改成 ``title``，返回两库的更新结果。"""

    sid = (session_id or "").strip()
    name = (title or "").strip()
    if not sid:
        raise ValueError("session id 不能为空")
    if not name:
        raise ValueError("标题不能为空")
    if len(name) > MAX_TITLE_LENGTH:
        raise ValueError(f"标题最多 {MAX_TITLE_LENGTH} 个字符")

    now = int(time.time() * 1000)
    session_db = Path(
        os.environ.get("AC_ZCODE_SESSION_DB", DEFAULT_SESSION_DB)
    ).expanduser()
    index_db = Path(
        os.environ.get("AC_ZCODE_TASKS_INDEX", DEFAULT_TASKS_INDEX)
    ).expanduser()
    if not session_db.exists():
        raise ValueError(f"ZCode 会话库不存在：{session_db}")

    result: dict[str, Any] = {
        "session_id": sid,
        "title": name,
        "session_db": str(session_db),
        "index_db": str(index_db),
        "session_updated": False,
        "index_updated": False,
    }

    with sqlite3.connect(str(session_db), timeout=10) as connection:
        connection.execute("PRAGMA busy_timeout=5000")
        cursor = connection.execute(
            "UPDATE session SET title=?, title_source='custom', "
            "time_title_updated=?, time_updated=? WHERE id=?",
            (name, now, now, sid),
        )
        result["session_updated"] = cursor.rowcount > 0

    if index_db.exists():
        with sqlite3.connect(str(index_db), timeout=10) as connection:
            connection.execute("PRAGMA busy_timeout=5000")
            cursor = connection.execute(
                "UPDATE tasks SET title=?, title_overridden=1, updated_at=? "
                "WHERE task_id=?",
                (name, now, sid),
            )
            result["index_updated"] = cursor.rowcount > 0

    if not result["session_updated"] and not result["index_updated"]:
        raise ValueError(f"没有找到会话：{sid}")
    return result
