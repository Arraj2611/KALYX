"""The console of ``run`` and ``record``, kept from holding up the work.

In a classic Windows console a mouse click starts a text selection (QuickEdit mode), and while text is selected every
write to the console waits. A run that prints would then stop watching and stop sending alerts. So while ``run`` and
``record`` work, QuickEdit is turned off (and restored on the way out), and their lines are written by a thread of
their own: the work only hands a line over and goes on.
"""

from __future__ import annotations

import ctypes
import queue
import sys
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

_STD_INPUT_HANDLE = -10
_ENABLE_QUICK_EDIT_MODE = 0x0040
_ENABLE_EXTENDED_FLAGS = 0x0080  # needed for a change to QuickEdit to take effect


@contextmanager
def quick_edit_off(kernel32: Any = None, platform: Optional[str] = None) -> Iterator[None]:
    """QuickEdit off while inside, then as it was. Silently nothing when not on Windows or not in a console.
    ``kernel32`` and ``platform`` are for tests."""
    restore = _quick_edit_off(kernel32, platform or sys.platform)
    try:
        yield
    finally:
        restore()


def _quick_edit_off(kernel32: Any, platform: str) -> Callable[[], None]:
    """Turn it off; the way to put the mode back, or a function that does nothing."""
    if platform != "win32":
        return _nothing
    try:
        kernel32 = kernel32 or ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(_STD_INPUT_HANDLE)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.pointer(mode)):
            return _nothing  # not a console: input from a file or a pipe
        before = mode.value
        if not kernel32.SetConsoleMode(handle, (before | _ENABLE_EXTENDED_FLAGS) & ~_ENABLE_QUICK_EDIT_MODE):
            return _nothing
    except Exception:  # a console mode that cannot be changed is only a convenience lost
        return _nothing

    def restore() -> None:
        try:
            kernel32.SetConsoleMode(handle, before)
        except Exception:
            pass

    return restore


def _nothing() -> None:
    pass


class Console:
    """Writes lines on its own thread, in the order given. ``say`` never waits for the console."""

    def __init__(self, write: Callable[[str], None]) -> None:
        self._write = write
        self._lines: queue.Queue[Optional[str]] = queue.Queue()
        self._thread = threading.Thread(target=self._loop, name="console", daemon=True)
        self._thread.start()

    def say(self, text: str) -> None:
        self._lines.put(text)

    def close(self, wait_seconds: float) -> bool:
        """Write what is left, waiting at most ``wait_seconds``; whether all of it was written. A console that stays
        blocked keeps the rest: the thread does not hold up the end of the process."""
        self._lines.put(None)
        self._thread.join(wait_seconds)
        return not self._thread.is_alive()

    def _loop(self) -> None:
        while True:
            text = self._lines.get()
            if text is None:
                return
            try:
                self._write(text)
            except Exception:  # a console that fails must not stop the others' lines
                pass
