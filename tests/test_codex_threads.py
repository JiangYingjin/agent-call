import contextlib
import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from agent_call.cli import _codex_thread_server, _resolve_thread_id, main
from agent_call.config import Config
from agent_call.codex_rpc import CodexRpcClient, CodexRpcError, unix_socket_path
from agent_call.codex_threads import format_thread_item, format_thread_summary


class FakeRpcWebSocket:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []
        self.closed = False

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def recv(self):
        if not self.messages:
            raise AssertionError("fake app-server 消息队列已耗尽")
        return json.dumps(self.messages.pop(0))

    def settimeout(self, value):
        pass

    def close(self):
        self.closed = True


class CodexRpcTests(unittest.TestCase):
    def _client(self, fake):
        patcher = mock.patch(
            "agent_call.codex_rpc.websocket.create_connection",
            return_value=fake,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return CodexRpcClient("ws://127.0.0.1:1", timeout=2)

    def test_initialize_declares_experimental_api(self):
        fake = FakeRpcWebSocket([{"id": 1, "result": {}}])
        client = self._client(fake)
        with client:
            pass
        self.assertEqual(fake.sent[0]["method"], "initialize")
        self.assertEqual(fake.sent[0]["params"]["capabilities"], {"experimentalApi": True})
        self.assertEqual(fake.sent[1]["method"], "initialized")
        self.assertTrue(fake.closed)

    def test_thread_items_request_skips_notifications(self):
        fake = FakeRpcWebSocket(
            [
                {"id": 1, "result": {}},
                {"method": "thread/started", "params": {"thread": {"id": "thr-child"}}},
                {"id": 2, "result": {"data": [{"item": {"type": "agentMessage", "text": "OK"}}]}},
            ]
        )
        client = self._client(fake)
        with client:
            result = client.thread_items("thr-child", limit=3, turn_id="turn-1")
        self.assertEqual(result["data"][0]["item"]["text"], "OK")
        request = fake.sent[2]
        self.assertEqual(request["method"], "thread/items/list")
        self.assertEqual(
            request["params"],
            {
                "threadId": "thr-child",
                "limit": 3,
                "sortDirection": "desc",
                "turnId": "turn-1",
            },
        )

    def test_thread_list_sends_parent_filter(self):
        fake = FakeRpcWebSocket(
            [
                {"id": 1, "result": {}},
                {"id": 2, "result": {"data": [{"id": "thr-child"}]}},
            ]
        )
        client = self._client(fake)
        with client:
            result = client.thread_list(parent_thread_id="thr-parent", limit=5)
        self.assertEqual(result["data"][0]["id"], "thr-child")
        params = fake.sent[2]["params"]
        self.assertEqual(fake.sent[2]["method"], "thread/list")
        self.assertEqual(params["parentThreadId"], "thr-parent")
        self.assertEqual(params["limit"], 5)

    def test_error_response_raises_codex_rpc_error(self):
        fake = FakeRpcWebSocket(
            [
                {"id": 1, "result": {}},
                {"id": 2, "error": {"code": -32600, "message": "bad thread"}},
            ]
        )
        client = self._client(fake)
        with self.assertRaisesRegex(CodexRpcError, "bad thread"):
            with client:
                client.thread_items("missing")

    def test_unix_socket_path(self):
        self.assertTrue(unix_socket_path("unix://").endswith("app-server-control.sock"))
        self.assertEqual(unix_socket_path("unix:///tmp/a.sock"), "/tmp/a.sock")


class FakeThreadClient:
    list_result = {"data": [], "nextCursor": None}
    items_result = {"data": [], "nextCursor": None}
    calls = []

    def __init__(self, server, timeout=15):
        self.server = server

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        pass

    def thread_list(self, **kwargs):
        self.calls.append(("list", kwargs))
        return self.list_result

    def thread_items(self, thread_id, **kwargs):
        self.calls.append(("items", thread_id, kwargs))
        return self.items_result


class ThreadCliTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeThreadClient
        self.client.calls = []
        self.client.list_result = {
            "data": [
                {
                    "id": "thr-child",
                    "parentThreadId": "thr-parent",
                    "agentNickname": "Kuhn",
                    "cwd": "/root/work",
                    "updatedAt": 1797380895,
                }
            ],
            "nextCursor": None,
        }
        self.client.items_result = {
            "data": [
                {
                    "turnId": "turn-1",
                    "item": {"type": "agentMessage", "id": "m1", "text": "SUBAGENT_OK"},
                },
                {
                    "turnId": "turn-1",
                    "item": {
                        "type": "subAgentActivity",
                        "id": "a1",
                        "kind": "started",
                        "agentThreadId": "thr-parent",
                        "agentPath": "/root/probe",
                    },
                },
            ],
            "nextCursor": "cursor-2",
        }

    def _run(self, argv, *, store=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        patches = [
            mock.patch("agent_call.cli.CodexRpcClient", self.client),
            mock.patch("agent_call.cli._codex_thread_server", return_value="unix://"),
        ]
        if store is not None:
            patches.append(mock.patch("agent_call.cli.SessionStore", return_value=store))
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_thread_list_json_with_parent_id(self):
        code, out, _ = self._run(["thread", "list", "thr-parent", "--limit", "5", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["parent_thread_id"], "thr-parent")
        self.assertEqual(payload["data"][0]["id"], "thr-child")
        self.assertEqual(
            self.client.calls,
            [("list", {"parent_thread_id": "thr-parent", "limit": 5, "cursor": None})],
        )

    def test_thread_list_resolves_ac_session(self):
        store = mock.Mock()
        store.get.return_value = SimpleNamespace(
            backend="codex", backend_session_id="thr-from-session"
        )
        code, out, _ = self._run(["thread", "list", "-s", "ac_1", "--json"], store=store)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["parent_thread_id"], "thr-from-session")
        store.get.assert_called_once_with("ac_1")

    def test_thread_items_default_desc_and_json(self):
        code, out, _ = self._run(
            ["thread", "items", "thr-child", "--limit", "2", "--turn", "turn-1", "--json"]
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["thread_id"], "thr-child")
        self.assertEqual(payload["data"][0]["item"]["text"], "SUBAGENT_OK")
        self.assertEqual(
            self.client.calls,
            [
                (
                    "items",
                    "thr-child",
                    {
                        "limit": 2,
                        "turn_id": "turn-1",
                        "cursor": None,
                        "sort_direction": "desc",
                    },
                )
            ],
        )

    def test_thread_items_human_output_and_asc(self):
        code, out, err = self._run(["thread", "items", "thr-child", "--asc"])
        self.assertEqual(code, 0)
        self.assertIn("[assistant] SUBAGENT_OK", out)
        self.assertIn("[subAgentActivity] kind=started agentThreadId=thr-parent path=/root/probe", out)
        self.assertIn("next_cursor=cursor-2", err)
        self.assertEqual(self.client.calls[0][2]["sort_direction"], "asc")

    def test_codex_thread_server_resolution(self):
        with mock.patch(
            "agent_call.cli.load_config",
            return_value=Config(servers={"codex": "ws://127.0.0.1:9999"}),
        ):
            self.assertEqual(_codex_thread_server("unix:///tmp/a.sock"), "unix:///tmp/a.sock")
            clean_env = {
                key: value
                for key, value in os.environ.items()
                if key != "AC_CODEX_SERVER"
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(_codex_thread_server(None), "ws://127.0.0.1:9999")

    def test_invalid_limit_is_rejected(self):
        code, _, err = self._run(["thread", "items", "thr-child", "--limit", "0"])
        self.assertEqual(code, 1)
        self.assertIn("--limit", err)

    def test_resolve_thread_id_errors(self):
        store = mock.Mock()
        store.get.return_value = SimpleNamespace(backend="zcode", backend_session_id="ses_1")
        with mock.patch("agent_call.cli.SessionStore", return_value=store):
            with self.assertRaisesRegex(ValueError, "不是 codex"):
                _resolve_thread_id(None, "ac_1")
        store.get.return_value = SimpleNamespace(backend="codex", backend_session_id=None)
        with mock.patch("agent_call.cli.SessionStore", return_value=store):
            with self.assertRaisesRegex(ValueError, "还没有 Codex 线程 ID"):
                _resolve_thread_id(None, "ac_1")
        with self.assertRaisesRegex(ValueError, "只能指定一个"):
            _resolve_thread_id("thr-1", "ac_1")
        with mock.patch.dict(os.environ, {"AC_SESSION_ID": "env_sess"}, clear=False):
            with mock.patch("agent_call.cli.SessionStore", return_value=store):
                self.assertEqual(_resolve_thread_id("thr-1", None), "thr-1")


class ThreadFormattingTests(unittest.TestCase):
    def test_thread_summary(self):
        line = format_thread_summary(
            {
                "id": "thr-child",
                "parentThreadId": "thr-parent",
                "agentNickname": "Kuhn",
                "cwd": "/root/work",
                "preview": "do something",
            }
        )
        self.assertIn("thr-child", line)
        self.assertIn("nickname=Kuhn", line)
        self.assertIn("parent=thr-parent", line)
        self.assertIn("do something", line)

    def test_format_common_items(self):
        self.assertEqual(
            format_thread_item({"item": {"type": "agentMessage", "text": "hi"}}),
            "[assistant] hi",
        )
        self.assertIn(
            "[collabAgentToolCall] tool=spawnAgent status=completed receivers=thr-child",
            format_thread_item(
                {
                    "item": {
                        "type": "collabAgentToolCall",
                        "tool": "spawnAgent",
                        "status": "completed",
                        "receiverThreadIds": ["thr-child"],
                    }
                }
            ),
        )
        self.assertIn(
            "[command] echo hi status=completed exit=0",
            format_thread_item(
                {
                    "item": {
                        "type": "commandExecution",
                        "command": ["echo", "hi"],
                        "status": "completed",
                        "exitCode": 0,
                    }
                }
            ),
        )


if __name__ == "__main__":
    unittest.main()
