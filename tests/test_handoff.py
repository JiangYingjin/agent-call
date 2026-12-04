import contextlib
import io
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agent_call import cli
from agent_call.driver import drive
from agent_call.handoff import (
    CONTINUE,
    HANDOFF,
    BoundarySwitch,
    HandoffDecision,
    HandoffLog,
    build_handoff_prompt,
    decide,
    make_boundary,
    next_session_id,
    perform_handoff,
    resolve_remaining_turns,
)
from agent_call.inbox import PENDING, SessionInbox, driver_alive, driver_lock
from agent_call.runtime import prepare_session
from agent_call.store import SessionStore


def _payload(
    context=300_000,
    threshold=205_000,
    hard_guard=629_145,
    q=13.0,
    hit=0.992,
    verdict="建议 handoff（下一个轮次边界执行）",
):
    return {
        "context": context,
        "q": q,
        "hit": hit,
        "remaining_turns": 5,
        "threshold": threshold,
        "hard_guard": hard_guard,
        "savings": 0.083,
        "verdict": verdict,
    }


def _write_fake_zhandoff(
    directory: Path,
    payload=None,
    *,
    code: int = 0,
    stderr: str = "",
    sleep: float = 0.0,
    raw: str | None = None,
) -> Path:
    script = directory / "zhandoff"
    lines = ["#!/usr/bin/env python3"]
    if sleep:
        lines.append("import time")
        lines.append(f"time.sleep({sleep!r})")
    if raw is not None:
        lines.append("import sys")
        lines.append(f"sys.stdout.write({raw!r})")
    elif payload is not None:
        lines.append("import json")
        lines.append(f"print(json.dumps({payload!r}))")
    if stderr:
        lines.append("import sys")
        lines.append(f"print({stderr!r}, file=sys.stderr)")
    lines.append(f"raise SystemExit({code})")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


class DecideTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _decide(self, payload=None, **kwargs):
        script = _write_fake_zhandoff(self.dir, payload or _payload())
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            return decide(
                "s1",
                backend=kwargs.pop("backend", "zcode"),
                backend_session_id=kwargs.pop("backend_session_id", "sess_abc"),
                **kwargs,
            )

    def test_handoff_when_context_reaches_threshold(self):
        decision = self._decide(_payload(context=300_000, threshold=205_000))
        self.assertEqual(decision.action, HANDOFF)
        self.assertEqual(decision.context, 300_000)
        self.assertEqual(decision.threshold, 205_000)
        self.assertEqual(decision.remaining_turns, 5)
        self.assertIn("C*", decision.reason)
        self.assertFalse(decision.degraded)

    def test_handoff_when_context_reaches_hard_guard(self):
        decision = self._decide(_payload(context=700_000, threshold=900_000))
        self.assertEqual(decision.action, HANDOFF)
        self.assertIn("硬护栏", decision.reason)

    def test_continue_below_threshold(self):
        decision = self._decide(_payload(context=120_000, threshold=205_000))
        self.assertEqual(decision.action, CONTINUE)
        self.assertFalse(decision.degraded)

    def test_continue_and_flag_ready_near_threshold(self):
        decision = self._decide(_payload(context=180_000, threshold=205_000))
        self.assertEqual(decision.action, CONTINUE)
        self.assertIn("先更新 INTENT/HANDOFF", decision.reason)

    def test_continue_when_remaining_turns_le_one(self):
        decision = self._decide(
            _payload(context=300_000), remaining_turns=1, r_source="explicit"
        )
        self.assertEqual(decision.action, CONTINUE)
        self.assertEqual(decision.r_source, "explicit")
        self.assertIn("R≤1", decision.reason)

    def test_hard_guard_overrides_remaining_turns_le_one(self):
        decision = self._decide(
            _payload(context=700_000), remaining_turns=1, r_source="explicit"
        )
        self.assertEqual(decision.action, HANDOFF)
        self.assertIn("硬护栏", decision.reason)

    def test_degrade_for_non_zcode_backend(self):
        decision = self._decide(_payload(), backend="opencode")
        self.assertEqual(decision.action, CONTINUE)
        self.assertTrue(decision.degraded)
        self.assertIn("opencode", decision.reason)

    def test_degrade_without_backend_session(self):
        decision = self._decide(_payload(), backend_session_id=None)
        self.assertEqual(decision.action, CONTINUE)
        self.assertTrue(decision.degraded)

    def test_degrade_when_binary_missing(self):
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(self.dir / "nope")}):
            decision = decide(
                "s1", backend="zcode", backend_session_id="sess_abc", timeout=1
            )
        self.assertEqual(decision.action, CONTINUE)
        self.assertTrue(decision.degraded)
        self.assertIn("zusage/zhandoff 不可用", decision.reason)

    def test_degrade_on_nonzero_exit(self):
        script = _write_fake_zhandoff(self.dir, code=3, stderr="boom")
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            decision = decide("s1", backend="zcode", backend_session_id="sess_abc")
        self.assertTrue(decision.degraded)
        self.assertIn("boom", decision.reason)

    def test_degrade_on_timeout(self):
        script = _write_fake_zhandoff(self.dir, _payload(), sleep=5)
        started = time.monotonic()
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            decision = decide(
                "s1", backend="zcode", backend_session_id="sess_abc", timeout=0.2
            )
        self.assertEqual(decision.action, CONTINUE)
        self.assertTrue(decision.degraded)
        self.assertIn("TimeoutExpired", decision.reason)
        self.assertLess(time.monotonic() - started, 3)

    def test_degrade_on_bad_json(self):
        script = _write_fake_zhandoff(self.dir, raw="not-json")
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            decision = decide("s1", backend="zcode", backend_session_id="sess_abc")
        self.assertTrue(decision.degraded)
        self.assertIn("JSON", decision.reason)

    def test_degrade_when_payload_lacks_context(self):
        script = _write_fake_zhandoff(self.dir, {"threshold": 1})
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            decision = decide("s1", backend="zcode", backend_session_id="sess_abc")
        self.assertTrue(decision.degraded)
        self.assertIn("context", decision.reason)

    def test_override_marks_observation_source(self):
        decision = self._decide(_payload(context=300_000, threshold=205_000))
        self.assertTrue(decision.zhandoff_overridden)
        self.assertTrue(decision.zhandoff_bin.endswith("zhandoff"))
        payload = decision.to_dict()
        self.assertTrue(payload["zhandoff_overridden"])
        self.assertEqual(payload["zhandoff_bin"], decision.zhandoff_bin)


