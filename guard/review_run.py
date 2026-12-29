"""Run one command inside one review (day 09). guard/reviews.py wires it to the review record.

    python -m guard.reviews --client <settings.yaml> run ... --as NAME -- <command> [args...]

The order is: install the signal handlers, open the review, start the command, wait for it, close that review and only
that one, restore the handlers. The review is closed whatever way the command ends, and the command's own exit code is
kept: 128+N when it died of signal N, 127 when it was not found, 126 when it could not be started.

Signals: SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGUSR1 and SIGUSR2 are passed on to the command, each followed by SIGCONT so
that a stopped command can act on it. A signal that was ignored when the launcher started (nohup, a shell's background
job) stays ignored and the command inherits that.

Terminal: when the launcher is in the foreground of a controlling terminal, the command stays in the launcher's own
process group, so it can read the terminal, Ctrl-Z and fg work, and Ctrl-C and Ctrl-backslash reach both. The launcher then
does not pass SIGINT and SIGQUIT on, or the command would get them twice. Anywhere else the command gets its own
process group and every signal is passed on. A limit: a SIGINT sent to the launcher alone, from another terminal, while
it runs in the foreground of a terminal, is not passed on. Use SIGTERM.

The command gets nothing about the review: no id, no path, no environment variable. Its input and output are the
launcher's own, so everything this launcher prints itself goes to stderr: the command's output may be JSON someone
parses. If the launcher is killed with SIGKILL, or the machine stops, nothing closes the review: it stays open until it
expires (at most 24 hours), and a run that is started again needs a new review.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import TYPE_CHECKING, Callable, Sequence

from guard.approvals import shown

if TYPE_CHECKING:  # guard/reviews.py imports this module
    from guard.reviews import Review

SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT, signal.SIGUSR1, signal.SIGUSR2)
# The terminal sends these to every process of the foreground group, so the command already has them.
FROM_THE_TERMINAL = (signal.SIGINT, signal.SIGQUIT)


def say(text: str, unescaped_end: str = "") -> None:
    """One line on stderr. A terminal that has gone away must not stop the review from being closed.

    `unescaped_end` is printed as it is, for text that is already made safe to show."""
    try:
        print(shown(text) + unescaped_end, file=sys.stderr, flush=True)
    except OSError:
        pass


def in_foreground_of_a_terminal() -> bool:
    """True when this process is in the foreground process group of its controlling terminal."""
    try:
        fd = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:
        return False
    try:
        return os.tcgetpgrp(fd) == os.getpgrp()
    except OSError:
        return False
    finally:
        os.close(fd)


class Relay:
    """Passes a signal on to the command. A signal that comes before the command is known is kept, not lost.

    `shares_terminal_group` is true when the command is in our process group in the foreground of a terminal."""

    def __init__(self, shares_terminal_group: bool = False) -> None:
        self.shares_terminal_group = shares_terminal_group
        self.child: subprocess.Popen | None = None
        self.early: list[int] = []  # signals that came while there was no child to send them to

    def __call__(self, number: int, frame: object) -> None:
        if self.child is None:
            self.early.append(number)
        elif not (self.shares_terminal_group and number in FROM_THE_TERMINAL):
            self._send(number)

    def adopt(self, child: subprocess.Popen) -> None:
        """The child exists: send it every signal that came meanwhile."""
        self.child = child
        while self.early:
            self._send(self.early.pop(0))

    def _send(self, number: int) -> None:
        try:
            self.child.send_signal(number)
            self.child.send_signal(signal.SIGCONT)  # a stopped command only acts on a signal once it runs again
        except OSError:
            pass  # it has just ended


def _install(relay: Relay) -> dict:
    """Takes every signal that is not ignored. One that was ignored at the start stays ignored."""
    return {number: signal.signal(number, relay) for number in SIGNALS if signal.getsignal(number) != signal.SIG_IGN}


def _restore(previous: dict) -> None:
    for number, handler in previous.items():
        signal.signal(number, signal.SIG_DFL if handler is None else handler)


def run_in_review(
    command: Sequence[str], open_it: Callable[[], Review], close_it: Callable[[Review], tuple[Review, bool]],
    how_to_close: Callable[[Review], str],
) -> int:
    """Open a review, run `command`, close that review. Returns the exit code.

    If the review cannot be opened, the error goes up, the command never starts and the handlers are put back.
    """
    relay = Relay(in_foreground_of_a_terminal())
    previous = _install(relay)
    review = None
    code = 1
    try:
        review = open_it()
        say(f"review #{review.id} opened until {review.expires_at.isoformat()}; running {command[0]}")
        code = _run_command(command, relay)
    finally:
        if review is not None:
            code = _close(review, close_it, how_to_close, code)
        _restore(previous)
    return code


def _run_command(command: Sequence[str], relay: Relay) -> int:
    if relay.early:
        say("a signal came before the command started; it is not started")
        return 128 + relay.early[0]
    try:
        # In a terminal's foreground the command stays in our group: a command in the background of a terminal is
        # stopped when it reads it. Anywhere else it gets its own group, so a group signal does not reach it twice.
        child = subprocess.Popen(list(command), process_group=None if relay.shares_terminal_group else 0)
    except OSError as err:
        say(f"cannot start {command[0]!r}: {err.strerror or err}")
        return 127 if isinstance(err, FileNotFoundError) else 126
    relay.adopt(child)
    status = child.wait()
    return 128 - status if status < 0 else status


def _close(review: Review, close_it: Callable, how_to_close: Callable[[Review], str], code: int) -> int:
    """Close this review only. A failure says how to close it by hand and never hides the command's own code."""
    try:
        _, closed = close_it(review)
    except Exception as err:
        say(f"error: review #{review.id} could not be closed ({str(err) or type(err).__name__}); it stays open until "
            f"{review.expires_at.isoformat()}; close it with: ", unescaped_end=how_to_close(review))
        return code or 1
    say(f"review #{review.id} closed" if closed else f"review #{review.id} was already closed by someone else")
    return code
