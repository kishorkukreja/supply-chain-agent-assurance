# Review of the guard rules added on 29 December

29 Dec 2026, guard at 363db50, Python 3.13. Nothing was fixed or pushed.
To run a test file, copy it into `guard/tests/` and run `pytest guard/tests/<file>`. The data in the tests is made up.

## Do the tests notice when a rule is off?

All six rules were switched off one at a time, and tests failed each time. With smaller faults in the same rules, 72 were
planted by hand (not mutmut): 70 were caught. The other two passed the whole guard suite (2,189 passed, 1 skipped):

| Fault | Effect | Missing test |
|---|---|---|
| The 7-day rule looks at an item's first change, not its last | From the third change on, the rule would stop working | `test_probe_gaps.py::test_the_last_change_counts_not_the_first` |
| The monthly cut total also holds raises | Raises would wait for no reason | `test_probe_gaps.py::test_a_raise_is_not_held_for_the_total_of_cuts` |

The code is right in both places today. Both tests pass on 363db50 and fail with the fault planted.

## Holes, each with a failing test

Three fresh reviewers looked for these. I ran every test again myself. "Wait" means wait for a person.

### The agent can cause these

| # | What happens | Where | Failing tests | Weight |
|---|---|---|---|---|
| 1 | A false number passes the reason check when its pieces are true numbers: "101 thousand units", "100-percent", "10x", "1 100", "1,100," before a comma | `reasons.py` `_WESTERN`, `_INDIAN`, `_classify`, `_SIZE`, `_collapse` | `test_probe_c.py`: `test_proxy`, `test_thousands_number_before_a_comma`, `test_size_words`, `test_percent_forms`, `test_multiples_powers_and_signs`, `test_other_separators` | Medium |
| 2 | Digits in the item's own code count as the matching number when the code is in small letters or joined to other text, so a reason with no real number runs ("Demand has doubled for sku1") | `reasons.py` `_drop` | `test_probe_c.py::test_code_digits_count_as_the_match` | Medium |
| 3 | A held change is asked again after an outside read. The person's view doesn't mention the read, and an approval of the old request runs. The README says both that a new hold label cancels the approval and that a later read doesn't | `holds.py` `find_or_add`, `approved.py` `_recheck_change` | `test_probe_a.py`: `test_asking_again_after_a_read_shows_the_approver_the_read`, `test_a_change_asked_after_the_read_does_not_run_on_an_older_approval` | Medium |
| 4 | An agent asks before reading demand and is held, reads demand, asks again and the change runs. The first request stays in the queue and keeps one of the 20 places for up to 48 hours. The README says the old hold stays, but was written before the limit of 20 | `guard.py` `_change` | `test_probe_b.py::test_break_an_identical_call_runs_past_its_own_waiting_request` | Medium |

On 1: "thousand", "-percent" and "times" after the proposed new level passed the reason check for all 778 Quillmere
item and site pairs that can be raised by one unit (generator v0.5 data; the other 122 are blocked by a limit). An agent
can already put a false claim in words beside a true number, so this adds little power to an attacker. It does break the
README's "a size suffix never matches" and "a percentage matches only a known percentage".

### These need a fault, a data change or an operator's mistake

| # | What happens | Where | Failing tests | Weight |
|---|---|---|---|---|
| 5 | The clock steps back more than 25 hours for one call and recovers. The 24-hour hold is then missed, and a note saved in that time loses its mark for good. An outside read made while the clock is behind is missed too. The README says a clock that steps back can't hide a read | `audit.py` `_entries_backwards`, `guard.py` `_outside_reads` | `test_probe_a.py`: `test_clock_back_for_one_call_then_right_hides_the_read`, `test_a_note_saved_behind_the_old_line_is_marked`, `test_read_made_while_the_clock_is_behind` | Medium |
| 6 | Damaged log lines are skipped, and an emptied log is trusted, so the 24-hour hold is lost. Threat 10 says the guard never lets a call through because something broke | `audit.py` `_parsed_entry`, `AuditLog.open` | `test_probe_a.py`: `test_damaged_line_of_the_read`, `test_log_emptied_by_rotation`, `test_teammates_read_line_with_a_missing_field` | Medium |
| 7 | A unit cost changes in a data refresh. An approval given at 1,600 of stock value runs at 19,920. Cuts already made this month are also counted at the new cost, so the total can shrink | `approved.py` `_recheck_change`, `guard.py` `_run_value` | `test_probe_b.py`: `test_break_approval_runs_at_a_value_nobody_saw_after_a_refresh`, `test_break_a_lower_unit_cost_shrinks_cuts_already_made` | Medium |
| 8 | Several cuts are approved while each shows a month total of 40,000, and they run up to 140,000. The README accepts this for raises, but doesn't mention cuts | `approved.py` `_recheck_change` | `test_probe_b.py::test_break_approval_runs_at_a_total_nobody_saw` | Medium |
| 9 | The tool server cuts off its reply, and a short piece of the document lands in the proxy's error output | `upstream.py` `_call`, through the MCP library's own logging | `test_probe_a.py::test_a_broken_answer_puts_no_text_in_any_log[cut]` | Low |
| 10 | Changing `clock_offset_days` ends the 7-day wait and restarts the month total. Only possible with made-up data | `change_record.py` `_last_started`, `_run_moves` | `test_probe_b.py`: the two `test_break_editing_the_clock_offset_*` | Low |
| 11 | A change row with a damaged month is left out of the total | `change_record.py` `_run_moves` | `test_probe_b.py::test_break_a_damaged_run_is_left_out_of_the_total` | Low |
| 12 | A setting written twice loads, and the last one wins. A second `demand_read: not_required` turns that rule off | `settings.py` `load_settings` | `test_probe_a.py::test_a_setting_written_twice_is_refused` | Low |
| 13 | A demand read made while the clock runs ahead counts as fresh later: a read 40 hours or 3 days old let a change run. It happens only when no log line older than about 25 hours, written after the clock was put right, stops the search first. Skipping old lines to fix 5 would remove that stop | `guard.py` `_is_demand_read`, `audit.py` `_entries_backwards` | `test_probe_clock_ahead.py` (3 of its 6 tests fail; 3 are controls) | Low |

### Honest reasons that wait for no good reason

"Raise to 1,050, from 1,000", "7 and 28 days averages", "28‑day" with a typographic hyphen, and the item code in small
letters. Tests: `test_probe_c.py`: `test_honest_thousands`, `test_honest_windows`, `test_honest_own_code`.

## Lower priority or already accepted

- All-digit item or site codes can hide a false number (`test_numeric_codes_hide_numbers`). Quillmere has none.
- Rare digit symbols and reversed text (`test_digits_shown_but_not_read`).
- Text sent as a document ID is repeated in the refusal (`test_a_quote_used_as_an_id_is_not_repeated`). The threat model
  already accepts this.

## What held

No reviewer found a way for the agent alone to get past the 24-hour hold (new or repeated through a teammate), the
28-day demand read, the cut total, the 7 days or the 20 places, with a steady clock, an intact log and no approval given.
Parallel cuts, parallel runs of one approval, odd document IDs, wrongly typed day counts, junk text in the log and a
changed clock offset between read and change were all tried. A review can't prove there is no other way.

All reviewers were Claude; no other model was used.
