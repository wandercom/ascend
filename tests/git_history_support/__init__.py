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

    def change(self, hours_ago: int, subject: str, author: str = "quillbot",
               **files: str) -> None:
        from ..sync_watermark_support import HOUR

        for stem, contents in files.items():
            (self.repo / f"{stem}.py").write_text(contents)
        self.git("add", "-A")
        stamp = (self.now - hours_ago * HOUR).isoformat()
        self.git("-c", "user.name=" + author, "-c", f"user.email={author}@example.invalid",
                 "commit", "-qm", subject, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
