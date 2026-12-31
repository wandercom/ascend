"""Coach commands — analyze, risks, STAR assessments, suggestions."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple, Optional

from ascend.audit import log_operation
from ascend.config import DB_PATH, load_config
from ascend.db import get_connection
from ascend.output import format_table, render_output


def _get_conn() -> sqlite3.Connection:
    return get_connection(DB_PATH)


def _resolve_member(identifier: str, conn: sqlite3.Connection) -> Optional[dict]:
    """Resolve member by name, github, email, or ID."""
    if identifier.isdigit():
        row = conn.execute("SELECT * FROM members WHERE id = ?", (int(identifier),)).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM members WHERE LOWER(name) = LOWER(?) OR github = ? OR email = ?",
            (identifier, identifier, identifier),
        ).fetchone()
    return dict(row) if row else None


# ---- Coach: Analyze ----

def cmd_coach_analyze(args: argparse.Namespace) -> None:
    """Comprehensive member analysis (LLM-powered)."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    config = load_config()

    m = _resolve_member(args.member, conn)
    if not m:
        conn.close()
        render_output({"error": f"member '{args.member}' not found"}, json_mode=True)
        return

    context = _gather_full_context(m, conn)
    conn.close()

    from ascend.summarizer import get_client
    client = get_client(config)

    if not client:
        if json_mode:
            render_output({"error": "LLM API key not configured", "context": context}, json_mode=True, copy=copy)
        else:
            render_output(f"Error: LLM API key not configured.\n\nContext data:\n{context}", copy=copy)
        log_operation("coach analyze", args={"member": args.member}, error="no API key")
        return

    # This rubric encodes ANALYSIS_STANDARD.md (repo root). Keep them in sync; the doc wins.
    system_prompt = (
        "You are a coaching advisor for engineering managers. You apply the Ascend Analysis "
        "Standard v2. Given comprehensive data about a team member, produce a detailed "
        "analysis.\n\n"
        "FIRST PRINCIPLES (do not violate):\n"
        "- An activity index (commit/PR/issue counts) is an indicator to investigate, NEVER a "
        "verdict. Prevention, multiplication, and craft leave no countable artifact and read "
        "as LOW — say so rather than concluding underperformance.\n"
        "- Name the data you do NOT have. If a dimension below is absent from the context, "
        "state that explicitly and lower confidence — never infer it from adjacent metrics.\n"
        "- Normalize before comparing: by ladder level (within-band) and by tenure "
        "(merges-per-active-week, not raw volume; <~12 weeks tenure = ramping, insufficient "
        "signal).\n\n"
        "COVER EVERY DIMENSION (flag any with no data):\n"
        "A. Output & throughput — commits, merged PRs, issues; and LANDING RATE (a large "
        "commits-vs-merged gap = work that isn't landing).\n"
        "B. Multiplication / review engagement — reviews GIVEN and co-authored commits. Heavy "
        "review-givers carry the team and will show suppressed personal output; that EXPLAINS "
        "a low index, it is not a deficit. Low givers who consume lots of review are the flag.\n"
        "C. Flow & latency (LANGUISHING) — stale open-PR hours, rotting PRs (idle >=7d), PR "
        "cycle-time p85 (time-to-land), and languishing tickets (little/no action for days).\n"
        "D. Quality & reliability (HEAVIEST BLOCK):\n"
        "   - REPEATED FAILURES — weight this most heavily of anything. The same class of "
        "issue recurring: reopened issues, the same bug/incident pattern more than once, "
        "regressions on previously-'fixed' areas. A pattern of repeats outweighs any volume "
        "metric.\n"
        "   - CATCHABLE ERRORS — defects a competent review, an existing test, or CI SHOULD "
        "have caught before merge/prod (the avoidable miss, not the genuinely-hard bug). "
        "Weighted with repeated failures.\n"
        "   - Bug-fix share (firefighting vs feature) and test presence.\n"
        "   - CFR / git reverts: DO NOT lean on this — on a fix-forward team reverts are "
        "near-zero and do not discriminate. Reopened/recurring issues is the real quality "
        "signal.\n\n"
        "WEIGHTING (heaviest -> lightest, all subordinate to normalization): repeated "
        "failures; then catchable errors + languishing flow; then quality mix + landing rate; "
        "then output volume + review engagement (engagement RAISES standing); CFR/reverts and "
        "Slack are informational only.\n\n"
        "OUTPUT SECTIONS:\n"
        "1. **Executive Summary** — current standing, key observations, confidence given data coverage\n"
        "2. **Performance Assessment** — across dimensions A-D, normalized for level and tenure\n"
        "3. **Attention Required** — lead with repeated failures and catchable errors; then languishing flow\n"
        "4. **Strengths & Wins** — include multiplication/review load explicitly\n"
        "5. **Growth Areas**\n"
        "6. **Recommended Actions** — specific next steps for the manager\n"
        "7. **Data Gaps** — dimensions not present in the provided context\n\n"
        "Be data-driven but empathetic. Use markdown formatting."
    )

    try:
        response = client.messages.create(
            model=config.model,
            max_tokens=4096,
            system=system_prompt,
            messages=[{"role": "user", "content": f"Analyze this team member:\n\n{context}"}],
        )
        analysis = response.content[0].text
    except Exception as e:
        if json_mode:
            render_output({"error": str(e)}, json_mode=True, copy=copy)
        else:
            render_output(f"LLM error: {e}", copy=copy)
        log_operation("coach analyze", args={"member": args.member}, error=str(e))
        return

    log_operation("coach analyze", args={"member": args.member}, result="success")

    if json_mode:
        render_output({"member": m["name"], "analysis": analysis}, json_mode=True, copy=copy)
    else:
        render_output(analysis, copy=copy)


# ---- Coach: Risks ----

