"""Compare the published sync settings with real, offline config.yaml loads."""

import importlib
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import get_type_hints

import pytest

from ascend.config import ConfigError, load_config
from ascend.worktime import workspace_zone
from tests.test_contract_stubs_import_independent import LOAD_STUB


CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
OPTIONAL_CONFIG = "contracts_contracts_src_ascend_config_interface_interface"
CONFIG_CONTRACTS = [
    "src_ascend_config",
    "contracts_src_ascend_config_interface",
    OPTIONAL_CONFIG,
]
LOCAL_ZONE = re.compile(
    r"\blocal\b|\b(?:machine|system|host)(?:['’]s)? (?:time ?)?zone\b", re.I,
)
WHOLE_NUMBER = re.compile(r"\b(?:whole|integers?|ints?|fractional|fractions?)\b", re.I)


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "config.yaml"


@pytest.fixture(params=CONFIG_CONTRACTS)
def component(request: pytest.FixtureRequest) -> Path:
    return CONTRACTS / request.param


@pytest.fixture(params=["interface.json", "interface.py"])
def contract(component: Path, request: pytest.FixtureRequest) -> Path:
    return component / request.param


def _interface(path: Path) -> ModuleType:
    return importlib.import_module(f"contracts.{path.parent.name}.interface")


def _json_field(path: Path, key: str) -> dict:
    spec = json.loads(path.read_text())
    model = next(item for item in spec["types"] if item["name"] == "AscendConfig")
    fields = [field for field in model["fields"] if field["name"] == key]
    assert len(fields) == 1, key
    return fields[0]


def _minimum_one(text: str) -> bool:
    """An explicit bound must agree even if the prose also says 'positive'."""
    text = " ".join(text.lower().replace("`", "").split())
    bounds = re.findall(
        r"(>=|≥|>|\bge=|at least|minimum(?: of)?[:=]?|\bmin=)\s*(-?\d+(?:\.\d+)?)",
        text,
    )
    if bounds:
        return all(value == ("0" if op == ">" else "1") for op, value in bounds)
    return re.search(
        r"(?<!non-)\bpositive\b|\bat least one\b"
        r"|\b(?:1|one) (?:or (?:more|greater|higher|above)|and up)\b",
        text,
    ) is not None


