"""One repository's history read: a single ``git log`` under a real time limit.

This is the one place that runs a long git read. It differs from the short
command runner in three ways: the read is tried once, a read that hits its
limit is told apart by the limit itself (never by words in git's output), and
the whole process group is stopped when the limit is hit, so a helper that git
started cannot keep the run waiting. In a partial clone the contents the read
needs are fetched first (``git_prefetch``), inside the same limit.

Each git runs in its own session, which is what lets it and its helpers be
stopped together. The cost is deliberate: a sync that is itself killed from
outside (not interrupted from the keyboard) leaves its reads to finish alone.

Repositories are read at the same time by worker threads. A worker only runs
the command and parses its own output; ``read_histories`` hands the results
back in the order the repositories were given, so the caller folds them on one
thread and the outcome cannot depend on which read finished first.
"""

from __future__ import annotations

import codecs
import concurrent.futures
import os
import re
import signal
import subprocess
import threading
import time
from itertools import batched
from pathlib import Path
from typing import Any, Iterator, Optional

from pydantic import BaseModel

from ascend.integrations import codestats, git_prefetch

# Git's text fields and paths cannot contain NUL. The last field, after
# the body, holds --numstat rows up to the next commit's leading NUL.
LOG_FORMAT = "%x00%H%x00%an%x00%ae%x00%s%x00%aI%x00%at%x00%b%x00"
_MAX_DETAIL = 160
# Time a stopped git gets to remove its lock and temporary files before it is killed.
_GRACE_SECONDS = 2.0
_URL_LOGIN = re.compile(r"(?<=://)[^/@\s]+@")
_QUOTED_PATH = re.compile(r'"(?:[^"\\]|\\["\\abfnrtv]|\\[0-3][0-7]{2})+"')
_QUOTED_RENAME = re.compile(rf"{_QUOTED_PATH.pattern} => .+|.+ => {_QUOTED_PATH.pattern}")


class HistoryRead(BaseModel):
    """How one repository's history read went, and the commits it found."""

    repo: str
    status: str = "complete"  # complete | incomplete | failed
    reason: Optional[str] = None
    records: list[dict[str, Any]] = []


class _Running:
    """The git processes alive now, so an abandoned run can stop them all."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: set[subprocess.Popen[str]] = set()
        self._stopped = False

    def start(self, cmd: list[str], feed: bool) -> Optional[subprocess.Popen[str]]:
        """Start ``cmd`` in its own process group, or None once stopped."""
        with self._lock:
            if self._stopped:
                return None
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE if feed else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                start_new_session=True,
            )
            self._live.add(proc)
            return proc

    def done(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._live.discard(proc)

    def stop_all(self) -> None:
        with self._lock:
            self._stopped = True
            live = list(self._live)
        _stop_groups(live)


def _signal_group(proc: subprocess.Popen[str], signum: int) -> None:
    """Signal the process and everything it started.

    Stopping the group assumes POSIX (the process leads its own session);
    elsewhere only the process itself is stopped.
    """
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signum)
        elif signum == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()
    except OSError:
        pass  # already gone


def _group_alive(proc: subprocess.Popen[str]) -> bool:
    if proc.poll() is None:
        return True
    if not hasattr(os, "killpg"):
        return False
    try:
        os.killpg(proc.pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _stop_groups(procs: list[subprocess.Popen[str]]) -> None:
    """Ask each process group to stop; kill what is still there after the grace.

    Asking first lets git remove its lock and temporary files.
    """
    for proc in procs:
        _signal_group(proc, signal.SIGTERM)
    give_up = time.monotonic() + _GRACE_SECONDS
    while any(_group_alive(proc) for proc in procs) and time.monotonic() < give_up:
        time.sleep(0.05)
    for proc in procs:
        if _group_alive(proc):
            _signal_group(proc, getattr(signal, "SIGKILL", signal.SIGTERM))


def _abandon(proc: subprocess.Popen[str]) -> None:
    """Give up on a read: stop its process group and stop listening to it."""
    _stop_groups([proc])
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            pipe.close()  # a helper outside the group cannot hold the run here
    try:
        proc.wait(timeout=_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _first_line(stderr: str) -> str:
    """The first non-empty line of git's error output, safe to show."""
    for line in (stderr or "").splitlines():
        if line.strip():
            return _URL_LOGIN.sub("", line.strip())[:_MAX_DETAIL]
    return ""


