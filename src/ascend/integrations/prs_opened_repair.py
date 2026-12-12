"""One-time repair of legacy `prs_opened` snapshot rows (stock -> flow).

Background (2026-11-11): every `source='sync'` snapshot written before the fix
stored the count of PRs *currently open* in `prs_opened`, and the activity index
(`score`) included it at weight 3 every day. Fixing collection only repairs
tomorrow; every report reads weeks of stored rows, so the stored rows carry the
defect until they age out.

This module rewrites those rows ONLY where the correction can be proven:

  P1  the row's `prs_opened` equals its `open_prs`
        -> the legacy value is the stock, and it stays in the row as `open_prs`,
           so replacing `prs_opened` destroys no information.
  P2  the stored `score` equals `activity_score(metrics)`
        -> the score is the pure function we believe it is, so the corrected
           score is determined by the corrected metrics.
  P3  the row's snapshot window is known
        -> from the row timestamps plus the audit log (see `resolve_windows`).
  P4  GitHub's created list reaches back past the earliest window for every repo
        -> the flow count is complete, not a lower bound.

A row failing P1/P2/P3 is left untouched and reported. P4 failing aborts the run.
Each rewritten row keeps its legacy stock, legacy score and window under
`prs_opened_repair`, so the change is reversible from the row itself.

Default is a dry run. Usage:

    python -m ascend.integrations.prs_opened_repair                 # dry run
    python -m ascend.integrations.prs_opened_repair --apply         # backup + write
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from ascend.integrations.snapshot import (
    BASIS_BACKFILL,
    BASIS_NOT_COLLECTED,
    PRS_OPENED_BASIS_KEY,
    activity_score,
    is_legacy_open_stock,
)

WINDOW_HOURS = 24
# A clean cron day: one full sync whose audit entry lands just after the last row.
_AUDIT_AFTER_LAST_ROW_MAX_S = 120
_ROW_SPREAD_MAX_S = 600


def _utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------- windows

def read_full_syncs(audit_path: Path) -> dict[str, list[datetime]]:
    """Full (all-member) `sync` runs from the audit log, keyed by LOCAL date —
    the same clock `take_snapshot` uses to pick a row's `date`."""
    by_date: dict[str, list[datetime]] = defaultdict(list)
    if not audit_path.exists():
        return by_date
    with open(audit_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("command") != "sync" or (e.get("args") or {}).get("member"):
                continue
            try:
                ts = _utc(e["timestamp"])
            except (KeyError, ValueError):
                continue
            by_date[ts.astimezone().strftime("%Y-%m-%d")].append(ts)
    for v in by_date.values():
        v.sort()
    return by_date


def resolve_windows(
    row_times: dict[str, tuple[datetime, datetime]],
    full_syncs: dict[str, list[datetime]],
) -> dict[str, dict[str, Any]]:
    """Per snapshot date, the 24h window its rows measured — or why it is unknown.

    The sync computes ``since = now - 24h`` when the snapshot stage starts and
    writes rows moments later, so the first row's insert time is the closest
    recorded instant to "now". That holds only when a single full sync wrote the
    date's rows; a later re-run UPDATEs metrics without touching ``created_at``,
    so on a re-run day the last full sync's audit timestamp is the reference.

    ``row_times`` maps date -> (first, last) row ``created_at`` (UTC).
    """
    out: dict[str, dict[str, Any]] = {}
    for date, (first, last) in row_times.items():
        syncs = full_syncs.get(date, [])
        if not syncs:
            out[date] = {"ok": False, "reason": "no full sync in the audit log for this date"}
            continue
        last_sync = syncs[-1]
        single_clean_run = (
            len(syncs) == 1
            and 0 <= (last_sync - last).total_seconds() <= _AUDIT_AFTER_LAST_ROW_MAX_S
            and (last - first).total_seconds() <= _ROW_SPREAD_MAX_S
            and first.astimezone().strftime("%Y-%m-%d") == date
        )
        if single_clean_run:
            until, ref = first, "first_row_insert"
        else:
            until, ref = last_sync, "audit_last_full_sync"
        out[date] = {
            "ok": True, "since": until - timedelta(hours=WINDOW_HOURS), "until": until,
            "ref": ref, "full_syncs": len(syncs),
        }
    return out


# ------------------------------------------------------------------------ plan

def plan_repair(
    rows: Iterable[dict[str, Any]],
    windows: dict[str, dict[str, Any]],
    created_by_handle: dict[str, list[tuple[datetime, str]]],
    handle_by_member: dict[int, Optional[str]],
    *,
    exclude_dates: frozenset[str] = frozenset(),
    repaired_at: Optional[str] = None,
) -> dict[str, Any]:
    """Pure planning step: which rows change, to what, and which are skipped.

    ``rows``: dicts with id, member_id, date, source, metrics (dict), score.
    ``created_by_handle``: handle -> [(created_at UTC, "repo#number"), ...].
    """
    repaired_at = repaired_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    changes: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    not_legacy = 0

    for r in rows:
        m = r["metrics"]
        if not is_legacy_open_stock(m, r.get("source")):
            not_legacy += 1
            continue

        def skip(reason: str) -> None:
            skipped.append({"id": r["id"], "member_id": r["member_id"],
                            "date": r["date"], "reason": reason})

        if r["date"] in exclude_dates:
            skip("date excluded (regenerated by a fresh sync instead)")
            continue
        if m.get("prs_opened") != m.get("open_prs"):                       # P1
            skip(f"P1 failed: prs_opened={m.get('prs_opened')} != open_prs={m.get('open_prs')}")
            continue
        if r["score"] is None or abs(float(r["score"]) - activity_score(m)) > 1e-9:  # P2
            skip(f"P2 failed: stored score {r['score']} != recomputed {activity_score(m)}")
            continue
        w = windows.get(r["date"])
        if not w or not w.get("ok"):                                       # P3
            skip(f"P3 failed: {(w or {}).get('reason', 'window unknown')}")
            continue

        handle = handle_by_member.get(r["member_id"])
        if handle:
            prs = sorted(
                ref for ts, ref in created_by_handle.get(handle, [])
                if w["since"] <= ts < w["until"]
            )
            basis = BASIS_BACKFILL
        else:
            prs, basis = [], BASIS_NOT_COLLECTED

        new_m = dict(m)
        new_m["prs_opened"] = len(prs)
        new_m[PRS_OPENED_BASIS_KEY] = basis
        new_m["prs_opened_repair"] = {
            "legacy_stock": m.get("prs_opened"),
            "legacy_score": r["score"],
            "window": [w["since"].isoformat(), w["until"].isoformat()],
            "window_ref": w["ref"],
            "repaired_at": repaired_at,
        }
        changes.append({
            "id": r["id"], "member_id": r["member_id"], "date": r["date"],
            "handle": handle, "old_prs_opened": m.get("prs_opened"),
            "new_prs_opened": len(prs), "old_score": float(r["score"]),
            "new_score": activity_score(new_m), "prs": prs,
            "old_metrics_json": r.get("metrics_json"), "new_metrics": new_m,
        })

    return {"changes": changes, "skipped": skipped, "not_legacy": not_legacy}


# ----------------------------------------------------------------------- apply

def _digest_untouched(conn: sqlite3.Connection, touched: set[int]) -> str:
    h = hashlib.sha256()
    for row in conn.execute(
        "SELECT id, member_id, date, source, metrics, score, created_at "
        "FROM performance_snapshots ORDER BY id"
    ):
        if row[0] in touched:
            continue
        h.update(repr(tuple(row)).encode())
    return h.hexdigest()


def apply_plan(conn: sqlite3.Connection, plan: dict[str, Any]) -> dict[str, Any]:
    """Write the planned rows in ONE transaction, then verify nothing else moved.

    Rolls back and raises if any row changed since planning, if the row count
    changes, or if any untouched row differs afterwards.
    """
    changes = plan["changes"]
    touched = {c["id"] for c in changes}
    count_before = conn.execute("SELECT COUNT(*) FROM performance_snapshots").fetchone()[0]
    digest_before = _digest_untouched(conn, touched)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for c in changes:
            cur = conn.execute(
                "UPDATE performance_snapshots SET metrics = ?, score = ? "
                "WHERE id = ? AND metrics = ? AND source = 'sync'",
                (json.dumps(c["new_metrics"]), c["new_score"], c["id"], c["old_metrics_json"]),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"row {c['id']} changed since planning; nothing written")
        count_after = conn.execute("SELECT COUNT(*) FROM performance_snapshots").fetchone()[0]
        if count_after != count_before:
            raise RuntimeError("row count changed; nothing written")
        if _digest_untouched(conn, touched) != digest_before:
            raise RuntimeError("an untouched row changed; nothing written")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"rows_updated": len(changes), "rows_total": count_before,
            "untouched_digest": digest_before}


