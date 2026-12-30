"""Check how the contract suites import and patch the code they exercise."""

from __future__ import annotations

import ast
import inspect
import runpy
from pathlib import Path
from pkgutil import resolve_name
from unittest.mock import Mock

import pytest

from ascend import scheduler

# Test functions and assert statements at the contract suite baseline.
BASELINE = {
    "audit": (21, 55),
    "config": (42, 114),
    "output": (47, 84),
    "scheduler": (70, 151),
    "summarizer": (57, 87),
}


def contract_path(part: str) -> Path:
    return Path(__file__).parent / f"src_ascend_{part}" / "contract_test.py"


def contract_tree(part: str) -> ast.Module:
    path = contract_path(part)
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def imports(tree: ast.Module) -> dict[str, str]:
    bindings = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                root = item.name.split(".")[0]
                bindings[item.asname or root] = item.name if item.asname else root
        elif isinstance(node, ast.ImportFrom):
            for item in node.names:
                bindings[item.asname or item.name] = f"{node.module}.{item.name}"
    return bindings


def qualified_name(node: ast.expr, bindings: dict[str, str]) -> str:
    name = ast.unparse(node)
    root, dot, rest = name.partition(".")
    return bindings.get(root, root) + dot + rest


def check_package(name: str) -> None:
    assert not name.startswith("src_ascend_"), name
    if "ascend" in name.split("."):
        assert name.startswith("ascend.") or name == "ascend", name


@pytest.mark.parametrize("part", BASELINE)
def test_contract_imports(part: str) -> None:
    paths = set()
    for node in ast.walk(contract_tree(part)):
        if isinstance(node, ast.Import):
            paths.update(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            paths.update(f"{node.module}.{item.name}" for item in node.names)
    for path in paths:
        check_package(path)
    module = f"ascend.{part}"
    assert any(path == module or path.startswith(module + ".") for path in paths)


def patch_targets(part: str) -> list[str]:
    tree = contract_tree(part)
    bindings = imports(tree)
    targets = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = qualified_name(node.func, bindings)
        if name not in (
            "unittest.mock.patch",
            "unittest.mock.patch.object",
            "monkeypatch.setattr",
        ):
            continue
        keywords = {kw.arg: kw.value for kw in node.keywords}
        target = node.args[0] if node.args else keywords.get("target")
        if isinstance(target, ast.Constant) and isinstance(target.value, str):
            targets.add(target.value)
        elif isinstance(target, (ast.Name, ast.Attribute)):
            attr = node.args[1] if len(node.args) > 1 else keywords.get("attribute")
            if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                targets.add(f"{qualified_name(target, bindings)}.{attr.value}")
    return sorted(targets)


@pytest.mark.parametrize("part", BASELINE)
def test_patch_object_uses_actual_owner(part: str) -> None:
    tree = contract_tree(part)
    bindings = imports(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if qualified_name(node.func, bindings) == "unittest.mock.patch.object":
            owner = node.args[0] if node.args else next(
                kw.value for kw in node.keywords if kw.arg == "target"
            )
            assert not isinstance(owner, ast.Constant), ast.unparse(node)


@pytest.mark.parametrize(
    "part,target",
    [(part, target) for part in BASELINE for target in patch_targets(part)],
)
def test_patch_target_exists(part: str, target: str) -> None:
    check_package(target)
    owner, dot, attribute = target.rpartition(".")
    assert dot, f"{part}: expected a dotted patch target, got {target!r}"
    if owner.startswith("ascend."):
        # Import the module explicitly so a missing dependency surfaces as such.
        # Only the remaining components are attributes of that module.
        _, module, *attrs = owner.split(".")
        obj = resolve_name(f"ascend.{module}:{'.'.join(attrs)}")
    else:
        obj = resolve_name(owner)
    assert hasattr(obj, attribute), f"{part}: missing {target}"


@pytest.mark.parametrize("part", BASELINE)
def test_contract_coverage_preserved(part: str) -> None:
    nodes = list(ast.walk(contract_tree(part)))
    tests = [
        node
        for node in nodes
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]
    test_count, assert_count = BASELINE[part]
    assert len(tests) >= test_count
    assert sum(isinstance(node, ast.Assert) for node in nodes) >= assert_count
    for node in nodes:
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"skip", "skipif", "xfail"}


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
def test_scheduler_private_import(name: str) -> None:
    assert imports(contract_tree("scheduler")).get(name) == f"ascend.scheduler.{name}"
    assert hasattr(scheduler, name)


def test_scheduler_keyword_calls() -> None:
    tree = contract_tree("scheduler")
    bindings = imports(tree)
    bindings.setdefault("schedule_to_cron", "ascend.scheduler.schedule_to_cron")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if qualified_name(node.func, bindings) == "ascend.scheduler.schedule_to_cron":
                assert not node.args, ast.unparse(node)


def test_cron_invariant_keeps_schedule_values(monkeypatch: pytest.MonkeyPatch) -> None:
    signature = inspect.signature(scheduler.schedule_to_cron)
    convert = Mock(wraps=scheduler.schedule_to_cron)
    monkeypatch.setattr(scheduler, "schedule_to_cron", convert)
    suite = runpy.run_path(str(contract_path("scheduler")))
    suite["TestInvariants"]().test_invariant_cron_format_5_fields()

    cases = []
    for call in convert.call_args_list:
        bound = signature.bind(*call.args, **call.kwargs)
        bound.apply_defaults()
        cases.append(tuple(bound.arguments.values()))
    assert cases == [
        (True, False, None, None, None, False, 9, 30),
        (False, True, None, None, None, False, 8, 0),
        (False, False, "monday", None, None, False, 10, 0),
        (False, False, None, None, None, True, 12, 0),
    ]
