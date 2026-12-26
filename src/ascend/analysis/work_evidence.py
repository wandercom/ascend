"""Read explicit, private work receipts. They are context, never scoring inputs."""
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit


STATES = frozenset({"merged", "deployed", "in_progress", "planned", "self_reported", "verified"})
SOURCES = frozenset({"github", "linear", "slack"})
# A merge or deployment is a code-host fact; only a GitHub receipt can support it.
CODE_HOST_STATES = frozenset({"merged", "deployed"})
FIELDS = {"id", "member", "at", "status", "summary", "sources"}
ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,95}\Z")
MEMBER = re.compile(r"[a-z0-9][a-z0-9-]{0,38}\Z", re.I)
SCOPE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z", re.I)
SEGMENT = re.compile(r"[A-Za-z0-9_.~-]+\Z")


def _time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("missing timezone")
    return parsed.astimezone(UTC)


def _allowed(scopes):
    """Map each configured source kind to (host, first path segment)."""
    allowed = {}
    for kind, value in (scopes or {}).items():
        if kind not in SOURCES or not value:
            continue
        if not isinstance(value, str) or not SCOPE.fullmatch(value):
            raise ValueError(f"invalid {kind} scope")
        value = value.lower()
        allowed[kind] = {"github": ("github.com", value), "linear": ("linear.app", value),
                         "slack": (f"{value}.slack.com", "archives")}[kind]
    return allowed


def _source(source, allowed):
    if not isinstance(source, dict) or source.keys() != {"kind", "url"} or source["kind"] not in SOURCES:
        raise ValueError("invalid source")
    if not isinstance(source["url"], str) or len(source["url"]) > 1024:
        raise ValueError("invalid source URL")
    if source["kind"] not in allowed:
        raise ValueError("source kind is not configured")
    host, first = allowed[source["kind"]]
    url = urlsplit(source["url"])
    segments = url.path.split("/")
    # Compare whole path segments, never a string prefix: `org-evil/` and `org/../x` must not pass.
    if (url.scheme != "https" or (url.hostname or "") != host or url.port is not None
            or url.username is not None or url.query or any(ch.isspace() for ch in source["url"])
            or len(segments) < 3 or segments[0] != "" or segments[1].lower() != first
            or not all(SEGMENT.fullmatch(part) and part not in {".", ".."} for part in segments[2:])):
        raise ValueError("invalid source URL")
    return dict(source)


def read_work_evidence(path, *, start, end, scopes):
    """Return (status, receipts by lower-cased member handle) for start <= at < end.

    `path` must be given explicitly; nothing is read from a default location. `start` and
    `end` are the report's completed-local-day window (see throughput.report_window).
    `scopes` names the GitHub org and Linear/Slack workspaces that receipts may link into.
    Status is one of: not_requested, unconfigured, unavailable, invalid, loaded.
    """
    if not path:
        return "not_requested", {}
    try:
        allowed = _allowed(scopes)
    except ValueError:
        return "invalid", {}
    if not allowed:
        return "unconfigured", {}
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("work evidence file is too large")
        root = json.loads(raw)
        if (not isinstance(root, dict) or root.keys() != {"schema", "items"}
                or root["schema"] != "ascend-work-evidence/1" or not isinstance(root["items"], list)):
            raise ValueError("unknown work evidence schema")
        unique = {}
        dated = {}
        for item in root["items"]:
            if not isinstance(item, dict) or item.keys() != FIELDS:
                raise ValueError("invalid work receipt")
            if (not isinstance(item["id"], str) or not ID.fullmatch(item["id"])
                    or not isinstance(item["member"], str) or not MEMBER.fullmatch(item["member"])
                    or item["status"] not in STATES or not isinstance(item["summary"], str)
                    or not item["summary"].strip() or len(item["summary"]) > 500
                    or any(ch in item["summary"] for ch in "\r\n")
                    or not isinstance(item["sources"], list) or not 1 <= len(item["sources"]) <= 32):
                raise ValueError("invalid work receipt fields")
            at = _time(item["at"])
            refs = {_source(x, allowed)["url"]: x for x in item["sources"]}
            normalized = {**item, "member": item["member"].lower(), "at": at.isoformat(),
                          "sources": [refs[key] for key in sorted(refs)]}
            kinds = {x["kind"] for x in normalized["sources"]}
            if normalized["status"] in CODE_HOST_STATES and "github" not in kinds:
                raise ValueError("merged or deployed work requires a GitHub receipt")
            if normalized["status"] == "verified" and kinds == {"slack"}:
                raise ValueError("verified work requires a non-Slack receipt")
            key = (normalized["member"], normalized["id"])
            if key in unique and unique[key] != normalized:
                raise ValueError("conflicting work receipt")
            unique[key] = normalized
            dated[key] = at
        result = {}
        for (member, rid), row in sorted(unique.items(), key=lambda pair: (pair[1]["at"], pair[0]), reverse=True):
            if start <= dated[(member, rid)] < end:
                result.setdefault(member, []).append(row)
        return "loaded", result
    except FileNotFoundError:
        return "unavailable", {}
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return "invalid", {}
