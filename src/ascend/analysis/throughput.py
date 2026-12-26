"""Descriptive counts from authored PR events on completed local dates."""

import json
import re
import subprocess
import time as clock
from email.utils import parsedate_to_datetime
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo


FIELDS = """qualifying_days qualifying_prs mean_per_coding_day median_per_coding_day
active_days functional_prs mean_per_active_day scheduled_days scheduled_functional_prs
mean_per_scheduled_workday off_schedule_functional_prs""".split()


def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("timestamp requires an offset")
    return parsed.astimezone(UTC)


def report_window(days, timezone, as_of=None):
    """Return (as_of, dates, start, end) for the completed timezone-local days before as_of.

    `start` is local midnight of the first date and `end` local midnight of the as_of date,
    both in UTC; the window is start <= t < end, so the partial current day is excluded.
    """
    zone = ZoneInfo(timezone)
    moment = instant(as_of) if as_of else datetime.now(UTC)
    today = moment.astimezone(zone).date()
    dates = [today - timedelta(days=offset) for offset in range(days, 0, -1)]
    start, end = [datetime.combine(day, time.min, zone).astimezone(UTC) for day in (dates[0], today)]
    return moment, dates, start, end


def classify(event):
    title = event.get("title", "").strip()
    labels = event.get("labels") or []
    markers = {"mechanical", "mechanical-rollout", "mechanical rollout", "mechanical_rollout"}
    tags = {str(label.get("name", "") if isinstance(label, dict) else label).lower()
            for label in labels if isinstance(label, (dict, str))}
    if (event.get("mechanical_rollout") is True or event.get("classification") in markers
            or tags & markers or re.search(r"\[mechanical(?:[ _-]rollout)?\]", title, re.I)
            or re.match(r"^(?:(?:\[[^\]]+\]|[\w.-]+(?:\([^)]*\))?:)\s*)*mechanical[ -]rollout\b", title, re.I)):
        return "excluded", "explicit_mechanical"
    files = event.get("changed_files")
    if not isinstance(files, list) or not files or not all(isinstance(path, str) and path for path in files):
        return "ambiguous", "missing_file_evidence"
    unknown = False
    for filename in files:
        path = Path(filename.lower())
        if (path.is_absolute() or ".." in path.parts or set(path.parts) & {"generated", "gen", "dist", "vendor"}
                or re.search(r"([._-](generated|gen)\.|\.pb\.go$|\.min\.js$)", path.name)):
            unknown = True
            continue
        if (path.parts[:2] == (".github", "workflows") or path.name in {
                "dependabot.yml", "dependabot.yaml", "renovate.json", "renovate.json5", ".gitlab-ci.yml"}
                or ".circleci" in path.parts):
            continue
        if (set(path.parts) & {"docs", "tests", "test", "__tests__", "spec", ".changeset", "releases"}
                or path.suffix in {".md", ".rst", ".lock"}
                or re.search(r"(^test_|[._-](test|spec)\.|^requirements.*\.txt$)", path.name)
                or path.name in {"package.json", "package-lock.json", "go.sum", "go.mod",
                                 "cargo.toml", "pyproject.toml", "pom.xml", "changelog", "version"}):
            continue
        if (path.suffix in {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java",
                            ".kt", ".swift", ".c", ".cpp", ".sh"}
                or ("config" in path.parts and path.suffix in {".yaml", ".yml", ".json", ".toml"})):
            if "rollout" in tags or re.search(r"\[rollout\]", title, re.I):
                return "ambiguous", "rollout_with_runtime_changes"
            return "functional", "runtime_or_configuration"
        unknown = True
    return ("ambiguous", "unverified_paths") if unknown else ("excluded", "non_runtime_files")


class SourceFailure(ValueError):
    """Provider failure with a report-safe category."""


def retry_delay(headers):
    value = headers.get("retry-after")
    if value is not None:
        if value.isdigit():
            return int(value)
        return max(0, parsedate_to_datetime(value).timestamp() - clock.time())
    if "x-ratelimit-reset" in headers:
        return max(0, int(headers["x-ratelimit-reset"]) + 1 - clock.time())
    return 60


