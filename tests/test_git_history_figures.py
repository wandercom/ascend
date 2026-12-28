"""Normative history contract, items 5 and 7."""
import json
import shutil
from pathlib import Path

from .git_history_support import History
from .sync_watermark_support import HOUR, START


def test_branch_and_move(tmp_path: Path) -> None:
    """#7 Missing side branches, counting merges or charging a rename would distort totals."""
    ws = History(tmp_path)
    ws.git("branch", "-M", "central")
    ws.change(6, "Start", engine="a\nb\nc\n")
    ws.git("checkout", "-qb", "side")
    ws.change(5, "Side work", side="d\n")
    ws.git("checkout", "-q", "central")
    ws.git("mv", "engine.py", "motor.py")
    ws.change(4, "Move")
    stamp = (START - 3 * HOUR).isoformat()
    ws.git("-c", "user.name=quillbot", "-c", "user.email=quillbot@example.invalid",
           "merge", "--no-ff", "-qm", "Combine", "side",
           GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
    ws.git("checkout", "-qb", "unmerged")
    ws.change(2, "Private branch", motor="a\nb\n", extra="e\nf\n")
    ws.git("checkout", "-q", "central")
    ws.run("sync")
    # Start + side + move + unmerged, adding 3 + 1 + 0 + 2 and dropping c.
    assert ws.sql("""SELECT json_extract(metrics,'$.commits_count'),
                     json_extract(metrics,'$.prod_lines_added'),
                     json_extract(metrics,'$.prod_lines_deleted')
                     FROM performance_snapshots""") == [(4, 6, 1)]


def populate(ws: History) -> None:
    ws.add("fern")
    ws.change(5, "Seed\n\nCo-authored-by: fern <fern@example.invalid>", seed="a\nb\n")
    shutil.copytree(ws.repo, ws.repo.parent / "zenith")
    ws.change(4, "Prepare", rotor="a\n")
    ws.change(3, "Fix orbit drift", "fern", rotor="b\nc\n")
    ws.select("amber")
    ws.change(2, "First", "fern", twin="d\n")
    ws.change(2, "Second", twin="d\ne\n")


def totals(record: dict) -> tuple:
    return tuple(record[key] for key in ("commits_count", "coauthored_commits",
                 "prod_lines_added", "fixes_others", "fixed_by_others"))


def collect(ws: History) -> tuple:
    report = ws.data("sync-github", "--hours", "12")
    members = {r["member"]: r for r in report["results"]}
    # Quillbot: Seed (2), Prepare (1), Second (1). Fern: Fix (2), First (1)
    # and trailer only on Seed. Only rotor changes hands in a fix.
    expected = {"quillbot": (3, 0, 4, 0, 1), "fern": (2, 1, 3, 1, 0)}
    assert {k: totals(v) for k, v in members.items()} == expected
    commits = members["quillbot"]["commits"]
    assert [c["repo"] for c in commits if c["message"] == "Seed"] == ["orbit"]
    (ws.home / "events").unlink(missing_ok=True)
    ws.run("sync", "--hours", "12")
    columns = [r[1] for r in ws.sql("PRAGMA table_info(performance_snapshots)")]
    rows = [dict(zip(columns, row, strict=True)) for row in ws.rows()]
    for row in rows:
        # Local identity and insertion time are outside the equality contract.
        del row["id"], row["created_at"]
        row["metrics"] = json.loads(row["metrics"])
    assert sorted(totals(r["metrics"]) for r in rows) == sorted(expected.values())
    return report, sorted(rows, key=lambda r: r["member_id"])


def test_parallel_credit(tmp_path: Path) -> None:
    """#5 Completion order must not shift shared commits, trailer credit or rework."""
    serial = History(tmp_path / "serial", git_workers=1)
    populate(serial)
    reference = collect(serial)
    parallel = History(tmp_path / "parallel")
    populate(parallel)
    parallel.direct(amber={"after": "orbit"}, orbit={"after": "zenith"}, zenith={"after": ""})
    assert collect(parallel) == reference
