"""会话收件箱：把"运行中追加消息、当前轮结束后按序执行"落在 ac 层。

队列与具体后端无关：Kilo / OpenCode / Codex / ZCode 都复用同一套
``session_input`` 语义——消息先入队，常驻驱动在上一轮结束后才取出下一条，
因此不会打断正在运行的回合。

存储复用 ``SessionStore`` 的 SQLite 数据库（默认
``~/.local/state/ac/state.db``），与后端会话映射同库不同表。驱动互斥使用
独立的文件锁，避免和 ``SessionStore.lock`` 的每轮会话锁互相死锁。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from .store import SessionStore

PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
INTERRUPTED = "interrupted"
CANCELLED = "cancelled"
TERMINAL = (DONE, FAILED, INTERRUPTED, CANCELLED)

NORMAL = "normal"
STEER = "steer"
# steer 消息排在同会话所有普通消息之前；数值越大越先执行。
STEER_PRIORITY = 100


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass(frozen=True)
class InboxMessage:
    id: str
    conversation_id: str
    seq: int
    text: str
    status: str
    created_at: str
    started_at: str | None
    ended_at: str | None
    result_text: str | None
    error: str | None
    job_id: str | None
    priority: int = 0
    kind: str = NORMAL


class DriverAlreadyRunning(RuntimeError):
    """同一会话已经有常驻驱动在运行。"""


class SessionInbox:
    """按会话维护的持久化消息队列。"""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(
            db_path or os.environ.get("AC_STATE_DB", "") or SessionStore().db_path
        )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    # ---- 内部 ----

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                    CREATE TABLE IF NOT EXISTS session_input (
                        id TEXT PRIMARY KEY,
                        conversation_id TEXT NOT NULL,
                        seq INTEGER NOT NULL,
                        text TEXT NOT NULL,
                        status TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        started_at TEXT,
                        ended_at TEXT,
                        result_text TEXT,
                        error TEXT,
                        job_id TEXT
                    )
                    """
            )
            connection.execute(
                """
                    CREATE UNIQUE INDEX IF NOT EXISTS session_input_seq_idx
                    ON session_input(conversation_id, seq)
                    """
            )
            connection.execute(
                """
                    CREATE INDEX IF NOT EXISTS session_input_status_idx
                    ON session_input(conversation_id, status, seq)
                    """
            )
            # 增量迁移：老库没有 priority/kind 两列，补上后用默认值
            # 保持既有消息的顺序语义（普通消息 priority=0）。
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(session_input)")
            }
            if "priority" not in columns:
                connection.execute(
                    "ALTER TABLE session_input "
                    "ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"
                )
            if "kind" not in columns:
                connection.execute(
                    "ALTER TABLE session_input "
                    "ADD COLUMN kind TEXT NOT NULL DEFAULT 'normal'"
                )

    @staticmethod
    def _message(row: sqlite3.Row | None) -> InboxMessage | None:
        if row is None:
            return None
        return InboxMessage(**dict(row))

    # ---- 入队 / 查询 ----

    def enqueue(
        self,
        conversation_id: str,
        text: str,
        *,
        kind: str = NORMAL,
        priority: int | None = None,
    ) -> InboxMessage:
        message_id = f"msg_{uuid.uuid4().hex[:24]}"
        created = _now()
        if priority is None:
            priority = STEER_PRIORITY if kind == STEER else 0
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM session_input "
                    "WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                seq = int(row["next"])
                connection.execute(
                    """
                    INSERT INTO session_input
                        (id, conversation_id, seq, text, status, created_at,
                         priority, kind)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        message_id,
                        conversation_id,
                        seq,
                        text,
                        PENDING,
                        created,
                        int(priority),
                        kind,
                    ),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        message = self.get(message_id)
        assert message is not None
        return message

    def get(self, message_id: str) -> InboxMessage | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM session_input WHERE id = ?", (message_id,)
            ).fetchone()
        return self._message(row)

    def next_pending(self, conversation_id: str) -> InboxMessage | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT * FROM session_input
                WHERE conversation_id = ? AND status = ?
                ORDER BY priority DESC, seq ASC LIMIT 1
                """,
                (conversation_id, PENDING),
            ).fetchone()
        return self._message(row)

    def list(
        self,
        conversation_id: str,
        *,
        limit: int = 50,
        statuses: tuple[str, ...] | None = None,
    ) -> list[InboxMessage]:
        query = "SELECT * FROM session_input WHERE conversation_id = ?"
        values: list[object] = [conversation_id]
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            query += f" AND status IN ({placeholders})"
            values.extend(statuses)
        query += " ORDER BY seq DESC LIMIT ?"
        values.append(max(1, int(limit)))
        with closing(self._connect()) as connection:
            rows = connection.execute(query, values).fetchall()
        return [self._message(row) for row in rows if row is not None]  # type: ignore[misc]

    def pending_count(self, conversation_id: str) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM session_input "
                "WHERE conversation_id = ? AND status = ?",
                (conversation_id, PENDING),
            ).fetchone()
        return int(row["total"]) if row else 0

    def active_count(self, conversation_id: str) -> int:
        """未结算（pending / running）的消息数。"""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM session_input "
                "WHERE conversation_id = ? AND status IN (?, ?)",
                (conversation_id, PENDING, RUNNING),
            ).fetchone()
        return int(row["total"]) if row else 0

    def move_pending(self, source: str, target: str) -> int:
        """把 source 的 pending 消息按序迁移到 target（同一条记录换会话）。

        handoff 使用：消息 id 保持不变，因此 ``ac send --wait`` 仍能按 id
        找到迁移后的消息并跟随到新会话。target 的 seq 从当前最大值继续，
        与先入队的交接提示保持“提示在前、旧消息在后”的顺序。
        """

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                rows = connection.execute(
                    """
                    SELECT id FROM session_input
                    WHERE conversation_id = ? AND status = ?
                    ORDER BY seq ASC
                    """,
                    (source, PENDING),
                ).fetchall()
                if not rows:
                    connection.commit()
                    return 0
                row = connection.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS next FROM session_input "
                    "WHERE conversation_id = ?",
                    (target,),
                ).fetchone()
                seq = int(row["next"])
                for item in rows:
                    connection.execute(
                        "UPDATE session_input SET conversation_id = ?, seq = ? WHERE id = ?",
                        (target, seq, item["id"]),
                    )
                    seq += 1
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return len(rows)

    # ---- 状态迁移 ----

    def mark_running(self, message_id: str, *, job_id: str | None = None) -> bool:
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, started_at = ?, job_id = ?
                    WHERE id = ? AND status = ?
                    """,
                (RUNNING, _now(), job_id, message_id, PENDING),
            )
        return cursor.rowcount == 1

    def mark_done(self, message_id: str, result_text: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, result_text = ?, ended_at = ?, error = NULL
                    WHERE id = ?
                    """,
                (DONE, result_text, _now(), message_id),
            )

    def mark_failed(self, message_id: str, error: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, error = ?, ended_at = ?
                    WHERE id = ?
                    """,
                (FAILED, error[:4000], _now(), message_id),
            )

    def mark_interrupted(self, message_id: str, reason: str) -> None:
        """用户主动中断：与失败区分，不触发 stop_on_error，也不算失败轮次。"""

        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, error = ?, ended_at = ?
                    WHERE id = ?
                    """,
                (INTERRUPTED, reason[:4000], _now(), message_id),
            )

    def cancel_pending(self, conversation_id: str, *, reason: str = "cancelled by ac stop") -> int:
        """把同会话所有 pending 消息标记为 cancelled（ac stop --discard-pending）。"""

        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, error = ?, ended_at = ?
                    WHERE conversation_id = ? AND status = ?
                    """,
                (CANCELLED, reason, _now(), conversation_id, PENDING),
            )
        return cursor.rowcount

    def fail_stale_running(self, conversation_id: str, *, reason: str) -> int:
        """驱动启动时结算上一次异常退出遗留的 running 项。

        不自动重跑是刻意的：崩溃可能发生在回合中途，重跑会重复副作用；
        需要重试时由人显式使用 ``ac requeue``。
        """

        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, error = ?, ended_at = ?
                    WHERE conversation_id = ? AND status = ?
                    """,
                (FAILED, reason, _now(), conversation_id, RUNNING),
            )
        return cursor.rowcount

    def requeue(self, message_id: str) -> InboxMessage:
        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                """
                    UPDATE session_input
                    SET status = ?, started_at = NULL, ended_at = NULL,
                        result_text = NULL, error = NULL
                    WHERE id = ? AND status IN (?, ?, ?, ?)
                    """,
                (PENDING, message_id, FAILED, INTERRUPTED, CANCELLED, DONE),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"消息不可重新入队：{message_id}")
        message = self.get(message_id)
        assert message is not None
        return message


