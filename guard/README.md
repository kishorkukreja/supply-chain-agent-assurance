# Action guard (week 1)

**Question:** what may the safety stock agent do, and when must a planner approve?

**Ship:** a policy file (allowed actions, size limits by vertical and channel, approval thresholds), a guard that
checks every proposed action against it, an audit log, and a one-page threat model.

Rules are written against standard supply chain actions (`actions.yaml`). Each agent connects through a
mapping file (`mappings/`), so the same guard can check our reference agent or a client's agent.
Unmapped tools are blocked by default. See ARCHITECTURE.md, "Assessing any agent".

Status (day 05): `guard.py` loads `actions.yaml` and a mapping, translates tool calls into standard actions
with their effect, and blocks unmapped tools and unmapped or missing arguments. `guarded_call` writes each decision
to the audit log and runs a tool only when the call is allowed. A safety stock change must also come with its linked
values, such as the reorder point. A supplier message is held until a named person approves it
(see "Supplier messages and approvals").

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
| `holds.py` | The hold queue: a second table in the same SQLite file, its states and deadlines |
| `suppliers.py` | The client's supplier list, read fresh each time, and the checks on a message's text |
| `approved.py` | `run_approved`: runs an approved hold once |
| `approvals.py` | A person's command: list, show, approve, reject, resolve |
| `audit.py` | The audit log: append-only JSON lines, one write at a time, on disk before the call goes on |
| `exact.py` | The guard's own copy of a call's arguments, taken only if JSON holds them exactly |
| `settings.py`, `clients/quillmere.yaml` | Per-client numbers (ordering interval, QCOM at 1 day, run length, shelf life divisor, space days, data age, linked values, hold deadline), the approvers, and the paths of the change record and audit log |

`guarded_call` needs a `GuardContext` (planning data, settings, change record, clock, audit log, hold queue,
supplier list). Without one every call is blocked, reads included, because it could not be logged. Purchase orders,
production slots, reorder points and every other change or delete are blocked until they have limits of their own.
Rules listed under `not_enforced` in `actions.yaml` are not checked yet.

`check()` is a preview. It runs nothing, reserves and holds nothing and writes nothing to the log. It can answer
`hold`. Without a context it can report a read as allowed that `guarded_call` would block.

A change whose process died, or whose tool raised, blocks its SKU and site until a person checks the planning
system and calls `ChangeRecord.resolve(change_id, applied, note, now)`. Only `not_applied` frees the run.
Create the record once with `ChangeRecord.create(path)`; the guard refuses a missing or corrupt record rather
than starting a new one. Record files are git-ignored.

## Audit log

Every `guarded_call` writes its decision to the audit log before any tool runs, whatever the verdict. If the line
cannot be written, the tool does not run and the call is blocked.

Create the log once with `AuditLog.create(path)` and open it with `AuditLog.open(path)`. The guard refuses a missing
log or one that is not a regular file, and never starts a new one by itself. The path is `audit_path` in the client's
settings, read like `record_path`. The two must be different files. `*-audit.jsonl` and `guard/records/` are
git-ignored.

One JSON object per line, ASCII only. Every field is on every line:

| Field | Holds |
|---|---|
| `at` | The guard's clock in UTC, ISO 8601. Null if the clock could not be used |
| `event` | `decision`, or `outcome` once the tool has run. About a hold: `expired`, `approved`, `rejected`, `cancelled`, `run` (the decision to run or refuse an approved hold) and `resolved` |
| `client`, `agent` | From the settings and the mapping. A line about a hold carries the hold's client, agent, tool, arguments, action and parameters. The one exception is another agent or client asking to run it: that `run` line carries the caller's own, with no action or parameters, and the reason names the owner |
| `tool` | The tool name the caller used. A name that is not a string is written as its `repr` |
| `args` | The arguments. An allowed tool is sent exactly these. Null when `args_exact` is false |
| `args_exact` | False when JSON cannot hold the arguments exactly. Such a call is always blocked |
| `args_repr` | Python's `repr` of those arguments, only when `args_exact` is false |
| `action`, `effect` | The standard action and its effect. Null for an unmapped tool |
| `params` | The action's parameters. Null when the call never got that far, or `args_exact` is false |
| `outcome` | `allow`, `block` or `hold` |
| `result` | `done` or `raised` on an outcome line, `applied` or `not_applied` on a resolved line, else null. The tool's return value is not logged |
| `error` | The exception's type name, never its text |
| `reason` | Why the guard decided that, or what went wrong after the tool ran |
| `hold_id` | The hold the line is about, else null |
| `person` | Who approved, rejected or resolved, else null |
| `change_id` | The row in the change record, for a safety stock change that reserved the run |
| `trace_id` | The string the caller passes to `guarded_call`. Null means missing. The guard never makes one up, and nothing supplies one yet |