# ---------------------------------------------------------------- live plumbing

def load_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = []
    for r in conn.execute(
        "SELECT id, member_id, date, source, metrics, score, created_at "
        "FROM performance_snapshots WHERE source = 'sync' ORDER BY id"
    ):
        rows.append({
            "id": r[0], "member_id": r[1], "date": r[2], "source": r[3],
            "metrics_json": r[4], "metrics": json.loads(r[4]) if r[4] else {},
            "score": r[5], "created_at": r[6],
        })
    return rows


def row_times(rows: list[dict[str, Any]]) -> dict[str, tuple[datetime, datetime]]:
    by_date: dict[str, list[datetime]] = defaultdict(list)
    for r in rows:
        by_date[r["date"]].append(_utc(r["created_at"]))
    return {d: (min(v), max(v)) for d, v in by_date.items()}


def collect_created(
    repos_dir: Path, org: str, since: datetime, *, progress=None,
) -> tuple[dict[str, list[tuple[datetime, str]]], list[dict[str, Any]]]:
    """Every PR created at/after ``since`` in each local repo, grouped by author.

    Returns ``(created_by_handle, repo_report)``. A repo whose list does not
    provably reach ``since`` is reported with ``complete: False`` (P4).
    """
    from ascend.integrations.github import (
        _PR_URL_REPO_RE, _created_at, _fetch_created_prs, _repo_slug_for, _run_cmd,
    )

    created: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    report: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    seen_urls: set[str] = set()
    repo_dirs = sorted(e for e in repos_dir.iterdir() if e.is_dir() and (e / ".git").exists())
    for i, entry in enumerate(repo_dirs, 1):
        slug = _repo_slug_for(entry, org)
        if slug is None:
            report.append({"repo": entry.name, "complete": True, "prs": 0,
                           "note": "origin is outside the org (sync skips it too)"})
        elif slug.lower() in seen_slugs:
            report.append({"repo": entry.name, "complete": True, "prs": 0,
                           "note": f"second clone of {slug}"})
        else:
            seen_slugs.add(slug.lower())
            prs, covered = _fetch_created_prs(slug, since, start_limit=400)
            if prs is None:
                # Only a dir that is not a repo in the org is safe to skip (the
                # sync skips it too). Anything else is an incomplete flow.
                _, err, rc = _run_cmd(["gh", "api", f"repos/{slug}", "--silent"], timeout=30)
                missing = rc != 0 and ("404" in err or "Not Found" in err)
                report.append({"repo": entry.name, "slug": slug, "complete": missing, "prs": 0,
                               "note": "not a repo in the org (sync skips it too)" if missing
                                       else f"gh failed: {err.strip()[:120]}"})
            else:
                n = dup = 0
                for pr in prs:
                    ts = _created_at(pr)
                    if ts is None or ts < since or not pr.get("author"):
                        continue
                    url = pr.get("url") or f"{slug}#{pr['number']}"
                    if url in seen_urls:      # same PR reached via a renamed/second clone
                        dup += 1
                        continue
                    seen_urls.add(url)
                    m = _PR_URL_REPO_RE.search(url)
                    name = m.group(1) if m else entry.name
                    created[pr["author"]].append((ts, f"{name}#{pr['number']}"))
                    n += 1
                report.append({"repo": entry.name, "slug": slug,
                               "complete": covered is not None and covered <= since,
                               "prs": n, "note": f"{dup} PRs already counted via another directory" if dup else ""})
        if progress:
            progress(i, len(repo_dirs), entry.name)
    return created, report


