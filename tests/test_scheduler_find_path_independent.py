"""Tests for executable lookup when writing schedules."""

import plistlib
from pathlib import Path
from unittest.mock import patch

import pytest

from ascend.scheduler import _find_ascend_path, write_plist


@pytest.fixture
def candidates(tmp_path, monkeypatch):
    system = Path("/usr/local/bin/ascend")
    local = tmp_path / ".local/bin/ascend"
    locations = {system: False, local: False}

    class CandidatePath(type(tmp_path)):
        @classmethod
        def home(cls):
            return cls(tmp_path)

        def exists(self):
            result = locations[self]
            if isinstance(result, PermissionError):
                raise result
            return result

    monkeypatch.setattr("ascend.scheduler.Path", CandidatePath)
    with patch("ascend.scheduler.shutil.which", return_value=None) as which:
        yield system, local, locations, which


class TestFindAscendPath:
    def test_search_path_wins(self, candidates):
        system, local, locations, which = candidates
        which.return_value = "/tools/bin/ascend"
        locations[system] = locations[local] = True

        assert _find_ascend_path() == "/tools/bin/ascend"
        which.assert_called_once_with("ascend")

    def test_system_before_local(self, candidates):
        system, local, locations, _ = candidates
        locations[system] = locations[local] = True

        assert _find_ascend_path() == str(system)

    def test_missing_system_uses_local(self, candidates):
        _, local, locations, _ = candidates
        locations[local] = True

        assert _find_ascend_path() == str(local)

    def test_unreadable_system_uses_local(self, candidates):
        system, local, locations, _ = candidates
        locations[system] = PermissionError()
        locations[local] = True

        assert _find_ascend_path() == str(local)

    def test_all_unreadable_returns_plain_name(self, candidates):
        system, local, locations, _ = candidates
        locations[system] = PermissionError()
        locations[local] = PermissionError()

        assert _find_ascend_path() == "ascend"

    def test_unreadable_local_after_missing_system(self, candidates):
        _, local, locations, _ = candidates
        locations[local] = PermissionError()

        assert _find_ascend_path() == "ascend"

    def test_write_plist_with_unreadable_system(self, candidates, tmp_path):
        system, _, locations, _ = candidates
        locations[system] = PermissionError()
        schedules_dir = tmp_path / "schedules"
        schedules_dir.mkdir()

        path = write_plist("test-schedule", "0 9 * * *", schedules_dir)

        assert path is not None
        plist = plistlib.loads(path.read_bytes())
        assert plist["Label"] == "com.ascend.schedule.test-schedule"
        assert plist["ProgramArguments"][-1] == "ascend schedule-run test-schedule"
