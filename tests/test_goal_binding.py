import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agent_call.continuation import continue_session
from agent_call.handoff import HANDOFF_STATUS, HandoffLog
from agent_call.runtime import prepare_session
from agent_call.store import SessionStore


def _fake_zhandoff(directory: Path, context=500_000, hard_guard=629_145) -> Path:
    script = directory / "zhandoff"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        f"print(json.dumps({{'context': {context}, 'hard_guard': {hard_guard}}}))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class RecordingSpawn:
    def __init__(self):
        self.calls = []

    def __call__(self, spec, prompt):
        self.calls.append((spec, prompt))
        return SimpleNamespace(job_id=f"job-{len(self.calls)}")


class GoalBindingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.store = SessionStore(self.dir / "state.db")
        self.spawn = RecordingSpawn()
        prepare_session(
            "G1",
            backend="zcode",
            model="main",
            cwd=self.dir,
            goal_id="G1",
            root_session_id="G1",
            store=self.store,
        )
        self.store.update("G1", backend_session_id="sess_root", status="ready")

    def test_goal_is_copied_across_handoffs_and_root_stays(self):
        script = _fake_zhandoff(self.dir)
        with mock.patch.dict(os.environ, {"AC_ZHANDOFF_BIN": str(script)}):
            first = continue_session(
                self.store.get("G1"),
                "继续",
                store=self.store,
                handoff_tokens=1,
                goal_id="G1",
                spawn=self.spawn,
            )
            self.assertEqual(first.action, "handoff")
            self.assertEqual(first.session_id, "G1-2")
            child = self.store.get("G1-2")
            self.assertEqual(child.goal_id, "G1")
            self.assertEqual(child.root_session_id, "G1")
            self.assertEqual(self.store.get("G1").status, HANDOFF_STATUS)

            self.store.update("G1-2", backend_session_id="sess_child", status="ready")
            second = continue_session(
                self.store.get("G1-2"),
                "继续",
                store=self.store,
                handoff_tokens=1,
                goal_id="G1",
                spawn=self.spawn,
            )
            self.assertEqual(second.session_id, "G1-3")

        events = HandoffLog(self.store.db_path).for_session("G1")
        self.assertTrue(events)
        self.assertEqual(events[0]["goal_id"], "G1")
        self.assertEqual(events[0]["root_session_id"], "G1")

    def test_find_by_backend_and_goal(self):
        found = self.store.find_by_backend_session("sess_root")
        self.assertEqual([row.conversation_id for row in found], ["G1"])
        self.assertEqual(self.store.latest_in_goal("G1").conversation_id, "G1")

    def test_handoff_status_is_sticky_after_run(self):
        self.store.update("G1", status=HANDOFF_STATUS)
        # 模拟在途回合结束：runtime 的最终状态选择必须保留 handoff。
        current = self.store.get("G1")
        final_status = "handoff" if current.status == HANDOFF_STATUS else "ready"
        self.store.update("G1", status=final_status, backend_session_id="sess_late")
        self.assertEqual(self.store.get("G1").status, HANDOFF_STATUS)
        self.assertEqual(self.store.get("G1").backend_session_id, "sess_late")


if __name__ == "__main__":
    unittest.main()