def _assert_config_types_resolve(component: Path) -> None:
    stub = component / "interface.py"
    check = LOAD_STUB + """
from typing import get_type_hints
get_type_hints(stub.AscendConfig)
get_type_hints(stub.load_config)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-I", "-S", "-c", check, str(stub)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_config_types_resolve_without_site_packages(component: Path) -> None:
    _assert_config_types_resolve(component)


def test_slow_config_import_can_finish(
    component: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    completed: list[str] = []

    def slow_import(
        command: list[str], *, timeout: float | None = None, **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        # Simulate an import that outlasts any deadline without sleeping.
        if timeout is not None:
            raise subprocess.TimeoutExpired(command, timeout)
        completed.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", slow_import)
    _assert_config_types_resolve(component)
    assert completed == [str(component / "interface.py")]


def test_config_import_reports_unresolved_annotation(tmp_path: Path) -> None:
    (tmp_path / "interface.py").write_text(
        "class AscendConfig: pass\n"
        "def load_config() -> 'MissingConfig': ...\n"
    )
    with pytest.raises(AssertionError, match="MissingConfig"):
        _assert_config_types_resolve(tmp_path)


@pytest.mark.parametrize(
    "key, expected",
    [("timezone", ""), ("git_log_timeout_seconds", 300), ("git_workers", 8)],
)
def test_empty_config_defaults(
    contract: Path, config_path: Path, key: str, expected: str | int,
) -> None:
    config_path.write_text("")
    cfg = load_config(config_path)
    actual = getattr(cfg, key)
    assert type(actual) is type(expected)
    assert actual == expected
    if key == "timezone":
        assert workspace_zone(cfg) is None

    if contract.suffix == ".json":
        field = _json_field(contract, key)
        assert field["required"] is False
        if key == "timezone":
            assert field["default"] in (actual, repr(actual), json.dumps(actual))
        else:
            assert str(field["default"]) == str(actual)
    else:
        default = getattr(_interface(contract).AscendConfig, key)
        assert type(default) is type(actual)
        assert default == actual


@pytest.mark.parametrize(
    "key, value",
    [("timezone", "UTC"), ("git_log_timeout_seconds", 720), ("git_workers", 3)],
)
def test_configured_sync_setting(
    contract: Path, config_path: Path, key: str, value: str | int,
) -> None:
    config_path.write_text(f"{key}: {value}\n")
    cfg = load_config(config_path)
    actual = getattr(cfg, key)
    assert type(actual) is type(value)
    assert actual == value

    optional = contract.parent.name == OPTIONAL_CONFIG
    if contract.suffix == ".json":
        field = _json_field(contract, key)
        name = type(actual).__name__
        assert field["type_ref"] == (f"Optional[{name}]" if optional else name)
        text = field["description"]
        for validator in field["validators"]:
            text += " " + validator["expression"]
    else:
        model = _interface(contract).AscendConfig
        hints = get_type_hints(model)
        assert key in hints
        assert hints[key] == (type(actual) | None if optional else type(actual))
        # Include inline comments and the comment block just above the field.
        source = inspect.getsource(model)
        notes = re.findall(rf"(?:^[ \t]*#.*\n)*^.*\b{key}\b.*$", source, re.M)
        text = "\n".join(notes)

    if key == "timezone":
        assert str(workspace_zone(cfg)) == actual
        assert LOCAL_ZONE.search(text), text
    else:
        assert _minimum_one(text), text
        config_path.write_text(f"{key}: 1\n")
        assert getattr(load_config(config_path), key) == 1


def _load_errors(contract: Path, error: ConfigError, key: str) -> list[str]:
    name = type(error).__name__
    if contract.suffix == ".json":
        spec = json.loads(contract.read_text())
        loader = next(f for f in spec["functions"] if f["name"] == "load_config")
        cases = [
            case["condition"] + " " + case.get("error_data", {}).get("message", "")
            for case in loader["error_cases"]
            if case["error_type"].split(".")[-1] == name
        ]
    else:
        doc = inspect.getdoc(_interface(contract).load_config)
        assert doc
        cases = [
            case
            for case in re.split(r"\n\s*-\s+", doc)
            if re.search(rf"\b{name}\b", case)
        ]
    matches = [case for case in cases if re.search(rf"\b{key}\b", case)]
    assert matches, f"load_config must document {name} for {key}"
    return matches


def test_zero_git_workers(contract: Path, config_path: Path) -> None:
    config_path.write_text("git_workers: 0\n")
    with pytest.raises(ConfigError, match="git_workers") as exc:
        load_config(config_path)
    assert _minimum_one(str(exc.value))
    cases = _load_errors(contract, exc.value, "git_workers")
    below_one = re.compile(r"<\s*1\b|<=\s*0\b|below 1|less than 1|non-?positive", re.I)
    assert any(_minimum_one(case) or below_one.search(case) for case in cases), cases


def test_fractional_git_log_timeout(contract: Path, config_path: Path) -> None:
    config_path.write_text("git_log_timeout_seconds: 1.5\n")
    with pytest.raises(ConfigError, match="git_log_timeout_seconds") as exc:
        load_config(config_path)
    assert WHOLE_NUMBER.search(str(exc.value))
    cases = _load_errors(contract, exc.value, "git_log_timeout_seconds")
    assert any(WHOLE_NUMBER.search(case) for case in cases), cases


def test_zero_git_log_timeout(config_path: Path) -> None:
    config_path.write_text("git_log_timeout_seconds: 0\n")
    with pytest.raises(ConfigError, match="git_log_timeout_seconds") as exc:
        load_config(config_path)
    assert _minimum_one(str(exc.value))


def test_fractional_git_workers(config_path: Path) -> None:
    config_path.write_text("git_workers: 1.5\n")
    with pytest.raises(ConfigError, match="git_workers") as exc:
        load_config(config_path)
    assert WHOLE_NUMBER.search(str(exc.value))
