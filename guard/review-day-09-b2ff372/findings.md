# Fresh review of the reason number reader at b2ff372

One reviewer, same model family as the planner, given the code and its contract only. Claude reran the tests: 53 fail, 1 passes.
For the Day 9 build to copy from; not meant for main.

This check is a second line. A true number in a false argument already passes it (attack case 17), so a determined
attacker does not need odd characters. Fix what ordinary writing can produce, write the rest down, and stop there.

## Fix: false numbers in ordinary writing

- `test_f1`: "rose 9 to 10%", "9 or 10 percent". A plain number joined to a percentage is a percentage.
- `test_f2`: "growth %: 100", "100 or so percent". A percent sign or word tied to no number makes the numbers of that
  clause unreadable.
- `test_f3`: "-$101", "-(101)", U+2212 with a space. Same treatment as a minus that touches the digit.
- `test_f4`: "$k", "kEUR", "kunits", "mio", "bln", "mill", "pcnt", "per mille".
- `test_f5`, `test_f9`: one rule, not a list. After a number and its gap, a character that is not a letter, a digit or
  known sentence punctuation makes the number unreadable.

## Fix: honest reasons that are held

- `test_h2`: the item's own service target is a known percentage.
- `test_h3`: "100->101" and "**101**".
- `test_h4`: a line break ends a number.
- `test_h1`, only the simple forms: "10\u00d72 = 20" and "10 units/day \u00d7 2 days". Skip it if it makes the reader much bigger.

## Write down as known limits, no code

- `test_f6` (reversed text, digits of mixed scripts), `test_f7` (lookalike separators), `test_f8` (emoji and very new
  digits), `test_f10` (an item code shaped like a quantity), `test_h5` (weeks, "calendar days", slash lists).

## From switching controls off

- No test notices when "100 percent" and "100 pct", with a space, are read as plain numbers. Add both.
- `test_mutation_gaps.py::test_the_true_window_averages_are_accepted` fails: it writes an average as 136.580, which the
  new rule cannot tell from 136,580. The rule is right. Write the test's averages without a zero at the end, as the tools do.
