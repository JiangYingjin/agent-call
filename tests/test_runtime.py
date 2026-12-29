import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent_call import runtime
from agent_call.backends import BackendResult
from agent_call.control import SessionControl
from agent_call.errors import StreamInterrupted
from agent_call.store import SessionStore


class BlockingBackend:
    """等待被 interrupt() 释放的假后端，用于验证 watchdog 链路。"""

    instance = None

    def __init__(self, server_url, timeout=0):
        self.server_url = server_url
        self.interrupted = False
        self.release = threading.Event()
        BlockingBackend.instance = self

    def interrupt(self):
        self.interrupted = True
        self.release.set()
        return True

    def run(self, prompt, *, backend_session_id, cwd, model, on_event=None):
        self.release.wait(timeout=5)
        raise StreamInterrupted(
            "用户中断", backend_session_id=backend_session_id or "ses_block"
        )


class FakeBackend:
    calls = []

    def __init__(self, server_url, timeout=0):
        self.server_url = server_url

    def run(self, prompt, *, backend_session_id, cwd, model, on_event=None):
        self.calls.append((prompt, backend_session_id, cwd, model))
        if on_event is not None:
            on_event({"type": "step_start"})
        return BackendResult("ok:" + prompt, backend_session_id or "ses_fake")


class _FastWatchdog(runtime._InterruptWatchdog):
    """轮询间隔缩短到 20ms，避免测试白等默认的 0.5s。"""

    def __init__(self, *args, **kwargs):
        kwargs["poll"] = 0.02
        super().__init__(*args, **kwargs)


class RuntimeTests(unittest.TestCase):
    def test_backend_default_cwd(self):
        self.assertEqual(
            runtime._resolve_cwd(None, None, "zcode"), str(Path.home() / ".agents")
        )
        self.assertEqual(
            runtime._resolve_cwd(None, None, "codex"), str(Path.home() / "work")
        )
        # 显式 --cwd 与已绑定会话仍然优先
        self.assertEqual(
            runtime._resolve_cwd("/tmp/project", None, "zcode"), "/tmp/project"
        )
        self.assertEqual(
            runtime._resolve_cwd(None, "/tmp/bound", "zcode"), "/tmp/bound"
        )

    def test_outer_id_reuses_backend_id(self):
        FakeBackend.calls = []
        old = runtime.BACKENDS.get("fake")
        runtime.BACKENDS["fake"] = FakeBackend
        try:
            with TemporaryDirectory() as directory:
                tmp_path = Path(directory)
                store = SessionStore(tmp_path / "state.db")
                first = runtime.run_agent(
                    "one",
                    session_id="task1",
                    backend="fake",
                    model="luna-fast",
                    cwd=str(tmp_path),
                    server_url="http://fake",
                    store=store,
                )
                second = runtime.run_agent(
                    "two",
                    session_id="task1",
                    backend="fake",
                    model="gateway/luna-fast",
                    cwd=str(tmp_path),
                    server_url="http://fake",
                    store=store,
                )
        finally:
            if old is None:
                runtime.BACKENDS.pop("fake", None)
            else:
                runtime.BACKENDS["fake"] = old
        self.assertEqual(first.conversation_id, second.conversation_id)
        self.assertEqual(first.conversation_id, "task1")
        self.assertEqual(first.backend_session_id, second.backend_session_id)
        self.assertEqual(first.backend_session_id, "ses_fake")
        self.assertIsNone(FakeBackend.calls[0][1])
        self.assertEqual(FakeBackend.calls[1][1], "ses_fake")

    def test_call_keeps_flow_observability_contract(self):
        call = runtime.Call(model="luna-fast", workspace="/tmp")
        self.assertEqual(call.model, "gateway/luna-fast")
        self.assertIsNone(call.last_log_path)

    def test_interrupt_watchdog_calls_backend_and_marks_error(self):
        old = runtime.BACKENDS.get("blocking")
        runtime.BACKENDS["blocking"] = BlockingBackend
        try:
            with TemporaryDirectory() as directory:
                db = Path(directory) / "state.db"
                store = SessionStore(db)
                control = SessionControl(db)

                def deliver():
                    time.sleep(0.8)
                    control.request_interrupt("block-task")

                threading.Thread(target=deliver, daemon=True).start()
                with self.assertRaises(runtime.AgentError) as caught:
                    runtime.run_agent(
                        "run",
                        session_id="block-task",
                        backend="blocking",
                        model="luna-fast",
                        cwd=directory,
                        server_url="http://fake",
                        store=store,
                        control=control,
                    )
                self.assertTrue(caught.exception.interrupted)
                self.assertTrue(BlockingBackend.instance.interrupted)
                self.assertFalse(control.state("block-task").active)
                self.assertEqual(store.get("block-task").status, "failed")
        finally:
            if old is None:
                runtime.BACKENDS.pop("blocking", None)
            else:
                runtime.BACKENDS["blocking"] = old

    def test_external_stop_calls_backend_and_marks_error(self):
        """SIGTERM 路径：external_stop 置位后必须像控制面 stop 一样中断后端。"""
        old = runtime.BACKENDS.get("blocking")
        runtime.BACKENDS["blocking"] = BlockingBackend
        try:
            with TemporaryDirectory() as directory:
                db = Path(directory) / "state.db"
                store = SessionStore(db)
                control = SessionControl(db)
                external_stop = threading.Event()

                def trigger():
                    time.sleep(0.02)
                    external_stop.set()

                threading.Thread(target=trigger, daemon=True).start()
                with mock.patch.object(runtime, "_InterruptWatchdog", _FastWatchdog), \
                        self.assertRaises(runtime.AgentError) as caught:
                    runtime.run_agent(
                        "run",
                        session_id="block-sigterm",
                        backend="blocking",
                        model="luna-fast",
                        cwd=directory,
                        server_url="http://fake",
                        store=store,
                        control=control,
                        external_stop=external_stop,
                    )
                self.assertTrue(caught.exception.interrupted)
                self.assertTrue(BlockingBackend.instance.interrupted)
                self.assertFalse(control.state("block-sigterm").active)
        finally:
            if old is None:
                runtime.BACKENDS.pop("blocking", None)
            else:
                runtime.BACKENDS["blocking"] = old

    def test_runtime_forwards_event_callback(self):
        FakeBackend.calls = []
        old = runtime.BACKENDS.get("fake")
        runtime.BACKENDS["fake"] = FakeBackend
        try:
            with TemporaryDirectory() as directory:
                store = SessionStore(Path(directory) / "state.db")
                events = []
                runtime.run_agent(
                    "one",
                    session_id="event-task",
                    backend="fake",
                    model="luna-fast",
                    cwd=directory,
                    server_url="http://fake",
                    store=store,
                    on_event=events.append,
                )
        finally:
            if old is None:
                runtime.BACKENDS.pop("fake", None)
            else:
                runtime.BACKENDS["fake"] = old
        self.assertEqual(events, [{"type": "step_start"}])
