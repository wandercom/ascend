"""Offline gh pr list over one repository, newest creations first."""
import argparse
import json
import operator
import os
import shlex
from datetime import UTC, datetime
from pathlib import Path


def instant(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def matches(row: dict, term: str) -> bool:
    field, expr = term.split(":", 1)
    value = row[field + "At"]
    if value is None:
        return False
    at = instant(value)
    if ".." in expr:
        left, right = expr.split("..")
        return instant(left) <= at <= instant(right)
    for prefix, compare in ((">=", operator.ge), ("<=", operator.le),
                            (">", operator.gt), ("<", operator.lt)):
        if expr.startswith(prefix):
            return compare(at, instant(expr[len(prefix):]))
    raise ValueError(term)


def main() -> None:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("pr", choices=["pr"])
    parser.add_argument("list", choices=["list"])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--json", required=True)
    parser.add_argument("--state", choices=["open", "merged"], required=True)
    parser.add_argument("--search", default="")
    parser.add_argument("--limit", type=int, required=True)
    args = parser.parse_args()
    data = json.loads((Path.home() / "pulls.json").read_text())
    if args.repo != "quartz-lab/orbit" or os.getenv("OUTAGE") == "github":
        parser.exit(1, "repository unavailable\n")
    terms = shlex.split(args.search)
    rows = [
        {key: row.get(key) for key in args.json.split(",")}
        for row in sorted(data, key=lambda r: instant(r["createdAt"]), reverse=True)
        if row["state"] == args.state.upper() and all(matches(row, t) for t in terms)
    ]
    print(json.dumps(rows[:args.limit]))


if __name__ == "__main__":
    main()
