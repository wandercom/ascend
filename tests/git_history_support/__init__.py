import json
from pathlib import Path

from ..sync_watermark_support import Workspace


class History(Workspace):
    def __init__(self, home: Path, **limits: int) -> None:
        super().__init__(home, configured=True)
        config = self.db.parent / "config.yaml"
        config.write_text(json.dumps(json.loads(config.read_text()) | limits))
        git = home / "bin" / "git"
        self.settings.update(REAL_GIT=str(git.resolve()),
                             HISTORY_SCRIPT=str(Path(__file__).with_name("boundary.py")))
        git.unlink()
        (home / "bin" / "gh").write_text("#!/bin/sh\necho '[]'\n")
        git.write_text('#!/bin/sh\nexec "$PYTHON" -I "$HISTORY_SCRIPT" "$@"\n')
        git.chmod(0o755)

    def select(self, name: str) -> None:
        self.repo = self.repo.parent / name
        if not self.repo.exists():
            self.repo.mkdir()
            self.git("init", "-q")

    def direct(self, **actions: dict) -> None:
        self.settings["HISTORY_ACTIONS"] = json.dumps(actions)
