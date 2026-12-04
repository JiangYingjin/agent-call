import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_call.control import (
    INTERRUPT,
    STEER,
    STOP,
    SessionControl,
)


class SessionControlTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        self.control = SessionControl(self.db)

    def test_empty_state_is_zero(self):
        state = self.control.state("s1")
        self.assertEqual(state.interrupt_seq, 0)
        self.assertEqual(state.stop_seq, 0)
        self.assertFalse(state.active)

    def test_request_interrupt_targets_active_message(self):
        self.control.set_active("s1", "msg_a", 4242)
        state = self.control.request_interrupt("s1", INTERRUPT)
        self.assertEqual(state.interrupt_seq, 1)
        self.assertEqual(state.interrupt_reason, INTERRUPT)
        self.assertEqual(state.interrupt_message_id, "msg_a")
        self.assertEqual(state.active_pid, 4242)

    def test_late_interrupt_has_empty_target(self):
        state = self.control.request_interrupt("s1", INTERRUPT)
        self.assertEqual(state.interrupt_seq, 1)
        self.assertEqual(state.interrupt_message_id, "")

    def test_request_stop_bumps_both_counters(self):
        self.control.set_active("s1", "msg_a")
        state = self.control.request_stop("s1")
        self.assertEqual(state.interrupt_seq, 1)
        self.assertEqual(state.interrupt_reason, STOP)
        self.assertEqual(state.stop_seq, 1)
        self.assertEqual(state.interrupt_message_id, "msg_a")

    def test_clear_stop_keeps_interrupt(self):
        self.control.request_stop("s1")
        self.control.clear_stop("s1")
        state = self.control.state("s1")
        self.assertEqual(state.stop_seq, 0)
        self.assertEqual(state.interrupt_seq, 1)

    def test_clear_active_only_matches_message(self):
        self.control.set_active("s1", "msg_a")
        self.control.clear_active("s1", "msg_b")
        self.assertTrue(self.control.state("s1").active)
        self.control.clear_active("s1", "msg_a")
        self.assertFalse(self.control.state("s1").active)

    def test_interrupted_since_requires_new_request_and_target(self):
        baseline = self.control.state("s1")
        self.control.set_active("s1", "msg_a")
        state = self.control.request_interrupt("s1", INTERRUPT)
        self.assertTrue(self.control.interrupted_since(state, baseline, "msg_a"))

        late_baseline = state
        self.assertFalse(
            self.control.interrupted_since(self.control.state("s1"), late_baseline, "msg_b")
        )
        self.control.request_interrupt("s1", INTERRUPT)
        newer = self.control.state("s1")
        self.assertFalse(self.control.interrupted_since(newer, state, "msg_b"))
        self.assertTrue(self.control.interrupted_since(newer, state, "msg_a"))

    def test_steer_reason_is_recorded(self):
        self.control.set_active("s1", "msg_a")
        state = self.control.request_interrupt("s1", STEER)
        self.assertEqual(state.interrupt_reason, STEER)


if __name__ == "__main__":
    unittest.main()