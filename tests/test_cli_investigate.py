"""Parser tests for coach investigate."""

import pytest

from ascend.cli import _build_parser, _rewrite_args


def test_coach_investigate_rewrites_and_parses():
    options = ["7", "--why", "Short window", "--verdict", "context"]
    rewritten = _rewrite_args(["coach", "investigate", *options])

    assert rewritten == ["coach-investigate", *options]
    args = _build_parser().parse_args(rewritten)
    assert args.command == "coach-investigate"


def test_investigate_requires_why(capsys):
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["coach-investigate", "7", "--verdict", "context"])

    assert exc_info.value.code == 2
    assert "--why" in capsys.readouterr().err


def test_investigate_rejects_unknown_verdict(capsys):
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(
            ["coach-investigate", "7", "--why", "Short window", "--verdict", "unknown"]
        )

    assert exc_info.value.code == 2
    assert "--verdict" in capsys.readouterr().err


def test_investigate_valid_defaults_to_yes():
    args = _build_parser().parse_args(
        ["coach-investigate", "7", "--why", "Short window", "--verdict", "context"]
    )

    assert args.valid == "yes"
