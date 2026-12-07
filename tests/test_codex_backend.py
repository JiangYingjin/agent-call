import json
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_call.codex_backend import CodexBackend
from agent_call.runtime import _resolve_cwd, _resolve_server


class FakeWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []
        self.timeouts = []
        self.closed = False

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def recv(self):
        if not self.messages:
            raise AssertionError("fake app-server 消息队列已耗尽")
        return json.dumps(self.messages.pop(0))

    def settimeout(self, value):
        self.timeouts.append(value)

    def close(self):
        self.closed = True


class CodexBackendTests(unittest.TestCase):
    def test_runtime_defaults_to_work_and_default_unix_socket(self):
        self.assertEqual(_resolve_cwd(None, None, "codex"), str(Path.home() / "work"))
        self.assertEqual(_resolve_server("codex", None, None), "unix://")
        self.assertEqual(_resolve_server("codex", "unix://", None), "unix://")

    def test_app_server_protocol_collects_agent_message(self):
        fake = FakeWebSocket(
            [
                {"id": 1, "result": {}},
                {"method": "thread/started", "params": {"thread": {"id": "thr-1"}}},
                {"id": 2, "result": {"thread": {"id": "thr-1"}}},
                {"id": 3, "result": {"turn": {"id": "turn-1"}}},
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-1",
                        "turnId": "turn-1",
                        "itemId": "item-1",
                        "delta": "Codex ",
                    },
                },
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-1",
                        "turnId": "turn-1",
                        "itemId": "item-1",
                        "delta": "OK",
                    },
                },
                {
                    "method": "item/completed",
                    "params": {
                        "item": {"type": "agentMessage", "id": "item-1", "text": "Codex OK"}
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {"turn": {"id": "turn-1", "status": "completed"}},
                },
            ]
        )

        # 后端在 WebSocket 握手前会先连真实的 Unix socket，因此这里临时监听一个，
        # 避免测试依赖本机是否装了 Codex app-server。
        with TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "app-server.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(sock_path))
            listener.listen(1)
            try:
                with patch(
                    "agent_call.codex_backend.websocket.create_connection",
                    return_value=fake,
                ):
                    result = CodexBackend(f"unix://{sock_path}", timeout=2).run(
                        "say OK",
                        backend_session_id=None,
                        cwd=tmp,
                        model="default",
                    )
            finally:
                listener.close()

            self.assertEqual(result.text, "Codex OK")
            self.assertEqual(result.backend_session_id, "thr-1")
            self.assertTrue(fake.closed)
            self.assertEqual(
                [message.get("method") for message in fake.sent],
                ["initialize", "initialized", "thread/start", "turn/start"],
            )
            thread_start = fake.sent[2]
            self.assertEqual(thread_start["params"]["cwd"], tmp)

        self.assertEqual(thread_start["params"]["sessionStartSource"], "startup")
        self.assertNotIn("ephemeral", thread_start["params"])


if __name__ == "__main__":
    unittest.main()
