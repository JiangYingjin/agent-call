import unittest

from agent_call.backends import KiloBackend, OpenCodeBackend
from agent_call.codex_backend import CodexBackend
from agent_call.zcode_backend import TASK_CHANNEL, ZCodeBackend


class FakeProcess:
    def __init__(self, running=True):
        self.running = running
        self.terminated = False
        self.killed = False

    def poll(self):
        return None if self.running else 0

    def terminate(self):
        self.terminated = True
        self.running = False

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True
        self.running = False


class RecordingOpenCode(OpenCodeBackend):
    def __init__(self, generation=2):
        self.server_url = "http://fake"
        self.timeout = 5
        self.username = "u"
        self.password = "p"
        self._api_generation = generation
        self._active_session_id = "ses_1"
        self.paths = []

    def _request_empty(self, path, *, method, timeout=None):
        self.paths.append((path, method))


class RecordingZCode(ZCodeBackend):
    def __init__(self):
        super().__init__("ws://")
        self.calls = []
        self._active_session_id = "sess_1"
        self._active_workspace = {
            "workspacePath": "/tmp/proj",
            "workspaceKey": "wk",
            "workspaceIdentity": "wi",
        }

    def _spawn_helper(self):
        return self

    def _connect(self):
        pass

    def _close(self):
        pass

    def _call(self, method, params=None, *, timeout=None, channel="zcode-agent"):
        self.calls.append((channel, method, params))
        return {}


class RecordingCodex(CodexBackend):
    def __init__(self):
        super().__init__("unix://", timeout=5)
        self.requests = []
        self.sent = []
        self._active_thread_id = "thread_1"
        self._active_turn_id = "turn_1"

    def _spawn_helper(self):
        return self

    def _connect(self):
        return object()

    def _close(self):
        pass

    def _send(self, message):
        self.sent.append(message)

    def _request(self, method, params, on_event):
        self.requests.append((method, params))
        return {}


class InterruptBackendTests(unittest.TestCase):
    def test_kilo_interrupt_terminates_child(self):
        backend = KiloBackend("http://fake")
        self.assertFalse(backend.interrupt())
        process = FakeProcess()
        backend._process = process
        self.assertTrue(backend.interrupt())
        self.assertTrue(process.terminated)

    def test_kilo_interrupt_finished_child_is_noop(self):
        backend = KiloBackend("http://fake")
        backend._process = FakeProcess(running=False)
        self.assertFalse(backend.interrupt())

    def test_opencode_v2_interrupt_uses_native_endpoint(self):
        backend = RecordingOpenCode(2)
        self.assertTrue(backend.interrupt())
        self.assertEqual(
            backend.paths, [("/api/session/ses_1/interrupt", "POST")]
        )

    def test_opencode_v1_interrupt_falls_back_to_abort(self):
        backend = RecordingOpenCode(1)
        self.assertTrue(backend.interrupt())
        self.assertEqual(backend.paths, [("/session/ses_1/abort", "POST")])

    def test_zcode_interrupt_uses_task_stop_generation(self):
        backend = RecordingZCode()
        self.assertTrue(backend.interrupt())
        self.assertEqual(len(backend.calls), 1)
        channel, method, params = backend.calls[0]
        self.assertEqual(channel, TASK_CHANNEL)
        self.assertEqual(method, "stopGeneration")
        payload = params[0]
        self.assertEqual(payload["taskId"], "sess_1")
        self.assertEqual(payload["workspacePath"], "/tmp/proj")
        self.assertEqual(payload["workspaceIdentity"], "wi")

    def test_zcode_interrupt_without_active_session_is_noop(self):
        backend = RecordingZCode()
        backend._active_session_id = ""
        self.assertFalse(backend.interrupt())
        self.assertEqual(backend.calls, [])

    def test_codex_interrupt_sends_turn_interrupt(self):
        backend = RecordingCodex()
        self.assertTrue(backend.interrupt())
        methods = [method for method, _ in backend.requests]
        self.assertIn("initialize", methods)
        self.assertIn("turn/interrupt", methods)
        payload = dict(backend.requests)["turn/interrupt"]
        self.assertEqual(payload, {"threadId": "thread_1", "turnId": "turn_1"})

    def test_codex_interrupt_without_turn_is_noop(self):
        backend = RecordingCodex()
        backend._active_turn_id = ""
        self.assertFalse(backend.interrupt())
        self.assertEqual(backend.requests, [])


if __name__ == "__main__":
    unittest.main()