def gh_api(endpoint, *fields):
    command = ["gh", "api", "--include", "--method", "GET", endpoint]
    for field in fields:
        command.extend(["-f", field])
    for attempt in range(2):
        try:
            response = subprocess.run(command, timeout=45, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            if attempt:
                raise SourceFailure("timeout") from None
            clock.sleep(1)
            continue
        output = response.stdout.replace(b"\r\n", b"\n")
        header, separator, body = output.partition(b"\n\n")
        if not header.startswith(b"HTTP/") or not separator:
            if response.returncode:
                raise SourceFailure("request_failed")
            return json.loads(output)
        lines = header.decode("latin-1").splitlines()
        status = int(lines[0].split()[1])
        headers = {}
        for line in lines[1:]:
            key, _, value = line.partition(":")
            headers[key.lower()] = value.strip()
        if 200 <= status < 300 and not response.returncode:
            return json.loads(body)
        if status == 429 or status == 403 and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0"):
            reason = "rate_limited"
            delay = retry_delay(headers)
        elif status in {500, 502, 503, 504}:
            reason = "upstream_error"
            delay = 1
        else:
            raise SourceFailure("access_denied" if status in {401, 403, 404} else "request_failed")
        if attempt or delay > 65:
            raise SourceFailure(reason)
        clock.sleep(delay)


API_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError)


def accessible(repo):
    try:
        return True if gh_api(f"repos/{repo}")["full_name"].lower() == repo else "scope_mismatch"
    except SourceFailure as error:
        return str(error)
    except API_ERRORS:
        return False


