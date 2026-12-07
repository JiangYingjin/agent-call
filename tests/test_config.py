import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from agent_call import cli, runtime
from agent_call.backends import KiloBackend
from agent_call.config import Config, load_config


def _write_config(directory: str, payload: dict) -> Path:
    path = Path(directory) / "config.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


class LoadConfigTests(unittest.TestCase):
    def test_reads_model_and_per_backend_servers(self):
        with TemporaryDirectory() as tmp:
            path = _write_config(
                tmp,
                {
                    "backend": "zcode",
                    "model": "main",
                    "servers": {"kilo": "http://127.0.0.1:9001 ", "zcode": "ws://"},
                },
            )
            config = load_config(path)
        self.assertEqual(config.backend, "zcode")
        self.assertEqual(config.model, "main")
        self.assertEqual(config.servers, {"kilo": "http://127.0.0.1:9001", "zcode": "ws://"})

    def test_ignores_unknown_backend_and_bad_values(self):
        with TemporaryDirectory() as tmp:
            path = _write_config(
                tmp,
                {"servers": {"nope": "http://x", "kilo": "", "opencode": 42}},
            )
            config = load_config(path)
        self.assertEqual(config.servers, {})

    def test_missing_file_returns_defaults(self):
        with TemporaryDirectory() as tmp:
            config = load_config(Path(tmp) / "absent.json")
        self.assertEqual(config, Config())


class ServerAndModelPriorityTests(unittest.TestCase):
    def test_cli_server_wins(self):
        config = Config(servers={"opencode": "http://config:1"})
        self.assertEqual(
            cli._pick_server("http://cli:2", "opencode", config), "http://cli:2"
        )

    def test_env_server_beats_config(self):
        config = Config(servers={"opencode": "http://config:1"})
        with mock.patch.dict(os.environ, {"AC_OPENCODE_SERVER": "http://env:3"}):
            self.assertIsNone(cli._pick_server(None, "opencode", config))

    def test_config_server_used_without_env(self):
        config = Config(servers={"opencode": "http://config:1"})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AC_OPENCODE_SERVER", None)
            self.assertEqual(
                cli._pick_server(None, "opencode", config), "http://config:1"
            )

    def test_backend_specific_model_env_beats_config(self):
        config = Config(model="gateway/kilo")
        with mock.patch.dict(os.environ, {"AC_ZCODE_MODEL": "main"}):
            self.assertIsNone(cli._pick_model(None, "zcode", config))

    def test_config_model_used_without_env(self):
        config = Config(model="gateway/kilo")
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in ("AC_MODEL", "AC_ZCODE_MODEL", "AC_CODEX_MODEL"):
                os.environ.pop(name, None)
            self.assertEqual(
                cli._pick_model(None, "opencode", config), "gateway/kilo"
            )


class BackendEntryPointTests(unittest.TestCase):
    def test_zcode_default_cwd_is_configurable(self):
        with mock.patch.dict(os.environ, {"AC_ZCODE_DEFAULT_CWD": "/srv/project"}):
            resolved = runtime._resolve_cwd(None, None, "zcode")
        self.assertEqual(resolved, "/srv/project")

    def test_kilo_binary_is_configurable(self):
        with mock.patch.dict(os.environ, {"AC_KILO_BIN": "/opt/kilo/bin/kilo"}):
            backend = KiloBackend("http://127.0.0.1:8038")
        self.assertEqual(backend.binary, "/opt/kilo/bin/kilo")


if __name__ == "__main__":
    unittest.main()
