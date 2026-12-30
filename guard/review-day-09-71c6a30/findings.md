# Review of the four new rules and the stored change values (71c6a30)

A fresh reviewer (same model family; no other model was asked) wrote `test_rev_rules.py`. Claude reran it: 12 cases fail, 61 pass.
No change got through, and no demand data for another window. Copy the file into `guard/tests/` to run it. Not for main.

| # | Finding | Tests | Decision |
|---|---|---|---|
| 1 | A text day count is written to the audit log when the call is blocked by an earlier check (an extra or missing argument, an unusable clock) | `test_text_day_count_is_logged_*` | Fix |
| 2 | `show` counts one cut twice when it was asked in other words, or when its twin already ran. The total is too high, never too low | `test_one_cut_asked_twice_in_other_words_is_counted_twice`, `test_a_cut_that_ran_is_counted_again_through_its_waiting_twin`, `test_the_holds_own_twin_is_added_to_it` | Fix |
| 3 | `show` on a version 1 record fails without naming the upgrade command | `test_show_on_a_version_1_record_still_shows_the_hold_or_names_the_upgrade` | Fix |
| 4 | A YAML merge of a mapping that itself overrides a merge is refused as a repeated key | `test_a_merge_of_a_mapping_that_itself_overrides_a_merge` | Leave: it refuses, and no shipped file uses a merge |