def collect(login, repositories, start, end, access):
    events, receipts = [], []
    pending = [(repositories, start, end)]
    requests_left = 256
    while pending:
        repos, first, last = pending.pop()
        status = "complete"
        failure = None
        try:
            if not all(access[repo] is True for repo in repos):
                if len(repos) > 1:
                    pending.extend(([repo], first, last) for repo in repos)
                    continue
                raise SourceFailure(access[repos[0]] or "repository_unavailable")
            inclusive = last - timedelta(seconds=1)
            query = " ".join(["is:pr", f"author:{login}", f"created:{first.isoformat()}..{inclusive.isoformat()}",
                              *(f"repo:{repo}" for repo in repos)])
            found = {}
            expected = None
            for page in range(1, 11):
                if requests_left <= 0:
                    raise ValueError()
                requests_left -= 1
                result = gh_api("search/issues", f"q={query}", "per_page=100", f"page={page}")
                total = result["total_count"]
                if result["incomplete_results"] or (expected is not None and expected != total):
                    raise ValueError()
                expected = total
                for item in result["items"]:
                    repo = item["repository_url"].split("/repos/")[-1].lower()
                    opened = instant(item["created_at"])
                    if (repo not in repos or item["user"]["login"].lower() != login
                            or not first <= opened < last or not item.get("node_id")
                            or "pull_request" not in item):
                        raise ValueError()
                    found[item["node_id"]] = repo, item
                if total > 1000:
                    break
                if len(found) == total:
                    break
                if len(result["items"]) != 100:
                    raise ValueError()
            if expected > 1000:
                if len(repos) > 1:
                    pending.extend(([repo], first, last) for repo in repos)
                elif last - first > timedelta(seconds=1):
                    midpoint = first + timedelta(seconds=int((last - first).total_seconds()) // 2)
                    pending.extend([(repos, first, midpoint), (repos, midpoint, last)])
                else:
                    raise ValueError()
                continue
            if len(found) != expected:
                raise ValueError()
            for identity, (repo, item) in found.items():
                files = gh_api(f"repos/{repo}/pulls/{int(item['number'])}/files", "per_page=100")
                events.append(dict(id=identity, author=login, repository=repo, created_at=item["created_at"],
                                   title=item["title"], labels=item.get("labels", []),
                                   changed_files=[row["filename"] for row in files]
                                   if len(files) < 100 else []))
        except API_ERRORS as error:
            status = "failed"
            failure = str(error) if isinstance(error, SourceFailure) else "source_incomplete"
        receipts.extend(dict(login=login, repository=repo, status=status, failure=failure, fetched_at=datetime.now(UTC).isoformat(),
                             **{"from": first.isoformat(), "until": last.isoformat()}) for repo in repos)
    return events, receipts


def scheduled(calendar, dates):
    try:
        if not (date.fromisoformat(calendar["covered_from"]) <= dates[0]
                and date.fromisoformat(calendar["covered_until"]) >= dates[-1]):
            return None
        hired = date.fromisoformat(calendar["employed_from"])
        departed = date.fromisoformat(calendar["employed_until"]) if calendar.get("employed_until") else date.max
        leave = {date.fromisoformat(day) for day in calendar["pto_dates"] + calendar["holiday_dates"]}
        return {day for day in dates if day.weekday() < 5 and hired <= day <= departed and day not in leave}
    except (KeyError, TypeError, ValueError):
        return None


def throughput_reports(args, members, conn):
    try:
        return _reports(args, members, conn)
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        raise SystemExit("Invalid throughput configuration or event source") from None


def _reports(args, members, conn):
    reports = {member["id"]: dict.fromkeys(FIELDS) | dict(status="unavailable", coverage=[],
               classification_counts={}, calendar_status="unavailable") for member in members}
    if not getattr(args, "refresh", False) or not getattr(args, "throughput_config", None):
        return reports
    if not 1 <= args.days <= 366 or args.threshold < 1:
        raise ValueError("throughput requires 1–366 days and a positive threshold")
    config = json.loads(Path(args.throughput_config).read_text())
    zone = ZoneInfo(args.timezone)
    as_of, dates, start, end = report_window(args.days, args.timezone, args.as_of)
    if not isinstance(config["repositories"], list) or not config["repositories"]:
        raise ValueError()
    repos = sorted({repo.lower() for repo in config["repositories"]})
    if not args.event_source:
        from ascend.config import load_config
        orgs = [config.get("github_org"), load_config().github_org]
        if any(repo.split("/")[0] != org.lower() for org in orgs if org for repo in repos):
            raise ValueError()
    if any(not re.fullmatch(r"[a-z0-9-]+/[a-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}
           for repo in repos):
        raise ValueError("invalid repository")
    aliases = {key.lower(): values for key, values in config.get("identities", {}).items()}
    if any(not isinstance(values, list) or not all(re.fullmatch(r"[a-zA-Z0-9-]+", login)
                                                   for login in [key, *values])
           for key, values in aliases.items()):
        raise ValueError()
    calendars = {key.lower(): value for key, value in config.get("calendars", {}).items()}
    owners = defaultdict(set)
    for record, primary in conn.execute("SELECT id, github FROM members WHERE github IS NOT NULL"):
        for login in [primary, *aliases.get(primary.lower(), [])]:
            owners[login.lower()].add(record)
    access = {}
    source = json.loads(Path(args.event_source).read_text()) if args.event_source else None
    for member in members:
        primary = (member.get("github") or "").lower()
        logins = {primary, *(alias.lower() for alias in aliases.get(primary, []))}
        report = reports[member["id"]]
        report.update(status="incomplete", threshold=args.threshold, timezone=args.timezone,
                     as_of=as_of.isoformat(), events=[], calendar_status="unavailable",
                     window_from=start.isoformat(), window_until=end.isoformat())
        schedule = scheduled(calendars.get(primary, {}), dates)
        if primary in calendars:
            report["calendar_status"] = "complete" if schedule is not None else "incomplete"
            report["scheduled_days"] = len(schedule) if schedule is not None else None
        if not repos or not all(re.fullmatch(r"[a-z0-9-]+", login) and owners[login] == {member["id"]}
                                for login in logins):
            continue
        events, receipts = [], []
        if args.event_source:
            if not isinstance(source, dict) or not isinstance(source.get("events"), list):
                continue
            events, receipts = source["events"], source.get("coverage") or []
        else:
            if not access:
                access = {repo: accessible(repo) for repo in repos}
            for login in sorted(logins):
                rows, windows = collect(login, repos, start, end, access)
                events.extend(rows)
                receipts.extend(windows)
        complete = True
        for login in sorted(logins):
            for repo in repos:
                intervals = []
                failures = set()
                failed_at = []
                full_at = []
                windows = []
                for row in receipts:
                    if not isinstance(row, dict) or not all(isinstance(row.get(key), str)
                                                           for key in ("login", "repository")):
                        complete = False
                        continue
                    if row["login"].lower() != login or row["repository"].lower() != repo:
                        continue
                    try:
                        window_start, window_end = instant(row["from"]), instant(row["until"])
                    except (ValueError, TypeError, KeyError):
                        failures.add("unknown")
                        continue
                    windows.append({key: row.get(key) for key in ("from", "until", "status", "fetched_at", "failure")})
                    if window_start < end and window_end > start:
                        fetched = instant(row["fetched_at"]) if row.get("fetched_at") else None
                        if row.get("status") == "complete":
                            intervals.append((window_start, window_end))
                            if fetched and window_start <= start and window_end >= end:
                                full_at.append(fetched)
                        else:
                            failed_at.append((fetched, row.get("status") or "unknown"))
                failures.update(reason for fetched, reason in failed_at
                                if not fetched or not full_at or max(full_at) <= fetched)
                cursor = start
                for left, right in sorted(intervals):
                    if left > cursor:
                        break
                    cursor = max(cursor, right)
                status = "complete" if cursor >= end else "stale" if windows else "missing"
                if failures:
                    status = sorted(failures)[0]
                complete &= status == "complete"
                report["coverage"].append(dict(login=login, repository=repo, status=status,
                                               windows=sorted(windows, key=lambda row: json.dumps(row, sort_keys=True))))
        seen = {}
        conflicting = set()
        authors = defaultdict(set)
        for row in events:
            if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("author"), str):
                repo = str(row.get("repository", "")).lower()
                if repo in repos:
                    authors[row["id"]].add((repo, row["author"].lower()))
        counts = Counter()
        daily = Counter()
        for event in events:
            if not isinstance(event, dict) or not all(isinstance(event.get(key), str)
                                                      for key in ("author", "repository")):
                complete = False
                continue
            if event["author"].lower() not in logins or event["repository"].lower() not in repos:
                continue
            try:
                opened = instant(event["created_at"])
            except (ValueError, TypeError, KeyError):
                complete = False
                continue
            if not start <= opened < end:
                continue
            if not isinstance(event.get("id"), str) or not event["id"]:
                complete = False
                continue
            event = event | {"title": event.get("title") or ""}
            identity = event["id"]
            if any(repo != event["repository"].lower() or author not in logins
                   for repo, author in authors[identity]):
                complete = False
                continue
            category, reason = classify(event)
            signature = (opened, category)
            if identity in seen:
                if seen[identity] != signature:
                    conflicting.add(identity)
                    complete = False
                continue
            seen[identity] = signature
            report["events"].append({key: event[key] for key in ("id", "repository", "created_at", "title")}
                                    | {"classification": category, "classification_reason": reason})
        report["events"] = [row for row in report["events"] if row["id"] not in conflicting]
        for row in report["events"]:
            opened, category = seen[row["id"]]
            counts[category] += 1
            if category == "functional":
                daily[opened.astimezone(zone).date()] += 1
        report["classification_counts"] = dict(counts)
        if not complete:
            continue
        total = sum(daily.values())
        qualifying = [count for count in daily.values() if count >= args.threshold]
        report.update(status="complete", functional_prs=total, active_days=len(daily),
                      mean_per_active_day=total / len(daily) if daily else None,
                      qualifying_days=len(qualifying), qualifying_prs=sum(qualifying),
                      mean_per_coding_day=sum(qualifying) / len(qualifying) if qualifying else None,
                      median_per_coding_day=median(qualifying) if qualifying else None)
        if schedule is not None:
            numerator = sum(daily[day] for day in schedule)
            report.update(calendar_status="complete", scheduled_days=len(schedule),
                          scheduled_functional_prs=numerator, off_schedule_functional_prs=total - numerator,
                          mean_per_scheduled_workday=numerator / len(schedule) if schedule else None)
    return reports
