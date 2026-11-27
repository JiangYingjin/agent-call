import unittest

from agent_call.backends import _normalize_opencode_v2_event, _opencode_v2_model_ref
from agent_call.events import format_event


def _event(event_type, **data):
    return {"id": "evt_test", "type": event_type, "data": {"sessionID": "ses_test", **data}}


class OpenCodeV2ModelRefTest(unittest.TestCase):
    def test_provider_and_model(self):
        self.assertEqual(
            _opencode_v2_model_ref("gateway/main"),
            {"providerID": "gateway", "id": "main"},
        )

    def test_model_without_provider_is_ignored(self):
        self.assertIsNone(_opencode_v2_model_ref("main"))

    def test_empty_parts_are_ignored(self):
        self.assertIsNone(_opencode_v2_model_ref("/main"))
        self.assertIsNone(_opencode_v2_model_ref("gateway/"))


class OpenCodeV2EventTest(unittest.TestCase):
    def test_reasoning_delta(self):
        event = _normalize_opencode_v2_event(
            _event(
                "session.reasoning.delta",
                assistantMessageID="msg_1",
                ordinal=2,
                delta="think",
            )
        )
        self.assertEqual(event["type"], "reasoning_delta")
        self.assertEqual(event["partID"], "msg_1:2")
        self.assertEqual(event["text"], "think")

    def test_tool_lifecycle(self):
        names = {}
        started = _normalize_opencode_v2_event(
            _event("session.tool.input.started", id="call_1", name="bash"),
            names,
        )
        self.assertEqual(started["type"], "tool_use")
        self.assertEqual(started["part"]["tool"], "bash")
        self.assertEqual(started["part"]["state"]["status"], "preparing")

        called = _normalize_opencode_v2_event(
            _event("session.tool.called", id="call_1", input={"command": "ls"}),
            names,
        )
        self.assertEqual(called["part"]["tool"], "bash")
        self.assertEqual(called["part"]["state"]["status"], "running")
        self.assertEqual(called["part"]["state"]["input"], {"command": "ls"})

        success = _normalize_opencode_v2_event(
            _event("session.tool.success", id="call_1", content=[{"type": "text", "text": "ok"}]),
            names,
        )
        self.assertEqual(success["part"]["state"]["status"], "completed")

        failed = _normalize_opencode_v2_event(
            _event("session.tool.failed", id="call_1", error={"message": "boom"}),
            names,
        )
        self.assertEqual(failed["part"]["state"]["status"], "error")
        self.assertEqual(failed["part"]["state"]["output"], "boom")

    def test_execution_events(self):
        started = _normalize_opencode_v2_event(_event("session.execution.started"))
        self.assertEqual(started["type"], "session_status")
        self.assertEqual(started["status"], "running")

        succeeded = _normalize_opencode_v2_event(_event("session.execution.succeeded"))
        self.assertEqual(succeeded["type"], "session_idle")

        failed = _normalize_opencode_v2_event(
            _event("session.execution.failed", error={"message": "provider down"})
        )
        self.assertEqual(failed["type"], "error")
        self.assertEqual(failed["message"], "provider down")

        idle = _normalize_opencode_v2_event(_event("session.idle"))
        self.assertEqual(idle["type"], "session_idle")

    def test_step_ended_tokens_and_cost(self):
        event = _normalize_opencode_v2_event(
            _event(
                "session.step.ended",
                finish="stop",
                tokens={"input": 3, "output": 4, "reasoning": 5},
                cost=0.5,
            )
        )
        self.assertEqual(event["type"], "step_finish")
        self.assertEqual(event["part"]["reason"], "stop")
        self.assertEqual(event["part"]["tokens"]["total"], 12)

    def test_unknown_event_is_ignored(self):
        self.assertIsNone(_normalize_opencode_v2_event(_event("session.unknown")))


class OpenCodeV2EventFormatTest(unittest.TestCase):
    def test_error_event_is_human_readable(self):
        self.assertEqual(
            format_event({"type": "error", "message": "provider down"}),
            ["[agent] error=provider down"],
        )


if __name__ == "__main__":
    unittest.main()