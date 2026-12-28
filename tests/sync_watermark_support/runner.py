"""Launch one installed CLI invocation with the contract's process-local seams."""
import json
import os
import sys
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path

from ascend.integrations import linear, slack

# The pinned pre-change CLI lacks this seam. Keep its cap defect observable.
if find_spec("ascend.clock"):
    import ascend.clock

    ascend.clock.now = lambda: datetime.fromisoformat(os.environ["RUN_AT"])


def record(name: str, params: dict | None) -> None:
    with (Path.home() / "requests.jsonl").open("a") as out:
        print(json.dumps([name, params]), file=out)


def graphql(api_key: str, query: str, variables: dict | None = None,
            **options: int) -> dict | None:
    record("linear", variables)
    if os.getenv("OUTAGE") == "linear":
        return None
    fixture = Path.home() / "issues.json"
    issues = json.loads(fixture.read_text()) if fixture.exists() else []
    if variables and "after" in variables:
        start = datetime.fromisoformat(variables["after"])
        issues = [i for i in issues if datetime.fromisoformat(i["updatedAt"]) >= start]
    return {"issues": {"nodes": issues, "pageInfo": {"hasNextPage": False, "endCursor": None}}}


def api(token: str, method: str, params: dict | None = None, **options: int) -> dict | None:
    record(method, params)
    if os.getenv("OUTAGE") == "slack" and method == "conversations.history":
        return None
    return {"ok": True, "channels": [{"name": "orbit", "id": "C12345678"}],
            "messages": [], "has_more": False, "response_metadata": {"next_cursor": ""}}


linear._graphql = graphql
slack._api = api
from ascend.cli import main

sys.exit(main())
