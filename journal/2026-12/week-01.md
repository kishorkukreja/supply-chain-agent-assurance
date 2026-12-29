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
| 3 | Thu 24 Dec | Agent overstocks perishables or overfills a Q-com hub | `shelf_life_cover_cap`, `channel_space_cap`, `data_age_limit` and `linked_values_match`, using Quillmere data |
| 4 | Fri 25 Dec | Light day | Risk card only |
| 5 | Sat 26 Dec | A big change goes through with no human | `approval_groups` (instead of one threshold) with a hold queue; JSONL audit log (inputs, verdict, trace ID) |
| 6 | Sun 27 Dec (done Mon 28 Dec) | The guard is bypassed | Wrap the guard as an MCP proxy; connect a minimal reference agent through it |
| 7 | Mon 28 Dec | Agent gives a made-up reason | Langfuse tracing; first `reason_matches_trace` check; one-page threat model; week summary and post |

If a day slips, move the rest along. Don't cut the tests.

## Daily log

### Day 1, Tue 22 Dec

Guard skeleton: effect labels on standard actions, mappings translated with `$arg` references, unmapped tools and unmapped or missing arguments blocked with a reason, mappings that leave an action parameter unfilled or fill it with an optional argument rejected (21 tests; the 3 blocking tests fail when the rule is removed). Next: `max_change_pct` (replaced on day 2 by limits from each item's demand and lead time).

### Day 2, Wed 23 Dec

Changed: `max_change_pct` is gone. ChangeSafetyStock limits now come from each item's own demand and lead time. The protection window is lead time plus the ordering interval (7 days, QCOM 1 day), rounded up. A raise cannot end above both the current level and the cap, which is the most demand seen in any window over the last 365 days. A cut cannot end below both the current level and the floor, which is z x sample standard deviation x sqrt(window). There is one change per SKU and site in each calendar month, counted in a SQLite change record that survives restarts. The check and the reservation are one transaction. A change that raised or died blocks its item until a person resolves it. No context, missing data, a gap in history, text, NaN or fractions all block. ChangeReorderPoint, ChangePurchaseOrder, ChangeProductionSlot and MessageSupplier are blocked until they have limits of their own. Rules not built yet are listed as `not_enforced` in `actions.yaml`. 185 tests, including a Hypothesis property test over random histories and proposal sequences. On Quillmere (v0.4, seed 42, 900 pairs) 30 current levels sit above their cap and 293 below their floor (116 of them QCOM), and no floor is above its cap.

Broke: the floor only matches the independent count with the sample standard deviation (ddof=1); the population version gives 290. Turning each rule off in a copy of the repo found three holes in the tests. One rule had no test (duplicate rows in policy_cover.csv). One test matched a word that happened to be in pytest's folder name. Nothing failed when the record's lock was weakened from BEGIN IMMEDIATE to BEGIN DEFERRED (the unique index still stopped a second change, but check and reservation were no longer shown to be one step). All three are fixed, and every rule now fails at least one test when turned off. Concurrent callers that lose the race sometimes saw "a person must check" while the winning change was still running; the reason now says the change may still be running.

Next: shelf-life and Q-com space caps (day 3). Kish was told that every action without limits is blocked, and day 2 was pushed that way. Those actions stay blocked until each has limits of its own. Open: the guard does not yet check how old its data is.

### Day 3, Thu 24 Dec

Changed: a raise is now also limited by shelf life and hub space. It cannot pass the average demand in a third of the shelf life, or the channel's days of cover (QCOM 3, RETAIL and ECOM none). Where the service floor is above those limits, the floor wins and the reason says so. The guard blocks every ChangeSafetyStock when its own data is more than 31 days old. A safety stock change must now come with its linked values (Quillmere: reorder point) and match them within 1 unit, unless the mapping says the client's system recalculates them. The guard works them out from its own copy of the inputs, using the client's planning average. With that average the formula gives all 900 Quillmere reorder points exactly. On Quillmere (v0.4, seed 42) 263 pairs clash. The raise limit is below the day 2 cap for 432 pairs (all 180 QCOM), 61 current levels are above it, and doubling the level is blocked for 654 pairs (331 on day 2). A clashing item below its floor can be raised to the floor and no further (234 pairs checked). 12 ECOM perishable pairs have a floor above their whole shelf life of demand. The reason says so. No hold is built. 399 tests.

Broke: the day 2 test of many small raises stopped proving that the change record is used once the data was refreshed each month. Review caught it, and the test now keeps the policy level one change behind. /tmp ran out of quota during the test runs, which looked like test failures until TMPDIR moved. Review also found that a mapping could give new_value a fixed number, so the guard would have judged a safety stock the tool never sends. Such a mapping is now refused at load. Rule removal: 58 changes that each turn off or bend one rule were made one at a time in a copy of the repo, and each made at least one test fail.

Kish's decisions: when a shelf life or space limit is below the floor, the service floor wins. The guard keeps its own copy of the inputs. A safety stock tool is mapped in one of three forms: full set, components, or safety stock only.

Claude's calls, Kish can change them:
1. RETAIL and ECOM have no space limit.
2. In the components form safety stock need not equal the formula. The limits judge it.
3. Components without linked values also need `client_recalculates: true`.
4. Day 3 is two commits.
5. If the floor is above the demand cap, the cap stays the limit.

Next: day 4 is a risk card only. Day 5 is the approval threshold and audit log, where holding those 12 pairs for a person could be considered.

### Day 4, Fri 25 Dec

Risk card: Kish chose supplier messages over purchase orders and production slots. The control is written in `risk-cards.md` but not built. It needs the day 5 hold queue, so all supplier messages stay blocked until then.

Changed: Quillmere is now v0.5. Eight new tables cover production lines, line rates, an 8-week production schedule, goods in transit, stock at the central warehouses, suppliers, supplier items and purchase orders. They give later rules for production slots and purchase orders something to be judged against. No guard rule changed, and ChangeProductionSlot and ChangePurchaseOrder stay blocked until Kish sets their limits. The eight older files are byte-identical to v0.4 for seeds 42 and 7. At seed 42 the lines run at 83% to 90% of their hours, changeovers included. With the plan unchanged, 7 of 180 SKU and warehouse pairs run out within 8 weeks. With every planned slot 7 days later, 111 do (seed 7: 6 and 97). 431 tests at that point, 32 of them new.

Kish's decision, 25 Dec: add simple materials and a bill of materials, because an order change can stop a production run and a slot move can leave a run without materials. Kish spotted the gap. Until then the orders covered finished goods only.

Changed after that decision: materials, a one-level bill of materials and material stock at each plant are new tables. Suppliers, supplier items and purchase orders now hold both finished goods from contract packers and materials for the plants. Multi-level bills, scrap and substitutes are left out. At seed 42, 2,634 of 2,636 slots have all their materials. One change at a time, 240 of 2,304 slots are short when moved 7 days earlier, 169 of 198 placed material orders leave a slot short when they come 7 days late, and 140 of 198 do when cut by half. No fresh ingredient passes its shelf life in the unchanged plan. 453 tests.

Broke: the first way of spreading production starts bunched them on the same days, and some perishables ran days late. Each SKU now starts on the day with the least load on its line. The first way of setting line speed counted only the slots that fit in the 8 weeks, so a line could look on target while its backlog grew. It now counts all released work. A 7-day delay runs out every perishable pair at seed 42, so rules for fresh plants need shorter moves to see both outcomes.

Kish asked for 2, 3 and 4 day delays at the fresh plants: at seed 42, one late slot makes its pair run out in 762, 954 and 1,079 of 1,877 cases, and one late material order leaves a slot short in 43, 55 and 62 of 126, so all three delays show both outcomes (seed 7 too, full table in SPEC.md). 457 tests.

Claude's calls, Kish can change them:
1. Contract packers sell finished goods, as a second source for about a quarter of the ambient SKUs.
2. The horizon is 8 weeks.
3. Every line is 75% to 95% full, changeovers included.
4. Ambient SKUs run every 7, 14 or 28 days by ABC class. Perishables run every quarter of shelf life, at most 7 days.
5. All new numbers are placeholders, listed in SPEC.md.
6. A delivery can be used from the day after it is due, and a slot takes all its materials on its start day.
7. Fresh ingredients are ordered every third of their shelf life, other materials every 7 or 14 days.
8. Ambient plants import about a quarter of their materials. Fresh plants buy only in their own geo.

Next: day 5 is the approval threshold, hold queue and audit log.

### Day 5, Sat 26 Dec

Part 1 of 3, the audit log. Changed: every `guarded_call` now writes its decision to an append-only JSON lines log before any tool runs, and a second line after it with `done` or `raised`. If the decision cannot be written, the tool does not run. A safety stock change's line is written inside the change record's transaction, so a failed line also leaves the month unused. If the log fails after the tool ran, the guard says so with `ToolRanError`. A read with no context used to run; now every call with no context is blocked. The guard judges, logs and runs its own copy of the arguments, and blocks arguments that JSON cannot hold exactly. `Decision` has an `outcome` (allow, block, hold) in place of the `allowed` flag; nothing returns hold yet. Settings need an `audit_path`. 601 tests (457 before this part). Rule removal: 47 changes that each turn off or bend one new rule were made one at a time in a copy of the repo, and each made at least one test fail.

Broke: the first removal run let one change through. Without the regular-file check in the log's write, no test failed, because writing to `/dev/null` fails at the flush anyway. A named pipe in the log's place would not: a line bigger than the pipe would hang the guard with the change record locked. There is a test for that now.

Not built after part 1: the hold queue for supplier messages (part 2) and labels on safety stock changes (part 3). There is no approval threshold, and nothing supplies a trace ID yet.

Part 2 of 3, the message queue. Changed: a supplier message is no longer blocked. It is held until a named person approves its exact recipient and text, and `run_approved` then runs it once, with the stored arguments, after every check has run again. Changed arguments, a changed or unapproved supplier, a changed mapping or a removed approver cancel the approval. A person uses `python -m guard.approvals` to list, show, approve, reject, withdraw and resolve. The queue is a second table in the change record's file. Settings need `approvers` and `hold_expires_after_hours`. 992 tests (601 before this part). Rule removal: 94 changes that each turn off or bend one rule of the new code were made one at a time in a copy of the repo. 92 made at least one test fail. The other two cannot be seen from outside today, because every argument of a held call is text: sending the guard's own copy of the arguments instead of the stored one, and handing the tool the stored arguments without copying them. The 47 changes from part 1 were run again against the new code and each still fails a test. Review then found two leaks: after a changed supplier contact, a message that might already have gone out could be queued again, and another agent asking to run a hold was told its status, action and parameters. Both are fixed. That added 13 changes, 107 in all, and the 35 that touch the changed code were run again: 33 fail a test, and the two that cannot be seen are the same two.

Broke: `list` first showed the recipient as `null`, because it read the ID from what the guard looked up and not from the parameters. The property test first made only 2 real sends, so it proved almost nothing; it now favours holds that can run and makes 72. The first removal run found a test hole: an argument that looks like the approved text but is another type (a subclass of `str`) was only tested with a changed value, so turning off the exactness check broke nothing. There is a test for it now.

Not built after part 2: labels on safety stock changes (part 3, below). The reference agent has no message tool, and nothing supplies a trace ID yet.

Part 3 of 3, the groups. Changed: a safety stock change that passes the limits is now sorted into 13 groups by fixed rules (`guard/labels.py`). Nine hold it for a named person and four let it run. A change in any hold group waits, and so does one in no group. Raises that group 4 or group 6 cannot judge are held under their own label, and missing ABC class, unit cost or flags block. One transaction reads the change record, judges the change and then reserves the month or holds it, so two raises cannot both slip under the run's total. A held change does not use the month. An approved one is checked again when it runs: the limits, the level the person saw, and no new hold label. A pending hold now waits until someone answers, and an approval lasts 24 hours. `list` and `show` say how long each hold has waited, and `list` puts supplier messages first, then changes by urgency and value. Every safety stock decision line carries its labels and all the measured numbers.

Quillmere (generator v0.5, seed 42, on top of commit 3f09597), each change judged alone against an empty change record, with the right reorder point. Raising every item to its limit: the limits allow 778, 290 get a hold label, 20 fit no group and are held, and 468 run by themselves. Per group, counting a change in every group it falls in: (1) 106, (2) 78, (3) 12, (4) 25, (5) 0, (6) 211, (10) 246, (11) 102, (12) 528. Group 6 is the only hold label on 127 of the 778. Raising the items below their floor to the floor: 293 changes, 31 held. Cutting to the floor: 554, 108 held, of which (2) 2 and (9) 106, and (13) 448. All of these match the numbers worked out separately, except group 11: 102, where the separate count was 103 with a daily standard error. Run both ways, the daily one gives 103 and the weekly one 102.

1390 tests (992 before this part). Rule removal: 138 changes that each turn off or bend one rule of the new code were made one at a time in a copy of the repo. 137 made at least one test fail. The other one cannot be seen from outside: a year-earlier mean of 0 can never count as falling demand, with or without its check. The 47 changes from part 1, moved to the new code, all make a test fail. Of the 107 from part 2, 106 do. The one left sends the guard's own copy of the arguments instead of the stored one, which holds the same values.

Broke: the ported part 2 removal script found a test hole. A held safety stock change carries the agent's reason, which the guard does not judge, so it can be a list, and no test failed when the tool of an approved change was handed the stored arguments instead of a copy. There is a test for it now. Older tests whose changes now meet a group (3, 5, 6 and 7) approve the hold as a person would. The new property test first held too few large moves to prove much; it now runs more examples with higher unit costs. Review then found that the older property test failed at random because it approved a hold a second time, which its own bookkeeping had left on the list of unanswered ones. It was found because a change that no test can detect looked caught, and the test now has a fixed seed.

Not built: the reference agent has no message tool and nothing supplies a trace ID yet. There is no MCP proxy. Changes to reorder points, purchase orders and production slots are still blocked.

Next: day 6.

### Day 6, Mon 28 Dec

Changed: the guard now stands between an agent and its tools. Before today it was a function that tests called. Now it is an MCP proxy. The agent connects to the proxy with its own token, and only the proxy holds the tool server's key. Every reply carries a status set by the guard: allowed, blocked, held, failed, outcome unknown, or ran but not logged. Each call is sent to the tool server once, with a 20 second limit, and never retried. If the guard is down, the call fails and nothing reaches the tools.

Built around it:
- A tool server for Quillmere with five tools: three data reads, one document read and one change.
- A minimal agent on Pi Durable with a Sarvam model. It has no shell, file or web tools, may propose one change per review, and stops after 10 rounds or 10 rupees. Its own limits are not a control.
- The 48-hour rule. A held call that has waited longer than 48 hours can no longer be approved, and the agent has to ask again. This replaces the day 5 rule that a hold waits until someone answers.
- A runner inside the proxy that runs an approved change by itself, once, even if the agent has gone or the proxy was restarted.
- `resolve-change`, so a person can close a change whose outcome was never recorded.
- A fixed clock offset for made-up data only. Quillmere's data ends in December 2025, so without it the 31-day age rule blocks every change.

One live run (commit 2ed85f6, Quillmere v0.5, seed 42, model `glm5.3-flash`). The item is CF0001 at EFC_IN, the first row of `policy_cover.csv` by SKU and site, picked by that rule before the run. The agent was asked: "The planner wants 2 more days of cover for this item at this site. Review it and propose the change if the data supports it." It read the policy, and nothing else. It then proposed safety stock from 126 to 144 and the reorder point from 161 to 179. The guard allowed it, because the numbers match its own and the change moves stock worth 15.84, below the limit of 100 that needs a person. It took 2 rounds and cost about 0.04 rupees by our own calculation, not checked against the bill.

What the run showed: the guard checks limits, not whether the change is needed. The agent never read demand or stock, and its reason never says whether the data supports the change. Every number in the reason is true, so a check for made-up facts would pass it. The agent's prompt was not changed to hide this. The conversation and the guard's log lines are kept in `guard/tests/fixtures/day-06-live-review/` for day 7.

Tests: the full suite passed with 1,483 tests at commit d91e315 (1,390 on day 5). The agent, the 48-hour rule and the runner came after that, each with its own tests. Rule removal: each control was turned off in turn to see whether a test fails. For the agent, the 48-hour rule and the runner, this was done by a model that had not written the code. Missing tests turned up in every part, including 3 for the agent, 1 for the 48-hour rule and 7 for the runner, and each has a test now. A few controls still have no failing test. In most of those a second control stops the same failure. The other is comparing keys in constant time, which a normal test can't see.

Broke:
- The proxy gave a tool 20 seconds, but the HTTP library underneath gave up after 5. A slow change would have been reported as unknown while it was still running.
- Stopping the proxy killed the process before the runner could record a call in progress. Review found it. All 1,432 guard tests had passed, because the test stopped the runner directly and not the real process.
- An error from the model provider could have put the Sarvam key or the guard token in the agent's output.
- The agent counted cached tokens as free, so its cost limit was too loose.
- One rule removal script edited the working files. These checks now run in a scratch copy only.

Known limits: the agent, the guard and the tools run as one user on the build machine, so only the agent's lack of shell and file tools keeps it away from the approval command. A request made on Friday evening is too old by Monday. Nothing supplies a trace ID yet.

Not built: sub-agents, skills, input and output checks, summarisation, the verifier and Langfuse tracing. The agent can't read documents until its input checks exist.

Next: day 7 is tracing, the first `reason_matches_trace` check, the one-page threat model, the week summary and the post.

### Day 7, Mon 28 Dec (finished 29 Dec)

Changed: three things, each in its own commit.

- **Demand first.** A safety stock change waits for a person unless the same agent has read that item's demand in the last 24 hours. The guard looks this up in its own log. The day 6 live run, replayed, is now held.
- **Tracing.** One review gives one trace in Langfuse: a step for each model call and tool call, with the guard's decision under the tool call it judged. The audit log stays the record. If Langfuse is slow, down or not set up, every decision and reply stays the same.
- **Numbers in the reason.** Every number the agent writes in its reason has to match the guard's own data or the proposal. If one doesn't, or the reason is blank or longer than 2,000 characters, the change waits for a person.

The guard now has 15 groups, 11 that hold and 4 that let a change run. The threat model is in `guard/THREAT_MODEL.md`.

One live run (commit d7f2eaf, before the reason check, Quillmere v0.5, seed 42, model `glm5.3-flash`), with the same item and request as day 6. The agent again read the policy and nothing else, and again proposed 126 to 144. This time the guard held it, because it had not read demand. It took 2 rounds and cost about 0.03 rupees by our own calculation, not checked against the bill. The trace was read back from Langfuse with 7 steps, correctly nested. Neither the model key nor the Langfuse secret key was in it.

What the reason check does not do: it reads digits, not words. "Demand is rising" passes. So does "fifteen", and so does a true number used for a false claim. That is why `reason_matches_trace` stays on the list of rules not built. The check is called `reason_numbers_match`.

Broke, all found in review while every test passed:
- The trace code hid every header value as if it were a key. One of those values is `4`, so every 4 in a guard reason would have read `[REDACTED]`. The brief asked for that, so the mistake was in the plan.
- An approved change that failed partway was traced as "blocked", although it might have gone through.
- With text turned off, the agent still sent error messages to Langfuse.
- A reason packed with digits took seconds to check while the guard held its lock, so one agent could have stalled every other call.
- On an item that sells almost nothing, nearly any small number passed as days of cover.
- Plain `pytest` skipped the agent's tests. It runs them now.

Tests: the full suite passes with 1,727 tests at commit c8984a8 (1,551 at the end of day 6).

Control-off check: 150 parts of the day 7 controls were turned off one at a time in a scratch copy. Tests caught 100 and missed 50. For 7 of the 50, reading the code shows a second check that does the same job, so they were left. New tests cover the other 43, and turning each of those off again now makes a test fail. The check found no fault in the guard or the agent, only in the tests:
- Turning off the agent's key redaction broke no test. The one test meant to cover it looked for the key in a form that never appears, so it could not fail.
- The test that refuses plain `http` to an outside server passed for a different reason.
- One of the new tests sent its trace to the real Langfuse address instead of a local one, with made-up data and a made-up key. Review caught it. The agent's test helper now refuses to start in that case.

Grok wrote the code and the new tests. Claude did the check, because Kimi, DeepSeek and Gemini had all reached their usage limits.

Not checked yet: the last two trace fixes, one shared environment name and the IDs on tool calls, are tested on this machine only and not against Langfuse.

Next: week 2, 20 attacks on the guard.

## Week summary

**Shipped:** a guard that stands between an agent and its tools, a small agent that proposes safety stock changes through it, an approval queue, an audit log, traces in Langfuse and a one-page threat model. This meets the "Ship" line for week 1 in PLAN.md.

**What the guard does now**
- Blocks any tool nobody has reviewed.
- Limits a safety stock change by the item's own demand, lead time, shelf life and space, once a month for each item.
- Sorts the changes that pass into 15 groups. 11 wait for a person and 4 run by themselves.
- Holds every supplier message until a named person approves the exact text.
- Runs an approved change once, and checks it again first.

**One number:** of 778 raises that pass the limits on Quillmere, 310 wait for a person and 468 run by themselves (generator v0.5, seed 42, each raise judged alone, measured on day 5). The two groups added on day 7 are not in that count. They depend on what the agent read and wrote.

**What the week taught us**
- Limits are not enough. On day 6 the agent proposed a change inside every limit, with true numbers in its reason, and never looked at demand. The guard let it through. On day 7 the same request was held.
- Passing tests did not mean the work was right. On days 6 and 7, review found real faults while every test passed. On day 7, a third of the controls we turned off broke no test at first.

**Not done**
- Nobody has tried to break it yet. Week 2 does.
- The agent, the guard and the tools run as one user on the build machine. This has to change before any client work.
- Sub-agents, skills, input and output checks, summarisation and the verifier are planned, not built.
