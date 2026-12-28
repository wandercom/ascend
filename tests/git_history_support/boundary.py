"""PATH executable for selected git -C <repo> log reads only."""
import json
import os
import sys
import time
from pathlib import Path

args = sys.argv[1:]
git = os.environ["REAL_GIT"]
home = Path.home()
if len(args) >= 3 and args[0] == "-C" and args[2] == "log":
    name = Path(args[1]).name
    action = json.loads(os.getenv("HISTORY_ACTIONS", "{}")).get(name)
    if action:
        with (home / "attempts").open("a") as out:
            print(name, file=out)
        if "delay" in action:
            time.sleep(action["delay"])  # Inject read duration, never synchronize with it.

os.execv(git, [git, *args])
