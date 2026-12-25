"""ac rename 的持久化逻辑测试（临时 SQLite，不碰真实 ZCode 数据）。"""

import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent_call.session_rename import rename_session_title


class SessionRenameTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.session_db = self.tmp / "session.db"
        self.index_db = self.tmp / "tasks-index.db"
        with sqlite3.connect(self.session_db) as connection:
            connection.execute(
                "CREATE TABLE session (id TEXT PRIMARY KEY, title TEXT, "
                "title_source TEXT, time_title_updated INTEGER, time_updated INTEGER)"
            )
            connection.execute(
                "INSERT INTO session VALUES ('sess_test', 'old', 'first_input', 0, 0)"
            )
        with sqlite3.connect(self.index_db) as connection:
            connection.execute(
                "CREATE TABLE tasks (task_id TEXT PRIMARY KEY, title TEXT, "
                "title_overridden INTEGER, updated_at INTEGER)"
            )
            connection.execute(
                "INSERT INTO tasks VALUES ('sess_test', 'old', 0, 0)"
            )
        self.env = mock.patch.dict(
            os.environ,
            {
                "AC_ZCODE_SESSION_DB": str(self.session_db),
                "AC_ZCODE_TASKS_INDEX": str(self.index_db),
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def test_rename_updates_both_stores(self):
        result = rename_session_title("sess_test", "  new title  ")
        self.assertTrue(result["session_updated"])
        self.assertTrue(result["index_updated"])
        with sqlite3.connect(self.session_db) as connection:
            row = connection.execute(
                "SELECT title, title_source FROM session WHERE id='sess_test'"
            ).fetchone()
        self.assertEqual(row, ("new title", "custom"))
        with sqlite3.connect(self.index_db) as connection:
            row = connection.execute(
                "SELECT title, title_overridden FROM tasks WHERE task_id='sess_test'"
            ).fetchone()
        self.assertEqual(row, ("new title", 1))

    def test_missing_session_raises(self):
        with self.assertRaises(ValueError):
            rename_session_title("sess_missing", "x")

    def test_empty_title_raises(self):
        with self.assertRaises(ValueError):
            rename_session_title("sess_test", "   ")

    def test_too_long_title_raises(self):
        with self.assertRaises(ValueError):
            rename_session_title("sess_test", "x" * 1025)


if __name__ == "__main__":
    unittest.main()
