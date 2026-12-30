# Review of the outside-read record and the clock check (a752082)

A fresh reviewer (same model family; no other model was asked) wrote `test_rev_clock.py`. Claude reran it: 16 fail, 3 pass.
Copy the file into `guard/tests/` to run it. For T3 Code to copy from, not for main.

| # | Finding | Tests | Decision |
|---|---|---|---|
| 1 | Data reads don't move `guard_clock`. After the clock steps back, one refused call or data read writes a back-dated newest line, and the next outside read or approved run goes ahead with nobody confirming the clock | `test_backdated_read_without_confirm_is_lost`, `test_expired_approval_runs_without_confirm` | Fix |
| 2 | Notes, reviews and approvals stamped while the clock ran ahead stay valid after `confirm-clock` | `test_note_saved_while_ahead_is_unmarked_after_confirm`, `test_review_opened_while_ahead_cannot_be_closed_and_comes_alive`, `test_approval_given_while_ahead_lasts_longer` | Fix |
| 3 | An outside read stamped far ahead holds the team's changes until 24 hours after that stamp | `test_read_stamped_ahead_holds_far_longer_than_24h` | Fix with 2 |
| 4 | A demand read stamped up to 5 minutes ahead doesn't count | `test_demand_read_with_two_minutes_drift_counts` | Fix |
| 5 | A `read_at` of minus infinity is skipped | `test_infinite_read_time_is_not_skipped` | Fix |
| 6 | A `clock_confirmed` line whose commit fails is not taken back | `test_confirm_whose_commit_fails_is_taken_back_in_the_log` | Fix |
| 7 | With one table missing, the message names a command that then refuses | `test_named_command_adds_a_missing_table` | Fix the message |
| 8 | The guard is idle and its clock wakes up behind true time but later than the last time seen | `test_read_with_clock_behind_after_idle` | Known limit |
| 9 | Tables added within 24 hours of an outside read: only the log has that read | `test_upgrade_log_read_hidden_by_backdated_line` | Known limit |
| 10 | `resolve` and `resolve-change` are refused while the clock is behind | `test_person_can_record_what_happened_with_clock_behind` | Keep: the person confirms the clock first |
