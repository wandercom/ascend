"""Check that the contract suites reach the installed package and retain coverage."""

import ast
from pathlib import Path
from pkgutil import resolve_name

import pytest

from ascend.audit import log_operation, read_audit
from ascend.scheduler import schedule_to_cron


# Counts in the original contract files, before repairing the patch targets.
ASSERT_COUNTS = {
    "audit": 55,
    "config": 114,
    "output": 84,
    "scheduler": 151,
    "summarizer": 87,
}


def _suite(part):
    path = Path(__file__).parent / f"src_ascend_{part}" / "contract_test.py"
    return ast.parse(path.read_text(), filename=str(path))


def _patch_targets(tree):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func)
        if name not in ("patch", "monkeypatch.setattr") and not name.endswith(".patch"):
            continue
        target = next((kw.value for kw in node.keywords if kw.arg == "target"), None)
        if node.args:
            target = node.args[0]
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            yield target.value


@pytest.mark.parametrize(
    "part, target",
    [
        (part, target)
        for part in ASSERT_COUNTS
        for target in sorted(set(_patch_targets(_suite(part))))
    ],
)
def test_patch_target_exists(part, target):
    owner, attribute = target.rsplit(".", 1)
    assert not owner.startswith(("src.ascend.", "src_ascend_")), (part, target)
    assert hasattr(resolve_name(owner), attribute), (part, target)


@pytest.mark.parametrize("part", ASSERT_COUNTS)
def test_single_package_import(part):
    modules = set()
    for node in ast.walk(_suite(part)):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add(node.module)
            if node.module in ("src", "ascend", "src.ascend"):
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)

    assert f"ascend.{part}" in modules
    assert not any(
        name and name.startswith(("src.ascend", "src_ascend_")) for name in modules
    )


@pytest.mark.parametrize(
    "name",
    [
        "_expand_field",
        "_cron_to_calendar_intervals",
        "_find_ascend_path",
        "_CRON_WEEKDAY_TO_PYTHON",
        "_DAY_MAP",
    ],
)
def test_scheduler_private_import(name):
    assert name in {
        alias.name
        for node in _suite("scheduler").body
        if isinstance(node, ast.ImportFrom) and node.module == "ascend.scheduler"
        for alias in node.names
    }


@pytest.mark.parametrize("part, minimum", ASSERT_COUNTS.items())
def test_assert_count(part, minimum):
    assert sum(isinstance(node, ast.Assert) for node in ast.walk(_suite(part))) >= minimum


def _case(part, test):
    return next(
        node for node in ast.walk(_suite(part))
        if isinstance(node, ast.FunctionDef) and node.name == test
    )


def test_write_plist_patches_path_lookup():
    case = _case("scheduler", "test_write_plist_creates_directory")
    targets = set(_patch_targets(case))
    assert "ascend.scheduler._find_ascend_path" in targets
    assert "ascend.scheduler.generate_plist" not in targets


def test_load_config_patched_at_owner():
    case = _case("summarizer", "test_generate_prep_no_config")
    assert "ascend.config.load_config" in set(_patch_targets(case))


@pytest.mark.parametrize(
    "case",
    [
        "test_get_config_value_malformed_yaml",
        "test_load_config_malformed_yaml",
        "test_set_config_value_malformed_existing_yaml",
    ],
)
def test_contract_accepts_yaml_scanner_error(case, tmp_path):
    from tests.src_ascend_config import contract_test

    malformed = "\nrepos_dir: /test\n  bad_indent: value\nmodel: [unclosed bracket\n"
    getattr(contract_test, case)(tmp_path, malformed)


def test_audit_serialization_error_uses_real_object():
    case = _case("audit", "test_log_operation_json_serialization_error")
    assert any(
        isinstance(node, ast.Call) and ast.unparse(node.func) == "NonSerializable"
        for call in _calls(case, "log_operation")
        for node in ast.walk(call)
    )
    assert not {"json.dump", "ascend.audit.json.dump"} & set(_patch_targets(case))


def _calls(case, function):
    for node in ast.walk(case):
        if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == function:
            yield node


