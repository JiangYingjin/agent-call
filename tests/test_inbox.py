import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_call.inbox import (
    DONE,
    FAILED,
    PENDING,
    RUNNING,
    SessionInbox,
    driver_alive,
    driver_lock,
)


class InboxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Path(self._tmp.name) / "state.db"
        self.inbox = SessionInbox(self.db)

    def test_enqueue_allocates_increasing_sequence(self):
        first = self.inbox.enqueue("s1", "第一条")
        second = self.inbox.enqueue("s1", "第二条")
        other = self.inbox.enqueue("s2", "别的会话")

        self.assertEqual(first.seq, 1)
        self.assertEqual(second.seq, 2)
        self.assertEqual(other.seq, 1)
        self.assertEqual(first.status, PENDING)
        self.assertEqual(self.inbox.pending_count("s1"), 2)

    def test_next_pending_follows_sequence(self):
        self.inbox.enqueue("s1", "一")
        second = self.inbox.enqueue("s1", "二")
        self.inbox.enqueue("s1", "三")

        first = self.inbox.next_pending("s1")
        self.assertEqual(first.text, "一")
        self.assertTrue(self.inbox.mark_running(first.id, job_id="job1"))

        nxt = self.inbox.next_pending("s1")
        self.assertEqual(nxt.id, second.id)
        self.assertEqual(nxt.status, PENDING)

    def test_mark_running_is_idempotent_guard(self):
        message = self.inbox.enqueue("s1", "hello")
        self.assertTrue(self.inbox.mark_running(message.id))
        self.assertFalse(self.inbox.mark_running(message.id))
        self.assertEqual(self.inbox.get(message.id).status, RUNNING)

    def test_done_and_failed_are_terminal(self):
        done = self.inbox.enqueue("s1", "ok")
        self.inbox.mark_running(done.id)
        self.inbox.mark_done(done.id, "结果")
        stored = self.inbox.get(done.id)
        self.assertEqual(stored.status, DONE)
        self.assertEqual(stored.result_text, "结果")

        failed = self.inbox.enqueue("s1", "bad")
        self.inbox.mark_running(failed.id)
        self.inbox.mark_failed(failed.id, "boom")
        self.assertEqual(self.inbox.get(failed.id).status, FAILED)

    def test_fail_stale_running_on_driver_restart(self):
        message = self.inbox.enqueue("s1", "会被打断")
        self.inbox.mark_running(message.id)
        settled = self.inbox.fail_stale_running("s1", reason="crashed")
        self.assertEqual(settled, 1)
        stored = self.inbox.get(message.id)
        self.assertEqual(stored.status, FAILED)
        self.assertIn("crashed", stored.error)

    def test_requeue_resets_terminal_message(self):
        message = self.inbox.enqueue("s1", "retry me")
        self.inbox.mark_running(message.id)
        self.inbox.mark_failed(message.id, "boom")
        again = self.inbox.requeue(message.id)
        self.assertEqual(again.status, PENDING)
        self.assertIsNone(again.error)
        self.assertIsNone(again.started_at)

    def test_list_newest_first_and_filters(self):
        for index in range(3):
            message = self.inbox.enqueue("s1", f"m{index}")
            self.inbox.mark_running(message.id)
            self.inbox.mark_done(message.id, "ok")
        pending = self.inbox.enqueue("s1", "pending")
        listed = self.inbox.list("s1", limit=2)
        self.assertEqual([item.id for item in listed], [pending.id, listed[1].id])
        only_done = self.inbox.list("s1", statuses=("done",))
        self.assertEqual(len(only_done), 3)

    def test_driver_lock_is_exclusive(self):
        with driver_lock("s1", db_path=self.db):
            self.assertTrue(driver_alive("s1", db_path=self.db))
            with self.assertRaises(Exception):
                with driver_lock("s1", db_path=self.db):
                    pass
        self.assertFalse(driver_alive("s1", db_path=self.db))


if __name__ == "__main__":
    unittest.main()