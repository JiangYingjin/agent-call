"""外层逻辑会话到具体 Agent 后端会话的持久化映射。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None


@dataclass(frozen=True)
class SessionRecord:
    conversation_id: str
    backend: str
    backend_session_id: str | None
    cwd: str
    model: str
    server_url: str
    status: str
    last_error: str | None
    created_at: str
    updated_at: str
    # 目标模式的不透明绑定：ac 只负责随 handoff 复制与查询，不解释 goal 语义。
    goal_id: str | None = None
    # 一条交接链的根会话；handoff 生成 <root>-N，避免出现 <base>-2-2。
    root_session_id: str | None = None


def default_state_db() -> Path:
    state_home = Path(
        os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")
    )
    return state_home / "ac" / "state.db"


class SessionStore:
    """使用 SQLite 保存会话映射，使用文件锁保证单会话串行。"""

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path or os.environ.get("AC_STATE_DB", default_state_db()))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_dir = self.db_path.parent / "locks"
        self.lock_dir.mkdir(parents=True, exist_ok=True)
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
                    CREATE TABLE IF NOT EXISTS sessions (
                        conversation_id TEXT PRIMARY KEY,
                        backend TEXT NOT NULL,
                        backend_session_id TEXT,
                        cwd TEXT NOT NULL,
                        model TEXT NOT NULL,
                        server_url TEXT NOT NULL,
                        status TEXT NOT NULL,
                        last_error TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        goal_id TEXT,
                        root_session_id TEXT
                    )
                    """
                )
                columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(sessions)")
                }
                if "goal_id" not in columns:
                    connection.execute("ALTER TABLE sessions ADD COLUMN goal_id TEXT")
                if "root_session_id" not in columns:
                    connection.execute(
                        "ALTER TABLE sessions ADD COLUMN root_session_id TEXT"
                    )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS sessions_backend_idx "
                    "ON sessions(backend_session_id)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS sessions_goal_idx ON sessions(goal_id)"
                )

    def get(self, conversation_id: str) -> SessionRecord | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return self._record(row) if row else None

    def create(
        self,
        conversation_id: str,
        *,
        backend: str,
        cwd: str,
        model: str,
        server_url: str,
        goal_id: str | None = None,
        root_session_id: str | None = None,
    ) -> SessionRecord:
        now = _now()
        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    """
                    INSERT INTO sessions
                        (conversation_id, backend, cwd, model, server_url, status,
                         created_at, updated_at, goal_id, root_session_id)
                    VALUES (?, ?, ?, ?, ?, 'starting', ?, ?, ?, ?)
                    """,
                    (
                        conversation_id, backend, cwd, model, server_url, now, now,
                        goal_id, root_session_id or conversation_id,
                    ),
                )
        record = self.get(conversation_id)
        assert record is not None
        return record

    def update(
        self,
        conversation_id: str,
        *,
        backend_session_id: str | None = None,
        status: str | None = None,
        last_error: str | None = None,
        goal_id: str | None = None,
    ) -> SessionRecord:
        changes: dict[str, str | None] = {"updated_at": _now()}
        if backend_session_id is not None:
            changes["backend_session_id"] = backend_session_id
        if status is not None:
            changes["status"] = status
        if last_error is not None:
            changes["last_error"] = last_error[:2000]
        if goal_id is not None:
            changes["goal_id"] = goal_id
        assignments = ", ".join(f"{key} = ?" for key in changes)
        values = [*changes.values(), conversation_id]
        with closing(self._connect()) as connection:
            with connection:
                cursor = connection.execute(
                    f"UPDATE sessions SET {assignments} WHERE conversation_id = ?",
                    values,
                )
                if cursor.rowcount != 1:
                    raise KeyError(f"会话不存在：{conversation_id}")
        record = self.get(conversation_id)
        assert record is not None
        return record

    def find_by_backend_session(self, backend_session_id: str) -> list[SessionRecord]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM sessions WHERE backend_session_id = ? "
                "ORDER BY updated_at DESC LIMIT 5",
                (backend_session_id,),
            ).fetchall()
        return [self._record(row) for row in rows]

    def find_by_goal(self, goal_id: str) -> list[SessionRecord]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM sessions WHERE goal_id = ? "
                "ORDER BY updated_at DESC LIMIT 20",
                (goal_id,),
            ).fetchall()
        return [self._record(row) for row in rows]

    def current_for_cwd(self, cwd: str) -> SessionRecord | None:
        """单机编排的兜底：同 cwd 最近 10 分钟内仍在运行的会话。

        只接受 running/starting，避免把几天前的 idle 会话误认成当前会话
        （hook 身份注入与 goal 兜底都依赖这个约束）。
        """
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM sessions "
                "WHERE cwd = ? AND status IN ('running','starting') "
                "AND updated_at >= strftime('%Y-%m-%dT%H:%M:%SZ','now','-10 minutes') "
                "ORDER BY updated_at DESC LIMIT 1",
                (cwd,),
            ).fetchone()
        return self._record(row) if row else None

    def latest_in_goal(self, goal_id: str) -> SessionRecord | None:
        records = [r for r in self.find_by_goal(goal_id) if r.status != "handoff"]
        return records[0] if records else None

    @contextmanager
    def lock(self, conversation_id: str) -> Iterator[None]:
        """锁住单个外层会话，禁止同一会话并发调用。"""
        key = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()
        path = self.lock_dir / f"{key}.lock"
        if fcntl is not None:
            with path.open("a+") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return

        # Windows 没有 fcntl；目录创建是原子的，足以覆盖单机 CLI 场景。
        marker = path.with_suffix(".directory")
        deadline = time.monotonic() + 30
        while True:
            try:
                marker.mkdir()
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"会话正在被其他进程使用：{conversation_id}")
                time.sleep(0.05)
        try:
            yield
        finally:
            marker.rmdir()

    @staticmethod
    def _record(row: sqlite3.Row) -> SessionRecord:
        return SessionRecord(**dict(row))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
