import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agent_call.control import SessionControl
from agent_call.driver import drive
from agent_call.inbox import DONE, FAILED, INTERRUPTED, STEER, SessionInbox


class DriveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        self.inbox = SessionInbox(self.db)

    def test_processes_messages_in_order(self):
        for text in ("一", "二", "三"):
            self.inbox.enqueue("s1", text)
        seen = []

        def runner(text):
            seen.append(text)
            return SimpleNamespace(text=f"done:{text}")

        code, turns, reason = drive(
            "s1", runner, inbox=self.inbox, max_turns=3, poll=0.01
        )
        self.assertEqual((code, turns, reason), (0, 3, "max_turns"))
        self.assertEqual(seen, ["一", "二", "三"])
        listed = self.inbox.list("s1", statuses=(DONE,))
        self.assertEqual(len(listed), 3)
        self.assertEqual(
            [item.result_text for item in reversed(listed)],
            ["done:一", "done:二", "done:三"],
        )

    def test_message_enqueued_during_turn_runs_after_it(self):
        first = self.inbox.enqueue("s1", "长任务")
        seen = []

        def runner(text):
            seen.append(text)
            if text == "长任务":
                # 模拟第一轮运行中 ac send 追加消息。
                self.inbox.enqueue("s1", "运行中追加")
                time.sleep(0.05)
            return SimpleNamespace(text="ok")

        code, turns, reason = drive(
            "s1", runner, inbox=self.inbox, max_turns=2, poll=0.01
        )
        self.assertEqual((code, turns, reason), (0, 2, "max_turns"))
        self.assertEqual(seen, ["长任务", "运行中追加"])
        self.assertEqual(self.inbox.get(first.id).status, DONE)

    def test_failure_continues_by_default(self):
        self.inbox.enqueue("s1", "bad")
        self.inbox.enqueue("s1", "good")

        def runner(text):
            if text == "bad":
                raise RuntimeError("boom")
            return SimpleNamespace(text="ok")

        code, turns, reason = drive(
            "s1", runner, inbox=self.inbox, max_turns=1, poll=0.01
        )
        self.assertEqual((code, turns, reason), (0, 1, "max_turns"))
        statuses = [item.status for item in reversed(self.inbox.list("s1"))]
        self.assertEqual(statuses, [FAILED, DONE])

    def test_stop_on_error(self):
        self.inbox.enqueue("s1", "bad")
        self.inbox.enqueue("s1", "never")

        def runner(text):
            raise RuntimeError("boom")

        code, turns, reason = drive(
            "s1",
            runner,
            inbox=self.inbox,
            max_turns=2,
            stop_on_error=True,
            poll=0.01,
        )
        self.assertEqual((code, turns, reason), (1, 0, "turn_error"))
        pending = self.inbox.next_pending("s1")
        self.assertEqual(pending.text, "never")

    def test_idle_timeout_exits(self):
        code, turns, reason = drive(
            "s1",
            lambda text: SimpleNamespace(text=""),
            inbox=self.inbox,
            idle_timeout=0.15,
            poll=0.02,
        )
        self.assertEqual((code, turns, reason), (0, 0, "idle_timeout"))

    def test_control_interrupt_marks_interrupted_and_continues(self):
        self.inbox.enqueue("s1", "长任务")
        self.inbox.enqueue("s1", "后续")
        control = SessionControl(self.db)
        seen = []

        def runner(text):
            seen.append(text)
            if text == "长任务":
                # 模拟 ac interrupt：目标取 drive 设置的 active message。
                control.request_interrupt("s1")
                raise RuntimeError("stopped by user")
            return SimpleNamespace(text=f"ok:{text}")

        code, turns, reason = drive(
            "s1",
            runner,
            inbox=self.inbox,
            control=control,
            max_turns=1,
            poll=0.01,
        )
        self.assertEqual((code, turns, reason), (0, 1, "max_turns"))
        self.assertEqual(seen, ["长任务", "后续"])
        statuses = [item.status for item in reversed(self.inbox.list("s1"))]
        self.assertEqual(statuses, [INTERRUPTED, DONE])

    def test_control_stop_interrupts_turn_and_exits(self):
        self.inbox.enqueue("s1", "长任务")
        self.inbox.enqueue("s1", "不会执行")
        control = SessionControl(self.db)

        def runner(text):
            control.request_stop("s1")
            raise RuntimeError("stopped")

        code, turns, reason = drive(
            "s1",
            runner,
            inbox=self.inbox,
            control=control,
            max_turns=5,
            poll=0.01,
        )
        self.assertEqual((code, turns, reason), (143, 0, "stop_requested"))
        messages = list(reversed(self.inbox.list("s1")))
        self.assertEqual(messages[0].status, INTERRUPTED)
        self.assertEqual(messages[1].text, "不会执行")
        self.assertEqual(self.inbox.next_pending("s1").text, "不会执行")

    def test_stale_stop_request_does_not_stop_new_driver(self):
        control = SessionControl(self.db)
        control.request_stop("s1")
        self.inbox.enqueue("s1", "one")

        code, turns, reason = drive(
            "s1",
            lambda text: SimpleNamespace(text="ok"),
            inbox=self.inbox,
            control=control,
            max_turns=1,
            poll=0.01,
        )
        self.assertEqual((code, turns, reason), (0, 1, "max_turns"))

    def test_steer_message_runs_before_older_pending(self):
        self.inbox.enqueue("s1", "普通")
        self.inbox.enqueue("s1", "插队", kind=STEER)
        seen = []

        def runner(text):
            seen.append(text)
            return SimpleNamespace(text="ok")

        code, turns, reason = drive(
            "s1", runner, inbox=self.inbox, max_turns=2, poll=0.01
        )
        self.assertEqual((code, turns, reason), (0, 2, "max_turns"))
        self.assertEqual(seen, ["插队", "普通"])

    def test_stop_signal_is_checked_between_turns(self):
        self.inbox.enqueue("s1", "one")
        state = {"stopped": False}

        def runner(text):
            state["stopped"] = True
            return SimpleNamespace(text="ok")

        code, turns, reason = drive(
            "s1",
            runner,
            inbox=self.inbox,
            max_turns=5,
            poll=0.01,
            should_stop=lambda: state["stopped"],
        )
        self.assertEqual((code, turns, reason), (143, 1, "stopped"))


if __name__ == "__main__":
    unittest.main()