import unittest

from agent_call.backends import _normalize_opencode_event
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


if __name__ == "__main__":
    unittest.main()
