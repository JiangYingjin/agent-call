import unittest
from tempfile import TemporaryDirectory
from pathlib import Path

from agent_call.store import SessionStore


class StoreTests(unittest.TestCase):
    def test_session_mapping_round_trip(self):
        with TemporaryDirectory() as directory:
            tmp_path = Path(directory)
            store = SessionStore(tmp_path / "state.db")
            record = store.create(
                "task1",
                backend="kilo",
                cwd=str(tmp_path),
                model="gateway/luna-fast",
                server_url="http://127.0.0.1:8038",
            )
            self.assertIsNone(record.backend_session_id)
            updated = store.update("task1", backend_session_id="ses_backend", status="ready")
            self.assertEqual(updated.backend_session_id, "ses_backend")
            self.assertEqual(store.get("task1").status, "ready")


    def test_same_session_lock_can_be_reacquired_after_release(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "state.db"
            first = SessionStore(db_path)
            second = SessionStore(db_path)
            with first.lock("task1"):
                pass
            with second.lock("task1"):
                pass
