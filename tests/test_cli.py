import unittest

from agent_call.cli import build_parser


class CliTests(unittest.TestCase):
    def test_backend_short_option(self):
        args = build_parser().parse_args(["-b", "codex", "你好"])
        self.assertEqual(args.backend, "codex")
        self.assertEqual(args.prompt, "你好")

    def test_backend_long_option_remains_supported(self):
        args = build_parser().parse_args(["--backend", "opencode", "检查"])
        self.assertEqual(args.backend, "opencode")


if __name__ == "__main__":
    unittest.main()
