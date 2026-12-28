"""PATH executable for selected git -C <repo> log reads only."""
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def gated_read(action: dict, name: str, git: str, args: list[str], home: Path) -> int:
    events = home / "events"
    with events.open("a") as stream:
        print("+", name, file=stream, flush=True)
        deadline = time.monotonic() + 10
        while True:
            lines = events.read_text().splitlines()
            started = {line[2:] for line in lines if line.startswith("+ ")}
            after = action.get("after")
            if len(started) >= action.get("width", 1) and (not after or "- " + after in lines):
                break
            if time.monotonic() >= deadline or (home / "expired").exists():
                (home / "expired").touch()
                sys.exit(f"history gate expired: {name}, observed {lines}")
            time.sleep(0.01)
        result = subprocess.run([git, *args], timeout=10)
        print("-", name, file=stream, flush=True)
        return result.returncode


args = sys.argv[1:]
git = os.environ["REAL_GIT"]
home = Path.home()
if len(args) >= 3 and args[0] == "-C" and "fetch" in args[2:] and "--all" not in args:
    batch = os.getenv("BATCH_FAULT")
    if batch == "error":
        sys.exit("batch unavailable")
    if batch:
        time.sleep(float(batch))  # Inject time spent fetching missing blobs.

if len(args) >= 3 and args[0] == "-C" and args[2] == "log":
    name = Path(args[1]).name
    action = json.loads(os.getenv("HISTORY_ACTIONS", "{}")).get(name)
    if action:
        with (home / "attempts").open("a") as out:
            print(name, file=out)
        if "after" in action or "width" in action:
            sys.exit(gated_read(action, name, git, args, home))
        if "error" in action:
            print("private stdout")
            print(action["error"], file=sys.stderr)
            sys.exit(23)
        if action.get("child"):
            # Parent exits, leaving a descendant holding both output pipes.
            if os.fork():
                os._exit(0)
            with (home / "lease").open("w") as lease:
                fcntl.flock(lease, fcntl.LOCK_EX)
                (home / "ready").touch()
                end = time.monotonic() + 26
                while not (home / "stop").exists() and time.monotonic() < end:
                    time.sleep(0.02)
            os._exit(0)
        if "delay" in action:
            time.sleep(action["delay"])  # Inject read duration, never synchronize with it.

os.execv(git, [git, *args])
