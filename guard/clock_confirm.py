"""confirm-clock (day 09): a person says the guard's clock is right now, and what a wrong clock stamped is cleared up.

    python -m guard.approvals --client <settings.yaml> confirm-clock --as NAME

A clock that ran ahead leaves rows and lines stamped later than the time that is now right. Left alone, a review opened
then could come alive again, an approval would outlive its deadline, a note would stay unmarked and an outside read
would hold the team's changes for days. So, in one transaction, everything stamped later than the confirmed time C is
dealt with, and each kind that had any gets one `clock_cleanup` line, with the count and the IDs (a note by its hash):

  reviews        opened or closed later than C: closed at the later of their start and C, by the person
  holds          pending ones made later than C, and approved ones made or approved later than C: cancelled.
                 Running and raised ones are left for a person.
  notes          saved later than C: marked, as if an outside document had been read before
  outside reads  stamped later than C: moved back to C, so they hold for 24 hours from now

Then the `clock_confirmed` line, last, which restarts the audit log's own mark of the latest time seen. A row that cannot
be read refuses the whole confirm. An old audit line stamped ahead cannot be changed: the search for outside reads stops
at the first line more than an hour older than its window, and the `clock_confirmed` line is newer than any such line,
so the line holds for at most 25 hours after C.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from guard import holds, memory, read_record, reviews
from guard.audit import AuditLog, entry
from guard.change_record import Clock, read_time, transaction


def confirm_clock(path: Path, audit: AuditLog, *, client: str, person: str, now: datetime | Clock) -> str | None:
    """A person says the clock is right now. Returns what was confirmed and cleared up, or None if it was not behind.

    Every line is written before the commit, so a line that cannot be written leaves everything as it was. If the
    commit fails, a `not_committed` line says that nothing was confirmed. A clock is read once the write lock is held.
    """
    _hold_back(path, audit, now)
    wrote = False
    try:
        with transaction(path) as conn:
            now = read_time(now)
            clock = read_record.clock_state(conn, now, audit)
            if not clock.behind():
                return None
            reference, why = clock.reference()
            gone = f"{person} confirmed the guard's clock, and it was behind: what it stamped later was cleared up"
            cleared = {
                "reviews closed": reviews.close_ahead(conn, client, now, person),
                "holds cancelled": holds.cancel_ahead(conn, client, now, gone),
                "notes marked": memory.mark_ahead(conn, client, now),
                "outside reads moved back": read_record.restart_reads(conn, client, clock.now),
            }
            for kind, ids in cleared.items():
                if ids:
                    audit.write(entry(
                        at=now, event="clock_cleanup", client=client, agent=None, tool="clock", outcome="allow",
                        reason=f"{person} confirmed the guard's clock: {len(ids)} {kind}", person=person,
                        measures={"kind": kind, "count": len(ids), "ids": ids},
                    ))
                    wrote = True
            audit.write(entry(
                at=now, event="clock_confirmed", client=client, agent=None, tool="clock", outcome="allow",
                reason=f"{person} confirmed the guard's clock: {clock.said()}", person=person,
                measures={"clock_reads": now.isoformat(), "latest_recorded_from": why,
                          "latest_recorded": (reference + timedelta(days=clock.offset_days)).isoformat()},
            ), restart_clock=True)
            wrote = True
            conn.execute("UPDATE guard_clock SET latest_seen = ? WHERE id = 1", (read_record.to_real(clock.now),))
    except BaseException as err:
        if wrote:
            _say_not_committed(audit, client, person, now, err)
        raise
    return f"{clock.said()}; " + ", ".join(f"{kind}: {len(ids)}" for kind, ids in cleared.items())


def _hold_back(path: Path, audit: AuditLog, now: datetime | Clock) -> None:
    """When the clock is behind, first raise `guard_clock` to the later of the two marks, in a transaction of its own.

    If the confirm then fails, or the process dies after its line, the clock still blocks."""
    with transaction(path) as conn:
        clock = read_record.clock_state(conn, read_time(now), audit)
        if clock.behind() and (clock.latest_seen is None or clock.reference()[0] > clock.latest_seen):
            conn.execute("UPDATE guard_clock SET latest_seen = ? WHERE id = 1",
                         (read_record.to_real(clock.reference()[0]),))


def _say_not_committed(audit: AuditLog, client: str, person: str, now: datetime, error: BaseException) -> None:
    """After a rollback: one line saying that nothing was confirmed or cleared up. It never raises."""
    reason = "the clock was not confirmed and nothing was cleared up: the change could not be committed"
    try:
        audit.write(entry(at=now, event=holds.NOT_COMMITTED, client=client, agent=None, tool="clock", outcome="block",
                          reason=reason, person=person))
    except Exception as err:
        error.add_note(f"{reason}; but the line that says so could not be written ({type(err).__name__}: {err})")
