"""Fetch what a partial clone's history read needs before the read starts.

In a clone made without file contents (``--filter=blob:none``) the history
read has to download the contents each commit's line counts need, and git
asks for them one commit at a time. Here the same contents are asked for up
front, a few thousand files per request, so the read that follows finds them
already there. The read itself is not changed.

This is best effort: when the repository is not a partial clone, or any step
fails, nothing is reported and the read runs exactly as it would have. Only
running out of time is passed on, because the time limit is shared with the
read.
"""

from __future__ import annotations

import os
import re
from concurrent.futures import Future
from pathlib import Path
from threading import Thread
from typing import Callable, Optional

# run(arguments after ``git -C <repository>``, text for stdin) -> stdout, stderr, exit code
Run = Callable[[list[str], Optional[str]], tuple[str, str, int]]

# Files asked for in one request. A request cut off by the time limit keeps
# nothing, so a very large backlog is split and each finished part stays.
_BATCH = 2000
_PROMISOR = re.compile(r"^remote\.(.+)\.promisor true$", re.MULTILINE)
_SUBMODULE = "160000"
# Discovery accepts any .git file, so bound the read even for a malformed one.
_MAX_POINTER_BYTES = 1 << 20
# Prefetch is the first step under the history deadline. Give the optional
# lookup less than even the shortest allowed limit (one second).
_PROBE_SECONDS = 0.5


def _read_git_path(pointer: Path, prefix: bytes = b"") -> Path:
    """Git records an absolute path or one relative to the file containing it."""
    with pointer.open("rb") as stream:
        data = stream.read(_MAX_POINTER_BYTES + 1)
    if len(data) > _MAX_POINTER_BYTES or not data.startswith(prefix):
        raise ValueError("invalid Git directory pointer")
    target = data[len(prefix):].rstrip(b"\r\n")
    if not prefix and data and not target:
        # Git treats a commondir of just line endings as ".", unlike an empty file.
        return pointer.parent
    if not target or b"\0" in target:
        raise ValueError("invalid Git directory path")
    return pointer.parent / os.fsdecode(target)


def _probe_partial(repo: Path) -> bool:
    """Limit the optional lookup while prefetch shares the history deadline."""
    result: Future[bool] = Future()

    def probe() -> None:
        try:
            result.set_result(is_partial(repo))
        except BaseException as exc:
            result.set_exception(exc)

    # A stalled filesystem must not hold up the timed log or process exit.
    # Only inspect files here, so a late result can never start a fetch.
    worker = Thread(target=probe, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        return False  # No thread available for the optional check.
    worker.join(timeout=_PROBE_SECONDS)
    return result.done() and result.result()


def is_partial(repo: Path) -> bool:
    """Whether ``repo`` holds packs from a remote that left objects out."""
    git_dir = repo / ".git"
    try:
        if git_dir.is_file():
            git_dir = _read_git_path(git_dir, b"gitdir: ")
        # Linked worktrees keep their objects in the shared directory.
        common = git_dir / "commondir"
        if common.exists(follow_symlinks=False):
            if not common.is_file():
                return False  # Git cannot use a directory or a dangling link.
            git_dir = _read_git_path(common)
        return any((git_dir / "objects" / "pack").glob("*.promisor"))
    except TimeoutError:
        raise
    except (OSError, ValueError):
        return False


def changed_blobs(raw_log: str) -> list[str]:
    """The file-content ids named by ``git log --raw --no-renames --no-abbrev``."""
    wanted: dict[str, None] = {}
    for line in raw_log.splitlines():
        fields = line[1:].split("\t")[0].split() if line.startswith(":") else []
        if len(fields) < 5 or fields[2] == fields[3]:
            continue  # not a change line, or the contents did not change
        for mode, oid in ((fields[0], fields[2]), (fields[1], fields[3])):
            if mode != _SUBMODULE and oid.strip("0"):
                wanted[oid] = None
    return list(wanted)


def prefetch(repo: Path, since_text: str, run: Run) -> None:
    """Download the contents the history read since ``since_text`` will need."""
    try:
        if _probe_partial(repo):
            _prefetch(since_text, run)
    except TimeoutError:
        raise
    except (OSError, ValueError):
        return


def _prefetch(since_text: str, run: Run) -> None:
    out, _, rc = run(["config", "--get-regexp", r"^remote\..*\.promisor$"], None)
    remote = _PROMISOR.search(out) if rc == 0 else None
    if remote is None:
        return
    # With rename detection off this needs no file contents, only the trees.
    out, _, rc = run([
        "log", "--all", "--no-merges", f"--since={since_text}",
        "--raw", "--no-renames", "--no-abbrev", "--format=",
    ], None)
    wanted = changed_blobs(out) if rc == 0 else []
    if not wanted:
        return
    out, _, rc = run(
        ["--no-lazy-fetch", "cat-file", "--batch-check=%(objectname)"],
        "\n".join(wanted) + "\n",
    )
    if rc != 0:
        return  # a git too old to look without downloading
    missing = [line.split()[0] for line in out.splitlines() if line.endswith(" missing")]
    for start in range(0, len(missing), _BATCH):
        _, _, rc = run([
            "-c", "fetch.negotiationAlgorithm=noop", "fetch", remote.group(1),
            "--no-tags", "--no-write-fetch-head", "--recurse-submodules=no",
            "--filter=blob:none", "--stdin",
        ], "\n".join(missing[start:start + _BATCH]) + "\n")
        if rc != 0:
            return
