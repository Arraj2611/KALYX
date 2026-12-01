"""One ``run`` or ``record`` at a time: a lock file that names the process holding it.

The file is created exclusively and removed on the way out, and only while it is still this process's own. Nothing
removes it for another process, so a process that was killed leaves it behind until the owner deletes it. A lock
therefore does not prove that its process is still there.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

# What a process holding the lock says it is doing.
RECORD = "record"
DRY_RUN_RUN = "run"
HAND_TRADING_RUN = "run --hand-trading"


@dataclass(frozen=True)
class Holder:
    """Who holds the lock. ``pid`` is ``None``, and ``doing`` empty, when the file cannot be understood."""

    pid: Optional[int]
    doing: str


class LockHeld(RuntimeError):
    """Another process holds the lock."""

    def __init__(self, holder: Holder) -> None:
        super().__init__("the lock is held")
        self.holder = holder


def lock_holder(path: Path) -> Optional[Holder]:
    """Who holds it, or ``None`` when there is no lock file."""
    try:
        text = Path(path).read_text(encoding="ascii")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return Holder(None, "")
    pid, _, doing = text.partition(" ")
    if not pid.isdigit() or doing not in (RECORD, DRY_RUN_RUN, HAND_TRADING_RUN):
        return Holder(None, "")
    return Holder(int(pid), doing)


@contextmanager
def run_lock(path: Path, doing: str) -> Iterator[None]:
    """Hold the lock for the length of the block. Raises ``LockHeld`` when the file is already there."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    mine = f"{os.getpid()} {doing}"
    try:
        file = open(path, "x", encoding="ascii")
    except FileExistsError:
        raise LockHeld(lock_holder(path) or Holder(None, "")) from None
    try:
        with file:
            file.write(mine)
    except BaseException:
        path.unlink(missing_ok=True)  # made just now, by this process
        raise
    try:
        yield
    finally:
        _release(path, mine)


def _release(path: Path, mine: str) -> None:
    try:
        if path.read_text(encoding="ascii") == mine:
            path.unlink()
    except (OSError, ValueError):  # left in place: the next start names it and says to delete it
        pass
