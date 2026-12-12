import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agent_call import cli
from agent_call.continuation import ContinueOutcome, continue_session
from agent_call.handoff import HANDOFF_STATUS, HandoffLog
from agent_call.inbox import driver_lock
from agent_call.runtime import prepare_session
from agent_call.store import SessionStore


def _payload(context=300_000, hard_guard=629_145):
    return {"context": context, "hard_guard": hard_guard, "threshold": 205_000}


def _write_fake_zhandoff(
    directory: Path,
    payload=None,
    *,
    code: int = 0,
    raw: str | None = None,
    sleep: float = 0.0,
) -> Path:
    script = directory / "zhandoff"
    lines = ["#!/usr/bin/env python3"]
    if sleep:
        lines.extend(["import time", f"time.sleep({sleep!r})"])
    if raw is not None:
        lines.extend(["import sys", f"sys.stdout.write({raw!r})"])
    elif payload is not None:
        lines.extend(["import json", f"print(json.dumps({payload!r}))"])
    lines.append(f"raise SystemExit({code})")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


class RecordingSpawn:
    def __init__(self):
        self.calls = []

    def __call__(self, spec, prompt):
        self.calls.append((spec, prompt))
        return SimpleNamespace(job_id=f"job-{len(self.calls)}")


class ContinueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.db = self.dir / "state.db"
        self.store = SessionStore(self.db)
        prepare_session(
            "s1", backend="zcode", model="main", cwd=self.dir, store=self.store
        )
        self.store.update("s1", backend_session_id="sess_abc")
        self.spawn = RecordingSpawn()

    def _continue(self, instruction="继续实现 X", **kwargs):
        record = self.store.get("s1")
        return continue_session(
            record,
            instruction,
            store=self.store,
            spawn=self.spawn,
            **kwargs,
        )

    def test_same_session_starts_one_job(self):
        script = _write_fake_zhandoff(self.dir, _payload(context=100_000))
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            outcome = self._continue()
        self.assertEqual(outcome.action, "same")
        self.assertEqual(outcome.session_id, "s1")
        self.assertEqual(outcome.job_id, "job-1")
        self.assertEqual(outcome.context, 100_000)
        spec, prompt = self.spawn.calls[0]
        self.assertEqual(spec.session_id, "s1")
        self.assertEqual(spec.backend, "zcode")
        self.assertEqual(prompt, "继续实现 X")
        self.assertEqual(self.store.get("s1").status, "ready")

    def test_context_over_threshold_hands_off(self):
        script = _write_fake_zhandoff(self.dir, _payload(context=450_000))
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            outcome = self._continue(
                instruction="继续实现 Y",
                intent_path="/x/INTENT.md",
                handoff_doc="/x/HANDOFF.md",
            )
        self.assertEqual(outcome.action, "handoff")
        self.assertEqual(outcome.session_id, "s1-2")
        self.assertEqual(outcome.new_session_id, "s1-2")
        self.assertEqual(self.store.get("s1").status, HANDOFF_STATUS)
        self.assertIsNotNone(self.store.get("s1-2"))
        self.assertEqual(self.store.get("s1-2").backend, "zcode")

        spec, prompt = self.spawn.calls[0]
        self.assertEqual(spec.session_id, "s1-2")
        self.assertIn("/x/INTENT.md", prompt)
        self.assertIn("/x/HANDOFF.md", prompt)
        self.assertIn("继续实现 Y", prompt)
        self.assertIn("先读以下交接文件", prompt)

        events = HandoffLog(self.db).for_session("s1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["new_session_id"], "s1-2")

    def test_hard_guard_applies_even_when_threshold_disabled(self):
        script = _write_fake_zhandoff(self.dir, _payload(context=700_000))
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            outcome = self._continue(handoff_tokens=0)
        self.assertEqual(outcome.action, "handoff")
        self.assertIn("硬护栏", outcome.reason)

    def test_degrade_to_same_when_observation_fails(self):
        with mock.patch.dict(
            os.environ, {"AC_ZHANDOFF_BIN": str(self.dir / "missing")}
        ):
            outcome = self._continue()
        self.assertEqual(outcome.action, "degraded")
        self.assertEqual(outcome.session_id, "s1")
        self.assertIn("同会话继续", outcome.reason)

    def test_non_zcode_degrades_to_same(self):
        prepare_session(
            "oc1",
            backend="opencode",
            model="gateway/kilo",
            cwd=self.dir,
            store=self.store,
        )
        outcome = continue_session(
            self.store.get("oc1"),
            "继续",
            store=self.store,
            spawn=self.spawn,
        )
        self.assertEqual(outcome.action, "degraded")
        self.assertEqual(outcome.session_id, "oc1")
        self.assertIn("opencode", outcome.reason)

    def test_refuses_handed_off_session(self):
        script = _write_fake_zhandoff(self.dir, _payload(context=450_000))
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            self._continue()
        with self.assertRaisesRegex(ValueError, "s1-2"):
            self._continue()

    def test_refuses_when_serve_driver_alive(self):
        with driver_lock("s1", db_path=self.db):
            with self.assertRaisesRegex(ValueError, "live serve"):
                self._continue()

    def test_rejects_empty_instruction(self):
        with self.assertRaisesRegex(ValueError, "不能为空"):
            self._continue(instruction="   ")


class ContinueCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        store = SessionStore(self.db)
        prepare_session(
            "s1", backend="zcode", model="main", cwd=self._tmp.name, store=store
        )

    def _fake_outcome(self):
        return ContinueOutcome(
            requested_session_id="s1",
            session_id="s1-2",
            backend_session_id=None,
            action="handoff",
            reason="测试",
            job_id="job-abc",
            context=450_000,
            hard_guard=629_145,
            handoff_tokens=400_000,
            new_session_id="s1-2",
        )

    def test_json_output(self):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"AC_STATE_DB": str(self.db)}):
            with mock.patch.object(
                cli, "continue_session", return_value=self._fake_outcome()
            ):
                with contextlib.redirect_stdout(out):
                    code = cli.main(["continue", "-s", "s1", "继续", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["action"], "handoff")
        self.assertEqual(payload["session_id"], "s1-2")
        self.assertEqual(payload["job_id"], "job-abc")

    def test_next_alias(self):
        args = cli._control_parser("next").parse_args(["-s", "s1", "继续"])
        self.assertEqual(args.session_id, "s1")
        self.assertEqual(args.instruction, "继续")

    def test_requires_session(self):
        with self.assertRaises(SystemExit):
            cli._control_parser("continue").parse_args(["继续"])


if __name__ == "__main__":
    unittest.main()

class ContinueGateTests(unittest.TestCase):
    """continue_gate：自动续跑闸门。只拦 ac continue，不影响 ac bg/一次性任务。"""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.store = SessionStore(self.dir / "state.db")
        prepare_session("g1", backend="zcode", model="main", cwd=self.dir, store=self.store)
        self.store.update("g1", backend_session_id="sess_g")
        self.spawn = RecordingSpawn()

    def _continue(self, gate):
        return continue_session(
            self.store.get("g1"),
            "继续",
            store=self.store,
            spawn=self.spawn,
            continue_gate=gate,
        )

    def test_gate_nonzero_blocks_continue(self):
        with self.assertRaises(ValueError) as ctx:
            self._continue("exit 1")
        self.assertIn("自动续跑已被暂停", str(ctx.exception))
        self.assertEqual(self.spawn.calls, [], "被闸门拦截时不应启动任何 job")

    def test_gate_zero_allows_continue(self):
        outcome = self._continue("exit 0")
        self.assertEqual(len(self.spawn.calls), 1)
        self.assertEqual(outcome.session_id, "g1")

    def test_gate_exit_2_is_fail_open(self):
        # 2 = 读不到控制面状态，必须放行，否则控制面故障会永久卡住续跑
        outcome = self._continue("exit 2")
        self.assertEqual(len(self.spawn.calls), 1)

    def test_gate_stderr_surfaces_in_error(self):
        with self.assertRaises(ValueError) as ctx:
            self._continue("echo '睡前暂停' >&2; exit 1")
        self.assertIn("睡前暂停", str(ctx.exception))

    def test_gate_receives_session_and_goal_env(self):
        """闸门命令必须拿到会话/目标，才能识别局部暂停（而不是只见全局闸门）。"""
        self.store.update("g1", goal_id="G-1")
        outcome = self._continue(
            'test -n "$AC_CONTINUE_SESSION" && test "$AC_CONTINUE_GOAL" = "G-1"'
        )
        self.assertEqual(len(self.spawn.calls), 1, "env 齐全时闸门应放行")
        with self.assertRaises(ValueError):
            self._continue('test -n "$AC_CONTINUE_SESSION" && exit 1')

    def test_no_gate_keeps_legacy_behavior(self):
        outcome = self._continue(None)
        self.assertEqual(len(self.spawn.calls), 1)
