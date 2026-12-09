import unittest
from unittest import mock

from agent_call.cli import build_parser


class CliTests(unittest.TestCase):
    def test_backend_short_option(self):
        args = build_parser().parse_args(["-b", "codex", "你好"])
        self.assertEqual(args.backend, "codex")
        self.assertEqual(args.prompt, "你好")

    def test_backend_long_option_remains_supported(self):
        args = build_parser().parse_args(["--backend", "opencode", "检查"])
        self.assertEqual(args.backend, "opencode")


class InterruptCliTests(unittest.TestCase):
    def test_interrupt_parser(self):
        from agent_call.cli import _control_parser

        args = _control_parser("interrupt").parse_args(["-s", "task1", "--wait"])
        self.assertEqual(args.session_id, "task1")
        self.assertTrue(args.wait)

    def test_steer_parser(self):
        from agent_call.cli import _control_parser

        args = _control_parser("steer").parse_args(["-s", "task1", "改做 B", "--no-start"])
        self.assertEqual(args.session_id, "task1")
        self.assertEqual(args.text, "改做 B")
        self.assertTrue(args.no_start)

    def test_stop_session_parser(self):
        from agent_call.cli import _job_parser

        args = _job_parser("stop").parse_args(
            ["-s", "task1", "--discard-pending", "--timeout", "5"]
        )
        self.assertIsNone(args.job)
        self.assertEqual(args.session_id, "task1")
        self.assertTrue(args.discard_pending)
        self.assertEqual(args.timeout, 5)


class DetachTests(unittest.TestCase):
    def test_detach_flags(self):
        args = build_parser().parse_args(["--detach", "任务"])
        self.assertTrue(args.detach)
        args = build_parser().parse_args(["--no-detach", "任务"])
        self.assertFalse(args.detach)
        args = build_parser().parse_args(["任务"])
        self.assertIsNone(args.detach)

    def test_pick_prefers_cli_then_env_then_config(self):
        from agent_call.cli import _pick

        with mock.patch.dict("os.environ", {"AC_CWD": "/env"}, clear=False):
            self.assertEqual(_pick("/cli", "AC_CWD", "/config"), "/cli")
            self.assertEqual(_pick(None, "AC_CWD", "/config"), "/env")
            with mock.patch.dict("os.environ", {"AC_CWD": ""}, clear=False):
                self.assertEqual(_pick(None, "AC_CWD", "/config"), "/config")
                self.assertIsNone(_pick(None, "AC_CWD", None))

    def test_bg_alias_creates_job(self):
        from agent_call import cli

        fake_job = mock.Mock(job_id="20260101-000000-aaaaaa")
        import contextlib
        import io

        with mock.patch.object(cli, "create_job", return_value=fake_job) as creator:
            with contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["bg", "-b", "zcode", "任务"])
        self.assertEqual(code, 0)
        spec = creator.call_args.args[0]
        self.assertEqual(spec.backend, "zcode")
        self.assertEqual(creator.call_args.args[1], "任务")

    def test_config_detach_default(self):
        from agent_call import cli
        from agent_call.config import Config

        fake_job = mock.Mock(job_id="20260101-000000-bbbbbb")
        import contextlib
        import io

        with mock.patch.object(cli, "load_config", return_value=Config(detach_default=True)):
            with mock.patch.object(cli, "create_job", return_value=fake_job):
                with contextlib.redirect_stdout(io.StringIO()):
                    code = cli.main(["任务"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()


class UnknownSubcommandGuardTests(unittest.TestCase):
    def test_bare_word_is_rejected(self):
        from agent_call.cli import _is_unknown_subcommand

        self.assertTrue(_is_unknown_subcommand(["list"]))
        self.assertTrue(_is_unknown_subcommand(["ls", "--json"]))
        self.assertTrue(_is_unknown_subcommand(["ps"]))

    def test_real_prompt_is_not_blocked(self):
        from agent_call.cli import _is_unknown_subcommand

        # 多词 prompt、中文、带引号内容都放行
        self.assertFalse(_is_unknown_subcommand(["check", "this", "repo"]))
        self.assertFalse(_is_unknown_subcommand(["继续"]))
        # 单词类 prompt 会被拦（这是有意的：用 `ac -- fix` 显式转义）
        self.assertTrue(_is_unknown_subcommand(["fix"]))
        self.assertFalse(_is_unknown_subcommand(["-b", "zcode", "hello"]))

    def test_known_commands_not_flagged(self):
        from agent_call.cli import _is_unknown_subcommand

        for cmd in ("jobs", "status", "log", "wait", "stop", "serve", "continue"):
            self.assertFalse(_is_unknown_subcommand([cmd]), cmd)

    def test_main_returns_2_for_bare_word(self):
        from agent_call.cli import main

        self.assertEqual(main(["list"]), 2)
        self.assertEqual(main(["ls", "--json"]), 2)
