# Action guard (week 1)

**Question:** what may the safety stock agent do, and when must a planner approve?

**Ship:** a policy file (allowed actions, size limits by vertical and channel, approval thresholds), a guard that
checks every proposed action against it, an audit log, and a one-page threat model.

Rules are written against standard supply chain actions (`actions.yaml`). Each agent connects through a
mapping file (`mappings/`), so the same guard can check our reference agent or a client's agent.
Unmapped tools are blocked by default. See ARCHITECTURE.md, "Assessing any agent".

Status (day 02): `guard.py` loads `actions.yaml` and a mapping, translates tool calls into standard actions
with their effect, and blocks unmapped tools and unmapped or missing arguments. `guarded_call` runs a tool only
when the call is allowed.

ChangeSafetyStock is limited by each item's own demand and lead time, never by a percentage:

- protection window = lead time + ordering interval (per client, per channel), rounded up to whole days
- cap: highest total demand in any run of window-length days over the last 365 days, rounded down, at least 1.
  A raise above both the current level and the cap is blocked
- floor: z(service target) x sample standard deviation (ddof=1) of daily demand x sqrt(window), rounded up.
  A cut below both the current level and the floor is blocked
- new_value must be a whole, non-negative number; missing or invalid data, a gap in history, or an unknown
  SKU and site blocks
- one change per SKU and site in each planning run (calendar month, UTC, from the guard's clock)

| File | Holds |
|---|---|
| `limits.py` | The limit maths, as pure functions |
| `planning_data.py` | The guard's own data: current level, lead time, service target, daily demand |
| `change_record.py` | SQLite record of changes that ran. Survives restarts; check and reservation are one transaction |
| `settings.py`, `clients/quillmere.yaml` | Per-client numbers (ordering interval, QCOM at 1 day, run length) |

ChangeSafetyStock needs a `GuardContext` (planning data, settings, change record, clock); without one it is
blocked. Every other change, send or delete action is blocked until it has limits of its own. Reads need no context.
Rules listed under `not_enforced` in `actions.yaml` are not checked yet.

A change whose process died, or whose tool raised, blocks its SKU and site until a person checks the planning
system and calls `ChangeRecord.resolve(change_id, applied, note, now)`. Only `not_applied` frees the run.
Create the record once with `ChangeRecord.create(path)`; the guard refuses a missing or corrupt record rather
than starting a new one. Record files are git-ignored.

**Known gap: the guard does not yet check how old its data is.** Quillmere's history ends on 2025-12-30 while
the guard's clock says December 2026. Cap and floor use the 365 days back from the demand table's last date,
not from today. No approvals, audit log or MCP proxy yet.

Run the tests: `pip install -r requirements-dev.txt && pytest`
