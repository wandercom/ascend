"""Validation, serialization, and defaults for member records."""

import pytest
from pydantic import ValidationError

from ascend.models.member import (
    CoachingEntry,
    Goal,
    Meeting,
    MeetingItem,
    Member,
    PerformanceSnapshot,
    Schedule,
    Team,
)


def test_member_round_trip():
    record = {
        "name": "unit-1",
        "personal_email": "unit-1@example.invalid",
        "phone": "+1 (202) 555-0142",
        "team_id": 2,
        "status": "inactive",
        "updated_at": "2026-01-02 03:04:05",
    }
    member = Member.model_validate(record)
    restored = Member.model_validate_json(member.model_dump_json())
    assert restored.model_dump(include=set(record)) == record


def test_team_validates_members():
    with pytest.raises(ValidationError) as error:
        Team.model_validate({"name": "group-1", "members": [{"id": 1}]})
    assert error.value.errors()[0]["loc"] == ("members", 0, "name")

    team = Team.model_validate({"name": "group-1", "members": [{"name": "unit-1"}]})
    assert isinstance(team.members[0], Member)
    assert team.members[0].name == "unit-1"


def test_meeting_item_starts_open():
    item = MeetingItem(kind="action_item", content="Review the draft")
    assert item.status == "open"


def test_meeting_preserves_fractional_sentiment():
    meeting = Meeting(member_id=1, date="2026-01-02", sentiment_score=0.625)
    assert meeting.sentiment_score == 0.625


def test_goal_starts_at_zero():
    goal = Goal(type="key_result", title="Complete ten reviews", target_value=10)
    assert goal.current_value == 0


def test_snapshot_metrics_are_a_dictionary():
    snapshot = PerformanceSnapshot(member_id=1, date="2026-01-02", source="manual")
    assert snapshot.metrics == {}
    metrics = {"issues_completed": 2}
    recorded = PerformanceSnapshot(
        member_id=1, date="2026-01-02", source="manual", metrics=metrics
    )
    assert recorded.model_dump()["metrics"] == metrics


def test_coaching_content_is_required_and_serialized():
    record = {"member_id": 1, "kind": "observation"}
    with pytest.raises(ValidationError) as error:
        CoachingEntry.model_validate(record)
    assert error.value.errors()[0]["loc"] == ("content",)

    entry = CoachingEntry.model_validate({**record, "content": "Reviewed the draft"})
    assert entry.model_dump()["content"] == "Reviewed the draft"


def test_schedule_starts_enabled():
    schedule = Schedule(name="daily", command="roster list", cron_expr="0 9 * * *")
    assert schedule.enabled is True
