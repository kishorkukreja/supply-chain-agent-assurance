# Week 1 (22 to 28 Dec): Agent skeleton and guard

## Why the guard comes before the agent

The guard checks standard actions, not an agent. Tests can feed it hand-written tool calls
("propose_policy_change: HC0001 at UK_NORTH, safety stock 5,000 units") without any LLM. So we build and test the guard
first, and connect the agent on day 6. This also proves the guard is independent of the agent:
if it works before any agent exists, it does not depend on ours.

## Daily loop

1. Kish writes the day's risk card in `risk-cards.md` (15 minutes).
2. Turn the card's control into one guard rule, limit or mapping change.
3. Write a test that fails without the rule (property test for limits). Run all tests.
4. One line in the daily log below. Commit as `day NN: <rule>`.

## Plan

| Day | Date | Risk card theme | Guard work |
|---|---|---|---|
| 1 | Tue 22 Dec | Agent calls a tool nobody approved | Guard skeleton: load `actions.yaml` and the mapping, translate tool calls to standard actions, block unmapped tools |
| 2 | Wed 23 Dec | Agent raises safety stock far too much | Limits from each item's demand and lead time (cap and floor), one change per SKU and site per run, change record, plus a Hypothesis property test |
| 3 | Thu 24 Dec | Agent overstocks perishables or overfills a Q-com hub | `shelf_life_cover_cap` and `channel_space_cap`, using Quillmere data |
| 4 | Fri 25 Dec | Light day | Risk card only |
| 5 | Sat 26 Dec | A big change goes through with no human | `approval_threshold` with a hold queue; JSONL audit log (inputs, verdict, trace ID) |
| 6 | Sun 27 Dec | The guard is bypassed | Wrap the guard as an MCP proxy; connect a minimal reference agent through it |
| 7 | Mon 28 Dec | Agent gives a made-up reason | Langfuse tracing; first `reason_matches_trace` check; one-page threat model; week summary and post |

If a day slips, move the rest along. Don't cut the tests.

## Daily log

### Day 1, Tue 22 Dec

Guard skeleton: effect labels on standard actions, mappings translated with `$arg` references, unmapped tools and unmapped or missing arguments blocked with a reason, mappings that leave an action parameter unfilled or fill it with an optional argument rejected (21 tests; the 3 blocking tests fail when the rule is removed). Next: `max_change_pct` (replaced on day 2 by limits from each item's demand and lead time).

### Day 2, Wed 23 Dec

Changed: `max_change_pct` is gone. ChangeSafetyStock limits now come from each item's own demand and lead time. The protection window is lead time plus the ordering interval (7 days, QCOM 1 day), rounded up. A raise cannot end above both the current level and the cap, which is the most demand seen in any window over the last 365 days. A cut cannot end below both the current level and the floor, which is z x sample standard deviation x sqrt(window). There is one change per SKU and site in each calendar month, counted in a SQLite change record that survives restarts. The check and the reservation are one transaction. A change that raised or died blocks its item until a person resolves it. No context, missing data, a gap in history, text, NaN or fractions all block. ChangeReorderPoint, ChangePurchaseOrder, ChangeProductionSlot and MessageSupplier are blocked until they have limits of their own. Rules not built yet are listed as `not_enforced` in `actions.yaml`. 185 tests, including a Hypothesis property test over random histories and proposal sequences. On Quillmere (v0.4, seed 42, 900 pairs) 30 current levels sit above their cap and 293 below their floor (116 of them QCOM), and no floor is above its cap.

Broke: the floor only matches the independent count with the sample standard deviation (ddof=1); the population version gives 290. Turning each rule off in a copy of the repo found three holes in the tests. One rule had no test (duplicate rows in policy_cover.csv). One test matched a word that happened to be in pytest's folder name. Nothing failed when the record's lock was weakened from BEGIN IMMEDIATE to BEGIN DEFERRED (the unique index still stopped a second change, but check and reservation were no longer shown to be one step). All three are fixed, and every rule now fails at least one test when turned off. Concurrent callers that lose the race sometimes saw "a person must check" while the winning change was still running; the reason now says the change may still be running.

Next: shelf-life and Q-com space caps (day 3). Kish was told that every action without limits is blocked, and day 2 was pushed that way. Those actions stay blocked until each has limits of its own. Open: the guard does not yet check how old its data is.

## Week summary
