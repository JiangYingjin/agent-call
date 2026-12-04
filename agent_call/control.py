"""会话控制面：跨进程的中断 / 停止请求。

控制面只记录"用户想把这一轮停下来"的意图，不直接操作后端连接。真正的
中断由正在执行该回合的进程（``runtime.run_agent`` 的 watchdog）看到
``interrupt_seq`` 增长后调用后端原生中断完成。这样前台 ``ac -s``、
``ac bg`` 和 ``ac serve`` 三种执行形态都走同一条路径，控制命令也不需
知道驱动 PID 或后端会话 ID。

用单调递增的 ``interrupt_seq`` / ``stop_seq`` 而不是布尔标志，是为了
避免"请求 → 消费 → 清空"之间的竞态：每个回合在开始时记下基线，只有
基线之后的增长才算数；迟到的请求不会误伤下一轮。
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .store import SessionStore

INTERRUPT = "interrupt"
STEER = "steer"
STOP = "stop"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass(frozen=True)
class ControlState:
    conversation_id: str
    interrupt_seq: int
    interrupt_reason: str
    interrupt_message_id: str
    interrupt_at: str
    stop_seq: int
    stop_at: str
    active_message_id: str
    active_pid: int
    active_started_at: str

    @property
    def active(self) -> bool:
        return bool(self.active_message_id) and self.active_pid > 0

    @property
    def interrupted(self) -> bool:
        return self.interrupt_seq > 0


class SessionControl:
    """``session_control`` 表的读写入口；与收件箱共用同一个 SQLite 库。"""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(
            db_path or os.environ.get("AC_STATE_DB", "") or SessionStore().db_path
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS session_control (
                        conversation_id TEXT PRIMARY KEY,
                        interrupt_seq INTEGER NOT NULL DEFAULT 0,
                        interrupt_reason TEXT NOT NULL DEFAULT '',
                        interrupt_message_id TEXT NOT NULL DEFAULT '',
                        interrupt_at TEXT NOT NULL DEFAULT '',
                        stop_seq INTEGER NOT NULL DEFAULT 0,
                        stop_at TEXT NOT NULL DEFAULT '',
                        active_message_id TEXT NOT NULL DEFAULT '',
                        active_pid INTEGER NOT NULL DEFAULT 0,
                        active_started_at TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL DEFAULT ''
                    )
                    """
                )

    # ---- 查询 ----

    def state(self, conversation_id: str) -> ControlState:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM session_control WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        if row is None:
            return ControlState(conversation_id, 0, "", "", "", 0, "", "", 0, "")
        return ControlState(
            conversation_id=conversation_id,
            interrupt_seq=int(row["interrupt_seq"]),
            interrupt_reason=str(row["interrupt_reason"] or ""),
            interrupt_message_id=str(row["interrupt_message_id"] or ""),
            interrupt_at=str(row["interrupt_at"] or ""),
            stop_seq=int(row["stop_seq"]),
            stop_at=str(row["stop_at"] or ""),
            active_message_id=str(row["active_message_id"] or ""),
            active_pid=int(row["active_pid"] or 0),
            active_started_at=str(row["active_started_at"] or ""),
        )

    def is_active(self, conversation_id: str) -> bool:
        return self.state(conversation_id).active

    # ---- 写入 ----

    def request_interrupt(
        self, conversation_id: str, reason: str = INTERRUPT
    ) -> ControlState:
        """请求停止当前回合；目标消息取请求时刻正在执行的那条。"""

        now = _now()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO session_control
                        (conversation_id, interrupt_seq, interrupt_reason,
                         interrupt_message_id, interrupt_at, updated_at)
                    VALUES (?, 1, ?, COALESCE((
                        SELECT active_message_id FROM session_control
                        WHERE conversation_id = ?
                    ), ''), ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        interrupt_seq = interrupt_seq + 1,
                        interrupt_reason = excluded.interrupt_reason,
                        interrupt_message_id = COALESCE(
                            NULLIF(active_message_id, ''), ''
                        ),
                        interrupt_at = excluded.interrupt_at,
                        updated_at = excluded.updated_at
                    """,
                    (conversation_id, reason, conversation_id, now, now),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return self.state(conversation_id)

    def request_stop(self, conversation_id: str) -> ControlState:
        """请求停止整个会话驱动；同时中断当前回合。"""

        now = _now()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO session_control
                        (conversation_id, interrupt_seq, interrupt_reason,
                         interrupt_message_id, interrupt_at, stop_seq, stop_at,
                         updated_at)
                    VALUES (?, 1, ?, COALESCE((
                        SELECT active_message_id FROM session_control
                        WHERE conversation_id = ?
                    ), ''), ?, 1, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        interrupt_seq = interrupt_seq + 1,
                        interrupt_reason = excluded.interrupt_reason,
                        interrupt_message_id = COALESCE(
                            NULLIF(active_message_id, ''), ''
                        ),
                        interrupt_at = excluded.interrupt_at,
                        stop_seq = stop_seq + 1,
                        stop_at = excluded.stop_at,
                        updated_at = excluded.updated_at
                    """,
                    (conversation_id, STOP, conversation_id, now, now, now),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return self.state(conversation_id)

    def clear_stop(self, conversation_id: str) -> None:
        """清理未消费的停止请求（没有驱动/活动回合时使用）。"""

        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    "UPDATE session_control SET stop_seq = 0, stop_at = '', "
                    "updated_at = ? WHERE conversation_id = ?",
                    (_now(), conversation_id),
                )

    def set_active(
        self, conversation_id: str, message_id: str, pid: int | None = None
    ) -> None:
        now = _now()
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO session_control
                        (conversation_id, active_message_id, active_pid,
                         active_started_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        active_message_id = excluded.active_message_id,
                        active_pid = excluded.active_pid,
                        active_started_at = excluded.active_started_at,
                        updated_at = excluded.updated_at
                    """,
                    (
                        conversation_id,
                        message_id,
                        int(pid if pid is not None else os.getpid()),
                        now,
                        now,
                    ),
                )

    def clear_active(self, conversation_id: str, message_id: str | None = None) -> None:
        """清除活动回合；传入 message_id 时只清匹配的那一条，避免误清下一轮。"""

        with closing(self._connect()) as connection:
            with connection:
                if message_id:
                    connection.execute(
                        "UPDATE session_control SET active_message_id = '', "
                        "active_pid = 0, active_started_at = '', updated_at = ? "
                        "WHERE conversation_id = ? AND active_message_id = ?",
                        (_now(), conversation_id, message_id),
                    )
                else:
                    connection.execute(
                        "UPDATE session_control SET active_message_id = '', "
                        "active_pid = 0, active_started_at = '', updated_at = ? "
                        "WHERE conversation_id = ?",
                        (_now(), conversation_id),
                    )

    # ---- 判定辅助 ----

    @staticmethod
    def stop_requested_since(state: ControlState, baseline: ControlState) -> bool:
        return state.stop_seq > baseline.stop_seq

    @staticmethod
    def interrupted_since(
        state: ControlState, baseline: ControlState, message_id: str
    ) -> bool:
        """这一轮是否被用户中断（且请求确实指向本轮）。"""

        if state.interrupt_seq <= baseline.interrupt_seq:
            return False
        target = state.interrupt_message_id
        return not target or target == message_id