"""One writer at a time, per kind of shared state.

Two of jobradar's commands writing the same files at once lose data: two
searches both rewrite the seen store and the run record, and an application
sweep that moves folders while a draft is being written has the draft's
tracker save bring the moved rows back. Until runs were scheduled on the
user's own machine that took two commands typed at once; now a scheduled run
can start while a search from the browser page is still going.

So each kind of shared state has a lock, a file in data/:

- SEARCH: the seen store, reports/runs.jsonl and the reports. Taken by a real
  search (`jobradar.search.main`), the archive sweep (`jobradar.archive`) and
  the scheduled job, which holds it for its whole run.
- APPLICATIONS: applications/ and its tracker. Taken by `jobradar.apply`'s
  commands that change them (drafting, marking, PDFs, the sweep), not by
  --lint or a --rav printout, which only read.

The lock is the operating system's (fcntl.flock, or msvcrt.locking on
Windows), not the file's existence: it is released when the process ends,
however it ends, so a crash never leaves a stale lock behind. The file stays,
and says who took it last, for the message a second run gets.

Locks are re-entrant within a process: the scheduled job holds SEARCH and
calls the search in the same process, which takes it again.

A practice run takes none: it writes only reports/practice.*, which nothing
else writes.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Iterator

SEARCH = "search"
APPLICATIONS = "applications"

# Windows locks byte ranges, and a locked range can't be read by others. The
# lock sits far past the holder's note at the start of the file, so a second
# run can still read who holds it. Locking beyond the end of a file is allowed.
_WINDOWS_LOCK_OFFSET = 1 << 20

_guard = threading.Lock()
_held: dict[str, list] = {}  # lock path -> [open file, depth], this process


class Busy(RuntimeError):
    """The lock is held by another process."""

    def __init__(self, name: str, holder: dict) -> None:
        self.name = name
        self.holder = holder
        self.description = describe(holder)
        super().__init__(f"Another jobradar run is in progress: {self.description}.")


def lock_path(root: Path, name: str) -> Path:
    return root / "data" / f"{name}.lock"


if os.name == "nt":
    import msvcrt

    def _try_lock(handle) -> bool:
        handle.seek(_WINDOWS_LOCK_OFFSET)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(handle) -> None:
        handle.seek(_WINDOWS_LOCK_OFFSET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(handle) -> bool:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _open(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o644), "r+b")


def _read_note(path: Path) -> dict:
    try:
        with open(path, "rb") as handle:
            data = json.loads(handle.read(4096).split(b"\0", 1)[0] or b"{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def describe(holder: dict) -> str:
    """'the scheduled job, since 08:00' — as much as the note says."""
    what = holder.get("what") or "another jobradar command"
    since = holder.get("since") or ""
    try:
        started = datetime.fromisoformat(since)
    except ValueError:
        return what
    when = (
        started.strftime("%H:%M")
        if started.date() == datetime.now().date()
        else started.strftime("%Y-%m-%d %H:%M")
    )
    return f"{what}, since {when}"


@contextlib.contextmanager
def held(root: Path, name: str, what: str) -> Iterator[None]:
    """Hold the lock for the block, or raise Busy at once if another process
    has it. `what` names the holder in another run's message ("a search")."""
    path = lock_path(root, name)
    key = str(path.resolve())
    with _guard:
        entry = _held.get(key)
        if entry is not None:
            entry[1] += 1
        else:
            handle = _open(path)
            if not _try_lock(handle):
                handle.close()
                raise Busy(name, _read_note(path))
            note = {"what": what, "since": datetime.now().isoformat(timespec="seconds"), "pid": os.getpid()}
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps(note).encode("utf-8"))
            handle.flush()
            _held[key] = [handle, 1]
    try:
        yield
    finally:
        with _guard:
            entry = _held[key]
            entry[1] -= 1
            if entry[1] == 0:
                del _held[key]
                handle = entry[0]
                try:
                    _unlock(handle)
                finally:
                    handle.close()


def holder(root: Path, name: str) -> dict | None:
    """Who holds the lock now, if another process does; None if it's free
    (or held by this one). Takes the lock for a moment to find out."""
    path = lock_path(root, name)
    if not path.exists():
        return None
    with _guard:
        if str(path.resolve()) in _held:
            return None
        handle = _open(path)
        try:
            if _try_lock(handle):
                _unlock(handle)
                return None
        finally:
            handle.close()
    return _read_note(path)
