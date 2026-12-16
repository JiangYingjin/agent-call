import unittest
from unittest.mock import patch

from agent_call.backends import _normalize_opencode_event, _opencode_response_error
from agent_call.credentials import read_credential
from agent_call.events import format_event


class EventTests(unittest.TestCase):
    def test_opencode_reasoning_delta_is_normalized(self):
        event = _normalize_opencode_event(
            {
                "type": "message.part.delta",
                "properties": {
                    "sessionID": "ses_test",
                    "partID": "part_test",
                    "field": "reasoning",
                    "delta": "先检查目录",
                },
            }
        )
        self.assertEqual(event["type"], "reasoning_delta")
        self.assertEqual(format_event(event), ["[reasoning] 先检查目录"])

    def test_opencode_tool_part_is_human_readable(self):
        event = _normalize_opencode_event(
            {
                "type": "message.part.updated",
                "properties": {
                    "sessionID": "ses_test",
                    "part": {
                        "type": "tool",
                        "tool": "glob",
                        "state": {"status": "completed", "input": {"pattern": "*.py"}},
                    },
                },
            }
        )
        self.assertEqual(event["type"], "tool_use")
        self.assertIn("[tool] glob status=completed", format_event(event)[0])

    def test_text_events_do_not_pollute_verbose_stderr(self):
        self.assertEqual(format_event({"type": "text", "text": "final"}), [])

    def test_subagent_events_are_labelled(self):
        self.assertEqual(
            format_event(
                {
                    "type": "subagent_thread",
                    "threadId": "thr-child",
                    "agentPath": "/root/probe",
                }
            ),
            ["[subagent] thread=thr-child agentPath=/root/probe"],
        )
        self.assertEqual(
            format_event(
                {
                    "type": "tool_use",
                    "tool": "commandExecution",
                    "state": {"status": "completed"},
                    "subagent": True,
                }
            ),
            ["[subagent] commandExecution status=completed"],
        )
        self.assertEqual(
            format_event(
                {
                    "type": "step_finish",
                    "reason": "completed",
                    "subagent": True,
                }
            ),
            ["[subagent] step finished reason=completed"],
        )

    @patch("agent_call.credentials.subprocess.run")
    def test_credential_prefers_environment(self, run):
        with patch.dict("os.environ", {"TEST_AGENT_PASSWORD": "from-env"}, clear=False):
            self.assertEqual(read_credential("test/entry", "TEST_AGENT_PASSWORD"), "from-env")
        run.assert_not_called()

    @patch("agent_call.credentials.subprocess.run")
    def test_credential_reads_first_pass_line(self, run):
        run.return_value.stdout = "from-pass\ncomment\n"
        self.assertEqual(read_credential("test/entry", "TEST_AGENT_PASSWORD"), "from-pass")
        run.assert_called_once()

    def test_opencode_downstream_error_is_not_success_text(self):
        error = _opencode_response_error(
            {"finish": "stop"}, "Codex WebSocket 请求失败：Codex WS 超时"
        )
        self.assertIn("下游模型错误", error)

    def test_normal_opencode_text_is_not_error(self):
        self.assertIsNone(_opencode_response_error({"finish": "stop"}, "任务已完成"))


if __name__ == "__main__":
    unittest.main()