# ---- 驱动互斥 ----


def driver_dir(db_path: str | Path | None = None) -> Path:
    base = Path(
        db_path or os.environ.get("AC_STATE_DB", "") or SessionStore().db_path
    )
    override = os.environ.get("AC_DRIVERS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return base.parent / "drivers"


def _driver_lock_path(conversation_id: str, db_path: str | Path | None = None) -> Path:
    key = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()
    return driver_dir(db_path) / f"{key}.lock"


@contextmanager
def driver_lock(
    conversation_id: str, *, db_path: str | Path | None = None
) -> Iterator[None]:
    """占用会话的驱动锁；已有驱动时抛 :class:`DriverAlreadyRunning`。"""

    path = _driver_lock_path(conversation_id, db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:  # pragma: no cover - Windows fallback
        marker = path.with_suffix(".marker")
        try:
            marker.mkdir()
        except FileExistsError as exc:
            raise DriverAlreadyRunning(
                f"会话已有常驻驱动在运行：{conversation_id}"
            ) from exc
        try:
            yield
        finally:
            marker.rmdir()
        return

    with path.open("a+") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DriverAlreadyRunning(
                f"会话已有常驻驱动在运行：{conversation_id}"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def driver_alive(conversation_id: str, *, db_path: str | Path | None = None) -> bool:
    """通过驱动锁判断是否有常驻驱动存活（不依赖 pid 文件）。"""

    try:
        with driver_lock(conversation_id, db_path=db_path):
            return False
    except DriverAlreadyRunning:
        return True