def cmd_coach_risks(args: argparse.Namespace) -> None:
    """Risk dashboard — algorithmic detection of flight, burnout, bus factor, underperformance."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)

    members = [dict(r) for r in conn.execute(
        "SELECT * FROM members WHERE status = 'active'"
    ).fetchall()]

    risk_reports = []
    for m in members:
        risks = _compute_risks(m, conn)
        if risks["signals"]:
            risk_reports.append(risks)

    conn.close()
    log_operation("coach risks")

    # Sort by total risk score descending
    risk_reports.sort(key=lambda r: r["risk_score"], reverse=True)

    if json_mode:
        render_output(risk_reports, json_mode=True, copy=copy)
    else:
        if not risk_reports:
            render_output("# Risk Dashboard\n\nNo risk signals detected.")
            return

        parts = [f"# Risk Dashboard\n"]
        parts.append(f"**Members with risk signals:** {len(risk_reports)}\n")

        headers = ["Member", "Risk Score", "Signals"]
        rows_data = []
        for r in risk_reports:
            signals_str = ", ".join(r["signals"])
            rows_data.append([r["member"], str(r["risk_score"]), signals_str])
        parts.append(format_table(headers, rows_data))

        parts.append("")
        for r in risk_reports:
            parts.append(f"\n## {r['member']} (risk score: {r['risk_score']})")
            for signal in r["signals"]:
                parts.append(f"- {signal}")
            if r.get("details"):
                for k, v in r["details"].items():
                    parts.append(f"  {k}: {v}")

        parts.append(f"\nGenerated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        render_output("\n".join(parts), copy=copy)


# ---- Coach: STAR ----

def cmd_coach_star(args: argparse.Namespace) -> None:
    """Record a STAR behavioral assessment."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)

    m = _resolve_member(args.member, conn)
    if not m:
        conn.close()
        render_output({"error": f"member '{args.member}' not found"}, json_mode=True)
        return

    star = {
        "situation": args.situation,
        "task": args.task,
        "action": args.action,
        "result": args.result,
    }
    content = json.dumps(star)

    cursor = conn.execute(
        "INSERT INTO coaching_entries (member_id, kind, content) VALUES (?, 'star_assessment', ?)",
        (m["id"], content),
    )
    conn.commit()
    entry_id = cursor.lastrowid

    result = {
        "id": entry_id,
        "member": m["name"],
        "member_id": m["id"],
        "kind": "star_assessment",
        "star": star,
    }

    conn.close()
    log_operation("coach star", args={"member": args.member})

    if json_mode:
        render_output(result, json_mode=True)
    else:
        parts = [f"STAR assessment recorded for {m['name']} (#{entry_id})"]
        parts.append(f"  Situation: {args.situation}")
        parts.append(f"  Task: {args.task}")
        parts.append(f"  Action: {args.action}")
        parts.append(f"  Result: {args.result}")
        render_output("\n".join(parts))


# ---- Coach: Suggest ----

def cmd_coach_suggest(args: argparse.Namespace) -> None:
    """Coaching suggestions for next 1:1 (LLM-powered)."""
    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    config = load_config()

    m = _resolve_member(args.member, conn)
    if not m:
        conn.close()
        render_output({"error": f"member '{args.member}' not found"}, json_mode=True)
        return

    context = _gather_full_context(m, conn)

    # Also include coaching history
    entries = conn.execute(
        "SELECT kind, content, created_at FROM coaching_entries WHERE member_id = ? ORDER BY created_at DESC LIMIT 10",
        (m["id"],),
    ).fetchall()
    if entries:
        context += "\n\nCoaching history:"
        for e in entries:
            context += f"\n  [{e['kind']}] {e['created_at']}: {e['content'][:200]}"

    # Include risk signals
    risks = _compute_risks(m, conn)
    if risks["signals"]:
        context += f"\n\nRisk signals: {', '.join(risks['signals'])}"

    conn.close()

    from ascend.summarizer import get_client
    client = get_client(config)

    if not client:
        if json_mode:
            render_output({"error": "LLM API key not configured", "context": context}, json_mode=True, copy=copy)
        else:
            render_output(f"Error: LLM API key not configured.\n\nContext data:\n{context}", copy=copy)
        log_operation("coach suggest", args={"member": args.member}, error="no API key")
        return

    system_prompt = (
        "You are a coaching advisor for engineering managers preparing for a 1:1 meeting. "
        "Given data about a team member, generate specific coaching suggestions:\n\n"
        "1. **Topics to discuss** — prioritized by importance\n"
        "2. **Questions to ask** — open-ended, growth-oriented\n"
        "3. **Feedback to give** — specific, behavioral (STAR format when applicable)\n"
        "4. **Watch for** — signals to observe during the conversation\n"
        "5. **Follow-up actions** — what to do after the meeting\n\n"
        "Be specific and actionable. Use markdown."
    )

    try:
        response = client.messages.create(
            model=config.model,
            max_tokens=4096,
            system=system_prompt,
            messages=[{"role": "user", "content": f"Coaching suggestions for {m['name']}:\n\n{context}"}],
        )
        suggestions = response.content[0].text
    except Exception as e:
        if json_mode:
            render_output({"error": str(e)}, json_mode=True, copy=copy)
        else:
            render_output(f"LLM error: {e}", copy=copy)
        log_operation("coach suggest", args={"member": args.member}, error=str(e))
        return

    log_operation("coach suggest", args={"member": args.member}, result="success")

    if json_mode:
        render_output({"member": m["name"], "suggestions": suggestions}, json_mode=True, copy=copy)
    else:
        render_output(suggestions, copy=copy)


# ---- Risk Algorithm ----

