"""Check audit and scheduling calls against their published interfaces."""

import inspect
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.audit import log_operation, read_audit
from ascend.scheduler import parse_cron, schedule_to_cron


@pytest.mark.parametrize(
    "component, function",
    [
        ("src_ascend_audit", log_operation),
        ("src_ascend_scheduler", schedule_to_cron),
    ],
)
def test_contract_signature(component, function):
    path = Path(__file__).resolve().parents[1] / "contracts" / component / "interface.json"
    contract = json.loads(path.read_text())
    spec = next(f for f in contract["functions"] if f["name"] == function.__name__)
    parameters = inspect.signature(function).parameters

    assert list(parameters) == [item["name"] for item in spec["inputs"]]
    for item in spec["inputs"]:
        parameter = parameters[item["name"]]
        assert parameter.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
        # The scheduler supplies explicit defaults even on inputs marked required.
        if item["default"] == "":
            assert parameter.default is inspect.Parameter.empty
        else:
            assert repr(parameter.default) == item["default"]


@pytest.fixture
def audit_history(tmp_path, monkeypatch):
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path)


class TestLogOperation:
    def test_positional_and_keyword_entries(self, audit_history):
        args = {"a": 1}
        positional = log_operation("sync", args, "partial", "timeout")
        keyword = log_operation(command="sync", args=args, result="partial", error="timeout")

        assert positional is keyword is None
        first, second = read_audit()
        for entry in (first, second):
            assert entry.pop("timestamp")
            assert entry == {
                "command": "sync",
                "args": args,
                "result": "partial",
                "error": "timeout",
            }

    def test_args_with_default_result_and_error(self, audit_history):
        log_operation("sync", {"a": 1})
        log_operation("sync", args={"a": 1})
        first, second = read_audit()
        for entry in (first, second):
            assert entry.pop("timestamp")
            assert entry == {"command": "sync", "args": {"a": 1}}

    def test_permission_error(self, audit_history):
        with patch.object(Path, "mkdir", side_effect=PermissionError):
            with pytest.raises(PermissionError):
                log_operation("sync", {"a": 1})

    def test_write_error(self, audit_history):
        with patch("builtins.open", side_effect=OSError("disk full")):
            with pytest.raises(OSError, match="disk full"):
                log_operation("sync", {"a": 1})

    def test_invalid_json_key(self, audit_history):
        with pytest.raises(TypeError, match="keys must be"):
            log_operation("sync", {("a", "b"): 1})


class TestScheduleToCron:
    def test_positional_and_keyword_schedule(self):
        positional = schedule_to_cron(False, False, "fri", None, None, False, 17, 45)
        keyword = schedule_to_cron(
            daily=False,
            weekdays=False,
            weekly="fri",
            biweekly=None,
            monthly=None,
            quarterly=False,
            hour=17,
            minute=45,
        )
        assert positional == keyword == "45 17 * * 5"

    def test_default_time(self):
        assert schedule_to_cron(True) == schedule_to_cron(daily=True) == "0 9 * * *"

    def test_unknown_weekly_day(self):
        with pytest.raises(ValueError, match="Unknown day: invalid"):
            schedule_to_cron(False, False, "invalid")

    def test_unknown_biweekly_day(self):
        with pytest.raises(ValueError, match="Unknown day: invalid"):
            schedule_to_cron(False, False, None, "invalid")

    def test_no_frequency(self):
        with pytest.raises(ValueError, match="No schedule frequency specified"):
            schedule_to_cron(False, False, None, None, None, False, 9, 0)


def test_cron_fields_export():
    from ascend.scheduler import CronFields

    fields = CronFields(minute="15", hour="8", dom="2", month="4", dow="5")
    assert fields == parse_cron("15 8 2 4 5")