class RemainingTurnsTests(unittest.TestCase):
    def test_priority(self):
        self.assertEqual(resolve_remaining_turns(7, 3, 20, 2), (7, "explicit"))
        self.assertEqual(resolve_remaining_turns(None, 3, 20, 2), (18, "max_turns"))
        self.assertEqual(resolve_remaining_turns(None, 3), (3, "pending"))
        self.assertEqual(resolve_remaining_turns(None, 0), (5, "default"))


class PerformHandoffTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        self.store = SessionStore(self.db)
        self.inbox = SessionInbox(self.db)
        prepare_session(
            "task1",
            backend="zcode",
            model="main",
            cwd=self._tmp.name,
            store=self.store,
        )

    def test_creates_new_session_and_moves_pending(self):
        first = self.inbox.enqueue("task1", "第二步")
        second = self.inbox.enqueue("task1", "第三步")
        decision = HandoffDecision(
            conversation_id="task1",
            action=HANDOFF,
            reason="测试触发",
            context=300_000,
            remaining_turns=2,
            threshold=205_000,
        )
        outcome = perform_handoff(
            self.store.get("task1"),
            decision,
            store=self.store,
            inbox=self.inbox,
            intent_path="/x/INTENT.md",
            handoff_doc="/x/HANDOFF.md",
            turn=1,
            last_result="第一步完成",
        )

        self.assertEqual(outcome.new_session_id, "task1-2")
        self.assertEqual(outcome.moved_messages, 2)
        new_record = self.store.get("task1-2")
        self.assertIsNotNone(new_record)
        self.assertEqual(new_record.backend, "zcode")
        self.assertEqual(new_record.model, "main")
        self.assertEqual(self.store.get("task1").status, "handoff")

        listed = list(reversed(self.inbox.list("task1-2", limit=10)))
        self.assertEqual(
            [item.id for item in listed],
            [outcome.prompt_message_id, first.id, second.id],
        )
        self.assertTrue(all(item.status == PENDING for item in listed))
        self.assertEqual(self.inbox.pending_count("task1"), 0)
        prompt = self.inbox.get(outcome.prompt_message_id)
        self.assertIn("/x/INTENT.md", prompt.text)
        self.assertIn("/x/HANDOFF.md", prompt.text)
        self.assertIn("第一步完成", prompt.text)

        events = HandoffLog(self.db).for_session("task1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["new_session_id"], "task1-2")
        self.assertEqual(HandoffLog(self.db).latest_target("task1"), "task1-2")

    def test_next_session_id_skips_existing(self):
        self.assertEqual(next_session_id("task1", self.store), "task1-2")
        prepare_session(
            "task1-2", backend="zcode", model="main", cwd=self._tmp.name, store=self.store
        )
        self.assertEqual(next_session_id("task1", self.store), "task1-3")

    def test_prompt_without_documents(self):
        decision = HandoffDecision(
            conversation_id="task1", action=HANDOFF, reason="测试"
        )
        text = build_handoff_prompt(
            old_session_id="task1",
            new_session_id="task1-2",
            decision=decision,
            turn=2,
            pending=1,
        )
        self.assertIn("没有提供交接文件路径", text)
        self.assertIn("1 条消息", text)

    def test_prompt_marks_simulated_observation(self):
        decision = HandoffDecision(
            conversation_id="task1",
            action=HANDOFF,
            reason="测试",
            context=700_000,
            threshold=205_000,
            zhandoff_bin="/tmp/fake-zhandoff.py",
            zhandoff_overridden=True,
        )
        text = build_handoff_prompt(
            old_session_id="task1",
            new_session_id="task1-2",
            decision=decision,
            turn=1,
        )
        self.assertIn("AC_ZHANDOFF_BIN 覆盖", text)
        self.assertIn("测试替身", text)
        self.assertIn("/tmp/fake-zhandoff.py", text)

    def test_handoff_log_records_observation_source(self):
        decision = HandoffDecision(
            conversation_id="task1",
            action=HANDOFF,
            reason="测试",
            zhandoff_bin="/tmp/fake-zhandoff.py",
            zhandoff_overridden=True,
        )
        perform_handoff(
            self.store.get("task1"),
            decision,
            store=self.store,
            inbox=self.inbox,
        )
        events = HandoffLog(self.db).for_session("task1")
        self.assertEqual(len(events), 1)
        self.assertIn("AC_ZHANDOFF_BIN 覆盖", events[0]["zhandoff_bin"])

    def test_move_pending_is_noop_when_empty(self):
        self.assertEqual(self.inbox.move_pending("task1", "task1-2"), 0)


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        self.store = SessionStore(self.db)
        self.inbox = SessionInbox(self.db)
        prepare_session(
            "task1",
            backend="zcode",
            model="main",
            cwd=self._tmp.name,
            store=self.store,
        )
        self.store.update("task1", backend_session_id="sess_abc")

    def test_continue_returns_none(self):
        script = _write_fake_zhandoff(Path(self._tmp.name), _payload(context=1000))
        self.inbox.enqueue("task1", "m")
        boundary = make_boundary(store=self.store, inbox=self.inbox)
        message = self.inbox.next_pending("task1")
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            result = boundary("task1", SimpleNamespace(turns_completed=1), message)
        self.assertIsNone(result)
        self.assertEqual(self.store.get("task1").status, "ready")

    def test_handoff_returns_switch_and_moves_queue(self):
        script = _write_fake_zhandoff(Path(self._tmp.name), _payload())
        message = self.inbox.enqueue("task1", "还没跑的消息")
        second = self.inbox.enqueue("task1", "再下一条")
        boundary = make_boundary(store=self.store, inbox=self.inbox)
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            switch = boundary("task1", SimpleNamespace(turns_completed=1), message)
        self.assertIsNotNone(switch)
        self.assertEqual(switch.new_session_id, "task1-2")
        self.assertEqual(self.inbox.get(message.id).conversation_id, "task1-2")
        self.assertEqual(self.inbox.get(second.id).conversation_id, "task1-2")
        self.assertEqual(self.inbox.pending_count("task1"), 0)

    def test_handoff_failure_keeps_current_session(self):
        script = _write_fake_zhandoff(Path(self._tmp.name), _payload())
        message = self.inbox.enqueue("task1", "还没跑的消息")
        self.inbox.enqueue("task1", "再下一条")
        boundary = make_boundary(store=self.store, inbox=self.inbox)
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}), mock.patch(
            "agent_call.handoff.prepare_session", side_effect=RuntimeError("boom")
        ):
            switch = boundary("task1", SimpleNamespace(turns_completed=1), message)
        self.assertIsNone(switch)
        self.assertEqual(self.inbox.pending_count("task1"), 2)
        self.assertIsNone(self.store.get("task1-2"))


class DriverBoundaryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        self.inbox = SessionInbox(self.db)

    def test_boundary_switches_session_at_turn_edge(self):
        for text in ("旧一", "旧二"):
            self.inbox.enqueue("s1", text)
        seen = []

        def runner_old(text):
            seen.append(("old", text))
            return SimpleNamespace(text=f"done:{text}")

        def runner_new(text):
            seen.append(("new", text))
            return SimpleNamespace(text=f"done:{text}")

        def boundary(session_id, stats, message):
            if session_id != "s1" or stats.turns_completed < 1:
                return None
            self.inbox.enqueue("s2", "交接提示")
            self.inbox.move_pending("s1", "s2")
            return BoundarySwitch(new_session_id="s2", reason="test")

        switched = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        code, turns, reason = drive(
            "s1",
            runner_old,
            inbox=self.inbox,
            max_turns=3,
            poll=0.01,
            boundary=boundary,
            runner_for=lambda session_id: runner_new,
            on_switch=lambda current: (
                switched.append(current),
                stack.enter_context(driver_lock(current, db_path=self.db)),
            ),
        )
        self.assertEqual((code, turns, reason), (0, 3, "max_turns"))
        self.assertEqual(
            seen,
            [("old", "旧一"), ("new", "交接提示"), ("new", "旧二")],
        )
        self.assertEqual(switched, ["s2"])
        self.assertTrue(driver_alive("s2", db_path=self.db))
        self.assertEqual(self.inbox.pending_count("s1"), 0)

    def test_boundary_not_called_without_pending(self):
        calls = []
        drive(
            "s1",
            lambda text: SimpleNamespace(text=""),
            inbox=self.inbox,
            idle_timeout=0.15,
            poll=0.02,
            boundary=lambda *args: calls.append(args) or None,
        )
        self.assertEqual(calls, [])


class HandoffCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"

    def _prepare(self):
        store = SessionStore(self.db)
        prepare_session(
            "task1",
            backend="zcode",
            model="main",
            cwd=self._tmp.name,
            store=store,
        )
        store.update("task1", backend_session_id="sess_abc")
        return store

    def test_should_handoff_json(self):
        self._prepare()
        script = _write_fake_zhandoff(Path(self._tmp.name), _payload())
        out = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"AC_STATE_DB": str(self.db), "AC_ZHANDOFF_BIN": str(script)},
        ), contextlib.redirect_stdout(out):
            code = cli.main(
                ["should-handoff", "-s", "task1", "--remaining-turns", "5", "--json"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["action"], HANDOFF)
        self.assertEqual(payload["session_id"], "task1")
        self.assertEqual(payload["remaining_turns"], 5)
        self.assertEqual(payload["r_source"], "explicit")
        self.assertEqual(payload["threshold"], 205_000)

    def test_should_handoff_degrades_for_unknown_session_backend(self):
        store = SessionStore(self.db)
        prepare_session(
            "task2",
            backend="opencode",
            model="gateway/kilo",
            cwd=self._tmp.name,
            store=store,
        )
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"AC_STATE_DB": str(self.db)}),
            contextlib.redirect_stdout(out),
        ):
            code = cli.main(["should-handoff", "-s", "task2", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["action"], CONTINUE)
        self.assertTrue(payload["degraded"])

    def test_manual_handoff_moves_queue(self):
        store = self._prepare()
        inbox = SessionInbox(self.db)
        message = inbox.enqueue("task1", "剩余消息")
        script = _write_fake_zhandoff(Path(self._tmp.name), _payload(context=1000))
        out = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {"AC_STATE_DB": str(self.db), "AC_ZHANDOFF_BIN": str(script)},
        ), contextlib.redirect_stdout(out):
            code = cli.main(
                [
                    "handoff",
                    "-s",
                    "task1",
                    "--intent",
                    "/x/INTENT.md",
                    "--json",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["old_session_id"], "task1")
        self.assertEqual(payload["new_session_id"], "task1-2")
        self.assertEqual(payload["moved_messages"], 1)
        self.assertEqual(inbox.get(message.id).conversation_id, "task1-2")
        self.assertEqual(store.get("task1").status, "handoff")

    def test_send_refuses_handed_off_session(self):
        store = self._prepare()
        inbox = SessionInbox(self.db)
        self.inbox = inbox
        decision = HandoffDecision(
            conversation_id="task1", action=HANDOFF, reason="测试"
        )
        perform_handoff(
            store.get("task1"), decision, store=store, inbox=inbox
        )
        stderr = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"AC_STATE_DB": str(self.db)}),
            contextlib.redirect_stderr(stderr),
        ):
            code = cli.main(["send", "-s", "task1", "继续"])
        self.assertEqual(code, 1)
        self.assertIn("task1-2", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()