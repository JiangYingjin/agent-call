import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_call import runtime
from agent_call.backends import BackendResult
from agent_call.store import SessionStore


class FakeBackend:
    calls = []

    def __init__(self, server_url, timeout=0):
        self.server_url = server_url

    def run(self, prompt, *, backend_session_id, cwd, model, on_event=None):
        self.calls.append((prompt, backend_session_id, cwd, model))
        if on_event is not None:
            on_event({"type": "step_start"})
        return BackendResult("ok:" + prompt, backend_session_id or "ses_fake")


class RuntimeTests(unittest.TestCase):
    def test_backend_default_cwd(self):
        self.assertEqual(
            runtime._resolve_cwd(None, None, "zcode"), str(Path.home() / ".cursor")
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
