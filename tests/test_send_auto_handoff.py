"""ac send 的 auto-handoff 透传与 session show 的交接信息。"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

from agent_call import cli


class SendAutoHandoffTests(unittest.TestCase):
    def test_send_parser_accepts_auto_handoff_flags(self):
        parser = cli._control_parser("send")
        args = parser.parse_args(
            ["-s", "s1", "--auto-handoff", "--remaining-turns", "3", "hi"]
        )
        self.assertTrue(args.auto_handoff)
        self.assertEqual(args.remaining_turns, 3)

    def test_start_driver_receives_auto_handoff(self):
        record = SimpleNamespace(
            conversation_id="s1", backend="zcode", model="main",
            cwd="/tmp", server_url="ws://",
        )
        captured = {}

        def fake_create(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(job_id="job-1")

        with mock.patch.object(cli, "create_driver_job", fake_create):
            cli._start_driver(record, 60, auto_handoff=True, remaining_turns=2)
        self.assertTrue(captured["auto_handoff"])
        self.assertEqual(captured["remaining_turns"], 2)

    def test_ensure_driver_passes_flags_on_start(self):
        record = SimpleNamespace(conversation_id="s1")
        captured = {}

        def fake_start(record, idle_timeout, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(job_id="job-1")

        with mock.patch.object(cli, "driver_alive", return_value=False), \
             mock.patch.object(cli, "_start_driver", fake_start):
            job = cli._ensure_driver_after_enqueue(
                record, mock.Mock(), mock.Mock(id="m1"),
                no_start=False, idle_timeout=60,
                auto_handoff=True, remaining_turns=2,
            )
        self.assertEqual(job.job_id, "job-1")
        self.assertTrue(captured["auto_handoff"])
        self.assertEqual(captured["remaining_turns"], 2)


class SessionShowTests(unittest.TestCase):
    def test_show_reports_handoff_target_and_driver_alive(self):
        record = SimpleNamespace(
            conversation_id="s1", backend="zcode", backend_session_id="b1",
            model="main", cwd="/tmp", status="handoff", goal_id=None,
            root_session_id="s1", updated_at="now",
        )
        store = mock.Mock()
        store.get.return_value = record
        store.db_path = "/tmp/state.db"
        with mock.patch.object(cli, "SessionStore", return_value=store), \
             mock.patch.object(cli, "HandoffLog") as log_cls, \
             mock.patch.object(cli, "driver_alive", return_value=False):
            log_cls.return_value.latest_target.return_value = "s2"
            args = SimpleNamespace(session_command="show", session_id="s1", json=True)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli._cmd_session(args)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["handoff_target"], "s2")
        self.assertFalse(payload["driver_alive"])


class HandoffGuardTests(unittest.TestCase):
    def test_handoff_rejects_already_handed_off_session(self):
        record = SimpleNamespace(conversation_id="s1", status="handoff")
        store = mock.Mock()
        store.get.return_value = record
        with mock.patch.object(cli, "SessionStore", return_value=store), \
             mock.patch.object(cli, "HandoffLog") as log_cls:
            log_cls.return_value.latest_target.return_value = "s2"
            with self.assertRaises(ValueError) as ctx:
                cli._cmd_handoff(SimpleNamespace(session_id="s1", json=True))
        self.assertIn("已交接", str(ctx.exception))
        self.assertIn("s2", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
