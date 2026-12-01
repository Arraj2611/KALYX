"""The console of run and record: QuickEdit off while they work, and lines written apart from the work, so that a
text selection in a Windows console cannot stop the watching or the alerts. No real console is changed here."""

import threading
import time

import pytest

from app.signals import __main__ as command
from app.signals.console import Console, quick_edit_off
from tests.signals.test_cycle import Dry, ist, quiet


class FakeKernel32:
    """Stands for the Windows console functions. ``mode`` is the console's input mode; None: not a console."""

    def __init__(self, mode=0x01F7, set_works=True) -> None:
        self.mode = mode
        self.set_works = set_works
        self.set_to: list[int] = []

    def GetStdHandle(self, which):
        assert which == -10  # the input handle: QuickEdit is an input mode
        return 7

    def GetConsoleMode(self, handle, pointer):
        if self.mode is None:
            return 0
        pointer.contents.value = self.mode
        return 1

    def SetConsoleMode(self, handle, mode):
        self.set_to.append(mode)
        return 1 if self.set_works else 0


def test_quick_edit_is_turned_off_inside_and_restored_after():
    kernel32 = FakeKernel32(mode=0x01F7)

    with quick_edit_off(kernel32, "win32"):
        assert kernel32.set_to == [(0x01F7 | 0x0080) & ~0x0040]

    assert kernel32.set_to[-1] == 0x01F7


def test_quick_edit_is_restored_also_when_the_work_raises():
    kernel32 = FakeKernel32(mode=0x00E7)

    with pytest.raises(KeyboardInterrupt):
        with quick_edit_off(kernel32, "win32"):
            raise KeyboardInterrupt

    assert kernel32.set_to == [0x00A7, 0x00E7]


@pytest.mark.parametrize("kernel32, platform", [
    (FakeKernel32(mode=None), "win32"),  # input from a file or a pipe
    (FakeKernel32(), "linux"),
    (object(), "win32"),  # functions missing
])
def test_without_a_windows_console_nothing_is_changed_and_nothing_fails(kernel32, platform):
    with quick_edit_off(kernel32, platform):
        pass

    assert getattr(kernel32, "set_to", []) == []


def test_lines_are_written_in_order_and_close_waits_for_them():
    written = []
    console = Console(written.append)

    for number in range(50):
        console.say(f"line {number}")

    assert console.close(5.0) and written == [f"line {number}" for number in range(50)]


def test_a_blocked_console_does_not_hold_up_the_one_who_says_a_line():
    released = threading.Event()
    console = Console(lambda text: released.wait())

    started = time.monotonic()
    for number in range(100):
        console.say(f"line {number}")
    assert time.monotonic() - started < 1.0

    assert console.close(0.2) is False  # gives up waiting; the rest stays unwritten
    released.set()


def test_a_run_goes_on_while_its_console_is_blocked(tmp_path, monkeypatch):
    released = threading.Event()
    monkeypatch.setattr(command, "_print", lambda text: released.wait())
    monkeypatch.setattr(command, "_CONSOLE_WAIT_SECONDS", 0.2)
    dry = Dry(tmp_path, ist(15, 27), quiet)

    try:
        assert dry.run() == 0  # three cycles to the close, though no line could be written
    finally:
        released.set()

    assert len(dry.wing.decisions()) == 3


def test_run_and_record_turn_quick_edit_off_while_they_work(tmp_path, monkeypatch):
    inside = []

    class Spy:
        def __enter__(self):
            inside.append("on")

        def __exit__(self, *exc):
            inside.append("off")

    monkeypatch.setattr(command, "quick_edit_off", lambda: Spy())

    for arguments in (["run"], ["record"]):
        folder = tmp_path / arguments[0]
        folder.mkdir()
        dry = Dry(folder, ist(15, 29), quiet)
        assert command.main(arguments, deps_factory=dry.deps) == 0

    assert inside == ["on", "off", "on", "off"]