def main(argv: Optional[list[str]] = None) -> int:
    from ascend.config import DB_PATH, HISTORY_DIR, load_config

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="back up the DB and write (default: dry run)")
    ap.add_argument("--db", type=Path, default=DB_PATH)
    ap.add_argument("--audit", type=Path, default=HISTORY_DIR / "audit.jsonl")
    ap.add_argument("--evidence", type=Path, required=True, help="write per-row evidence JSONL here")
    ap.add_argument("--exclude-date", action="append", default=[],
                    help="leave this date's rows alone (repeatable), e.g. today")
    args = ap.parse_args(argv)

    config = load_config()
    conn = sqlite3.connect(args.db)
    rows = load_rows(conn)
    legacy = [r for r in rows if is_legacy_open_stock(r["metrics"], r["source"])]
    print(f"sync rows: {len(rows)}; legacy stock rows: {len(legacy)}")
    if not legacy:
        print("nothing to repair")
        return 0

    windows = resolve_windows(row_times(legacy), read_full_syncs(args.audit))
    usable = [w for d, w in windows.items() if w.get("ok") and d not in args.exclude_date]
    if not usable:
        print("no date has a provable window; nothing to repair")
        return 1
    earliest = min(w["since"] for w in usable)
    print(f"dates: {len(windows)}; provable windows: {len(usable)}; earliest window start: {earliest.isoformat()}")

    def progress(i, n, name):
        if i % 20 == 0 or i == n:
            print(f"  listed PRs for {i}/{n} repos", flush=True)

    created, repo_report = collect_created(Path(config.repos_dir), config.github_org, earliest,
                                           progress=progress)
    incomplete = [r for r in repo_report if not r["complete"]]
    print(f"repos: {len(repo_report)}; with PRs in range: {sum(1 for r in repo_report if r['prs'])}; "
          f"PRs in range: {sum(r['prs'] for r in repo_report)}; incomplete: {len(incomplete)}")
    for r in incomplete:
        print(f"  INCOMPLETE {r['repo']}: {r['note'] or 'page cap reached before window start'}")

    handle_by_member = {r[0]: (r[1] or None) for r in conn.execute("SELECT id, github FROM members")}
    plan = plan_repair(rows, windows, created, handle_by_member,
                       exclude_dates=frozenset(args.exclude_date))
    ch, sk = plan["changes"], plan["skipped"]
    print(f"rows to rewrite: {len(ch)}; skipped: {len(sk)}; already flow: {plan['not_legacy']}")
    reasons: dict[str, int] = defaultdict(int)
    for s in sk:
        reasons[s["reason"].split(":")[0]] += 1
    for k, v in sorted(reasons.items()):
        print(f"  skipped {v}: {k}")
    if ch:
        print(f"  sum legacy stock {sum(c['old_prs_opened'] for c in ch)} -> sum flow "
              f"{sum(c['new_prs_opened'] for c in ch)}; mean score "
              f"{sum(c['old_score'] for c in ch) / len(ch):.2f} -> "
              f"{sum(c['new_score'] for c in ch) / len(ch):.2f}")

    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    with open(args.evidence, "w") as f:
        f.write(json.dumps({"kind": "header", "db": str(args.db), "apply": args.apply,
                            "windows": {d: {k: (v.isoformat() if isinstance(v, datetime) else v)
                                            for k, v in w.items()} for d, w in sorted(windows.items())},
                            "repos": repo_report}) + "\n")
        for c in ch:
            f.write(json.dumps({"kind": "change", **{k: v for k, v in c.items()
                                                      if k not in ("old_metrics_json", "new_metrics")},
                                "window": c["new_metrics"]["prs_opened_repair"]["window"]}) + "\n")
        for s in sk:
            f.write(json.dumps({"kind": "skip", **s}) + "\n")
    print(f"evidence: {args.evidence}")

    if incomplete:
        print("P4 failed: GitHub created list incomplete for at least one repo — not writing.")
        return 2
    if not args.apply:
        print("dry run — no rows written (pass --apply to write)")
        return 0

    conn.close()
    backup = args.db.with_name(
        f"{args.db.name}.bak-prs-opened-repair-{datetime.now().strftime('%Y-%m-%dT%H%M%S')}"
    )
    shutil.copy2(args.db, backup)
    if hashlib.sha256(backup.read_bytes()).digest() != hashlib.sha256(args.db.read_bytes()).digest():
        print("backup does not match the database — not writing")
        return 3
    print(f"backup: {backup}")
    conn = sqlite3.connect(args.db, isolation_level=None)
    result = apply_plan(conn, plan)
    conn.close()
    print(f"applied: {result['rows_updated']} rows updated of {result['rows_total']}; "
          f"all other rows verified unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
