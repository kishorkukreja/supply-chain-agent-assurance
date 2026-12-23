# Week 1 (22 to 28 Dec): Agent skeleton and guard

## Why the guard comes before the agent

The guard checks standard actions, not an agent. Tests can feed it hand-written tool calls
("propose_policy_change: HC0001 at UK_NORTH, +400%") without any LLM. So we build and test the guard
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
| 2 | Wed 23 Dec | Agent raises safety stock far too much | `max_change_pct` rule plus a Hypothesis property test |
| 3 | Thu 24 Dec | Agent overstocks perishables or overfills a Q-com hub | `shelf_life_cover_cap` and `channel_space_cap`, using Quillmere data |
| 4 | Fri 25 Dec | Light day | Risk card only |
| 5 | Sat 26 Dec | A big change goes through with no human | `approval_threshold` with a hold queue; JSONL audit log (inputs, verdict, trace ID) |
| 6 | Sun 27 Dec | The guard is bypassed | Wrap the guard as an MCP proxy; connect a minimal reference agent through it |
| 7 | Mon 28 Dec | Agent gives a made-up reason | Langfuse tracing; first `reason_matches_trace` check; one-page threat model; week summary and post |

If a day slips, move the rest along. Don't cut the tests.

## Daily log

### Day 1, Tue 22 Dec

Guard skeleton: effect labels on standard actions, mappings translated with `$arg` references, unmapped tools and unmapped or missing arguments blocked with a reason, mappings that leave an action parameter unfilled or fill it with an optional argument rejected (21 tests; the 3 blocking tests fail when the rule is removed). Next: `max_change_pct`.

## Week summary