def _compute_risks(member: dict, conn: sqlite3.Connection) -> dict[str, Any]:
    """Compute risk signals for a member. Returns dict with signals list and score."""
    signals: list[str] = []
    details: dict[str, Any] = {}
    risk_score = 0

    member_id = member["id"]
    # "Today" comes from the one clock, in the workspace time zone rows are dated in.
    from ascend.worktime import days_ago
    thirty_days_ago = days_ago(30)
    seven_days_ago = days_ago(7)

    # Get flags
    flags = [r["flag"] for r in conn.execute(
        "SELECT flag FROM member_flags WHERE member_id = ?", (member_id,)
    ).fetchall()]

    # Explicit flags
    if "flight_risk" in flags:
        signals.append("flight_risk flag set")
        risk_score += 30
    if "pip" in flags:
        signals.append("on PIP")
        risk_score += 20

    # Performance data (last 30 days), one entry per calendar day
    from ascend.snapshot_days import member_days
    snapshots = member_days(conn, member_id, thirty_days_ago)

    # The snapshot "score" is a visible-activity index (a weighted sum of
    # commits/PRs/issues), NOT a performance verdict. Prevention, multiplication,
    # and craft leave no countable artifact, so they register as LOW here. Every
    # signal derived from it is therefore an indicator that should route attention
    # ("investigate why"), never a conclusion. Risk weights are deliberately small.
    if snapshots:
        scores = [s["score"] or 0 for s in snapshots]
        avg_score = sum(scores) / len(scores)
        details["avg_activity_30d"] = round(avg_score, 1)

        # Multiplication: reviewing others' PRs and helping land others' commits
        # (co-authorship). Activity metrics tend to miss this kind of work — its
        # value lands in someone else's output, not in this member's own
        # commit/PR counts — so we surface it explicitly and let it explain a low
        # activity index rather than reading as underperformance.
        total_reviews = 0
        total_coauthored = 0
        for s in snapshots:
            m = s["metrics"]
            total_reviews += m.get("reviews_given", 0)
            total_coauthored += m.get("coauthored_commits", 0)
        total_multiplication = total_reviews + total_coauthored
        details["reviews_given_30d"] = total_reviews
        details["coauthored_commits_30d"] = total_coauthored
        details["multiplication_30d"] = total_multiplication

        # Low visible output — an indicator, not a verdict. If the person is doing
        # heavy multiplication, that explains the low index; surface it as
        # multiplication instead of flagging it as a risk.
        if avg_score < 3 and len(snapshots) >= 3:
            if total_multiplication >= 5:
                signals.append(
                    f"multiplication: {total_reviews} reviews + {total_coauthored} co-authored "
                    "commits on others' work in 30d — value lands in others' output, not this "
                    "member's activity index"
                )
            else:
                signals.append(
                    "low visible output: activity index avg < 3 over 30d — "
                    "investigate why (may be prevention/multiplication/illegible work)"
                )
                risk_score += 15

        # Declining trend
        if len(scores) >= 3:
            first_half = sum(scores[:len(scores) // 2]) / max(1, len(scores) // 2)
            second_half = sum(scores[len(scores) // 2:]) / max(1, len(scores) - len(scores) // 2)
            if first_half > 0 and second_half < first_half * 0.5:
                signals.append("declining visible activity: second half < 50% of first half — investigate why")
                risk_score += 10

        # Sustained high output — high activity is not burnout by itself; the real
        # signal is load vs. recharge, which lives in the 1:1, not the commit count.
        if avg_score > 40:
            signals.append(
                "sustained high visible output (avg > 40) — check load vs. recharge in 1:1; "
                "high output is not burnout by itself"
            )
            risk_score += 5

        # Overwork: high issues_in_progress
        # Averaged over the days that carry the reading; a day without it is
        # not a day with zero work in progress.
        wip = [
            s["metrics"]["issues_in_progress"] for s in snapshots
            if s["metrics"].get("issues_in_progress") is not None
        ]
        avg_wip = (sum(wip) / len(wip)) if wip else 0.0
        if avg_wip > 5:
            signals.append(f"high WIP: avg {avg_wip:.1f} issues in progress")
            risk_score += 10
            details["avg_wip"] = round(avg_wip, 1)
    else:
        # No countable activity. This is an indicator to look closer, not a
        # deficit — it is exactly what illegible/prevention work, or a data gap,
        # produces. Small weight; the answer is "investigate," not "underperformer."
        signals.append("no visible activity data in last 30 days — investigate why (illegible/prevention work, or a data gap)")
        risk_score += 5

    # Meeting freshness — INFORMATIONAL ONLY, never risk. At any real team size
    # the baseline 1:1 cadence may be monthly or longer, gaps are often
    # deliberate, and not every 1:1 is recorded here (recorded != occurred).
    # Treating a gap as risk manufactures false signal, so it lives in details
    # and adds zero risk_score.
    last_meeting = conn.execute(
        "SELECT date FROM meetings WHERE member_id = ? ORDER BY date DESC LIMIT 1",
        (member_id,),
    ).fetchone()
    if last_meeting:
        details["last_recorded_1on1"] = last_meeting["date"]
    else:
        details["last_recorded_1on1"] = "none on record (note: not all 1:1s are uploaded)"

    # Sentiment trend
    recent_meetings = conn.execute(
        """SELECT sentiment_score FROM meetings
           WHERE member_id = ? AND date >= ? AND sentiment_score IS NOT NULL
           ORDER BY date""",
        (member_id, thirty_days_ago),
    ).fetchall()
    if len(recent_meetings) >= 2:
        sentiments = [r["sentiment_score"] for r in recent_meetings]
        avg_sentiment = sum(sentiments) / len(sentiments)
        details["avg_sentiment_30d"] = round(avg_sentiment, 2)
        if avg_sentiment < 0.4:
            signals.append(f"low meeting sentiment: avg {avg_sentiment:.2f}")
            risk_score += 15
        if len(sentiments) >= 3 and sentiments[-1] < sentiments[0] - 0.2:
            signals.append("declining sentiment trend")
            risk_score += 10

    # Open items overload
    open_items_count = conn.execute(
        """SELECT COUNT(*) FROM meeting_items mi
           JOIN meetings m ON m.id = mi.meeting_id
           WHERE m.member_id = ? AND mi.status = 'open'""",
        (member_id,),
    ).fetchone()[0]
    if open_items_count > 10:
        signals.append(f"action item overload: {open_items_count} open items")
        risk_score += 10
        details["open_items"] = open_items_count

    # Bus factor: sole contributor (only person with snapshots in their team)
    if member.get("team_id"):
        team_members_with_data = conn.execute(
            """SELECT COUNT(DISTINCT ps.member_id)
               FROM performance_snapshots ps
               JOIN team_members tm ON tm.member_id = ps.member_id
               WHERE tm.team_id = ? AND ps.date >= ?""",
            (member["team_id"], thirty_days_ago),
        ).fetchone()[0]
        if team_members_with_data == 1:
            signals.append("bus factor: sole contributor with data on team")
            risk_score += 15

    # Cap at 100
    risk_score = min(risk_score, 100)

    return {
        "member": member["name"],
        "member_id": member_id,
        "risk_score": risk_score,
        "signals": signals,
        "details": details,
    }


# ---- Context Gathering ----

def _gather_full_context(member: dict, conn: sqlite3.Connection) -> str:
    """Gather comprehensive context about a member for LLM prompts."""
    parts = [f"Member: {member['name']}"]
    if member.get("title"):
        parts.append(f"Title: {member['title']}")
    if member.get("github"):
        parts.append(f"GitHub: {member['github']}")
    if member.get("email"):
        parts.append(f"Email: {member['email']}")

    # Flags
    flags = [r["flag"] for r in conn.execute(
        "SELECT flag FROM member_flags WHERE member_id = ?", (member["id"],)
    ).fetchall()]
    if flags:
        parts.append(f"Flags: {', '.join(flags)}")

    # Performance snapshots (the ten most recent days)
    from ascend.snapshot_days import latest_days
    snapshots = latest_days(conn, member["id"], 10)
    if snapshots:
        parts.append("\nPerformance snapshots:")
        for s in snapshots:
            metrics = s["metrics"]
            # Surface multiplication (reviews given / co-authored) — it is collected but was
            # previously dropped here, so the analysis never saw the work that lands in
            # others' output. Per ANALYSIS_STANDARD.md §1.B this is a decisive dimension.
            parts.append(
                f"  {s['date']}: score={s['score']}, "
                f"commits={metrics.get('commits_count', 0)}, "
                f"prs_merged={metrics.get('prs_merged', 0)}, "
                f"prs_opened={metrics.get('prs_opened', 0)}, "
                f"reviews_given={metrics.get('reviews_given', 0)}, "
                f"coauthored={metrics.get('coauthored_commits', 0)}, "
                f"issues_done={metrics.get('issues_completed', 0)}, "
                f"issues_wip={metrics.get('issues_in_progress', 0)}, "
                # Flow & quality (§1.C/§1.D). reopened = REPEATED FAILURES (heaviest).
                f"reopened={metrics.get('reopened', 0)}, "
                f"bug_share={metrics.get('bug_share', 0)}, "
                f"stale_hours={metrics.get('stale_hours', 0)}, "
                f"rotting_prs={metrics.get('rotting_prs', 0)}, "
                f"pr_cycle_p85h={metrics.get('pr_cycle_p85_hours', 0)}"
            )

    # Meetings
    meetings = conn.execute(
        """SELECT date, summary, sentiment_score FROM meetings
           WHERE member_id = ? ORDER BY date DESC LIMIT 5""",
        (member["id"],),
    ).fetchall()
    if meetings:
        parts.append("\nRecent meetings:")
        for mtg in meetings:
            parts.append(f"  {mtg['date']} (sentiment: {mtg['sentiment_score'] or '?'})")
            if mtg["summary"]:
                parts.append(f"    {mtg['summary'][:300]}")

    # Open items
    items = conn.execute(
        """SELECT mi.kind, mi.content FROM meeting_items mi
           JOIN meetings m ON m.id = mi.meeting_id
           WHERE m.member_id = ? AND mi.status = 'open'
           ORDER BY mi.created_at DESC LIMIT 10""",
        (member["id"],),
    ).fetchall()
    if items:
        parts.append("\nOpen action items:")
        for item in items:
            parts.append(f"  - [{item['kind']}] {item['content']}")

    # Goals
    goals = conn.execute(
        "SELECT type, title, current_value, target_value, status FROM goals WHERE member_id = ? ORDER BY id",
        (member["id"],),
    ).fetchall()
    if goals:
        parts.append("\nGoals:")
        for g in goals:
            progress = ""
            if g["target_value"]:
                progress = f" ({g['current_value'] or 0}/{g['target_value']})"
            parts.append(f"  - [{g['type']}] {g['title']}{progress} [{g['status']}]")

    # Coaching entries
    entries = conn.execute(
        "SELECT kind, content, created_at FROM coaching_entries WHERE member_id = ? ORDER BY created_at DESC LIMIT 5",
        (member["id"],),
    ).fetchall()
    if entries:
        parts.append("\nCoaching history:")
        for e in entries:
            parts.append(f"  [{e['kind']}] {e['created_at']}: {e['content'][:200]}")

    return "\n".join(parts)


# ---- Coach: Outliers (ANALYSIS_STANDARD.md §0.5 — Mirror, not Frame) ----
#
# This command surfaces cohort-relative ANOMALIES-TO-INVESTIGATE. It deliberately does
# NOT produce a ranked / positional "bottom-N" list (forbidden by §0.5). Every flag ships
# with candidate explanations — including the exonerating §1.D controls — and a pointer to
# the investigation that must precede any consequential action (§8).

# Compiled once at import (not per call). Roman-numeral product-engineer levels (PE II).
_ROMAN_RE = re.compile(r"\b([ivx]{1,4})\b", re.IGNORECASE)
_LADDER_BANDS = ("principal", "staff", "senior", "junior", "intern", "lead")


def _parse_level(title: Optional[str]) -> str:
    """Best-effort ladder-band extraction from a free-text title.

    Returns a normalized band string for cohorting, or 'unknown'. Unknown level means
    the member is compared only within tenure/criticality — never silently mis-banded.
    """
    if not title:
        return "unknown"
    t = title.lower()
    band = []
    for kw in _LADDER_BANDS:
        if kw in t:
            band.append(kw)
            break
    m = _ROMAN_RE.search(t)
    if m and ("engineer" in t or "pe" in t):
        band.append(m.group(1))
    return "-".join(band) if band else "unknown"


def _member_criticality(conn: sqlite3.Connection, member_id: int) -> Optional[str]:
    """Read an explicit 'criticality:<class>' member flag if present.

    Returns the class (critical/high/standard/low) or None. None is honest 'unknown'
    per §0.4 — the §1.D blast-radius control then degrades to a caveat rather than a
    fabricated value.
    """
    rows = conn.execute(
        "SELECT flag FROM member_flags WHERE member_id = ?", (member_id,)
    ).fetchall()
    for r in rows:
        flag = (r["flag"] or "").lower()
        if flag.startswith("criticality:"):
            return flag.split(":", 1)[1].strip() or None
    return None


class _AnalysisWindow(NamedTuple):
    """Inclusive workspace dates and the instant the first day begins."""

    from_date: str
    to_date: str | None = None
    since: datetime | None = None


def _has_sync_gap(
    conn: sqlite3.Connection, snapshots: list[dict], window: _AnalysisWindow,
) -> bool:
    """Check for holes between the member's recorded sync spans, including backfills."""
    from ascend.sync_windows import Window, subtract
    from ascend.worktime import parse_instant

    spans = []
    for row in snapshots:
        if row["source"] != "sync":
            continue
        start, end = row.get("window_start"), row.get("window_end")
        if start is None and end is None:
            continue  # Legacy snapshots have counters but no recorded span.
        since, until = parse_instant(start), parse_instant(end)
        if since is None or until is None or since >= until:
            return True
        spans.append(Window(since=since, until=until))

    if not spans:
        return False
    first = min(span.since for span in spans)
    if window.since is not None and first > window.since:
        # An earlier sync establishes a gap at the start of the report. A
        # member's first ever sync may legitimately start partway through a day.
        previous = conn.execute(
            """SELECT 1 FROM performance_snapshots
               WHERE member_id = ? AND source = 'sync' AND date < ?
                 AND window_start IS NOT NULL AND window_end IS NOT NULL LIMIT 1""",
            (snapshots[0]["member_id"], window.from_date),
        ).fetchone()
        if previous:
            return True
    period = Window(since=first, until=max(span.until for span in spans))
    return bool(subtract(period, spans))


def _snapshot_count(value: Any) -> int | None:
    """Keep whole counts additive even when a slice stores a JSON float."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and value >= 0 else None


def _pair_bug_counts(metrics: dict) -> None:
    """Keep each slice's bugs and touched issues together when rebuilding a day."""
    from ascend.analysis.peer_comparison import _measurement

    if "issues_touched" not in metrics:
        metrics.pop("bug_issues", None)
        return
    bugs = _snapshot_count(metrics.get("bug_issues"))
    if "bug_issues" not in metrics and _measurement(metrics.get("bug_share")) == 0:
        bugs = 0  # Sparse snapshots can report a measured zero directly.
    if bugs is None or bugs > metrics["issues_touched"]:
        metrics["issues_touched"] = 0
        bugs = 0
    metrics["bug_issues"] = bugs


def _analysis_days(
    conn: sqlite3.Connection, member_id: int, window: _AnalysisWindow,
) -> tuple[list[dict], int | None, str | None, set[str]]:
    """Return days, approval evidence and dimensions with incomplete coverage."""
    from ascend.analysis.peer_comparison import _measurement
    from ascend.snapshot_days import _parsed, merge_days

    # Check each slice before collapsing days. One slice's counter can otherwise
    # hide a missing counter on another slice of the same day (§10.3).
    snapshots = []
    unapproved: int | None = 0
    gap = None
    missing: set[str] = set()
    # SELECT * also works on older, read-only schemas without window columns.
    for row in conn.execute(
        """SELECT * FROM performance_snapshots
           WHERE member_id = ? AND date >= ? AND (? IS NULL OR date <= ?)
           ORDER BY date, id""",
        (member_id, window.from_date, window.to_date, window.to_date),
    ):
        metrics = _parsed(row["metrics"])
        merged = metrics.get("prs_merged")
        without = metrics.pop("prs_merged_without_human_approval", None)
        sources = metrics.get("source_availability")
        if not isinstance(sources, dict):
            sources = {}
        if sources.get("github") != "observed":
            gap = "GitHub approval evidence missing or unobserved"
            missing.update((
                "merges_per_week", "reviews_given", "stale_hours", "pr_cycle_p85_hours",
            ))
        elif type(merged) is not int or merged < 0:
            gap = gap or "missing or invalid merge count"
            missing.add("merges_per_week")
        elif type(without) is not int or not 0 <= without <= merged:
            unapproved = None
        elif unapproved is not None:
            unapproved += without
        if sources.get("linear") != "observed":
            missing.update(("reopened", "bug_share"))
        for key in ("reviews_given", "reopened"):
            count = metrics.get(key)
            if type(count) is not int or count < 0:
                missing.add(key)
            if key in metrics and type(count) not in (int, float):
                metrics[key] = 0
        # Normalize after checking approval evidence. Keep an explicit null
        # touched count present so it can't fall back to completed issues.
        for key in ("prs_merged", "issues_completed", "issues_touched"):
            if key in metrics:
                metrics[key] = _snapshot_count(metrics[key]) or 0

        # A split day recomputes the percentile before we check for a measured zero.
        if "pr_cycle_hours" in metrics:
            samples = metrics["pr_cycle_hours"]
            if not isinstance(samples, list):
                samples = []
            metrics["pr_cycle_hours"] = [
                hours for hours in map(_measurement, samples) if hours is not None and hours >= 0
            ]
        # With no ingredients, merge_days defaults an all-null reading to zero.
        for key in ("pr_cycle_p85_hours", "bug_share"):
            if metrics.get(key) is None:
                metrics.pop(key, None)
        snapshots.append({**row, "metrics": metrics})

    if not snapshots:
        return [], None, "no snapshot data in window", missing
    if _has_sync_gap(conn, snapshots, window):
        gap = gap or "gap in GitHub sync coverage"
        missing.update((
            "merges_per_week", "reviews_given", "reopened", "pr_cycle_p85_hours", "bug_share",
        ))
    # A single snapshot carries its share directly, independent of bug_issues.
    slices = Counter(snapshot["date"] for snapshot in snapshots)
    for snapshot in snapshots:
        if slices[snapshot["date"]] > 1:
            _pair_bug_counts(snapshot["metrics"])
    return merge_days(snapshots), None if gap else unapproved, gap, missing


def _observed_zero(metrics: dict, key: str) -> bool:
    """Distinguish a measured zero from an empty day's default reading."""
    sources = metrics.get("source_availability")
    source = "linear" if key == "bug_share" else "github"
    if not isinstance(sources, dict) or sources.get(source) != "observed":
        return False
    # Older snapshots used completed issues and did not store cycle samples.
    if key == "bug_share":
        count = metrics.get("issues_touched", metrics.get("issues_completed"))
    elif key == "pr_cycle_p85_hours":
        if "pr_cycle_hours" in metrics:
            return bool(metrics["pr_cycle_hours"])
        count = metrics.get("prs_merged")
    else:
        return True  # Stale hours can be zero even with no open PRs.
    return type(count) is int and count > 0


def _aggregate_member_metrics(
    conn: sqlite3.Connection, member_id: int, days: int, *, window: _AnalysisWindow | None = None,
) -> dict:
    """Aggregate a member's snapshots over the window into one metrics dict.

    Sums event-style signals (reopened, merges, commits, reviews); averages rate/latency
    signals (stale_hours, cycle p85, bug_share) over the days that carry them.

    The report fixes the last workspace day once for all members. Outlier
    analysis keeps its existing open-ended lookback. Rows for one day are
    read as one day.
    """
    from ascend.analysis.peer_comparison import _measurement
    from ascend.worktime import days_ago

    for_report = window is not None
    if window is None:
        window = _AnalysisWindow(days_ago(days - 1, load_config()))
    rows, unapproved, gap, missing = _analysis_days(conn, member_id, window)

    agg: dict[str, Any] = {
        "reopened": 0, "prs_merged": 0, "commits": 0, "reviews_given": 0,
        "coauthored_commits": 0, "issues_completed": 0,
    }
    readings: dict[str, list[float]] = {
        "pr_cycle_p85_hours": [], "stale_hours": [], "bug_share": [],
    }
    for row in rows:
        m = row["metrics"]
        agg["reopened"] += m.get("reopened", 0) or 0
        agg["prs_merged"] += m.get("prs_merged", 0) or 0
        agg["commits"] += m.get("commits_count", 0) or 0
        agg["reviews_given"] += m.get("reviews_given", 0) or 0
        agg["coauthored_commits"] += m.get("coauthored_commits", 0) or 0
        agg["issues_completed"] += m.get("issues_completed", 0) or 0
        for key, values in readings.items():
            if for_report:
                value = _measurement(m.get(key))
                if value is not None and (value != 0 or _observed_zero(m, key)):
                    values.append(value)
            elif m.get(key):
                # Outliers retain their existing nonzero daily averages.
                values.append(float(m[key]))

    merged = agg["prs_merged"]
    if gap is None and not merged:
        gap = "no merges in window"
    if gap is None and unapproved is None:
        gap = "missing or invalid human approval counts"
    approved = merged - unapproved if unapproved is not None else None
    agg["prs_merged_with_human_approval"] = approved
    agg["prs_merged_without_human_approval"] = unapproved
    agg["human_review_rate"] = approved / merged if approved is not None and merged else None
    agg["human_review_rate_reason"] = gap

    weeks = max(days / 7.0, 1e-9)
    agg["merges_per_week"] = agg["prs_merged"] / weeks
    for key, values in readings.items():
        agg[key] = sum(values) / len(values) if values else 0.0
        if not values:
            missing.add(key)
    agg["snapshots"] = len(rows)
    if for_report:
        # Keep individual totals even when only part of the period was observed.
        agg["measurements"] = {
            key: agg[key] if rows and key not in missing else None
            for _, key, _ in _ANALYSIS_DIMENSIONS
        }
    return agg


# Dimension specs per ANALYSIS_STANDARD §1/§2. repeated_failures is the heaviest-weighted
# signal; catchable_errors is intentionally ABSENT (not yet collected) and is reported as a
# data gap by the command rather than proxied (§0.4).
def _dimension_specs():
    from ascend.analysis.outliers import DimensionSpec
    return [
        DimensionSpec("repeated_failures", "reopened", "high_bad", threshold_sd=2.0),
        DimensionSpec("languishing_prs", "stale_hours", "high_bad", threshold_sd=2.0),
        DimensionSpec("slow_cycle", "pr_cycle_p85_hours", "high_bad", threshold_sd=2.0),
        DimensionSpec("low_output", "merges_per_week", "low_bad", threshold_sd=2.0),
        DimensionSpec("bug_heavy", "bug_share", "high_bad", threshold_sd=2.0),
    ]


def cmd_coach_outliers(args: argparse.Namespace) -> None:
    """Surface cohort-relative anomalies-to-investigate (§0.5). NOT a ranking."""
    from ascend.analysis.cohorts import criticality_class  # noqa: F401 (future use)
    from ascend.analysis.outliers import detect_outliers
    from ascend.analysis import investigation as inv
    from ascend.integrations.github import first_commit_date, tenure_weeks

    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    days = getattr(args, "days", None) or 90
    config = load_config()

    inv.ensure_tables(conn)

    members = [dict(r) for r in conn.execute(
        "SELECT * FROM members WHERE status = 'active'"
    ).fetchall()]

    member_metrics: list[dict] = []
    data_gaps = {"tenure_unknown": 0, "criticality_unknown": 0}
    for m in members:
        agg = _aggregate_member_metrics(conn, m["id"], days)
        if agg["snapshots"] == 0:
            continue  # no data — cannot compare; excluded, not flagged (§0.4)
        tw = None
        try:
            fcd = first_commit_date(
                m.get("github") or "", str(config.repos_dir),
                email=m.get("email"), personal_email=m.get("personal_email"),
            )
            tw = tenure_weeks(fcd)
        except Exception:
            tw = None
        if tw is None:
            data_gaps["tenure_unknown"] += 1
        crit = _member_criticality(conn, m["id"])
        if crit is None:
            data_gaps["criticality_unknown"] += 1
        member_metrics.append({
            "member_id": m["id"],
            "name": m["name"],
            "level": _parse_level(m.get("title")),
            "tenure_weeks": tw,
            "criticality": crit,
            "novelty": 0.0,  # not yet collected — §1.D novelty control reads as inactive
            **{k: agg[k] for k in (
                "reopened", "stale_hours", "pr_cycle_p85_hours",
                "merges_per_week", "bug_share",
            )},
        })

    specs = _dimension_specs()
    flags = detect_outliers(member_metrics, specs)

    # Persist each flag as an open hypothesis (§8) so it can be investigated.
    period = f"last_{days}d"
    for f in flags:
        try:
            fid = inv.record_flag(
                conn,
                member_id=f["member_id"],
                dimension=f["dimension"], period=period, cohort_key=f.get("cohort_key"),
                value=f.get("value"), cohort_median=f.get("cohort_median"),
                cohort_sd=f.get("cohort_sd"), z_score=f.get("z_score"),
                explanations=f.get("explanations"),
            )
            f["flag_id"] = fid
        except Exception:
            f["flag_id"] = None

    conn.close()
    log_operation("coach outliers", args={"days": days, "flags": len(flags)})

    result = {
        "period": period,
        "members_analyzed": len(member_metrics),
        "anomalies": flags,
        "data_gaps": data_gaps,
        "catchable_errors": "not collected — data gap per §0.4/§7; not proxied.",
        "note": "One optional lens: engineers >2 SD from their cohort norm, with context "
                "(incl. reasons the gap may be benign). Full picture: `report-analysis`.",
    }

    if json_mode:
        render_output(result, json_mode=True, copy=copy)
        return

    if not flags:
        render_output(
            f"# Cohort outliers — {period}\n\nNo engineers cross the 2 SD bar "
            f"({len(member_metrics)} analyzed) — not that everyone is 'fine'; this is just "
            f"one lens. For the full per-engineer picture, use `report-analysis`.", copy=copy
        )
        return

    parts = [f"# Cohort outliers — {period}"]
    parts.append(
        "An optional lens: engineers >2 SD from their level/tenure/criticality cohort on a "
        "dimension, each with context (including reasons the gap may be benign). For the full "
        "per-engineer picture, use `report-analysis`.\n"
    )
    parts.append(f"Members analyzed: {len(member_metrics)}  |  Flags: {len(flags)}")
    parts.append(
        f"Data gaps: tenure unknown for {data_gaps['tenure_unknown']}, "
        f"criticality unknown for {data_gaps['criticality_unknown']}. "
        "Catchable-errors dimension: NOT collected (not proxied, per §0.4).\n"
    )
    # Group by dimension; within, order is incidental (no positional meaning).
    by_dim: dict[str, list] = {}
    for f in flags:
        by_dim.setdefault(f["dimension"], []).append(f)
    # repeated_failures first only because it is the heaviest-weighted DIMENSION, not a rank.
    dim_order = ["repeated_failures", "bug_heavy", "languishing_prs", "slow_cycle", "low_output"]
    for dim in sorted(by_dim, key=lambda d: dim_order.index(d) if d in dim_order else 99):
        parts.append(f"\n## {dim} ({len(by_dim[dim])})")
        for f in by_dim[dim]:
            fid = f.get("flag_id")
            name = _analysis_name(str(f["member"]))
            parts.append(
                f"\n**{name} (ID {f['member_id']})** — "
                f"value {f['value']:.2f} vs cohort median "
                f"{f.get('cohort_median', 0):.2f} (z={f.get('z_score', 0):+.1f}, "
                f"{f.get('severity', 'watch')}; cohort `{f.get('cohort_key')}`, "
                f"n={f.get('cohort_n')}){f' — flag #{fid}' if fid else ''}"
            )
            for ex in f.get("explanations", []):
                tag = "EXONERATES" if ex.get("exonerating") else "concern"
                parts.append(f"  - [{tag}] {ex.get('label')}: {ex.get('rationale')}")
            if fid:
                parts.append(
                    f"  (optional — log what you find: "
                    f"`ascend coach-investigate {fid} --why ... --verdict ...`)"
                )
    render_output("\n".join(parts), copy=copy)


def cmd_coach_investigate(args: argparse.Namespace) -> None:
    """Record an investigation against a flag (§8 — the Mirror's teeth)."""
    from ascend.analysis import investigation as inv

    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    inv.ensure_tables(conn)

    valid = (getattr(args, "valid", "yes") or "yes").lower() in ("yes", "y", "true", "1")
    try:
        iid = inv.record_investigation(
            conn,
            flag_id=args.flag_id,
            why=args.why,
            comparison_valid=valid,
            what_would_change=getattr(args, "what_would_change", None),
            verdict=args.verdict,
            investigated_by=getattr(args, "by", None) or "manager",
        )
    except ValueError as e:
        conn.close()
        render_output({"error": str(e)}, json_mode=True)
        return

    conn.close()
    log_operation("coach investigate", args={"flag_id": args.flag_id, "verdict": args.verdict})
    result = {"investigation_id": iid, "flag_id": args.flag_id, "verdict": args.verdict}
    if json_mode:
        render_output(result, json_mode=True)
    else:
        render_output(
            f"Investigation #{iid} recorded for flag #{args.flag_id} "
            f"(verdict: {args.verdict}). Flag status -> investigated."
        )


def cmd_coach_audit(args: argparse.Namespace) -> None:
    """Misfire audit (§9) — keep the metric honest; demote dimensions >30% misfire."""
    from ascend.analysis import investigation as inv

    conn = _get_conn()
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    inv.ensure_tables(conn)

    audit = inv.misfire_audit(conn, since=getattr(args, "since", None))
    conn.close()
    log_operation("coach audit")

    result = {"misfire_audit": audit}
    if json_mode:
        render_output(result, json_mode=True, copy=copy)
        return

    parts = ["# Analysis self-accuracy audit (§9)"]
    parts.append(
        "How often did flagged anomalies turn out to be noise (per logged investigations)? "
        "This audits the analysis itself — a dimension that misfires too often isn't earning "
        f"its keep. Threshold: misfire rate > {audit.get('threshold', 0.30)}.\n"
    )
    per_dim = audit.get("dimensions", audit) if isinstance(audit, dict) else {}
    if isinstance(per_dim, dict) and per_dim:
        for dim, stats in per_dim.items():
            if not isinstance(stats, dict):
                continue
            rec = stats.get("recommendation", "")
            parts.append(
                f"- **{dim}**: {stats.get('misfires', 0)}/{stats.get('investigated', 0)} "
                f"misfires (rate {stats.get('misfire_rate', 0):.0%}) {('-> ' + rec) if rec else ''}"
            )
    else:
        parts.append("_No investigated flags yet — nothing to audit._")
    render_output("\n".join(parts), copy=copy)


# ---- Analysis for all (ANALYSIS_STANDARD.md §0.5) ----
#
# The primary surface: comprehensive, honest analysis for EVERY engineer — output,
# multiplication, flow, quality, and the industry frameworks — each shown both in absolute
# terms and relative to the member's level/tenure/criticality cohort. It presents the full
# multi-dimensional picture and is agnostic about how the reader uses it. The analytical
# controls (cohort normalization, surfacing illegible/multiplication work, data-gap honesty,
# CFR-demotion) are here to keep the analysis TRUE, not to police usage.

# Dimensions shown per engineer with cohort-relative standing. (name, metric_key, lower_is_better)
_ANALYSIS_DIMENSIONS = [
    ("merges_per_week", "merges_per_week", False),
    ("reviews_given", "reviews_given", False),
    ("human_review_rate", "human_review_rate", False),
    ("reopened", "reopened", True),
    ("bug_share", "bug_share", True),
    ("stale_hours", "stale_hours", True),
    ("pr_cycle_p85_hours", "pr_cycle_p85_hours", True),
]


def _fw_metrics(agg: dict, days: int) -> dict:
    """Map an aggregate into the metrics dict the frameworks module expects."""
    return {
        "commits_count": agg.get("commits", 0),
        "prs_merged": agg.get("prs_merged", 0),
        "issues_completed": agg.get("issues_completed", 0),
        "reviews_given": agg.get("reviews_given", 0),
        "coauthored_commits": agg.get("coauthored_commits", 0),
        "reopened": agg.get("reopened", 0),
        "bug_share": agg.get("bug_share", 0.0),
        "stale_hours": agg.get("stale_hours", 0.0),
        "pr_cycle_p85_hours": agg.get("pr_cycle_p85_hours", 0.0),
        "period_days": days,
    }


def _analysis_name(name: str) -> str:
    """Keep a roster name on one line and literal in Markdown."""
    name = " ".join(name.splitlines()).replace("\t", " ")
    return re.sub(r"([\\|`*_~\[\]<>]|&(?=#?\w+;))", r"\\\1", name)


def _human_review_table(profiles: list[dict]) -> str:
    """Show the observed approval breakdown separately from reviews given."""
    rows = []
    for p in profiles:
        metrics = p["metrics"]
        merged = metrics["prs_merged"]
        approved = metrics["prs_merged_with_human_approval"]
        unapproved = metrics["prs_merged_without_human_approval"]
        rate = metrics["human_review_rate"]
        standing = p.get("standing", {}).get("human_review_rate")
        if rate is None:
            display = f"unavailable ({p['human_review_rate_reason']})"
        elif approved and rate < 0.01:
            display = "<1%"
        elif unapproved and rate > 0.99:
            display = ">99%"
        else:
            display = f"{rate:.0%}"
        rows.append([
            _analysis_name(p["member"]),
            str(merged) if merged or approved is not None else "—",
            str(approved) if approved is not None else "—",
            str(unapproved) if unapproved is not None else "—",
            f"{standing:+.2f}" if standing is not None else "—",
            display,
        ])
    return format_table(
        ["Engineer", "Merged", "Approved", "Unapproved", "Cohort z", "Rate"], rows,
    )


def _analysis_profiles(
    conn: sqlite3.Connection, args: argparse.Namespace, days: int,
) -> tuple[list[dict], dict[int, dict]]:
    """Read the full roster and the profiles to display from a single snapshot."""
    from ascend.analysis.cohorts import cohort_key
    from ascend.analysis.peer_comparison import _CURRENT_STATUSES
    from ascend.integrations.frameworks import frameworks_report
    from ascend.integrations.github import first_commit_date, tenure_weeks
    from ascend.worktime import day_start, today, workspace_zone

    only_member = (getattr(args, "member", None) or "").lower()
    only_team = getattr(args, "team", None)
    config = load_config()

    end = today(config)
    try:
        start = end - timedelta(days=days - 1)
    except OverflowError:  # A lookback beyond the calendar, as in worktime.days_ago.
        start = date.min
    since = day_start(start, workspace_zone(config)) if start > date.min else None
    window = _AnalysisWindow(start.isoformat(), end.isoformat(), since)

    if not conn.in_transaction:
        conn.execute("BEGIN")

    roster: list[dict] = []
    visible: dict[int, dict] = {}
    for row in conn.execute("SELECT * FROM members"):
        m = dict(row)
        profile = {"member_id": m["id"], "member": m["name"], "title": m.get("title")}
        # Keep private status text off displayed profiles. A non-current member
        # needs only roster fields for the helper to explain the exclusion.
        peer = {**profile, "status": m.get("status"), "role": m.get("role"), "metrics": {}}
        roster.append(peer)
        if (m.get("status") or "").strip().lower() not in _CURRENT_STATUSES:
            continue

        agg = _aggregate_member_metrics(conn, m["id"], days, window=window)
        tw = None
        try:
            fcd = first_commit_date(
                m.get("github") or "", str(config.repos_dir),
                email=m.get("email"), personal_email=m.get("personal_email"),
            )
            tw = tenure_weeks(fcd)
        except Exception:
            tw = None
        crit = _member_criticality(conn, m["id"])
        level = _parse_level(m.get("title"))
        profile.update(
            level=level, tenure_weeks=tw, criticality=crit, has_data=agg["snapshots"] > 0,
        )
        peer.update(profile, metrics=agg["measurements"])

        # Current members keep their individual results even when excluded from comparison.
        if only_member and not (
            only_member in (m["name"] or "").lower()
            or only_member == str(m["id"])
            or only_member == (m.get("github") or "").lower()
        ):
            continue
        if only_team and "team_id" in m and str(m["team_id"]) != str(only_team):
            continue
        visible[m["id"]] = {
            **profile,
            "cohort": cohort_key(level, tw, crit),
            "metrics": {
                "merges_per_week": agg.get("merges_per_week", 0.0),
                "reviews_given": agg.get("reviews_given", 0),
                "reopened": agg.get("reopened", 0),
                "bug_share": agg.get("bug_share", 0.0),
                "stale_hours": agg.get("stale_hours", 0.0),
                "pr_cycle_p85_hours": agg.get("pr_cycle_p85_hours", 0.0),
                "commits": agg.get("commits", 0),
                "prs_merged": agg.get("prs_merged", 0),
                "prs_merged_with_human_approval": agg["prs_merged_with_human_approval"],
                "prs_merged_without_human_approval": agg["prs_merged_without_human_approval"],
                "human_review_rate": agg["human_review_rate"],
            },
            "human_review_rate_reason": agg["human_review_rate_reason"],
            "frameworks": frameworks_report(_fw_metrics(agg, days), period_days=days),
        }

    return roster, visible


def _analysis_standings(roster: list[dict], visible: dict[int, dict]) -> dict:
    """Attach comparisons to the displayed profiles and return full-roster eligibility."""
    from ascend.analysis.peer_comparison import compare_peers

    # Eligibility is roster-wide. The number measured and any gap depend on the metric.
    visible_ids = set(visible)
    scope = {}
    for dim, key, _ in _ANALYSIS_DIMENSIONS:
        values = {p["member_id"]: p["metrics"].get(key) for p in roster}
        peers = compare_peers(roster, values, visible_ids)
        if not scope:
            scope["eligible_member_ids"] = peers["eligible_member_ids"]
            scope["exclusions"] = peers["exclusions"]
        for row in peers["comparisons"]:
            p = visible[row["member_id"]]
            p["tenure_unknown"] = row["tenure_unknown"]
            p.setdefault("comparisons", {})[dim] = {
                "cohort_n": row["cohort_n"], "gap": row["gap"],
            }
            if row["z_score"] is not None:
                p.setdefault("standing", {})[dim] = row["z_score"]

    reasons = {e["member_id"]: e["reason"] for e in scope["exclusions"]}
    for member_id, p in visible.items():
        p["comparison_eligible"] = member_id not in reasons
        p["exclusion_reason"] = reasons.get(member_id)
    return scope


def _peer_comparison_summary(profiles: list[dict], scope: dict) -> str:
    """Group dimensions with the same measured count and gap for each engineer."""
    eligible = ", ".join(map(str, scope["eligible_member_ids"])) or "none"
    lines = [f"Eligible member IDs across the full roster — {eligible}"]
    for excluded in scope["exclusions"]:
        name = _analysis_name(excluded["member"])
        reason = excluded["reason"].replace("_", " ")
        lines.append(f"- {name} (ID {excluded['member_id']}) — excluded ({reason})")

    lines.append("\nCohort size (n) counts measured members, including the subject when measured.")
    for p in profiles:
        name = _analysis_name(p["member"])
        groups: dict[tuple[int, str | None], list[str]] = {}
        for dim, comparison in p.get("comparisons", {}).items():
            gap = comparison["gap"]
            label = dim.replace("_", " ")
            if gap is None:
                label += f" {p['standing'][dim]:+.2f}"
            groups.setdefault((comparison["cohort_n"], gap), []).append(label)
        for (n, gap), labels in groups.items():
            detail = gap.replace("_", " ") if gap else "cohort z"
            lines.append(
                f"- {name} (ID {p['member_id']}) — {detail} (n={n}) — {', '.join(labels)}"
            )
    return "\n".join(lines)


def cmd_report_analysis(args: argparse.Namespace) -> None:
    """Comprehensive analysis for every engineer, with cohort-relative standing (§0.5)."""
    json_mode = getattr(args, "json", False)
    copy = getattr(args, "copy", False)
    days = getattr(args, "days", None) or 90
    sort_key = getattr(args, "sort", None) or "name"
    with closing(_get_conn()) as conn:
        roster, visible = _analysis_profiles(conn, args, days)

    scope = _analysis_standings(roster, visible)
    profiles = list(visible.values())

    # Sorting is a convenience for the reader; it carries no verdict.
    def _sort_val(p):
        if sort_key in ("name",):
            return (p["member"] or "").lower()
        if sort_key in p["metrics"]:
            value = p["metrics"][sort_key]
            return -value if value is not None else float("inf")
        return (p["member"] or "").lower()
    profiles.sort(key=_sort_val)

    log_operation("report analysis", args={"days": days, "members": len(profiles)})

    result = {
        "period": f"last_{days}d",
        "engineers": profiles,
        **scope,
        "note": "Comprehensive analysis for every engineer. Metrics shown absolute and "
                "cohort-relative (z within level/tenure/criticality). cohort_n counts eligible "
                "members measured for that metric before filtering, including the subject "
                "when measured. catchable-errors is not collected (data gap, not proxied). "
                "Human review rate is the share of merged PRs with human approval observed "
                "at collection.",
    }
    if json_mode:
        render_output(result, json_mode=True, copy=copy)
        return

    parts = [f"# Engineering analysis — every engineer · last {days}d (sorted by {sort_key})"]
    parts.append(
        "Per-engineer, all dimensions, absolute + cohort-relative (z within "
        "level/tenure/criticality). `*`=|z|>2 vs cohort. catchable-errors: not collected.\n"
    )
    names = [_analysis_name(p["member"]) for p in profiles]
    width = max(22, max(map(len, names), default=0) + 1)
    header = (f"{'Engineer':<{width}}{'Level':<10}{'Ten':>4}{'Mrg/wk':>7}{'Rev':>5}"
              f"{'Reopen':>7}{'Bug%':>6}{'Stale':>7}{'Cyc85':>7}")
    parts.append(header)
    parts.append("-" * len(header))
    for p, name in zip(profiles, names):
        if not p["has_data"]:
            parts.append(f"{name:<{width}}{p['level'][:9]:<10}  — no snapshot data in window")
            continue
        mk = p["metrics"]
        st = p.get("standing", {})

        def mark(dim, val, fmt):
            s = "*" if abs(st.get(dim, 0)) > 2 else " "
            return f"{fmt.format(val)}{s}"
        tw = f"{p['tenure_weeks']:.0f}" if p["tenure_weeks"] is not None else "?"
        parts.append(
            f"{name:<{width}}{p['level'][:9]:<10}{tw:>4}"
            f"{mark('merges_per_week', mk['merges_per_week'], '{:.1f}'):>7}"
            f"{mark('reviews_given', mk['reviews_given'], '{:.0f}'):>5}"
            f"{mark('reopened', mk['reopened'], '{:.0f}'):>7}"
            f"{mark('bug_share', mk['bug_share']*100, '{:.0f}'):>6}"
            f"{mark('stale_hours', mk['stale_hours'], '{:.0f}'):>7}"
            f"{mark('pr_cycle_p85_hours', mk['pr_cycle_p85_hours'], '{:.0f}'):>7}"
        )
    parts.append("\n## Human review rate")
    parts.append(
        "Share of merged PRs with human approval observed at collection. "
        "Cohort z requires at least two measured rates. Rev above counts reviews given.\n"
    )
    parts.append(_human_review_table(profiles))
    parts.append("\n## Peer comparisons")
    parts.append(_peer_comparison_summary(profiles, scope))

    with_data = sum(p["has_data"] for p in profiles)
    parts.append(
        f"\n{with_data}/{len(profiles)} engineers with data. "
        "DORA/SPACE/DX Core 4 per engineer available via --json. "
        "Read it however you like — this is analysis, not a verdict."
    )
    render_output("\n".join(parts), copy=copy)