def _run(
    running: _Running, cmd: list[str], deadline: float, text_in: Optional[str] = None,
) -> tuple[str, str, int]:
    """Run ``cmd`` once, to its end. Raises TimeoutError when ``deadline``
    passes first, after stopping the command and everything it started."""
    proc = running.start(cmd, text_in is not None)
    if proc is None:
        raise TimeoutError("run stopped")
    try:
        stdout, stderr = proc.communicate(text_in, timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _abandon(proc)
        raise TimeoutError("time limit hit") from None
    finally:
        running.done(proc)
    return stdout, stderr, proc.returncode


def _numstat_path(path: str) -> str:
    """Unquote a single Git path and distinguish it from Git's display labels.

    A literal file can have the same name as a quoted rename or non-UTF-8
    label. Mark the label's first quote with NUL, which no Git path contains.
    """
    if not _QUOTED_PATH.fullmatch(path):
        if '"' in path and _QUOTED_RENAME.fullmatch(path):
            return path.replace('"', '\x00"', 1)
        return path
    try:
        # Several octal byte escapes can make up one UTF-8 character.
        raw, _ = codecs.escape_decode(path[1:-1].encode("utf-8"))
        return raw.decode("utf-8") if b"\x00" not in raw else path
    except UnicodeError:
        return "\x00" + path


def _numstat_key(field: str) -> str:
    """Use the decoded name for touches and line counts wherever possible."""
    path = _numstat_path(field)
    if "\n" in path:
        # In a filename a newline is an ordinary character. Regex '$' can
        # match before it and '.' can miss it inside a directory name.
        key = path.replace("\n", "\x00n")
        if codestats.classify(path) != codestats.classify(key):
            return key
    return path


def _parse_history(stdout: str) -> list[dict[str, Any]]:
    """Keep the message intact even when it quotes a complete numstat row."""
    fields = iter(stdout.split("\x00"))
    next(fields)  # before the first commit
    records = []
    for parts in batched(fields, 8):
        if len(parts) < 8:
            break
        sha, name, email, subject, date, timestamp, body, stats = parts
        files = []
        for line in stats.split("\n"):
            cols = line.split("\t")
            if len(cols) == 3 and (cols[0].isdigit() or cols[0] == "-"):
                added = int(cols[0]) if cols[0].isdigit() else 0
                deleted = int(cols[1]) if cols[1].isdigit() else 0
                files.append((_numstat_key(cols[2]), added, deleted))
        try:
            ts = int(timestamp)
        except ValueError:
            ts = 0
        records.append({
            "hash": sha, "author_name": name, "author_email": email,
            "message": subject, "date": date, "ts": ts, "body": body, "files": files,
        })
    return records


def read_history(
    repo: Path, since_text: str, limit: int, running: Optional[_Running] = None,
) -> HistoryRead:
    """Read ``repo``'s commits since ``since_text``, giving up after ``limit`` seconds."""
    live = running or _Running()
    deadline = time.monotonic() + limit

    def git(args: list[str], text_in: Optional[str] = None) -> tuple[str, str, int]:
        return _run(live, ["git", "-C", str(repo), *args], deadline, text_in)

    try:
        git_prefetch.prefetch(repo, since_text, git)
        stdout, stderr, returncode = git([
            "log", "--all", "--no-merges", "--numstat",
            f"--since={since_text}", f"--format={LOG_FORMAT}",
        ])
    except TimeoutError:
        return HistoryRead(
            repo=repo.name, status="incomplete",
            reason=f"{repo.name}: git log timed out after {limit} seconds",
        )
    if returncode != 0:
        detail = _first_line(stderr) or f"exit status {returncode}"
        return HistoryRead(
            repo=repo.name, status="failed", reason=f"{repo.name}: git log failed: {detail}",
        )
    return HistoryRead(repo=repo.name, records=_parse_history(stdout))


def read_histories(
    repos: list[Path], since_text: str, *, limit: int, workers: int,
) -> Iterator[HistoryRead]:
    """Yield every repository's read, in the order given, ``workers`` at a time.

    Close the iterator (or leave it unfinished) and the reads still running
    are stopped rather than waited for.
    """
    running = _Running()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers))
    futures = [pool.submit(read_history, repo, since_text, limit, running) for repo in repos]
    try:
        for future in futures:
            yield future.result()
    finally:
        for future in futures:
            future.cancel()
        running.stop_all()
        pool.shutdown(wait=True)
