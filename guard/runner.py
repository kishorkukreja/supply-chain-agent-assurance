"""Run approved holds when the guard proxy is running (day 06).

The proxy's process runs each approved hold once by itself, in a background thread next to the MCP server, so an
approval is used even when the agent that asked is long gone. The runner polls the hold queue read only about once a
second and hands every approved hold, one at a time, to `run_approved`, which stays the only judge. It adds no second
set of checks and does not change `run_approved`'s.
"""
from __future__ import annotations

import sys
import threading
import time
from typing import Any

from guard.approved import run_approved
from guard.guard import AgentMapping, GuardContext
from guard.holds import Hold


class Runner:
    """Runs approved holds, one at a time, for as long as the proxy runs.

    Started and stopped with the proxy. `stop()` waits for a call in progress, so its outcome is still recorded. An
    idle poll writes nothing to the record or the log and takes no write lock.

    Each approved hold goes to `run_approved` with the hold's own stored tool and arguments, the mapping of the agent
    that made it, and a `tool_fn` that sends through the same upstream the proxy uses, once, with no retry. A hold that
    is refused but is still approved afterwards, such as by a locked database or a broken log, is tried again no sooner
    than `retry_delay` seconds. A held call that is no longer approved is not tried again, and a hold whose agent is not
    in the mappings is skipped with one note. Two proxy processes on one queue still run each hold once: `run_approved`'s
    claim decides, and the loser moves on.
    """

    def __init__(
        self,
        context: GuardContext,
        mappings: list[AgentMapping],
        upstream: Any,
        interval: float = 1.0,
        retry_delay: float = 60.0,
    ):
        self.context = context
        self.upstream = upstream
        self.interval = interval
        self.retry_delay = retry_delay
        self.mappings = {mapping.agent: mapping for mapping in mappings}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next_try: dict[int, float] = {}
        self._noted: set[str] = set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="guard-runner", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Signal the loop to stop and wait for a call in progress, so that its outcome is recorded."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()

    # --- The loop --------------------------------------------------------------------------

    def _run(self) -> None:
        last_error: str | None = None
        while not self._stop.is_set():
            try:
                self._poll()
                last_error = None  # a poll worked, so the next problem is worth one new note
            except BaseException as err:  # an exception never stops the loop
                name = type(err).__name__
                if name != last_error:
                    self._note(name)
                    last_error = name
            self._stop.wait(self.interval)

    def _poll(self) -> None:
        holds = self.context.holds.approved_for(self.context.settings.client)
        now = time.monotonic()
        left = {hold.id for hold in holds}
        for hold_id in list(self._next_try):
            if hold_id not in left:
                del self._next_try[hold_id]
        for hold in holds:
            if self._stop.is_set():
                return
            if now < self._next_try.get(hold.id, 0):
                continue
            self._process(hold)

    def _process(self, hold: Hold) -> None:
        mapping = self.mappings.get(hold.agent)
        if mapping is None:
            if hold.agent not in self._noted:
                self._noted.add(hold.agent)
                self._note(f"hold #{hold.id} was made by agent {hold.agent!r}, which is not in the agents file; "
                           "it is skipped")
            return

        def tool_fn(**sent: Any) -> Any:
            return self.upstream.call(hold.tool, sent)

        try:
            decision, _ = run_approved(mapping, hold.id, hold.tool, hold.args, tool_fn, self.context, hold.trace_id)
        except BaseException as err:
            self._note(type(err).__name__)
            if self._still_approved(hold.id):
                self._next_try[hold.id] = time.monotonic() + self.retry_delay
            return
        if decision.allowed:
            return
        if self._still_approved(hold.id):
            self._next_try[hold.id] = time.monotonic() + self.retry_delay

    def _still_approved(self, hold_id: int) -> bool:
        try:
            return any(hold.id == hold_id for hold in self.context.holds.approved_for(self.context.settings.client))
        except BaseException:
            return True

    @staticmethod
    def _note(text: str) -> None:
        print(f"guard runner: {text}", file=sys.stderr, flush=True)
