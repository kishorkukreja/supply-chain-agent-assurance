# Action guard (week 1)

**Question:** what may the safety stock agent do, and when must a planner approve?

**Ship:** a policy file (allowed actions, size limits by vertical and channel, approval thresholds), a guard that
checks every proposed action against it, an audit log, and a one-page threat model.

Rules are written against standard supply chain actions (`actions.yaml`). Each agent connects through a
mapping file (`mappings/`), so the same guard can check our reference agent or a client's agent.
Unmapped tools are blocked by default. See ARCHITECTURE.md, "Assessing any agent".

Status (day 03): `guard.py` loads `actions.yaml` and a mapping, translates tool calls into standard actions
with their effect, and blocks unmapped tools and unmapped or missing arguments. `guarded_call` runs a tool only
when the call is allowed. A safety stock change must also come with its linked values, such as the reorder point.

ChangeSafetyStock is limited by each item's own demand and lead time, never by a percentage:

- protection window = lead time + ordering interval (per client, per channel), rounded up to whole days
- cap: highest total demand in any run of window-length days over the last 365 days, rounded down, at least 1.
  A raise above both the current level and the cap is blocked
- floor: z(service target) x sample standard deviation (ddof=1) of daily demand x sqrt(window), rounded up.
  A cut below both the current level and the floor is blocked
- average: mean daily demand over the same 365 days
- shelf life limit: average x (shelf life in days / 3, rounded down, at least 1 day), rounded down, at least 1
- space limit: average x the channel's days of cover (QCOM 3), rounded down, at least 1. RETAIL and ECOM have none
- raise limit: the cap, lowered to the shelf life and space limits, but not below the floor. If the floor is above
  the cap, the cap stays the limit. A raise above both the current level and the raise limit is blocked. A level
  already above it may move down
- clash: the floor is above the shelf life limit or the space limit. Nothing extra is blocked or held. Every
  limit reason that reports numbers says which limit the floor overrode. It also says, in different words, when the
  floor is more than the average demand in the item's whole shelf life
- data age: today's UTC date minus the older of the demand table's last date and the level date. Above 31 days
  blocks, and so does a date after today. It is checked on every call
- a missing or invalid shelf life, a SKU listed twice in `skus.csv`, or a channel not listed in
  `channel_space_days` blocks
- new_value must be a whole, non-negative number; missing or invalid data, a gap in history, or an unknown
  SKU and site blocks
- one change per SKU and site in each planning run (calendar month, UTC, from the guard's clock)

| File | Holds |
|---|---|
| `limits.py` | The limit maths, as pure functions |
| `linked.py` | Linked value formulas, tolerances and comparisons, as pure functions |
| `planning_data.py` | The guard's own data: current level, lead time, service target, daily demand, shelf life, planning average |
| `change_record.py` | SQLite record of changes that ran. Survives restarts; check and reservation are one transaction |
| `settings.py`, `clients/quillmere.yaml` | Per-client numbers (ordering interval, QCOM at 1 day, run length, shelf life divisor, space days, data age, linked values) |

ChangeSafetyStock needs a `GuardContext` (planning data, settings, change record, clock); without one it is
blocked. Every other change, send or delete action is blocked until it has limits of its own. Reads need no context.
Rules listed under `not_enforced` in `actions.yaml` are not checked yet.

A change whose process died, or whose tool raised, blocks its SKU and site until a person checks the planning
system and calls `ChangeRecord.resolve(change_id, applied, note, now)`. Only `not_applied` frees the run.
Create the record once with `ChangeRecord.create(path)`; the guard refuses a missing or corrupt record rather
than starting a new one. Record files are git-ignored.

## Linked values

A planning system holds values worked out from safety stock: reorder point, min, max, target level. Changing safety
stock alone leaves them wrong. So a ChangeSafetyStock call is blocked unless they come with it and match. The guard
only judges. It never fills in or corrects a value.

Each mapped safety stock tool states one form:

| Form | The call carries | `client_recalculates: true` |
|---|---|---|
| `full_set` | At least one linked value, no components | Refused at load |
| `components` | All of `avg_daily_demand`, `lead_time_days`, `demand_sd`. Linked values are optional | Needed when there are no linked values. Refused with linked values |
| `safety_stock_only` | No linked values or components | Needed, or every call is blocked as incomplete |

new_value, linked and component parameters must be `$name` arguments, never fixed or optional. No argument may fill
two of them.

- The client's settings list its linked values and each formula. A call that maps them must carry exactly that list.
- `lead_time` is safety stock + average demand x lead time, rounded up. `lead_time_plus_interval` also adds the
  channel's ordering interval to the lead time. The formulas are a fixed set in `linked.py`.
- A linked value must be whole units and within 1 unit of its formula.
- A component must be a finite number within 0.001 of the guard's copy. `demand_sd` is the sample standard deviation
  (ddof=1) of the item's 365 days. Linked values are always worked out from the guard's copy, not the sent components.
- Safety stock does not have to equal any formula. The limits above judge it.
- A blocked set does not use the run. One set is one change.

**Planning average.** Linked values and components use the client's own `avg_daily_demand` from `policy_cover.csv`.
With the 365-day average, Quillmere's reorder points differ from the file by -24 to +37 units. The limits still use the
365-day average.

**`client_recalculates`** is a reviewer's statement about the client's system. The guard cannot check it.

A max based on order quantity or minimum order quantity (MOQ) is blocked until its formula is added in code.

## Settings added on day 03

All four are required and checked when the file loads.

| Key | Quillmere | Meaning |
|---|---|---|
| `shelf_life_divisor` | 3 | Cover may not exceed shelf life divided by this. Whole number, at least 1 |
| `channel_space_days` | QCOM 3, RETAIL and ECOM `no_limit` | Days of cover per channel. Whole number of at least 1, or `no_limit` |
| `max_data_age_days` | 31 | Oldest data the guard will judge a change on. Whole number, at least 1 |
| `linked_values` | `reorder_point: lead_time` | The values that must change with safety stock, and each one's formula. Not empty. Unknown names or formulas are refused |

## What the limits do not cover

The limits are on safety stock per item. They do not limit physical stock or a whole hub. In Quillmere (v0.4,
seed 42) the current reorder point is already above the 3-day space limit for 100 of 180 QCOM pairs, and above
the shelf life limit for 277 of 315 perishable pairs.

`quillmere-brands/generate.py` also sets `max_cover_days=21` for RETAIL and ECOM. `SPEC.md` gives a space reason
only for QCOM, so both are `no_limit` here. With 21 days, the raise limit would be below the cap for 769 pairs
instead of 432, the current level would be above the raise limit for 153 instead of 61, and doubling the level
would be blocked for 708 instead of 654. Clashes would stay at 263.

## Deployment

The guard only reads its CSV files. Whoever deploys the guard chooses their path, and nothing in an agent's call
can replace a value. **Requirement, not checked by code:** the agent's account must not be able to write to that
folder. `skus.csv` and `policy_cover.csv` carry no date, so their age is inferred from the demand table.

No approvals, audit log or MCP proxy yet.

Run the tests: `pip install -r requirements-dev.txt && pytest`
