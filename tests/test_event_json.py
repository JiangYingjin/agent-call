import json

from agent_call.cli import _print_event_json


def test_print_event_json_writes_one_json_line(capsys):
    _print_event_json({"type": "step_finish", "part": {"tokens": {"total": 3}}})
    err = capsys.readouterr().err
    assert err.startswith("AC_EVENT ")
    payload = json.loads(err[len("AC_EVENT ") :])
    assert payload["type"] == "step_finish"
    assert payload["part"]["tokens"]["total"] == 3
