"""后台 job 生命周期、重试与停止测试（不连接真实后端）。"""

import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_call import jobs
from agent_call.errors import RetryableBackendError, StreamInterrupted
from agent_call.runtime import AgentResult


def _result(session="ac_test", text="OK"):
    return AgentResult(
        conversation_id=session,
        backend_session_id="sess_backend",
        backend="zcode",
        model="main",
        cwd="/tmp",
        server_url="ws://",
        text=text,
        events=[],
    )


class JobTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"AC_JOBS_DIR": str(self.root)})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def _create(self, **overrides):
        spec = jobs.JobSpec(
            session_id=overrides.pop("session_id", "ac_test"),
            backend=overrides.pop("backend", "zcode"),
            model=overrides.pop("model", "main"),
            cwd=overrides.pop("cwd", "/tmp"),
            server_url=overrides.pop("server_url", "ws://"),
            **overrides,
        )
        job = jobs.Job(jobs.new_job_id(), self.root)
        job.dir.mkdir(parents=True)
        job._write_meta(
            {
                "job_id": job.job_id,
                "session_id": spec.session_id,
                "backend": spec.backend,
                "model": spec.model,
                "cwd": spec.cwd,
                "server_url": spec.server_url,
                "status": "queued",
                "retries": spec.retries,
                "timeout": spec.timeout,
                "verbose": spec.verbose,
                "json": spec.json_output,
                "started_at": jobs.now_iso(),
                "started_ts": time.time(),
                "attempts": [],
            }
        )
        return job


class WorkerTests(JobTestBase):
    def test_success_writes_done_and_result(self):
        job = self._create()
        with mock.patch("agent_call.jobs.run_agent", return_value=_result()):
            code = jobs.worker_main(job.job_id, stdin=io.StringIO("hi"))
        meta = job.read_meta()
        self.assertEqual(code, 0)
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(json.loads(job.result_path.read_text())["text"], "OK")
        self.assertEqual(len(meta["attempts"]), 1)

    def test_failure_is_nonzero_and_retries(self):
        job = self._create(retries=1)
        error = RetryableBackendError("流式响应被远程中断")
        with mock.patch("agent_call.jobs.run_agent", side_effect=error):
            code = jobs.worker_main(job.job_id, stdin=io.StringIO("hi"))
        meta = job.read_meta()
        self.assertEqual(code, 1)
        self.assertEqual(meta["status"], "failed")
        self.assertEqual(meta["exit_code"], 1)
        self.assertEqual(len(meta["attempts"]), 2)
        self.assertTrue(all(item["retryable"] for item in meta["attempts"]))
        self.assertIn("流式响应被远程中断", meta["last_error"])

    def test_non_retryable_fails_without_retry(self):
        job = self._create(retries=3)
        with mock.patch(
            "agent_call.jobs.run_agent", side_effect=ValueError("参数错误")
        ):
            code = jobs.worker_main(job.job_id, stdin=io.StringIO("hi"))
        meta = job.read_meta()
        self.assertEqual(code, 1)
        self.assertEqual(len(meta["attempts"]), 1)

    def test_user_interrupt_error_is_not_retried(self):
        job = self._create(retries=3)
        error = StreamInterrupted("用户中断")
        error.interrupted = True
        with mock.patch("agent_call.jobs.run_agent", side_effect=error) as runner:
            code = jobs.worker_main(job.job_id, stdin=io.StringIO("hi"))
        meta = job.read_meta()
        self.assertEqual(code, 130)
        self.assertEqual(meta["status"], "interrupted")
        self.assertEqual(meta["exit_code"], 130)
        self.assertEqual(runner.call_count, 1)
        self.assertEqual(meta["attempts"][0]["status"], "interrupted")

    def test_success_with_interrupted_result_marks_job_interrupted(self):
        from dataclasses import replace

        job = self._create()
        result = replace(_result(), interrupted=True)
        with mock.patch("agent_call.jobs.run_agent", return_value=result):
            code = jobs.worker_main(job.job_id, stdin=io.StringIO("hi"))
        meta = job.read_meta()
        self.assertEqual(code, 130)
        self.assertEqual(meta["status"], "interrupted")
        self.assertEqual(meta["exit_code"], 130)

    def test_partial_failure_switches_session(self):
        job = self._create(retries=1)
        responses = [
            StreamInterrupted("中断", partial=True),
            _result(session="ac_test-r2"),
        ]

        def fake(*args, **kwargs):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with mock.patch("agent_call.jobs.run_agent", side_effect=fake) as runner:
            code = jobs.worker_main(job.job_id, stdin=io.StringIO("hi"))
        meta = job.read_meta()
        self.assertEqual(code, 0)
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["attempts"][0]["session_switched_to"], "ac_test-r2")
        self.assertEqual(runner.call_args_list[1].kwargs["session_id"], "ac_test-r2")


class StopAndReconcileTests(JobTestBase):
    def test_stop_kills_worker(self):
        job = self._create()
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            job.update(pid=process.pid, status="running")
            meta = jobs.stop_job(job, grace=3)
            self.assertIn(meta["status"], ("interrupted", "failed"))
            self.assertNotEqual(meta["exit_code"], 0)
            deadline = time.time() + 3
            while process.poll() is None and time.time() < deadline:
                time.sleep(0.1)
            self.assertIsNotNone(process.poll())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_reconcile_marks_dead_worker_failed(self):
        job = self._create()
        process = subprocess.Popen(["sleep", "1"], start_new_session=True)
        process.wait()
        job.update(pid=process.pid, status="running")
        meta = jobs.reconcile(job)
        self.assertEqual(meta["status"], "failed")
        self.assertEqual(meta["exit_code"], 1)

    def test_reconcile_keeps_alive_worker_running(self):
        job = self._create()
        process = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            job.update(pid=process.pid, status="running")
            meta = jobs.reconcile(job)
            self.assertEqual(meta["status"], "running")
        finally:
            process.kill()
            process.wait()


class ResolveTests(JobTestBase):
    def test_resolve_by_prefix_and_last(self):
        first = self._make_job("20260101-000000-aaaaaa", started_ts=1.0)
        second = self._make_job("20260101-000001-bbbbbb", started_ts=2.0)
        self.assertEqual(jobs.resolve_job("20260101-000000-aaa", self.root).job_id, first.job_id)
        self.assertEqual(jobs.resolve_job("last", self.root).job_id, second.job_id)
        with self.assertRaises(FileNotFoundError):
            jobs.resolve_job("no-such-job", self.root)

    def _make_job(self, job_id, *, started_ts):
        job = jobs.Job(job_id, self.root)
        job.dir.mkdir(parents=True)
        job._write_meta({"job_id": job_id, "status": "done", "started_ts": started_ts})
        return job


if __name__ == "__main__":
    unittest.main()