"""ac wait 对 serve job 的空闲返回语义。

serve 驱动处理完消息后仍保持 running（常驻等下一轮，直到 idle_timeout），
``ac wait`` 应在队列清空（无 pending/running）时返回 idle，而不是等到
常驻进程退出。
"""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_call import jobs
from agent_call.inbox import SessionInbox


class ServeWaitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "jobs"
        self.root.mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "AC_JOBS_DIR": str(self.root),
                "AC_STATE_DB": str(Path(self.temp.name) / "state.db"),
            },
        )
        self.env.start()
        self.inbox = SessionInbox()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def _serve_job(self, session="sub-wait", **meta_updates):
        job = jobs.Job(jobs.new_job_id(), self.root)
        job.dir.mkdir(parents=True)
        meta = {
            "job_id": job.job_id,
            "kind": "serve",
            "session_id": session,
            "current_session_id": session,
            "backend": "zcode",
            "status": "running",
            "pid": os.getpid(),
            "exit_code": None,
            "started_at": jobs.now_iso(),
            "started_ts": time.time(),
            "turns_completed": 0,
        }
        meta.update(meta_updates)
        job._write_meta(meta)
        return job

    def _regular_job(self, session="bg-wait", **meta_updates):
        job = jobs.Job(jobs.new_job_id(), self.root)
        job.dir.mkdir(parents=True)
        meta = {
            "job_id": job.job_id,
            "kind": "job",
            "session_id": session,
            "backend": "zcode",
            "status": "running",
            "pid": os.getpid(),
            "exit_code": None,
            "started_at": jobs.now_iso(),
            "started_ts": time.time(),
        }
        meta.update(meta_updates)
        job._write_meta(meta)
        return job

    def test_idle_without_pending_returns_immediately(self):
        job = self._serve_job()
        start = time.monotonic()
        meta = jobs.wait_job(job, poll=0.02, timeout=2)
        self.assertEqual(meta["status"], "idle")
        self.assertEqual(meta["wait_result"], "idle")
        self.assertEqual(meta["exit_code"], 0)
        self.assertLess(time.monotonic() - start, 1.0)

    def test_pending_message_keeps_waiting_until_done(self):
        job = self._serve_job()
        msg = self.inbox.enqueue("sub-wait", "任务")

        def finish():
            time.sleep(0.25)
            self.inbox.mark_done(msg.id, "ok")

        thread = threading.Thread(target=finish)
        thread.start()
        start = time.monotonic()
        meta = jobs.wait_job(job, poll=0.02, timeout=3)
        thread.join()
        self.assertGreaterEqual(time.monotonic() - start, 0.2)
        self.assertEqual(meta["status"], "idle")
        self.assertEqual(meta["exit_code"], 0)

    def test_pending_times_out(self):
        job = self._serve_job()
        self.inbox.enqueue("sub-wait", "任务")
        with self.assertRaises(TimeoutError):
            jobs.wait_job(job, poll=0.02, timeout=0.2)

    def test_running_message_counts_as_active(self):
        job = self._serve_job()
        msg = self.inbox.enqueue("sub-wait", "任务")
        self.inbox.mark_running(msg.id)
        with self.assertRaises(TimeoutError):
            jobs.wait_job(job, poll=0.02, timeout=0.2)

    def test_failed_message_returns_nonzero(self):
        job = self._serve_job()
        msg = self.inbox.enqueue("sub-wait", "任务")
        self.inbox.mark_failed(msg.id, "boom")
        meta = jobs.wait_job(job, poll=0.02, timeout=2)
        self.assertEqual(meta["status"], "idle")
        self.assertEqual(meta["exit_code"], 1)

    def test_terminal_serve_job_returns_original_status(self):
        job = self._serve_job(status="done", exit_code=0)
        meta = jobs.wait_job(job, poll=0.02, timeout=2)
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)

    def test_regular_job_still_waits_for_terminal(self):
        job = self._regular_job()
        with self.assertRaises(TimeoutError):
            jobs.wait_job(job, poll=0.02, timeout=0.2)

    def test_regular_job_terminal_returns(self):
        job = self._regular_job(status="done", exit_code=0)
        meta = jobs.wait_job(job, poll=0.02, timeout=2)
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