**Order of writes.**

1. The decision line. For an allowed safety stock change it is written inside the change record's transaction, after
   the `started` row and before the commit. If the line fails, the row is rolled back and the month is not used.
2. The tool runs.
3. For a change, the change record is marked `done` or `raised`. Then the outcome line.

If the outcome line cannot be written after the tool returned, `guarded_call` raises `ToolRanError`. The tool DID
run; the error carries the `decision` and the `result`. If the tool raised, its own error is raised, with a note.

**A missing outcome line** after an `allow` means the log does not know what happened, for example because the
process died or the log failed. The tool may or may not have run. For a change, check the change record and the
planning system.

If the change record's commit fails after an `allow` line, the tool does not run, and a second decision line says
`block` for the same `change_id` (if the log can still be written). A `change_id` that was never committed can be
used again by a later change.

**Exact arguments.** The guard copies a call's arguments before it judges them, and judges, logs and runs that copy.
It accepts only `dict` with string keys, `list`, `str` without lone surrogates, `int`, finite `float`, `bool` and
`None`, with containers nested at most 64 deep inside the outermost one. Subclasses such as `np.float64`, and tuples, are refused. Every tool is affected, reads too.

**Limits of the log.**

- It is not tamper-proof. Anyone who can write to the file can edit or delete lines, and there is no hash chain.
  The agent's account must not be able to write to it. The code does not check that.
- It holds full arguments, including message text. Protect it. `AuditLog.create` makes it readable by its owner only.
- It uses `fcntl`, so it runs on Linux and macOS only. It has been tested on Linux.
- It grows for ever. Nothing rotates or prunes it.
- Lock order for the whole guard: the change record's database first, then the audit file.

## Supplier messages and approvals

Every supplier message waits until a named person approves its exact recipient and text. Then it can run once.
The rules hold for every client; who may approve and how long a hold lives are settings.

**What a mapping must do.** A `MessageSupplier` tool fills `supplier_id`, `subject` and `body` each from its own
required `$argument`. A fixed value, or one argument used twice, is refused at load: the guard would judge text the
tool never sends.

**Hard checks.** A message that fails one is blocked and never enters the queue:

- The supplier list is read fresh on every call, as text. The ID matches exactly one row, `approved` is `True`, and
  `contact_email` is one plain address: exactly one `@` with something on both sides, printable ASCII, no spaces,
  commas, semicolons, angle brackets or quotes. A missing, unreadable or malformed file blocks every message.
- Subject and body are text and not blank. The subject holds no control, line separator or paragraph separator
  character, because a line break could add a hidden Bcc header. The body may hold newlines and tabs, and no other
  control character.
- The arguments are exact JSON (see above) and the clock works.

A message that passes is held: `decision.outcome` is `hold` and `decision.hold_id` names it. Nothing runs. An
identical call (same client, agent, tool, arguments, action, parameters and supplier contact) gets the same hold while
it is pending or approved. While a hold with the same client, agent, tool and arguments is running or raised, the call
is blocked, even if the supplier contact has changed since, because the earlier message may have gone out.
`guarded_call` never uses an approval.

**States.**

| State | Meaning | Can become |
|---|---|---|
| `pending` | Waits for a person | approved, rejected, expired |
| `approved` | A person approved exactly these contents | running, rejected (withdrawn), cancelled, expired |
| `running` | Claimed by `run_approved`. The tool may be running or may have run | done, raised, applied, not_applied, and cancelled only when the tool never started |
| `raised` | The tool raised. The message may have gone out | applied, not_applied |
| `done`, `applied`, `not_applied`, `rejected`, `cancelled`, `expired` | Finished | nothing |

The contents of a hold are never changed after it is written. Every operation on the queue is one `BEGIN IMMEDIATE`
transaction and first expires every pending or approved hold whose deadline is now or past. The one exception is
recording `done` or `raised`, which does not expire anything, so a broken log cannot stop it. The deadline is set once,
when the call is held, and covers both approving and running. If the clock reads earlier than the hold was made, it is
neither approved nor run.

**Running an approved hold.** `run_approved(mapping, hold_id, tool, args, tool_fn, context, trace_id=None)`:

