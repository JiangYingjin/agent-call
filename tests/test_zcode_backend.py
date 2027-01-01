"""ZCode core channel 协议与后端流程测试（不连接真实 core）。"""

import json
import unittest
from pathlib import Path
from unittest import mock

from agent_call.zcode_backend import (
    ZCodeBackend,
    _message_events,
    _message_role,
    _message_text,
    _model_selection,
    _Reader,
    _serialize,
    _session_id,
)


def _frame(body: bytes) -> bytes:
    head = bytearray(13)
    head[0] = 1
    head[9:13] = len(body).to_bytes(4, "big")
    return bytes(head) + body


def _response(request_id: int, result) -> bytes:
    return _frame(_serialize([201, request_id]) + _serialize(result))


def _parse_request(body: bytes):
    reader = _Reader(body)
    header = reader.read()
    args = reader.read() if reader.remaining else None
    return header, args


class FakeCoreSocket:
    """按方法名回答请求的最小 core 模拟。"""

    def __init__(self, responder):
        self.responder = responder
        self.chunks: list[bytes] = []
        self.requests: list[tuple[str, object]] = []

    def send_binary(self, data: bytes):
        header, args = _parse_request(data[13:])
        method = header[3]
        self.requests.append((method, args))
        result = self.responder(method, args)
        if isinstance(result, Exception):
            payload = _frame(_serialize([202, header[1]]) + _serialize({"message": str(result)}))
        else:
            payload = _response(header[1], result)
        self.chunks.append(payload)

    def recv(self) -> bytes:
        if not self.chunks:
            raise TimeoutError("no frames")
        return self.chunks.pop(0)

    def settimeout(self, _value):
        return None

    def close(self):
        return None


class SerializationTests(unittest.TestCase):
    def test_round_trip_values(self):
        value = {
            "workspacePath": "/srv/project",
            "workspaceIdentity": "remote:server:x:/srv/project",
            "counting": 7,
            "flags": [True, False, None],
        }
        reader = _Reader(_serialize(value))
        self.assertEqual(reader.read(), value)

    def test_header_and_args_are_separate_values(self):
        body = _serialize([100, 3, "zcode-agent", "sendPrompt"]) + _serialize(
            [{"sessionId": "sess_x", "content": "你好"}]
        )
        header, args = _parse_request(body)
        self.assertEqual(header, [100, 3, "zcode-agent", "sendPrompt"])
        self.assertEqual(args, [{"sessionId": "sess_x", "content": "你好"}])

    def test_frame_parser_handles_partial_frames(self):
        backend = ZCodeBackend("ws://")
        payload = _response(1, {"ok": True})
        backend._pending = payload[:5]
        self.assertEqual(backend._drain_frames(), [])
        backend._pending += payload[5:]
        frames = backend._drain_frames()
        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0][:2], [201, 1])
        self.assertEqual(frames[0][1], {"ok": True})


