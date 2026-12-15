"""Read explicit, private work receipts. They are context, never scoring inputs."""
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit


STATES = frozenset({"merged", "deployed", "in_progress", "planned", "self_reported", "verified"})
SOURCES = frozenset({"github", "linear", "slack"})
FIELDS = {"id", "member", "at", "status", "summary", "sources"}
ID = re.compile(r"[a-z0-9][a-z0-9_.:-]{0,95}\Z")
MEMBER = re.compile(r"[a-z0-9][a-z0-9-]{0,38}\Z", re.I)


def _time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("missing timezone")
    return parsed.astimezone(UTC)


def _source(source):
    if not isinstance(source, dict) or source.keys() != {"kind", "url"} or source["kind"] not in SOURCES:
        raise ValueError("invalid source")
    if not isinstance(source["url"], str) or len(source["url"]) > 1024:
        raise ValueError("invalid source URL")
    url = urlsplit(source["url"])
    expected = {"github": ("github.com", "/exampleorg/"), "linear": ("linear.app", "/exampleorg/"),
                "slack": ("exampleorg.slack.com", "/archives/")}[source["kind"]]
    if (url.scheme != "https" or url.netloc != expected[0] or not url.path.startswith(expected[1])
            or url.query or any(ch.isspace() for ch in source["url"])):
        raise ValueError("invalid source URL")
    return dict(source)


def read_work_evidence(path, *, days, as_of=None):
    """Return source state and records indexed by verified roster GitHub handle."""
    path = Path(path) if path else Path.home() / ".ascend" / "work-evidence.json"
    try:
        with path.open("rb") as stream:
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("work evidence file is too large")
        root = json.loads(raw)
        if (not isinstance(root, dict) or root.keys() != {"schema", "items"}
                or root["schema"] != "ascend-work-evidence/1" or not isinstance(root["items"], list)):
            raise ValueError("unknown work evidence schema")
        end = _time(as_of) if as_of else datetime.now(UTC)
        start = end - timedelta(days=days)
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
            refs = {_source(x)["url"]: x for x in item["sources"]}
            normalized = {**item, "member": item["member"].lower(), "at": at.isoformat(),
                          "sources": [refs[key] for key in sorted(refs)]}
            if normalized["status"] in {"verified", "merged", "deployed"} and not any(
                x["kind"] != "slack" for x in normalized["sources"]
            ):
                raise ValueError("verified work requires a non-Slack receipt")
            key = (normalized["member"], normalized["id"])
            if key in unique and unique[key] != normalized:
                raise ValueError("conflicting work receipt")
            unique[key] = normalized
            dated[key] = at
        result = {}
        for (member, rid), row in sorted(unique.items(), key=lambda pair: (pair[1]["at"], pair[0]), reverse=True):
            if start < dated[(member, rid)] <= end:
                result.setdefault(member, []).append(row)
        return "loaded", result
    except FileNotFoundError:
        return "unavailable", {}
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return "invalid", {}