1. In one transaction: expire old holds. The hold must exist, belong to this agent and client, and be approved. If
   not, nothing changes, so one agent cannot cancel another's approval. Another agent or client is told only that the
   hold is not its own: the decision carries no status, action, parameters or contents.
2. The tool name and arguments must be the approved ones. The approver must still be on the list and not be the
   agent. Every guard check runs again with the current mapping and the current supplier list, and the action,
   parameters and contact must be unchanged. If any of this fails the hold is **cancelled** and the approval is gone.
3. Mark it running, write the `run` line, commit.
4. Run the tool once, with the arguments stored in the hold, not the caller's copy.
5. Mark it done or raised, commit, write the outcome line. `ToolRanError` and notes work as for a safety stock change.

**What a crash leaves.**

| It happens | The hold | What to do |
|---|---|---|
| Before a hold is committed | None. The log may hold a `hold` line for it, and its number is used again | Nothing |
| After the hold, before the agent hears of it | Pending | The same call returns the same number |
| During approve, reject or resolve | As before, or fully changed | Run the command again if `show` says it did not happen |
| Before the claim is committed | Approved. The log may hold a `run` line that says allow | It can still run |
| After the claim: before the tool, inside it, or before `done` is committed | Running. It never expires and is never retried | A person checks and resolves it |
| After `done` is committed, before the outcome line | Done | The log does not say how it ended; the queue does |

**First-time setup**, once per client, by a person:

```python
ChangeRecord.create(settings.record_path)
HoldQueue.create(settings.record_path)
AuditLog.create(settings.audit_path)
```

A change record made before the queue existed is refused by `HoldQueue.open`, not upgraded. Add the queue with
`add-queue` below. It keeps the changes, and never repairs or replaces a queue. The context then takes
`HoldQueue.open(settings.record_path)` and `SupplierList(data_dir / "suppliers.csv")`.

**Commands.**

```
python -m guard.approvals --client guard/clients/quillmere.yaml add-queue
python -m guard.approvals --client ... list
python -m guard.approvals --client ... show 3
python -m guard.approvals --client ... approve 3 --as demo-planner-1
python -m guard.approvals --client ... reject 3 --as demo-planner-1 --reason "wrong week"
python -m guard.approvals --client ... resolve 3 --as demo-planner-1 --applied --note "found in the sent folder"
```

- `list` shows the pending, approved, running and raised holds, supplier messages first.
- `show` prints every reason a person is needed, the recipient, the contact, and the exact subject and body. Every
  character that is not printable, and the printable ones that show as nothing, appears as an escape such as
  `\u202e`, and a backslash appears as `\\`. Lines of other people's text start with `  | `, or `  + ` where a long
  line was wrapped, so a message cannot pass for the command's own output.
- `approve`, `reject` and `resolve` need a name from `approvers`. The agent that asked is refused even if listed,
  whatever the case or width of the letters. `reject` also withdraws an approval that has not run.
- Errors go to stderr with exit code 1.

**Settings** (required):

| Key | Quillmere | Meaning |
|---|---|---|
| `approvers` | `demo-planner-1`, `demo-planner-2` (made up) | Who may decide. Not empty, printable, no outer spaces, unique ignoring case |
| `hold_expires_after_hours` | 24, a placeholder that Kish has not chosen | Whole number from 1 to 8760, or `never` |

**Limits.**

- A name is not a login. Whoever deploys the guard must keep the agent's account away from the database, the audit
  log, `suppliers.csv` and this command. The code does not check that.
- The fingerprint is not tamper protection. Whoever can write to the database can change a hold.
- The guard cannot check which address the tool really uses. It judges the supplier ID and shows the contact on the
  list.
- An edit is only seen against a hold number. A reworded message sent as a new call is a new hold, and the old
  approval stays until it runs, expires or is withdrawn.
- While a message is running or raised, only the same client, agent, tool and arguments are blocked. The check does not
  see a second message tool with the same text. A hold made for another supplier contact before the first one was
  claimed stays in the queue, and can still be approved and run.
- The log says which arguments differed from the approved ones, not what was sent instead.
- Lookalike letters are not caught, and right-to-left letters can make a line read in another order. `show` does not
  mark trailing spaces.
- Varied calls can still flood the queue, and a rejected message can be proposed again.
- With `never`, an old approved message can go out much later.
- After the audit line but before the commit, a crash leaves a line for something that did not happen.
- The reference agent has no message tool yet.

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

No MCP proxy yet. Only supplier messages are held: no safety stock change is held for a person.

Run the tests: `pip install -r requirements-dev.txt && pytest`