class HelperTests(unittest.TestCase):
    def test_model_selection(self):
        with mock.patch.dict(
            "os.environ",
            {
                "AC_ZCODE_PROVIDER": "",
                "AC_ZCODE_PROVIDER_CONFIG": "/nonexistent/provider_config.json",
            },
            clear=False,
        ):
            self.assertEqual(
                _model_selection("ed15aec2/dsf"),
                {"providerId": "ed15aec2", "modelId": "dsf"},
            )
            self.assertIsNone(_model_selection("dsf"))
        with mock.patch.dict("os.environ", {"AC_ZCODE_PROVIDER": "prov"}, clear=False):
            self.assertEqual(_model_selection("dsf"), {"providerId": "prov", "modelId": "dsf"})

    def test_reasoning_level_prefers_max(self):
        catalog = [
            {
                "ref": {"providerId": "prov", "modelId": "main"},
                "reasoning": {
                    "levels": [{"value": "disabled"}, {"value": "enabled"}, {"value": "max"}],
                    "defaultLevel": "enabled",
                },
            }
        ]
        with mock.patch.dict("os.environ", {"AC_ZCODE_PROVIDER": "prov"}, clear=False):
            self.assertEqual(
                _model_selection("main", catalog),
                {
                    "providerId": "prov",
                    "modelId": "main",
                    "options": {"reasoningLevel": "max"},
                },
            )
            self.assertEqual(
                _model_selection("main$high", catalog)["options"],
                {"reasoningLevel": "high"},
            )

    def test_model_provider_resolved_from_config(self):
        import tempfile

        payload = {
            "config": {
                "providerOrder": ["prov_b", "prov_a"],
                "providerConfigRules": {
                    "providerRules": [
                        {"providerId": "prov_a", "config": {"modelOrder": ["dsf"]}},
                        {"providerId": "prov_b", "config": {"personalModelIds": ["main"]}},
                    ]
                },
            }
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump(payload, handle)
            path = handle.name
        try:
            with mock.patch.dict(
                "os.environ",
                {"AC_ZCODE_PROVIDER": "", "AC_ZCODE_PROVIDER_CONFIG": path},
                clear=False,
            ):
                self.assertEqual(
                    _model_selection("main"),
                    {"providerId": "prov_b", "modelId": "main"},
                )
                self.assertEqual(
                    _model_selection("dsf"),
                    {"providerId": "prov_a", "modelId": "dsf"},
                )
        finally:
            Path(path).unlink(missing_ok=True)

    def test_message_role_and_text(self):
        message = {
            "info": {"role": "assistant"},
            "parts": [{"type": "text", "text": "收到"}, {"type": "reasoning", "text": "想"}],
        }
        self.assertEqual(_message_role(message), "assistant")
        self.assertEqual(_message_text(message), "收到")
        self.assertEqual(_message_role({"role": "user"}), "user")

    def test_session_id_from_snapshot(self):
        self.assertEqual(_session_id({"session": {"sessionId": "sess_a"}}), "sess_a")
        self.assertEqual(_session_id({"sessionId": "sess_b"}), "sess_b")
        self.assertEqual(_session_id({}), "")


class BackendFlowTests(unittest.TestCase):
    def _backend(self, responder, *, workspace_identity="remote:server:t:/srv/project"):
        env = {
            "AC_ZCODE_WORKSPACE_IDENTITY": workspace_identity,
            "AC_ZCODE_PROJECT_ID": "proj_1",
        }
        patcher = mock.patch.dict("os.environ", env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        backend = ZCodeBackend("ws://", timeout=30)
        socket = FakeCoreSocket(responder)
        backend._ws = socket
        backend._connect = lambda: None  # type: ignore[method-assign]
        backend._close = lambda: None  # type: ignore[method-assign]
        return backend, socket

    def test_new_session_creates_sends_and_returns_text(self):
        snapshots = [
            {"projection": {"status": "running"}, "messages": []},
            {
                "projection": {"status": "idle"},
                "messages": [
                    {"info": {"role": "user"}, "parts": [{"type": "text", "text": "hi"}]},
                    {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "收到"}]},
                ],
            },
        ]

        def responder(method, args):
            if method == "createSession":
                return {"session": {"sessionId": "sess_new"}}
            if method == "sendPrompt":
                return {"accepted": True, "sessionId": "sess_new"}
            if method == "readSession":
                return snapshots.pop(0) if len(snapshots) > 1 else snapshots[0]
            raise AssertionError(method)

        backend, socket = self._backend(responder)
        with mock.patch("agent_call.zcode_backend.time.sleep", return_value=None):
            result = backend.run("hi", backend_session_id=None, cwd="/srv/project", model="")
        self.assertEqual(result.backend_session_id, "sess_new")
        self.assertEqual(result.text, "收到")
        methods = [method for method, _ in socket.requests]
        self.assertEqual(methods[:3], ["createSession", "sendPrompt", "readSession"])
        create_args = socket.requests[0][1][0]
        self.assertEqual(create_args["projectId"], "proj_1")
        self.assertEqual(create_args["mode"], "yolo")
        self.assertEqual(create_args["workspacePath"], "/srv/project")
        send_args = socket.requests[1][1][0]
        self.assertEqual(send_args["mode"], "yolo")
        self.assertEqual(
            create_args["workspaceIdentity"], "remote:server:t:/srv/project"
        )

    def test_existing_session_resumes_without_create(self):
        old_messages = [
            {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "旧"}]},
        ]
        new_messages = old_messages + [
            {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "新"}]},
        ]
        sends = [0]

        def responder(method, args):
            if method == "readSession":
                return {
                    "projection": {"status": "idle"},
                    "messages": new_messages if sends[0] else old_messages,
                }
            if method == "sendPrompt":
                sends[0] += 1
                return {"accepted": True}
            raise AssertionError(method)

        backend, socket = self._backend(responder)
        with mock.patch("agent_call.zcode_backend.time.sleep", return_value=None):
            result = backend.run(
                "继续", backend_session_id="sess_old", cwd="/srv/project", model=""
            )
        self.assertEqual(result.backend_session_id, "sess_old")
        self.assertEqual(result.text, "新")
        methods = [method for method, _ in socket.requests]
        self.assertNotIn("createSession", methods)
        self.assertEqual(methods[0], "readSession")

    def test_unloaded_session_is_resumed_before_sending(self):
        old_messages = [
            {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "旧"}]},
        ]
        new_messages = old_messages + [
            {"info": {"role": "assistant"}, "parts": [{"type": "text", "text": "续"}]},
        ]
        state = {"reads": 0, "sends": 0}

        def responder(method, args):
            if method == "readSession":
                state["reads"] += 1
                if state["reads"] == 1:
                    return RuntimeError("Session runtime is not ready")
                return {
                    "projection": {"status": "idle"},
                    "messages": new_messages if state["sends"] else old_messages,
                }
            if method == "resumeSession":
                return {"session": {"sessionId": "sess_old"}, "messages": old_messages}
            if method == "sendPrompt":
                state["sends"] += 1
                return {"accepted": True}
            raise AssertionError(method)

        backend, socket = self._backend(responder)
        with mock.patch("agent_call.zcode_backend.time.sleep", return_value=None):
            result = backend.run(
                "继续", backend_session_id="sess_old", cwd="/srv/project", model=""
            )
        self.assertEqual(result.backend_session_id, "sess_old")
        self.assertEqual(result.text, "续")
        methods = [method for method, _ in socket.requests]
        self.assertIn("resumeSession", methods)
        self.assertNotIn("createSession", methods)
        resume_args = next(args for method, args in socket.requests if method == "resumeSession")[0]
        self.assertEqual(resume_args["sessionId"], "sess_old")
        self.assertEqual(resume_args["workspacePath"], "/srv/project")

    def test_resume_failure_falls_back_to_new_session(self):
        def responder(method, args):
            if method == "readSession":
                return RuntimeError("Session runtime is not ready")
            if method == "resumeSession":
                return RuntimeError("resume not supported")
            if method == "createSession":
                return {"session": {"sessionId": "sess_new"}}
            if method == "sendPrompt":
                return {"accepted": True}
            raise AssertionError(method)

        backend, socket = self._backend(responder)
        backend._wait_for_turn = lambda *a, **k: ("好", [])  # type: ignore[method-assign]
        with mock.patch("agent_call.zcode_backend.time.sleep", return_value=None):
            result = backend.run(
                "继续", backend_session_id="sess_old", cwd="/srv/project", model=""
            )
        self.assertEqual(result.backend_session_id, "sess_new")
        sent = next(args for method, args in socket.requests if method == "sendPrompt")[0]
        self.assertTrue(sent["content"].startswith("[ac-resume]"))

    def test_remote_workspace_without_project_registers_and_retries(self):
        calls = {"create": 0}

        def responder(method, args):
            if method == "createSession":
                calls["create"] += 1
                if calls["create"] == 1:
                    return RuntimeError("project.remote-project-required")
                return {"session": {"sessionId": "sess_new"}}
            if method == "readProjects":
                return []
            if method == "saveProject":
                return {"id": "proj_new"}
            raise AssertionError(method)

        backend = ZCodeBackend("ws://", timeout=5)
        backend._project_id = lambda workspace: ""  # type: ignore[method-assign]
        socket = FakeCoreSocket(responder)
        backend._ws = socket
        workspace = {"workspacePath": "/srv/project", "workspaceIdentity": "remote:server:t:/srv/project"}
        with mock.patch.dict("os.environ", {"AC_ZCODE_AUTO_PROJECT": "1"}, clear=False):
            self.assertEqual(backend._create_session(workspace), "sess_new")
        methods = [method for method, _ in socket.requests]
        self.assertIn("saveProject", methods)
        self.assertEqual(methods.count("createSession"), 2)
        retried = socket.requests[-1][1][0]
        self.assertEqual(retried["projectId"], "proj_new")
        save_args = next(args for method, args in socket.requests if method == "saveProject")[0]
        self.assertEqual(save_args["roots"], ["/srv/project"])

    def test_auto_project_disabled_reports_actionable_error(self):
        backend = ZCodeBackend("ws://", timeout=5)
        backend._project_id = lambda workspace: ""  # type: ignore[method-assign]
        backend._ws = FakeCoreSocket(
            lambda method, args: RuntimeError("project.remote-project-required")
        )
        workspace = {"workspacePath": "/srv/project", "workspaceIdentity": "remote:server:t:/srv/project"}
        with mock.patch.dict("os.environ", {"AC_ZCODE_AUTO_PROJECT": "0"}, clear=False):
            with self.assertRaisesRegex(Exception, "AC_ZCODE_PROJECT_ID"):
                backend._create_session(workspace)


class MessageEventsTests(unittest.TestCase):
    def test_step_finish_deduplicated_across_polls(self):
        messages = [
            {
                "info": {"role": "assistant"},
                "parts": [
                    {
                        "type": "step-finish",
                        "partId": "step-1",
                        "tokens": {"input": 10, "output": 2},
                    }
                ],
            }
        ]
        emitted: dict[str, str] = {}
        seen_tools: set[str] = set()
        seen_steps: set[str] = set()
        first = _message_events(messages, emitted, seen_tools, seen_steps)
        second = _message_events(messages, emitted, seen_tools, seen_steps)
        self.assertEqual([event["type"] for event in first], ["step_finish"])
        self.assertEqual(second, [])


if __name__ == "__main__":
    unittest.main()
