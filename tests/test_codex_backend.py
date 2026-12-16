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
                        "threadId": "thr-1",
                        "turnId": "turn-1",
                        "item": {"type": "agentMessage", "id": "item-1", "text": "Codex OK"},
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thr-1",
                        "turn": {"id": "turn-1", "status": "completed"},
                    },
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


    def _run_fake_codex(self, messages, timeout=2):
        fake = FakeWebSocket(messages)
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
                    result = CodexBackend(f"unix://{sock_path}", timeout=timeout).run(
                        "say OK",
                        backend_session_id=None,
                        cwd=tmp,
                        model="default",
                    )
            finally:
                listener.close()
        return fake, result

    def test_child_thread_events_do_not_pollute_parent_result_or_terminate(self):
        events = []
        fake, result = self._run_fake_codex(
            [
                {"id": 1, "result": {}},
                {"id": 2, "result": {"thread": {"id": "thr-parent"}}},
                {"id": 3, "result": {"turn": {"id": "turn-parent"}}},
                {
                    "method": "item/started",
                    "params": {
                        "threadId": "thr-parent",
                        "turnId": "turn-parent",
                        "item": {
                            "type": "subAgentActivity",
                            "id": "act-1",
                            "kind": "started",
                            "agentThreadId": "thr-child",
                            "agentPath": "/root/probe",
                        },
                    },
                },
                {
                    "method": "thread/started",
                    "params": {"thread": {"id": "thr-child", "parentThreadId": "thr-parent"}},
                },
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-child",
                        "turnId": "turn-child",
                        "itemId": "child-msg",
                        "delta": "SUBAGENT_",
                    },
                },
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-child",
                        "turnId": "turn-child",
                        "itemId": "child-msg",
                        "delta": "OK",
                    },
                },
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": "thr-child",
                        "turnId": "turn-child",
                        "item": {
                            "type": "agentMessage",
                            "id": "child-msg",
                            "text": "SUBAGENT_OK",
                        },
                    },
                },
                {
                    "method": "item/started",
                    "params": {
                        "threadId": "thr-child",
                        "turnId": "turn-child",
                        "item": {
                            "type": "commandExecution",
                            "id": "child-cmd",
                            "command": ["echo", "hi"],
                            "status": "inProgress",
                        },
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thr-child",
                        "turn": {"id": "turn-child", "status": "completed"},
                    },
                },
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-parent",
                        "turnId": "turn-parent",
                        "itemId": "parent-msg",
                        "delta": "PARENT_",
                    },
                },
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-parent",
                        "turnId": "turn-parent",
                        "itemId": "parent-msg",
                        "delta": "DONE",
                    },
                },
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": "thr-parent",
                        "turnId": "turn-parent",
                        "item": {
                            "type": "agentMessage",
                            "id": "parent-msg",
                            "text": "PARENT_DONE",
                        },
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thr-parent",
                        "turn": {"id": "turn-parent", "status": "completed"},
                    },
                },
            ]
        )
        self.assertEqual(result.text, "PARENT_DONE")
        self.assertEqual(result.backend_session_id, "thr-parent")
        subagent_events = [event for event in result.events if event.get("type") == "subagent_thread"]
        self.assertEqual(len(subagent_events), 1)
        self.assertEqual(subagent_events[0]["threadId"], "thr-child")
        self.assertEqual(subagent_events[0]["parentThreadId"], "thr-parent")
        child_tools = [
            event
            for event in result.events
            if event.get("type") == "tool_use"
            and event.get("threadId") == "thr-child"
            and event.get("subagent")
        ]
        self.assertEqual(len(child_tools), 1)
        self.assertEqual(child_tools[0]["tool"], "commandExecution")
        self.assertTrue(fake.closed)

    def test_events_from_other_turn_on_same_thread_are_ignored(self):
        _, result = self._run_fake_codex(
            [
                {"id": 1, "result": {}},
                {"id": 2, "result": {"thread": {"id": "thr-1"}}},
                {"id": 3, "result": {"turn": {"id": "turn-2"}}},
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-1",
                        "turnId": "turn-1",
                        "itemId": "old-msg",
                        "delta": "OLD",
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thr-1",
                        "turn": {"id": "turn-1", "status": "completed"},
                    },
                },
                {
                    "method": "item/agentMessage/delta",
                    "params": {
                        "threadId": "thr-1",
                        "turnId": "turn-2",
                        "itemId": "new-msg",
                        "delta": "NEW",
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thr-1",
                        "turn": {"id": "turn-2", "status": "completed"},
                    },
                },
            ]
        )
        self.assertEqual(result.text, "NEW")

if __name__ == "__main__":
    unittest.main()
