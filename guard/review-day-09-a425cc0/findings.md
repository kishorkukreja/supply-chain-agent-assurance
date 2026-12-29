# Fresh review of the Day 9 rules at a425cc0

Two reviewers got the code and its contract, with no hint of what we thought of it. Claude reran every test below at
a425cc0 and each one fails as described. The reviewers used the same model family as the planner; no other model was asked.
These files are for the Day 9 build to copy. They are not meant for main. `test_rev_agent.py` and `test_rev_scheduled.py`
belong in `agent/tests/`, the others in `guard/tests/`.

## A change can go through when it should wait or stop

1. **A tool listed twice passes the pin check.** The MCP library drops a tool with an invalid `x-mcp-header` before the
   guard counts. `test_rev_pins.py` (3 tests). Send `types.ListToolsRequest` through `session.send_request` instead of
   `session.list_tools()`, so the guard sees what the server wrote. It also stops server text on stderr
   (`test_rev_stderr.py`).
2. **A change asked after a review closed still runs.** `close_review` gets a clock reading from before it had the write
   lock. `test_rev_race.py`, `test_rev_scope.py::test_change_after_recorded_close_does_not_run`. Read the clock inside
   the transaction, for open as well as close.
3. **A closed review is open again when the clock steps back.** `test_rev_scope.py::test_closed_review_stays_closed...`.
   At first judging, a review with `closed_at` set never covers anything. The recheck of an approved hold keeps the
   as-it-stood rule.
4. **A repeat judged from another stock level leaves the old approval alive.** `test_rev_repeat.py`, two
   `test_other_level_*`. In `_hold_change`, look at every hold from `unrun_holds`, not only the fingerprint match.
5. **An approval can run up to 30 seconds past its deadline** while it waits for the write lock.
   `test_deadline_passes_while_waiting_for_the_lock`. Read the clock after the lock is held.

## Agent and launcher

6. **A symlink or hard link gets round the state lock.** `test_rev_agent.py::test_second_process_through_a_link...`.
7. **`scheduled.ts` takes no state lock**, so `start.ts` can open its state file. `test_rev_scheduled.py`.
8. **`scheduled.ts` can exit 0 with no result.** `test_rev_scheduled.py`. The backstop is only in `start.ts`.
9. **SIGQUIT, SIGUSR1 and SIGUSR2 kill the launcher and leave the command running with its review open.**
   `test_rev_launcher.py`.
10. **A command that reads the terminal hangs and Ctrl-C does not end it.** `test_command_reads_terminal`.
11. **`install.sh` accepts a python that only works with the shell's PYTHONPATH**, and installs with no `node` on PATH.
    `test_rev_agent.py`.
12. **Small launcher ones:** the printed close command can be wrong (backslash, a name starting with `-`), and `nohup`
    is overridden. `test_rev_launcher.py`.

## The log says something that is not so

13. **"Cancelled" stays on the log when the cancellation was rolled back.** Four tests in `test_rev_repeat.py`
    (`*_log`, `test_one_failed_decision_line...`).
14. **"Stays approved" is logged for a hold a person rejected or that ran out during the check.** Two tests.
15. **A second missing tool gets no line of its own.** `test_two_missing_tools...`. Put the tool name in the key.
16. **A raised hold whose change row a person resolved directly lets a repeat run**, though the held path refuses it.
    `test_raised_hold_with_row_resolved_is_not_sent_again`.

## Accepted limits, so their two tests are expected to fail

- `test_pin_refused_repeat_then_old_runs`: a repeat refused by the pin check is not judged, so it cancels nothing.
- `test_reviewed_tool_back_in_time_but_retry_delay`: a tool that returns under 60 seconds before the deadline can miss it.

## Two missing tests, found by switching controls off (46 of 48 noticed)

- A changed tool and a call that would be HELD: nothing may be queued. Making the pin check stop only allowed calls
  goes unnoticed.
- A signal that comes before the command starts: the command must never start. Removing that check goes unnoticed.