@pytest.mark.parametrize(
    "test, count",
    [
        ("test_log_operation_all_params", 1),
        ("test_log_operation_minimal_params", 1),
        ("test_log_operation_creates_parent_dirs", 1),
        ("test_log_operation_empty_optional_params", 1),
        ("test_log_operation_complex_args", 1),
        ("test_log_operation_permission_error", 1),
        ("test_log_operation_json_serialization_error", 1),
        ("test_log_operation_partial_optional_params", 1),
        ("test_invariant_append_only", 2),
        ("test_invariant_timestamp_format", 1),
        ("test_invariant_command_field", 1),
        ("test_invariant_valid_json_lines", 3),
    ],
)
def test_audit_calls_stay_positional(test, count):
    calls = _calls(_case("audit", test), "log_operation")
    assert sum(len(call.args) == 4 and not call.keywords for call in calls) >= count


def test_scheduler_call_stays_positional():
    case = _case("scheduler", "test_invariant_cron_format_5_fields")
    calls = _calls(case, "schedule_to_cron")
    assert any(
        len(call.args) == 1 and isinstance(call.args[0], ast.Starred) and not call.keywords
        for call in calls
    )


def test_log_operation_call_styles(tmp_path, monkeypatch):
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", tmp_path)
    args = {"limit": 2}
    positional = log_operation("sync", args, "partial", "timeout")
    keyword = log_operation(command="sync", args=args, result="partial", error="timeout")

    assert positional is keyword is None
    first, second = read_audit()
    assert first.pop("timestamp")
    assert second.pop("timestamp")
    assert first == second == {
        "command": "sync",
        "args": args,
        "result": "partial",
        "error": "timeout",
    }


def test_schedule_to_cron_call_styles():
    positional = schedule_to_cron(False, False, "wed", None, None, False, 14, 25)
    keyword = schedule_to_cron(
        daily=False,
        weekdays=False,
        weekly="wed",
        biweekly=None,
        monthly=None,
        quarterly=False,
        hour=14,
        minute=25,
    )
    assert positional == keyword == "25 14 * * 3"


def test_common_location_rejects_bare_fallback(monkeypatch):
    from tests.src_ascend_scheduler import contract_test

    suite = contract_test.TestFindAscendPath()
    suite.test_find_ascend_path_common_location()
    monkeypatch.setattr(contract_test, "_find_ascend_path", lambda: "ascend")
    suite.test_find_ascend_path_fallback()
    with pytest.raises(AssertionError):
        suite.test_find_ascend_path_common_location()


def test_missing_config_rejects_default_substitution(monkeypatch):
    from unittest.mock import Mock

    from ascend.config import AscendConfig
    from tests.src_ascend_summarizer import contract_test

    generate = contract_test.generate_prep

    def use_default(member, meetings, items, data, config, client):
        return generate(member, meetings, items, data, AscendConfig(), client)

    contract_test.test_generate_prep_no_config(Mock())
    monkeypatch.setattr(contract_test, "generate_prep", use_default)
    with pytest.raises(AssertionError):
        contract_test.test_generate_prep_no_config(Mock())


def test_permission_cases_with_unrestricted_access(tmp_path, monkeypatch):
    from ascend.config import AscendConfig
    from tests.src_ascend_audit import contract_test as audit
    from tests.src_ascend_config import contract_test as config

    monkeypatch.setattr("os.chmod", lambda *args, **kwargs: None)
    config.test_get_config_value_io_error(tmp_path)
    config.test_load_config_permission_denied(tmp_path)
    config.test_save_config_io_error(tmp_path, AscendConfig())
    config.test_set_config_value_io_error(tmp_path)
    history = tmp_path / "history"
    monkeypatch.setattr("ascend.audit.HISTORY_DIR", history)
    audit.TestLogOperation().test_log_operation_permission_error(history)
    audit.TestReadAudit().test_read_audit_permission_error(history)

    path = tmp_path / "readable.yaml"
    path.write_text("model: test")
    monkeypatch.setattr("ascend.config.CONFIG_PATH", path)
    assert config.get_config_value("model", None) == "test"
