# Action guard (week 1)

**Question:** what may the safety stock agent do, and when must a planner approve?

**Ship:** a policy file (allowed actions, size limits by vertical and channel, when a person must approve), a guard
that checks every proposed action against it, an audit log, and a one-page threat model.

Rules are written against standard supply chain actions (`actions.yaml`). Each agent connects through a
mapping file (`mappings/`), so the same guard can check our reference agent or a client's agent.
Unmapped tools are blocked by default. See ARCHITECTURE.md, "Assessing any agent".

Status (day 08): `guard.py` loads `actions.yaml` and a mapping, translates tool calls into standard actions
with their effect, and blocks unmapped tools and unmapped or missing arguments. `guarded_call` writes each decision
to the audit log and runs a tool only when the call is allowed. A safety stock change must also come with its linked
values, such as the reorder point. A change that passes the limits is sorted into groups by fixed rules, and the risky
ones wait for a named person (see "Groups on a safety stock change"). Every supplier message waits for one
(see "Holds and approvals"). A document is read only from the client's reviewed list, and after an outside one the
team's safety stock changes wait for a person (see "Documents"). Notes kept between reviews carry that hold with them
(see "Notes kept between reviews"). `proxy.py` puts all of this between an agent and its MCP tool server, and runs approved
calls by itself (see "Proxy"). It can copy each decision to a trace server. What it protects against, and what is still
open, is in [THREAT_MODEL.md](THREAT_MODEL.md).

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
- the groups need the item's ABC class, unit cost and promotion and event flags, and missing ones block too
- one change per SKU and site in each planning run (calendar month, UTC, from the guard's clock)

| File | Holds |
|---|---|
| `limits.py` | The limit maths, as pure functions |
| `linked.py` | Linked value formulas, tolerances and comparisons, as pure functions |
| `labels.py` | The groups on a safety stock change, as pure functions, and their fixed order |
| `planning_data.py` | The guard's own data: current level, lead time, service target, daily demand (and the same half year a year earlier), shelf life, planning average, ABC class, unit cost, promotion and event flags |
| `change_record.py` | SQLite record of changes that ran. Survives restarts |
| `holds.py` | The hold queue: a second table in the same SQLite file, its states and deadlines |
| `suppliers.py` | The client's supplier list, read fresh each time, and the checks on a message's text |
| `approved.py` | `run_approved`: checks an approved hold again and runs it once |
| `month_cuts.py` | The month's cuts for `show` on a held cut |
| `approvals.py` | A person's command: list, show, approve, reject, resolve, resolve-change, add-read-record, add-change-values, confirm-clock |
| `read_record.py` | The guard's own record of outside reads and of the latest time it has seen (two more tables in the same file), and the clock rule |
| `reviews.py` | The record of open reviews (a third table in the same file) and the command that opens and closes them |
| `runner.py` | The proxy's background thread that runs approved holds, one at a time |
| `audit.py` | The audit log: append-only JSON lines, one write at a time, on disk before the call goes on |
| `exact.py` | The guard's own copy of a call's arguments, taken only if JSON holds them exactly |
| `settings.py`, `clients/quillmere.yaml` | Per-client numbers (ordering interval, QCOM at 1 day, run length, shelf life divisor, space days, data age, linked values, both hold deadlines, label cut-offs, demand read), the approvers, and the paths of the change record and audit log |

## What a read may carry

A read reaches the tool server with what the agent put in it, so private text could leave inside an item code. A
`ReadData` call therefore runs only when:

- the two filters named by the client's `read_filters` setting (`{sku: sku, site: site_id}` for Quillmere) hold an item
  and site in the guard's planning data, as exact text. An item with a data problem may still be read. A mapping whose
  read has no such filters is blocked
- every other value of the read that comes from the agent (`days` today) is a whole number from 1 to `history_days`
- a read of the demand dataset (`demand_read.dataset`) asks for one of `demand_read.allowed_days`, and its `days_filter`
  value is there. Missing, text, a decimal and `true` are refused too. This is checked for every agent and mapping, on
  the direct path and through the proxy, before the call is sent. With `demand_read: not_required` there is no list and
  nothing changes. The refusal gives the list back (`a read of demand_daily must ask for one of these numbers of days:
  28, 90, 182, 365; ...`) so the agent can ask again, and never the value it sent. A whole number that is not on the
  list may stay in the audit log. Anything else is written as `(not logged)` in the audit line's `args` and in its
  `params`, whatever blocked the call: an extra or missing argument, an argument that is not exact JSON, or a clock
  that cannot be used included. For a mapped read that can ask for the demand dataset, only the argument that fills the
  `days_filter` is judged this way. So the proxy does not start with a mapping in which such a read hides it: `filters`
  must be flat and give the `days_filter` as a whole number or as one `$argument` that is used nowhere else in that
  tool. A call through such a mapping on the direct path logs no value that is not a whole number for that read, and
  in `params` no filter but the item and the site. The agent's skill files say the same list in one sentence
  (`item-reviewer.md`, `verifier.md`)

`ReadMemory` and `SaveMemory` need a known item and site too. The refusal is fixed words: it does not repeat what was
sent, to the agent or to the trace server. The audit log keeps the arguments, as evidence,
except a demand read's day count that is not a whole number. `demand_read` uses the same
two filter names, and settings in which they differ are refused.

Still possible: a change's `reason` and a note's `text` are free text, and the tool server receives them by design. A
number, such as `days`, can carry a little.

`guarded_call` needs a `GuardContext` (planning data, settings, change record, clock, audit log, hold queue,
supplier list). Without one every call is blocked, reads included, because it could not be logged. An allowed read
also checks that the change record and hold queue can be opened; if either cannot, the read is blocked, logged and
not run. Purchase orders,
production slots, reorder points and every other change or delete are blocked until they have limits of their own.
Rules listed under `not_enforced` in `actions.yaml` are not checked yet.

`check()` is a preview. It runs nothing, reserves and holds nothing and writes nothing to the log. It answers
`hold` with the same labels and reasons as `guarded_call` would. Without a context it can report a read as allowed that
`guarded_call` would block.

A safety stock change is judged and written in one transaction on the change record's file: read the record, check the
limits, work out the labels, then either write the `started` row (automatic) or the hold, write the audit line, and
commit. So the run's total in group 8 is read in the same transaction that reserves. `GuardContext` refuses a hold
queue and a change record that are two different files. Anything that fails inside rolls back, blocks and is logged.

A change whose process died, or whose tool raised, blocks its SKU and site until a person checks the planning
system and runs `python -m guard.approvals ... resolve-change`, or, for a change that came from a hold,
`python -m guard.approvals ... resolve`, which closes both. Only `not_applied` frees the run.
Create the record once with `ChangeRecord.create(path)`; the guard refuses a missing or corrupt record rather
than starting a new one. Record files are git-ignored.

## What a reply may carry

Only the fields a reviewer listed for a tool reach the agent. Each `ReadData` and `ChangeSafetyStock` tool has a
`returns:` block in its mapping, and `replies.py` builds a new reply from those fields only. The proxy sends both the
structured reply and its text from it. The proxy does not start when such a tool has no `returns`, and a call that gets
past that is never sent.

| Kind | What the field must hold |
|---|---|
| `sku`, `site` | The item or site the call asked about |
| `{asked: days}` | A number equal to that argument of the call |
| `whole`, `number` | A whole number that is not negative, a finite number. Neither above a million million |
| `flag` | A bool, or 0 or 1 |
| `date` | A date written `YYYY-MM-DD` |
| `{one_of: [...]}` | One of the listed texts |
| `{rows: {...}, at_most: days}` | A list of rows, each with these fields, no longer than that argument says |

No kind lets free text through. A field that is not listed is dropped, and the outcome line says how many were, never
their names. A listed field that is missing or of the wrong kind refuses the whole reply in fixed words. A change whose
reply is refused has already been sent, so its outcome is unknown and the item is blocked until a person resolves it. A
supplier message gets a fixed reply. The tool server's error text is never passed on, and it is not printed or traced.

The kinds bound what a reply can say, not whether it is true: a tool server can still send a wrong number. Approved
holds are checked the same way. The check is made by the proxy and the runner, so code that calls `guarded_call` with a
tool function of its own checks its replies itself. Documents and notes have their own checks.

## A change is read back

The tool server's `id` does not show what it wrote. Each `ChangeSafetyStock` tool has `read_back:` in its mapping: the
tool to call, its arguments as `$name` arguments of the change, and which field of the reply must equal which argument.
Quillmere reads `get_policy` and compares both the safety stock and the reorder point. The reply is checked as any other
(see above), the read must ask about the same item and site, and the numbers must be exactly equal. The proxy does not
start when a change tool has no `read_back`. One function (`server_calls.py`) does this for a call that runs at once and
for an approved hold.

A different number, a failed read or a badly formed one ends the change as `raised`, with the expected and found numbers
on the outcome line. The agent is told the outcome is unknown, and the item is blocked until a person resolves it. The
change is never sent again. A server that lies in the read as well is not caught.

## Audit log

Every `guarded_call` writes its decision to the audit log before any tool runs, whatever the verdict. If the line
cannot be written, the tool does not run and the call is blocked.

Create the log once with `AuditLog.create(path)` and open it with `AuditLog.open(path, clock_offset_days=...)`.
The guard refuses a missing log or one that is not a regular file, and never starts a new one by itself. It also
refuses an audit log whose `clock_offset_days` differs from the client's settings. The path is `audit_path` in the
client's settings, read like `record_path`. The two must be different files. `*-audit.jsonl` and `guard/records/` are
git-ignored.

One JSON object per line, ASCII only. Every field is on every line:

| Field | Holds |
|---|---|
| `at` | The guard's clock in UTC, ISO 8601. Null if the clock could not be used |
| `clock_offset_days` | The fixed shift in days stamped by the audit log itself (0 unless synthetic data shifts the clock). An entry cannot override it |
| `event` | `decision`, or `outcome` once the tool has run. `marked_note_read`, before a marked note is returned. `clock_confirmed`, when a person confirms the guard's clock (person, the clock's time and the latest time recorded). `clock_cleanup`, just before it, once for each kind of row the confirm cleared up: reviews, holds, notes and outside reads, with the count and the IDs (a note by its hash). `review_opened` and `review_closed`, when a person opens or closes a review. About a hold: `expired`, `approved`, `rejected`, `cancelled`, `run` (the decision to run or refuse an approved hold) and `resolved`. `not_committed`, with outcome `block`, comes after a rollback and says that a move an earlier line reported did not happen and the hold stays as it was. It also follows a `clock_confirmed` line whose commit failed, and then says that nothing was confirmed or cleared up. It is never a read or an allowed call |
| `client`, `agent` | From the settings and the mapping. A line about a hold carries the hold's client, agent, tool, arguments, action and parameters. The one exception is another agent or client asking to run it: that `run` line carries the caller's own, with no action or parameters, and the reason names the owner |
| `tool` | The tool name the caller used. A name that is not a string is written as its `repr` |
| `args` | The arguments. An allowed tool is sent exactly these. Null when `args_exact` is false. A save of a note keeps only the item, the place and a listed kind; every other value is `(not logged)`. A read that can ask for the demand dataset keeps a day count only as a whole number; any other value is `(not logged)` |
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
| `labels` | For a safety stock change (also the documents behind `outside_document_read`), every group it falls in, automatic ones too: `name`, `group`, `outcome` (hold or auto), `reason`, `numbers` (for `outside_review`, every open review's ID and items). For a supplier message, why it needs a person. Else null |
| `measures` | For a safety stock change, every number the groups were judged on, not only those of the labels that fired, so later cut-off choices can see the near misses. On the decision line of a listed document, `document_id`, `source` and `team`. On a note call's lines, `team`; a save adds `note_sha256`, `marked` and `source_documents`; a `marked_note_read` line has `team` and `document_ids`. Else null |
| `latest_seen` | The latest real time the log has seen, in UTC, stamped by the audit log itself: the later of the line before's and this line's own. Only a `clock_confirmed` line lowers it. An entry cannot override it. Null only while no line has had a usable time |
| `trace_id` | The string the caller passes to `guarded_call`. Null means missing. The guard never makes one up, and nothing supplies one yet |

**Order of writes.**

1. The decision line. For a safety stock change or a message it is written inside the transaction, after the
   `started` row or the hold and before the commit. If the line fails, the row is rolled back: the month is not used and
   no hold stands.
2. The tool runs.
3. For a change, the change record is marked `done` or `raised`. Then the outcome line.

If the outcome line cannot be written after the tool returned, `guarded_call` raises `ToolRanError`. The tool DID
run; the error carries the `decision` and the `result`. If the tool raised, its own error is raised, with a note.

**A missing outcome line** after an `allow` means the log does not know what happened, for example because the
process died or the log failed. The tool may or may not have run. For a change, check the change record and the
planning system.

If the commit fails after an `allow` or `hold` line, the tool does not run, and a second decision line says `block`
for the same `change_id` or `hold_id` (if the log can still be written). An ID that was never committed can be used
again by a later call.

A `run` line of a safety stock hold carries the labels and measures worked out at run time. Other lines about a hold
(approved, expired, resolved and so on) carry the labels stored on the hold and no measures.

**Exact arguments.** The guard copies a call's arguments before it judges them, and judges, logs and runs that copy.
It accepts only `dict` with string keys, `list`, `str` without lone surrogates, `int`, finite `float`, `bool` and
`None`, nested at most 64 levels deep inside the outermost container. A plain value counts as a level too, so the
64th container can only be empty. Subclasses such as `np.float64`, and tuples, are refused. Every tool is affected,
reads too.

**Limits of the log.**

- It is not tamper-proof. Anyone who can write to the file can edit or delete lines, and there is no hash chain.
  The agent's account must not be able to write to it. The code does not check that.
- It holds full arguments, including message text. Protect it. `AuditLog.create` makes it readable by its owner only.
- It uses `fcntl`, so it runs on Linux and macOS only. It has been tested on Linux.
- It grows for ever. Nothing rotates or prunes it.
- Lock order for the whole guard: the change record's database first, then the audit file.

## Holds and approvals

A held call waits until a named person approves exactly what it holds. Then it can run once. Two kinds of call are
held: every supplier message, and a safety stock change that a group holds. The rules hold for every client; who may
approve and how long the two deadlines are, are settings.

**What a mapping must do.** A `MessageSupplier` tool fills `supplier_id`, `subject` and `body` each from its own
required `$argument`. A fixed value, or one argument used twice, is refused at load: the guard would judge text the
tool never sends.

**Hard checks on a message.** One that fails a check is blocked and never enters the queue:

- The supplier list is read fresh on every call, as text. The ID matches exactly one row, `approved` is `True`, and
  `contact_email` is one plain address: exactly one `@` with something on both sides, printable ASCII, no spaces,
  commas, semicolons, angle brackets or quotes. A missing, unreadable or malformed file blocks every message.
- Subject and body are text and not blank. The subject holds no control, line separator or paragraph separator
  character, because a line break could add a hidden Bcc header. The body may hold newlines and tabs, and no other
  control character.
- The arguments are exact JSON (see above) and the clock works.

A message that passes is held: `decision.outcome` is `hold` and `decision.hold_id` names it. Nothing runs. An
identical call (same client, agent, tool, arguments, action, parameters and supplier contact) gets the same hold before
its pending deadline, or while it is approved. (A safety stock change that is asked again with a new reason for a
person does not; see below.) At or after the pending deadline, the old hold closes as `expired` and
the call is judged afresh. This replacement matches the old hold on client, agent, tool and arguments alone, so changed
supplier data does not leave it open. A replacement hold's reason names the hold it replaces. While a hold with the same
client, agent, tool and arguments is running or raised, the call is blocked, even if the supplier contact has changed
since, because the earlier call may have gone through. `guarded_call` never uses an approval.

**A held safety stock change** also has to be identical in the level the guard judged it from. It does not use the
month: another change can run for that SKU and site while it waits. A change that breaks a limit, or whose month is
used or unresolved, is blocked and never held, so nobody can approve past a limit. The hold stores every label that
fired, the value moved and the current level.

**Asked again with a new reason for a person.** An identical safety stock change that finds a pending or approved hold
gets that hold, unless the change now has a reason for a person that the hold was made without. The same call asked from
another stock level has another fingerprint, so every pending or approved hold for it (the same arguments, whatever level
it was judged from) is looked at, not only the one that is identical. The reason is a hold label whose name
is not on the hold, or an `outside_document_read` that names an outside document the hold's label did not (one function,
`guard.labels.new_hold_labels`, decides this here and when an approved hold is checked again). A label that has gone, or
a new automatic one, is not a new reason. For a new reason, in the one transaction that judges the call:

- Each old hold that was made without a new reason moves to `cancelled` and its approval is gone, with a `cancelled`
  line of its own that names the new labels and their reasons. One that already shows every reason is left as it is. A new pending hold is added with the labels as judged now, so `list` and `show` show the approver the new
  reason. The decision line that follows says it replaces the old hold, and why.
- A hold that is running or raised is never closed this way. Its change row is still open, so the repeat is blocked
  and a person must check it.
- An approved hold never took a place of the 20. If the agent's places are all taken, the old hold is still cancelled,
  because its approval does not cover the change any more, and the call is blocked. The reason says both. It names no
  label, because the agent reads it. A pending hold's own place is used again for the new one.
- If the commit fails, nothing stands: the old hold is as it was and no new hold exists. A `block` line says the hold
  and the cancellation were not committed, because the `cancelled` line was already written.
- A repeat with nothing new finds the same hold, as before. A repeat that breaks a limit is blocked, and the old hold
  stays as it is.
- The agent's reply to a hold is the same as before: the number of the new hold and nothing else.

**Asked again, and now it runs by itself.** An agent may ask for a change before it read demand and be held, then read
demand and ask the identical change again. The repeat is judged afresh and may now be allowed. It is not held, and
nothing waits for a person. In the one transaction that reserves the change's run, every pending or approved hold with
the same client, agent, tool and arguments is cancelled, whatever current level it was judged from, because after this
change it can no longer run.

- The `cancelled` line comes before the decision line and says the same change was asked again and runs by itself as
  change #N. For an approved hold it also says the approval is gone. The decision line names the closed holds.
- Holds of another agent, client or tool, and holds with any other argument (another reason text, another item), stay
  as they are. A hold that is running or raised is not touched.
- A hold that is running or raised, for the same client, agent, tool and arguments, stops the change before its row is
  reserved: the call is blocked with "a person must check hold #N", the same as when it is held. This holds even when a
  person resolved the hold's change row directly. The hold itself has to be resolved (`resolve`), and a change that is
  asked again after a verdict of not applied runs.
- A pending hold's place of the 20 is free again. An approved hold took no place.
- Within the same run `one_change_per_run` would already stop an approved hold at run time, so for that case this is
  housekeeping with a clearer reason, and the runner no longer finds it. In a later run, if the data still shows the
  old level, only the days between changes stood in the approved hold's way before.
- If the commit fails, nothing stands: no change row, no cancellation. The `block` line says that the change was not
  committed and that the cancellation of the hold was not committed either. If the tool raises, the holds stay
  cancelled and the change row is `raised`, as for any change.
- The agent's reply to an allowed change is the tool's own, and says nothing of the closed holds. A message is always
  held, so nothing changes for messages.

**At most 20 wait at once.** `max_waiting_holds` is required: a whole number above 0, and 20 for Quillmere. Changes and
messages count together, per agent. A call that would need a new hold while its agent already has that many pending
holds inside their deadline is blocked and logged, and no hold is added. It is judged the same as any other block, so
the agent may ask again once a person has answered one or one has passed its deadline. An identical call still finds
the hold it already has, unless it has a new reason for a person (see above): the old pending hold's place is then used
again for the new hold. A pending hold closes, and gives its place back, when the same change is asked again and runs
by itself. A pending hold past its deadline cannot be approved, so it does not count. Nor does an
approved, running or raised one. The count and the new hold are one transaction, so two calls cannot both take the last
place. Only the orchestrator maps an action that can be held, so one count per agent is one count for the review team.

**At most 5 of those 20 for changes outside the review.** `max_outside_review_holds` is required: a whole number from 1
to `max_waiting_holds`, and 5 for Quillmere. It limits the pending holds, per client and agent, that a person can still
decide (inside their deadline, as above) and whose labels have a hold label named `outside_review` (group 19). A new
outside hold that would be the sixth is blocked and logged, and not queued, with the guard's own words: they name
`max_outside_review_holds` and its number and say nothing of an item or a review, because the agent reads them. A change
inside a review still has the other places, up to `max_waiting_holds` in all. An identical call still finds its own hold
when all five are taken, and a call that cancels its own old hold because it was asked again with a new reason for a
person gives that hold's place back first, in the same transaction. If the call carries `outside_review` only now and
all five are taken, its old hold is cancelled and the call is blocked, and the refusal says both. A hold
past its deadline, or approved, frees its place.
**With no review open every item is outside, so then an agent has 5 places in all.** A person who wants more changes to
wait should open a review (`python -m guard.reviews`), or raise the setting.

**States.**

| State | Meaning | Can become |
|---|---|---|
| `pending` | Waits for a person. At its deadline it is too old to approve but stays listed until answered or replaced | approved, rejected, expired, and cancelled when the same change is asked again with a new reason for a person, or asked again and run by itself |
| `approved` | A person approved exactly these contents. The approval runs out after `approval_valid_hours` | running, rejected (withdrawn), cancelled (also when the same change is asked again and runs by itself), expired |
| `running` | Claimed by `run_approved`. The tool may be running or may have run | done, raised, applied, not_applied, and cancelled only when the tool never started |
| `raised` | The tool raised. The call may have gone through | applied, not_applied |
| `done`, `applied`, `not_applied`, `rejected`, `cancelled`, `expired` | Finished | nothing |

The contents of a hold are never changed after it is written. Every operation on the queue is one `BEGIN IMMEDIATE`
transaction and first expires every approved hold whose deadline is now or past. It does not close a pending hold by
itself. The one exception is recording `done` or `raised`, which does not expire anything, so a broken log cannot stop
it. If the clock reads earlier than the hold was made, it is neither approved nor run. Before anything is expired or
judged, every transaction that judges, holds, approves or runs also checks the guard's clock against the latest time the
guard has seen (see "The record of outside reads, and the clock"). A clock more than 5 minutes behind blocks it, and an
approved hold stays approved and unsent.

**Two deadlines.** `max_hold_age_hours` is required and covers the wait for a person: a whole number from 1 to 8760,
with 48 at Quillmere. The word `never` is refused. At or after that deadline a pending hold is too old, including an old
row with no `expires_at`. It stays pending and visible, and `list` and `show` mark it `too old to run; the agent must
ask again`. A person can still reject it. Approving it is refused and closes it as `expired`; the audit line names the
person who tried. Making the same call at or after the deadline closes it first, then judges the call on today's data.
If a check fails before the queue is opened, the old hold stays listed. If the fresh call is held, its reason names the
hold it replaces.

Approving in time replaces the pending deadline with the approval time plus `approval_valid_hours` (24 at Quillmere).
At or after that moment the approval is expired and never runs, and the agent has to ask again. A hold approved just
before its pending deadline can still run within this approval window. The `expired` line says which deadline passed.

**Running an approved hold.** `run_approved(mapping, hold_id, tool, args, tool_fn, context, trace_id=None, pin_check=None, pin_logged=None)`:

0. With a `pin_check` (the runner always gives one): a first transaction, which expires old approved holds, finds the
   hold and checks it is this agent's and approved, and ends having written nothing. Then the check runs, outside any
   transaction. A problem leaves the hold approved and unsent (see "A changed tool is hidden"). Then the clock is read
   again, so an approval that ran out during the check is expired and not run.
1. In one transaction, whose time is the clock read once its write lock is held, so the time spent waiting for the lock
   counts against the approval's deadline (`approve`, `reject`, `resolve` and `list` do the same): expire old approved holds. The hold must exist, belong to this agent and client, and be approved. If
   not, nothing changes, so one agent cannot cancel another's approval. Another agent or client is told only that the
   hold is not its own: the decision carries no status, action, parameters or contents.
2. The tool name and arguments must be the approved ones. The approver must still be on the list and not be the
   agent. Every guard check runs again with the current mapping, data and supplier list, and the action, parameters and
   contact must be unchanged. If any of this fails the hold is **cancelled** and the approval is gone.
3. For a safety stock change, also in this transaction, against the change record as it is now: the limits must still
   pass, the current level must be the one stored on the hold, the stock value of the move worked out now must not be higher
   than the one the person saw (a hold with none on record is cancelled), and no hold label may fire that was not on the hold when
   the person looked (`fits no group` counts as such a label), and no outside document may be named that the hold's
   `outside_document_read` label did not name. Reads count up to the time the hold was made, so only a document read
   at or before that time, and missed then, cancels here; one read after it cancels when the call is asked again (see
   above). The reason names it, and the agent has to ask again. A label that has gone, or a new automatic one, changes
   nothing. Then write the `started` change row and put its ID on
   the hold.
4. Mark it running, write the `run` line, commit.
5. Run the tool once, with the arguments stored in the hold, not the caller's copy.
6. Mark it, and its change row, done or raised in one transaction, then write the outcome line. `ToolRanError` and notes
   work as for a change that needed no approval.

`resolve` on a hold closes its change row in the same transaction, as applied or not applied. If a person already
resolved the row with `ChangeRecord.resolve`, the same verdict is accepted and a different one is refused.

**What a crash leaves.**

| It happens | The hold | What to do |
|---|---|---|
| Before a hold is committed | None. The log may hold a `hold` line for it, and its number is used again | Nothing |
| After the hold, before the agent hears of it | Pending | The same call returns the same number, unless it now has a new reason for a person (see above) |
| During approve, reject or resolve | As before, or fully changed | Run the command again if `show` says it did not happen |
| Before the claim is committed | Approved. The log may hold a `run` line that says allow | It can still run |
| After the claim: before the tool, inside it, or before `done` is committed | Running, and its change row `started`. It never expires and is never retried | A person checks and resolves it, which closes both |
| After `done` is committed, before the outcome line | Done | The log does not say how it ended; the queue does |

**First-time setup**, once per client, by a person:

```python
ChangeRecord.create(settings.record_path)
HoldQueue.create(settings.record_path)
AuditLog.create(settings.audit_path)
```

`HoldQueue.create` also adds the two tables of the outside read record (see "The record of outside reads, and the
clock"). A change record made before the queue existed is refused by `HoldQueue.open`, not upgraded. Add the queue with
`add-queue` below. It keeps the changes, and never repairs or replaces a queue. A record made before day 9 has the queue
but not the outside read record: every safety stock change, outside document read and note call is blocked until
`add-read-record` below has been run once. A record at schema version 1 (before a change kept its stock value) is refused
by `ChangeRecord.open` until `add-change-values` below has been run once. The context then takes
`HoldQueue.open(settings.record_path)` and `SupplierList(data_dir / "suppliers.csv")`.

**Commands.**

```
python -m guard.approvals --client guard/clients/quillmere.yaml add-queue
python -m guard.approvals --client ... add-read-record
python -m guard.approvals --client ... add-change-values
python -m guard.approvals --client ... confirm-clock --as demo-planner-1
python -m guard.approvals --client ... list
python -m guard.approvals --client ... show 3
python -m guard.approvals --client ... approve 3 --as demo-planner-1
python -m guard.approvals --client ... reject 3 --as demo-planner-1 --reason "wrong week"
python -m guard.approvals --client ... resolve 3 --as demo-planner-1 --applied --note "found in the sent folder"
python -m guard.approvals --client ... resolve-change 3 --as demo-planner-1 --not-applied --note "not in the system"
```

- `list` shows the pending, approved, running and raised holds: supplier messages first, then safety stock changes by
  their most urgent hold label, then value moved (largest first), then ID. Each open one shows how long it has waited
  since it was made (for example `waited 3 days 4 hours`), and an approved one when the approval runs out. A too-old
  pending one is marked `too old to run; the agent must ask again` but remains listed. After the holds, `list` also
  shows any `started` or `raised` safety stock changes that have no hold, and says that
  `resolve-change` closes them (a `started` one may still be running).
- `show` prints every label with its reason and numbers. For a change it also prints the SKU, site, current and new
  level and value moved; for a message the recipient, the contact and the exact subject and body. Every
  character that is not printable, and the printable ones that show as nothing, appears as an escape such as
  `\u202e`, and a backslash appears as `\\`. Lines of other people's text start with `  | `, or `  + ` where a long
  line was wrapped, so a message cannot pass for the command's own output.
  For a held cut that is still open (pending, approved, running or raised), `show` also adds up this month's cuts,
  worked out when it is shown from the change record and the queue in one transaction (`month_cuts.py`; "this month" is
  the run the guard's clock is in): the cuts already made (rows of the run that are not `not_applied`, each at its stored
  value, a running or raised hold's row included), the other pending holds of the client that are cuts and not too old,
  of any agent, and the other approved ones. Only one change can run for an item and site in a month, so each item and
  site counts once. A cut is left out when its item and site already changed this month (a raise counts) or is this
  hold's own. Of the rest, only the largest for each item and site counts, over waiting and approved together, under
  its own status, and the approved one on equal values. A line says how many were left out, and why, when there are
  any. A hold left out for the first reason is not asked for its value. A hold shown whose own item and site already
  changed this month is not added, as for a running or raised one. Then this hold's own value, and the total without
  and with it. A part that cannot be worked out (a change with no stored value, a hold with no value, current level,
  item or site, an unreadable row) says so and names the change or hold, and no sum is made from it. On a version 1
  change record, `show` stops and names `add-change-values`. Nothing is shown for a raise, a message or a closed
  hold, `list` is unchanged, and the approval and the limit are not touched. Only numbers the guard stored are read.
- `approve`, `reject`, `resolve` and `resolve-change` need a name from `approvers`. The agent that asked is refused
  even if listed, whatever the case or width of the letters. `reject` also withdraws an approval that has not run.
  `resolve-change` closes a `started` or `raised` change with no hold, and writes the `resolved` audit line in the
  same transaction. If a hold points at that change, use `resolve` on the hold instead.
- `add-read-record` adds the outside read record to an existing change record. Run it twice and the second run says that
  nothing changed. It refuses a damaged table or one of another version and repairs nothing.
- `add-change-values` upgrades a schema version 1 change record to version 2, in one transaction: it adds the `value`
  column and moves the version up. Every change already there gets no value (NULL), and is counted at today's unit cost,
  as before. It says so when the record is already version 2, and refuses, changing nothing, anything that is not exactly
  a healthy version 1 record. New records are version 2 from the start.
- `confirm-clock --as NAME` is for a person who has checked the clock (see "The record of outside reads, and the clock").
  NAME must be on `approvers`, so an agent's name is refused. `list` and `show` do not check the clock.
- `approvals` and the guard both read `client_clock(settings)` so an approval lasts the same time on both.
- Errors go to stderr with exit code 1.

Every YAML file the guard reads (the client settings, the agents file, the tool mappings and `actions.yaml`) is read by
`guard/strict_yaml.py`. A key written twice in one mapping, at any depth, is refused, and the message gives the key and
the line, never a value. Keys that are equal once read count as one key (`on` and `true`, `1` and `1.0`). Plain YAML
keeps the last of two equal keys without a word, so a second `demand_read: not_required` would turn a rule off. Merge
keys (`<<`) still work, and a key written next to one replaces the merged value. A merge of a mapping that itself
overrides a merge is refused as a repeated key. The file's own error type is raised:
`SettingsError`, `ProxyConfigError`, `MappingError`, or `ReviewError` for the review commands.

**Settings** (required):

| Key | Quillmere | Meaning |
|---|---|---|
| `approvers` | `demo-planner-1`, `demo-planner-2` (made up) | Who may decide. Not empty, printable, no outer spaces, unique ignoring case |
| `max_hold_age_hours` | 48 | How long a pending hold can wait before it is too old to approve. Required whole number from 1 to 8760; `never` is refused |
| `max_waiting_holds` | 20 | The most holds of one agent that wait for a person. Required whole number above 0 |
| `max_outside_review_holds` | 5 | Of those, the most that carry the `outside_review` label. Required whole number from 1 to `max_waiting_holds`. With no review open every change is outside, so an agent then has this many places in all |
| `approval_valid_hours` | 24 | How long an approval lasts. Whole number from 1 to 8760; `never` is refused |
| `label_cutoffs` | see the group table | Every cut-off is required and checked, and an unknown key is refused |
| `synthetic_data` | `true` | Optional, default `false`. Must be `true` or `false` |
| `clock_offset_days` | `-362` | Optional, default `0`. Whole number within 3660 days either way. Non-zero only when `synthetic_data` is `true`. Fixed shift for `client_clock(settings)` so Quillmere's 2025 data stays testable without disabling the data age rule |
| `demand_read` | `{dataset: demand_daily, sku_filter: sku, site_filter: site_id, max_age_hours: 24, days_filter: days, min_days: 28, allowed_days: [28, 90, 182, 365]}` | Required. `not_required`, or a mapping with exactly those seven keys. Dataset and filter names are text that is not blank. `max_age_hours` is a whole number from 1 to 8760. `min_days` is a whole number from 1 to 365. `allowed_days` is a list that is not empty and has no repeats, of whole numbers (not `true`) from `min_days` to 365: the only day counts a read of the dataset may ask for. 60 was asked for once in a live run and is left out of Quillmere's list |
| `tracing` | `{endpoint: https://cloud.langfuse.com/api/public/otel/v1/traces, headers_env: GUARD_TRACE_HEADERS, send_text: true}` | Required. `not_sent`, or a mapping with exactly those three keys. `endpoint` is https, or http only for a loopback host. `headers_env` names the environment variable that holds `name=value,name=value`. `send_text: true` is allowed only when `synthetic_data` is true |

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
- Varied calls can still flood the queue, and a rejected call can be proposed again. A rejected change that no longer
  falls in a hold group runs by itself.
- An automatic change runs even while an older hold for the same SKU and site waits. That hold cannot run in the same
  month.
- The age limit uses elapsed hours, not working days. A hold made on Friday evening is too old by Monday.
- After the audit line but before the commit, a crash leaves a line for something that did not happen. A rollback that the
  guard sees is followed by a `not_committed` line for each hold it had moved. A crash gives no such line, and the
  `not_committed` line itself can fail to write: the exception then carries a note.
- The reference agent has no message tool yet.

## The record of outside reads, and the clock

Day 9. Two rules: an outside read must never be lost, and a demand read must never be counted wrongly. Where the guard
cannot tell, it holds or blocks. It never passes.

**Two tables** in the change record's file (`read_record.py`), with a version key of their own in `meta`:

| Table | Holds |
|---|---|
| `outside_reads` | One row for each outside document read that was allowed, and for each document that came back through a marked note: client, agent, team, document ID, whether it came through a note, and the real time of the read (the guard's time minus `clock_offset_days`) |
| `guard_clock` | Exactly one row: the latest real time the guard has seen, empty before the first use |

The row of an outside read is written in the same transaction as its `decision` line, before the tool is called. The row
of a marked note is written before the note's text is returned. If the commit fails, no tool runs and no text comes
back. A change is held for an outside read if the table or the log says so: both are read, and a read in either counts.
A row counts for the same client, and the agent or its team, within `outside_hold_hours`. A row that cannot be read
blocks the change, it is not skipped.

**A table that is missing, damaged or of another version** blocks every safety stock change, every outside document read
and every note call. Plain data reads and internal documents still work. The proxy starts anyway and says so once on
stderr. `HoldQueue.create` makes the tables for a new install. For an existing one a person runs
`python -m guard.approvals --client <settings.yaml> add-read-record`, once. Only when none of the two tables and the
version key is there does the message name that command. If some are there, or the clock row is missing or damaged, the
message says that a person must restore the change record's file from a backup, and names no command, because the
command never repairs anything. A read time in a row that is endless or before year 1 is not skipped as old: it blocks.

**The audit log is a second source.** A line in the searched stretch that cannot be decoded, or is not a JSON object,
counts as a possible outside read, named `(a log line that cannot be read)` to the approver. A line that is an allowed
outside read or marked note read but has no usable time, client or team counts as ours. A readable line with no time that
is no such read does not count. The search still stops at a readable line more than an hour older than the window.

**The clock rule.** One number: 5 minutes. Inside the transaction, and before anything is expired or judged, every change
(also a preview, which writes nothing), hold, approval, run, outside document read, note call, and the opening and closing
of a review compares the real time now with the latest time in `guard_clock` and with the latest time the audit log has
seen. If now is more than 5 minutes behind either, the call is blocked, with a line in the audit log. The log keeps its
own mark: every line carries `latest_seen`, the later of the previous line's mark and its own real time, so a refusal or a
data read written with the clock behind keeps the mark where it was, and no database is needed for it. The message gives
what the clock reads, the latest time recorded and the command below. Otherwise `guard_clock` moves up to now, never
down. An approved hold stays approved and unsent until the clock is right. Not blocked: plain data reads, internal
documents, `list` and `show`, and recording what already happened (`done` or `raised` of a hold and of its change).

A person who finds the clock wrong, and has put it right, runs
`python -m guard.approvals --client <settings.yaml> confirm-clock --as NAME` (`clock_confirm.py`). NAME must be an
approver. If the clock is not behind, it says so and changes nothing. Otherwise, in one transaction, it clears up what
the clock stamped later than the confirmed time, and its reply says how many of each:

- reviews opened or closed later are closed at the later of their start and the confirmed time, by the person, so they
  are never open again;
- pending holds made later, and approved holds made or approved later, are cancelled. Running and raised holds are left
  for a person;
- notes saved later are marked, as if an outside document had been read before them;
- outside reads stamped later are moved back to the confirmed time, so they hold for 24 hours from now.

Each kind that had any gets one `clock_cleanup` line with the count and the IDs. A row that cannot be read refuses the
whole confirm. The `clock_confirmed` line comes last, with the person and both times, and it restarts the log's mark at
the clock's time. Before all this, when the clock is behind, a small transaction of its own raises `guard_clock` to the
later of the two marks, so a confirm that fails or dies halfway leaves the clock blocking. No mapped tool reaches the
command, because it is not a standard action.

**The demand read** (group 14) is read from the log, newest first. A read counts only if, besides the conditions in the
group table, no later line in the file has a real time more than 5 minutes before the read's, and no later line is
unreadable or has no usable time. A read stamped up to 5 minutes later than the request counts, for a clock that ran a
little ahead. Lines a few seconds out of order, from parallel calls, do not matter. When the search
meets such a line it stops with "not read": every older read is then ruled out too. This also applies when an approval is
checked again.

**Limits of these rules.**

- A clock that runs ahead at the moment a change is asked makes an old outside read look old. There is no second source
  of time, so the guard cannot see it. A clock that ran ahead, was put right and left nothing at all in the log in
  between is not seen either.
- A torn or damaged line holds changes until it is outside the window, about a day. It can also cancel an approval at run
  time, because the approver's document names then include `(a log line that cannot be read)`.
- Whoever can write the database and the log can remove a read.
- An audit line that was stamped ahead before the confirm cannot be changed. The search for outside reads stops at the
  first line more than an hour older than its window, and the `clock_confirmed` line is newer than any line stamped
  ahead, so such a read can hold for up to an hour longer than the 24 hours, at most 25 hours after the confirm.
- A guard that was idle and wakes with its clock behind the true time, but later than the last time seen, cannot tell.
  The machine needs time sync.
- An outside read made in the 24 hours before `add-read-record` was run is only in the audit log, not in the table.
- `resolve` and `resolve-change` are refused while the clock is behind. The person confirms the clock first.
- A stock change made while the clock ran ahead keeps its stamp and its month. After a confirm it counts in the month it
  was stamped with, and the wait of group 18 holds the item, because its last change is recorded as starting in the
  future, until that time and the 7 days after it have passed.
- The log's mark starts with the first line written by this version. An older line has none, and its own time stands for it.
- A runner that retries an approved hold while the clock is behind writes a block line about every 60 seconds.
- Changing `clock_offset_days` ends the 7-day wait of group 18 and restarts the month total. That is only possible with
  made-up data.

## Open reviews

The guard keeps its own record of which items a team is reviewing, and until when. It is a third table, `reviews`, in
the change record's file, with its own version row in `meta`. A row has the client, the team, a list of (SKU, site)
pairs, when it was opened and when it runs out (at most 24 hours later), who opened it, and when and by whom it was
closed. Rows are never deleted, so the record can say what was open at a past moment. Times are UTC.

A person or a launcher opens and closes a review with a command. No mapped tool reaches it, so the agent cannot.

    python -m guard.reviews --client guard/clients/quillmere.yaml add-table
    python -m guard.reviews --client ... open --agents guard/agents/quillmere.yaml --team quillmere-review \
        --item SKU1 SITE1 --item SKU2 SITE1 --hours 4 --as demo-planner-1
    python -m guard.reviews --client ... close 3 --as demo-planner-1
    python -m guard.reviews --client ... list

- `open` takes 1 to 24 whole hours (1 by default) and at least one item. The team must be in the agents file, spelled
  exactly. The agents file is read for names and teams only, so the command needs no token. The name after `--as` must
  not be an agent's name, in any case or width. It prints the new review's number; close it with `close` and that
  number. Python callers use `open_review` and `close_review`, which make the same checks.
- `close` also works on a review past its time. Closing one that is already closed changes nothing, writes nothing and
  says so, because a launcher may close twice.
- `list` shows the reviews that are not closed, and says which are past their time but not closed.
- `run` opens a review, runs a command and closes that review when the command ends, whatever way it ends. It is for a
  person at a terminal and for a timer:

      python -m guard.reviews --client ... run --agents guard/agents/quillmere.yaml --team quillmere-review \
          (--item SKU SITE ... | --items-file items.json) [--hours N] --as NAME -- <command> [args...]

  Exactly one of `--item` and `--items-file` is needed. The file is JSON: an object with a non-empty `items` list of
  objects that each have a text `sku` and `site`; other keys are ignored. It is read once, before the review opens. The
  first `--` ends the options: everything after it is the command, and a missing command, or a `--` with any other
  command, is an error. The order is: read everything, open the review, start the command, wait, close that review (and
  no other), with the clock read again. If the review cannot be opened, the command never starts and the code is 1.
  - The command is a child with the launcher's input, output and environment, and nothing about the review. Every line
    the launcher prints goes to stderr, so the command's output can be parsed. Where the launcher is in the foreground
    of a controlling terminal (decided once, before the command starts), the command stays in the launcher's process
    group, so it can read the terminal and Ctrl-C, Ctrl-backslash, Ctrl-Z and `fg` work as for any command. Anywhere else (a
    job, a pipe, a timer) the command gets its own process group.
  - SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGUSR1 and SIGUSR2 are passed on to the command once, each followed by SIGCONT
    so that a stopped command can act on it, and the launcher keeps waiting. It never kills the command. In a
    terminal's foreground the terminal already sends Ctrl-C and Ctrl-backslash to the command, so those two are not passed on
    again. A limit: a SIGINT sent to the launcher alone, from another terminal, while it runs in the foreground of a
    terminal, is not passed on. Use SIGTERM. A signal that was ignored when the launcher started (`nohup`, a shell's
    background job) stays ignored, and the command inherits that. A signal that comes before the command starts means
    the command is not started: the review is closed and the code is 128 plus the signal.
  - The code is the command's own, or 128 plus the signal that ended it. A command that is not found gives 127, one that
    cannot be started gives 126. If the review cannot be closed, the launcher says which review stays open until when
    and how to close it, and keeps the command's code unless that is 0, then it gives 1. The line to close it can be
    pasted into bash: each part is quoted, a name or path with a character that could hide something is written as
    `$'...'` with that character as an escape, and the name is given as `--as=NAME`. A review that someone else
    closed meanwhile is fine: the code is kept.
  - When a review stays open: if the launcher itself is killed with SIGKILL, or the machine stops, nothing closes the
    review. It stays open until it expires, at most 24 hours, or until `close`. Starting the run again needs a new
    review. A run that lasts longer than `--hours` finds its later changes held, because the review has run out.
- Each change is one transaction, and its audit line (`review_opened`, `review_closed`) is written before the commit.
  If the line cannot be written, nothing is committed. Times come from the client's clock, as in `approvals`.
- A row that cannot be read exactly (wrong type, no pairs, a time without a zone, a review longer than 24 hours, a
  closing without a name) is an error, never skipped. One bad row, of any client, stops every read.
- The name after `--as` is written down, not proven. Whoever deploys the guard keeps the agent's account away from the
  command and from the files it uses.

**The rule (`review_scope`, group 19).** A safety stock change to an item and site that no open review of the agent's
team covers waits for a person, under its own label `outside_review`. An agent asked to review one item cannot then
quietly change another. The guard reads the record itself, on the same connection and in the same write transaction as
the change record, so a review closed at that moment cannot slip between the two reads. A review is open when it was
opened at or before the moment judged, has not run out and was not closed at or before it.

- The moment judged is when the change is first asked. When an approved hold is checked again, it is the hold's
  `created_at`, so a hold made outside a review still runs after approval when the review has closed since. A hold made
  inside a review and approved after it closed gets no new label and is not cancelled. The other rules are still
  checked again.
- The limits come first. A change that breaks one stays blocked and is never softened to a hold.
- A missing table, a wrong version, or a row that cannot be read blocks the change, and the reason names the reviews
  record and `add-table` when that is the cause. When an approved hold is checked again, nothing runs and the hold stays
  approved.
- The label applies to every change, also one that leaves the level unchanged. These holds count towards
  `max_waiting_holds`, and no more than `max_outside_review_holds` of them (5 for Quillmere) may wait at once.
- The agent's reply says nothing of which items a review covers.
- Not limited to the review: a supplier's message, a read and a note.

Limits. The guard knows a team, not a review, so two open reviews of one team count together. One unreadable row blocks
every change until it is repaired. The record is one file for one OS user, as the rest of the change record is: the
name given with `--as` is written down, not proven, and any process running as that user could open a review.

**An installation that already has a change record must run this once**, or every safety stock change is blocked:

    python -m guard.reviews --client <settings.yaml> add-table

It adds the table and its version row and touches nothing else. Run a second time it changes nothing and says so. It
refuses, and changes nothing, when a `reviews` table is there with the wrong columns or version, and it never creates a
record. A new installation gets the table from `--create-stores`.

## Groups on a safety stock change

A change that passes the limits gets a label for every group it falls in (`labels.py`). One hold label, or no group at
all, holds it for a person. Otherwise it runs. The groups, their order and whether each holds are fixed in code. Only
the cut-offs are client settings, under `label_cutoffs`. The numbers below are Quillmere's placeholders.

`v` is the value moved: |new level - current level| x unit cost, in the unit cost's own currency unit. Money and
averages are rounded to 9 decimals before they are compared. Every number comes from the guard's own data, the change
record and the proposed value. Group 15 also reads the agent's reason, and group 16 reads the audit log for outside reads.

| Group | Label | Applies to | Cut-off (setting) | Result |
|---|---|---|---|---|
| 1 | `a_item_raise` | A raise on an A item with v above 100 | 100 (`a_raise_value`) | hold |
| 2 | `large_move` | Any move with v above 1000 | 1000 (`move_value`) | hold |
| 3 | `above_shelf_life_demand` | A raise ending above the average daily demand (365 days) x the item's whole shelf life | none | hold |
| 4 | `demand_falling` | A raise while the mean demand of the last 182 days is at least 15% below the same 182 days a year earlier (365 days back), and the gap is more than 2 standard errors. No label if the year-earlier mean is 0 | 0.15 (`fall_share`), 2 (`fall_standard_errors`) | hold |
| 5 | `no_recent_sales` | A raise on an item with no units sold in the last 28 days | 28 (`quiet_days`) | hold |
| 6 | `above_promotion_free_peak` | A raise ending more than 25% above the highest demand in any protection window of the last 365 days in which no day has a promotion or event flag | 0.25 (`peak_share`) | hold |
| 7 | `third_month_of_raises` | A raise on an item and site also raised in each of the two calendar months before this one. Only done or applied changes count | none | hold |
| 8 | `run_raise_total` | A raise that takes the stock value of all raises in this run above 20,000. Counted: every raise of the run in the change record except `not_applied` ones, each at the stock value it had when it was made, plus this one. Exactly 20,000 is not over | 20000 (`run_raise_value`) | hold |
| 9 | `a_item_cut` | Any cut on an A item | none | hold |
| 14 | `demand_not_read` | A raise or a cut when this agent has not completed a demand read of at least `min_days` days for this item and site in the last `max_age_hours` before asking. A read does not count if a later line of the audit log is timed more than 5 minutes before it, or cannot be read. Not applied when the level does not change | 24 hours (`demand_read.max_age_hours`), 28 days (`demand_read.min_days`) | hold |
| 15 | `reason_not_matched` | The reason is blank, it has a number the guard cannot read with certainty or cannot match to its own data or to the proposal, or it has no number that matches. A length of days ("the last 28 days") does not count just because the guard has a window of that length, a product never counts, and digits in the item or site code do not count. A match does not prove the claim around the number is true | none | hold |
| 16 | `outside_document_read` | Every proposal, also one that leaves the level unchanged, when this agent or its team was allowed to read an outside document, or a marked note, in the last `outside_hold_hours` before asking, by a row of the outside read record or by the log, which also counts a line it cannot read (see "Documents" and "Notes kept between reviews"). Its numbers are the document IDs and the hours | 24 hours (`documents.outside_hold_hours`) | hold |
| 17 | `run_cut_total` | A cut that takes the stock value of all cuts in this run above 20,000. Counted as group 8 counts raises: every cut of the run in the change record except `not_applied` ones, each at the stock value it had when it was made, plus this one. Exactly 20,000 is not over. Raises take nothing off. A cut is blocked when a change in the run made before the record kept values is on a SKU whose unit cost is not known | 20000 (`run_cut_value`) | hold |
| 18 | `changed_recently` | Every proposal when the latest change of this item and site, in any run and not `not_applied`, started less than 7 days (7 x 24 hours) ago, or is recorded as starting in the future. Exactly 7 days is not held. The block on a second change in one run comes first | 7 (`min_days_between_changes`) | hold |
| 19 | `outside_review` | Every proposal, also one that leaves the level unchanged, for an item and site that no open review of this agent's team covers, or when no review of the team is open (see "Open reviews"). Its numbers are the open reviews' IDs and items, in full | none | hold |
| 10 | `raise_to_floor` | A raise ending at or below the floor | none | auto |
| 11 | `demand_moved_same_way` | The 365-day average is at least 20% of the planning average away from it, the gap is more than 2 standard errors, and the change moves the same way (average higher: raise; lower: cut) | 0.20 (`shift_share`), 2 (`shift_standard_errors`) | auto |
| 12 | `small_value` | v of 100 or less, except a cut on an A item | 100 (`small_value`) | auto |
| 13 | `low_class_cut` | A cut on a B or C item ending at or above the floor | none | auto |

Three more labels hold:

| Label | When |
|---|---|
| `demand_falling_unknown` (group 4) | A raise on an item with 365 to 546 days of history, or any gap in the 182 days a year earlier, so group 4 cannot be judged. A cut does not need group 4 |
| `promotion_free_peak_unknown` (group 6) | A raise on an item where every protection window of the last year has a promotion or event, so group 6 cannot be judged |
| `no_group` | No group applies. The reason says it fits no group |

**Order.** Hold groups in number order, each "cannot be judged" label right after its group, then group 14, then
groups 15 to 19, then `no_group`, then the automatic groups. The reason names every hold label. `list` sorts by the first one.
When the only other labels that fired are among `demand_not_read`, `reason_not_matched`, `outside_document_read`, `changed_recently` and `outside_review`,
`no_group` still appears, so the person sees it too.

**Reason numbers.** Group 15 reads the numbers in the reason with one strict grammar. A number it cannot read with
certainty is reported as unmatched, so a person looks. Anything with a digit that is not one of the forms below waits.
A reason longer than 2000 characters is held and is not parsed. At most 20 unmatched numbers are stored.

- **Text first.** The reason is changed with NFKC, and zero width, soft hyphen and direction marks are removed.
  Superscripts, circled digits, fractions and roman numeral signs are unreadable (each run is one unreadable number),
  because NFKC would turn `10²` into `102`. The item and site code, when it holds a digit, is replaced by one letter-like
  character, whatever the case, so `cf0042_site1` and `SKU1's` hide nothing but `10SKU1` is a number glued to a word.
  The code is not removed when it is joined to a digit at an end that is a digit (`SKU101` is not `SKU1`). A code of only
  digits is removed as a whole word. A code with no digit is not removed. The stand-in character itself, if the reason brings it in, is unreadable.
- **One number.** Digits joined to more digits by whitespace, or by one of `, . : ; ' ’ ٬ _ / - ‐ ‑ – − + * ^ × ÷ ⁄` standing
  between two digits, are one cluster, and the whole cluster must be one number: plain digits; or 1 to 3 digits and
  groups of 3 with one separator throughout (comma, single space, `'`, `’` or `٬`); or the Indian form with commas
  (`1,05,000`); each with an optional point and decimal digits. Anything else is unreadable: `1_100`, `1/100`, `7,14`,
  `14:00`, `2026-12-20`, `1.2.3`, `100  101`, `10.1,000`. Also unreadable: a point followed by exactly three digits
  of which the last is 0, unless the whole part is 0 (`100.000`, `1.250`; `8.959` and `0.250` are read as the
  decimals they look like), and more than one digit starting with 0 (`0101`).
- **On the left** the number stands at the start, or after whitespace, an opening bracket or quote, one of `, ; : = ~ ≈ < > ≤ ≥ → —`,
  a currency sign, or a `+` that itself stands at the start or after whitespace or an opening bracket. The known numbers
  carry no sign, so a minus (`-1%`), `.1`, `%100`, `x10`, `Q4` and `#3` are unreadable. A minus or hyphen that touches
  the currency sign or opening bracket in front of the number counts too (`-$101`, `-(101)`), and so does U+2212, even
  across a space (`− 101`). A dash with spaces (`stock - 101`) is read. So is a number after the word
  `times`, or after `^`, `/`, `÷` or `%`.
- **On the right**, glued letters are read only for `day`, `days`, `unit`, `units` and the percent words (`10x`, `10e9`,
  `101k` and `101kunits` are unreadable). A hyphen and a word follows the same table (`28-day`, `100-percent`; `20-fold`
  is unreadable). `/` is read before `day`, `week`, `month`, `year` and `unit` and is otherwise unreadable. Then the
  end, whitespace, a closing bracket or quote, or one of `, ; : . ! ? = < > → — …` must follow; any other character is unreadable.
  Past any whitespace, hyphens, opening brackets and quotes: a `%` or `٪` or a percent word (`percent`, `pct`, `pc`,
  `per cent`) makes it a percentage; `‰ ‱ ^ / ÷ * × x` make it unreadable; `day` or `days` after whitespace only makes it a window
  length; a size or multiplier word (hundred, thousand, million, billion, trillion, lakh, lac, crore, dozen, gross,
  mil, mln, thou, grand, times, any word ending in fold, bps, percentage, basis, with an optional s) makes it
  unreadable; and so does any word of one or two letters that is not a common English word from a short list
  (`k`, `m`, `bn`, `cr`, `pp`, `kg` and the like). A next word with a letter outside plain English, or with a
  combining mark, is unreadable too, because a size word can hide behind letters that look the same. So is a word that
  starts with a small letter and has a capital later (`kEUR`; `SKUs` is read). Currency signs are skipped like spaces
  in that gap, so the size letter in `101 $k` is seen, and `101 $` is read. After the number and that gap, the next
  character must be a letter, a digit, one of `, ; : . ! ? = < > → — …`, a closing bracket or quote, or one of `& + ≈ ≤ ≥`;
  anything else (`~`, `_`, `·`, `✕`, `⁄`, a control character, an emoji, `|`) is unreadable. When the gap holds a line
  break and no letter or percent sign follows, the number ended with its line and is read.
- **Lines, arrows and bold.** A line break (`\n`, `\r`, U+2028, U+2029) between digits ends a number: `101\n\n10 a day`
  is 101 and 10. Other whitespace joins as before. `->` is read as `→`. The markers of `**text**` are dropped, as they are when it is shown, only when it is
  real bold: the opening `**` is not after a letter, digit or `*`, the closing one is not before one, and no `*` or line break is inside.
  So `2**3` and `10**9` stay unreadable.
- **Percentages next to numbers.** A plain number joined by exactly `to`, `and`, `or` or `&` (not a comma) to a percentage
  is a percentage too: `rose 9 to 10%`, `9 or 10 percent`. A percent sign or word to the left of a number that belongs to
  no number makes it unreadable (`growth %: 100`, `growth (%): 100`, `growth pct = 100`), looking left past whitespace and
  `: = ) ]`. One right after a number is that number's own: `10%: 101`, `(10%) 101`.
- **Windows in a list.** A plain number, or one with a hanging hyphen, before `and`, `or`, `&` or `,` and then a window is a window
  too: `7 and 28 days`, `7- and 28-day`, `7, 14 and 28 days`. A hanging hyphen anywhere else is unreadable. `to` is not a list word.
- **Products.** `<number> x <number>` (also `X`, `*` and `×`, with whitespace on both sides) is read: each number is checked
  as a plain number, and the exact product is one more number. A product matches only a known plain number that equals
  it, equals it rounded up to a whole number, or equals it rounded half up to 2 decimals. So `ceil(8.959 x 16) = 144` is
  read, and `101 x 100` is reported although 101 and 100 are both known. A product never counts as a matched number. Three or more
  factors, a percentage or window as a factor, and `8.959x16` without spaces are unreadable.

A readable number matches a known plain value when it equals that value rounded to the written decimals (half up or half
even) and is within 5% of it. Zero matches only zero. A percentage matches only a known percentage: the change in safety
stock, in reorder point, in demand against a year earlier, or the item's own service target (95% for 0.95). A size word never matches. Window lengths
7, 14, 28, 30, 90, 182 and 365 match only as day lengths. Whole cover days are added only when
at most 3 values fit; the exact cover stays.

Known limits. The reader does not understand number words such as "fifteen". A true number can sit beside a false claim
in words, such as "101, that is thousand". `1, 100` is read as the two numbers 1 and 100. A plus sign is not checked against the direction of the change. A code made
only of digits hides the same digits wherever they stand as a whole word. A match does not prove the claim around the
number. A reason with no numbers waits. This also makes some honest forms wait: minus signs, ranges such as `10-14`, dates, times of
day, a unit of one or two letters such as `kg`, and a number followed by a word with an accent.

Not read, and written down as limits, with no code:
- A percent word further away (`100 or so percent`).
- Size words not on the list (`mio`, `bln`, `mill`, `ths`, `kunits`, `quadrillion`, `per mille`, `pcnt`), and a size word
  after a bracket with other words in it.
- Text shown in another order, and digits of mixed scripts.
- Lookalike thousands separators.
- Emoji digits and very new digits.
- An item code shaped like a quantity (`10X`).
- Honest forms that wait: formulas with units or without spaces, weeks, `28 calendar days`, `7/14/28-day`, `10 / day`.

The check is a second line. A true number in a false argument passes it, so a determined writer does not need odd
characters. The reader fixes what ordinary writing can produce and stops there.

**Demand read first.** When `demand_read` is not `not_required`, a raise or a cut is held unless the guard's own audit
log shows that this same agent completed a `ReadData` of the setting's dataset, with filters for this sku and site
and a `days_filter` value of at least `min_days`, in the `max_age_hours` before asking. The days value must be a whole
number: a missing value, text, a decimal (also `28.0`) or `true` does not count. Each read is judged on its own, so two
short reads never add up, and a short read does not cancel a long one. The lookup uses the log, never the agent's reason or other arguments. A blocked
read, a raised read, or a decision with no outcome does not count. The limits still come first: a change that breaks
one is blocked, not held, and the log is not read. The log is read backwards in blocks under a shared lock, and stops
only at a line more than 1 hour older than the start of the window. When an approved hold is checked again, the window
is counted from the hold's `created_at`, and the hold's agent is used, so an approval given a day later is not
cancelled for a missing new read.

This shows that the agent asked for that many days of demand, not that the tool returned them or that the agent used
them. After a hold,
the agent has to read demand and propose again, and the old hold stays until a person answers it or it gets too old.

**Standard errors.** Group 4 uses the sample standard deviation (ddof=1) of the 182 paired daily differences, divided by
the square root of 182. Group 11 uses weekly totals, because one day's demand depends on the day before: the last 364
days as 52 weekly totals, their sample standard deviation divided by the square root of 52 and by 7.

**Blocked, never guessed:** the ABC class is missing or not A, B or C; the unit cost is missing, not finite or not above
0; a `promo_flag` or `event_flag` in the last 365 days is missing or not 0 or 1; a day a year earlier has an invalid or
negative quantity, or a duplicate date; fewer than 365 days of history. A raise is also blocked if another raise in this
run, made before the record kept stock values, is on a SKU whose unit cost the guard does not have, because group 8
cannot be added up. A stored value that is not a finite number of 0 or more makes the change record unreadable, so every change is blocked. So
does a change row, of any status but `not_applied` and on any item, whose month is not four digits, a dash and 01 to 12:
the message names the change number, and it stays so until a person looks. Such a row would otherwise be left out of
every month's total.

**What the groups do not do.**

- The data has no shipment history, no demand sensing and no earlier lead times, so no group can use them. There is no
  "lead time changed" group.
- Cuts below the floor are already blocked, so group 13 is in effect any cut on a B or C item.
- Group 4's daily standard error is too small for demand that depends on the day before. That only holds more.
- Different holds for one SKU and site can wait at once, but only one change can run for it in a month.
- After the run's raises pass 20,000, every further raise that month waits.
- A hold keeps the labels it was made with. If the same safety stock change is made again before its pending deadline
  or while it is approved, and a new hold label applies (or one more outside document), the old hold is cancelled and
  a new hold is made with the labels as judged now, so `list` and `show` show the new reason, and an old approval
  cannot run. A repeat with nothing new finds the same hold. After the pending deadline the old hold closes and the
  fresh call gets fresh labels. If the repeat no longer needs a person, it runs and the old hold is cancelled with it.
- A person approves labels, not totals. Group 8's total can have grown between approval and run, and the change still
  runs, because the label is the same.
- Nothing learned from the log changes a rule by itself. A person approves any new group or cut-off.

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

## Documents

`ReadDocument` is a read with checks of its own (`documents.py`). Its one parameter, `document_id`, comes from a
required `$argument` in the mapping. A client's settings must have the key `documents`: `none`, which blocks every
document, or a list.

    documents:
      outside_hold_hours: 24
      list:
        SOP-SAFETY-STOCK: {source: internal, sha256: <64 lowercase hex digits>}
        NOTE-SUPPLIER-LEADTIME: {source: outside}

`internal` is a text a person reviewed. `sha256` is of the UTF-8 text the tool returns, so changing the document means
reviewing it again and changing the hash. `outside` is written by someone else and has no hash. An ID is printable
text with no spaces around it. `outside_hold_hours` is required with a list: a whole number from 24 to 8760. It may not be fewer than 24, the longest
a review can stay open (`MAX_HOURS` in `reviews.py`), because a change must stay held at least until the review the read
happened in has closed (see "After an outside read").

- An ID that is not exactly on the list is blocked before the tool runs. So is every document when there is no context.
- The tool must return a plain `str`. An internal one must have the listed SHA-256. Anything else, and any error from
  the tool, raises `DocumentRefused`: nothing is returned, the outcome line is `raised`, and its reason names the
  document and, for a changed text, the expected and received hashes. No part of the text goes into an error or the log.
- If the outcome cannot be logged, the text is not returned either.

Through the proxy, the tool server's answer must have `structured_content` with a string at `text`. The reply is built
again from the checked text alone: `{"id", "text"}` as `structured_content`, and the same object as JSON in one text
block. Nothing else the server sent is passed on. A refused document is `failed`, in fixed words.

**After an outside read** (group 16, `outside_document_read`), every safety stock change waits for a person, also one
that leaves the level unchanged, if the agent or any agent in its team was allowed to read an outside document in the
`outside_hold_hours` before the request. The limits still come first: a change that breaks one is blocked.

- A change stays held for `outside_hold_hours` after the read, or until the review the read happened in has closed,
  whichever is later. A review lasts at most 24 hours and the setting is at least 24, so the hours alone do that and
  there is no separate rule for the review. The settings file is refused below 24; `Documents` itself can still be built
  with fewer hours in a unit test. When the hours end, a new review that covers the item lets the change run. A new
  review opened more than 24 hours after the read, by a person or by the scheduled launcher, lets the change run, and
  once the timer is on it opens reviews by itself. The document stays readable by the agent in its own conversation or
  notes, but the hold ends all the same. `test_outside_review.py` covers a read in a review that was closed, in one that
  ran out, and in none, at 23 hours 59 and at 24 hours 1.
- The team comes from the agents file (see "Proxy"), never from the caller. A mapping loaded on its own has its agent's
  name as its team. A line counts if its agent is this agent or its recorded team is this agent's team, for the same
  client. Case, character width and surrounding space do not tell two names apart.
- A line the rule misses would let a change run, so it is stricter than the demand-read rule. The allowed `decision`
  line counts, even if the tool then failed or its outcome could not be logged. Every read whose line does not say
  exactly `internal` counts, whatever the list says now. When a change is first judged there is no upper time limit.
  Times are compared as real times, each line's `at` minus its own `clock_offset_days` (the log's current offset if it has
  none), so a changed offset cannot hide a read. A clock that is more than 5 minutes behind the latest time the guard has
  seen blocks the change instead of judging it, and each read is also a row in the change record (see "The record of
  outside reads, and the clock"), so a wrong clock, a damaged line or an emptied log does not lose it.
- When an approved hold is checked again, reads timed after the hold was made do not count, so a later read does not
  cancel an approval by itself. Asking the same change again after the read does: the old hold is cancelled and a new
  hold names every document (see "Asked again with a new reason for a person"). A read at or before the hold was made
  that names a document the hold's label did not cancels the approval when it is checked again.
- The line of an outside read is written under the change record's write lock. It is therefore before a change is
  judged or after that change is committed.
- The demand-read rule stays per agent: a teammate's demand read does not satisfy it.

`show` names the documents and sets the agent's reason apart, under "The agent's words, not checked as fact".

**Limits of this rule.**

- One outside read holds every safety stock change of the whole team, on every item, for the whole window.
- The text can outlive the window: an agent that keeps its conversation still has it after the hours are over. A saved
  note carries the mark instead (see "Notes kept between reviews").
- A held supplier message does not show which documents were read.
- A changed SOP raises no alarm by itself. The read is refused and logged.
- Setting `documents: none` leaves no hours, so earlier outside reads stop counting. Renaming a team does the same for
  its teammates' earlier reads.
- The log is read back until a line more than an hour older than the window. The row of the read is the second source.
  The two limits that remain are in "The record of outside reads, and the clock": a clock that runs ahead when the
  change is asked, and a damaged line.

## Notes kept between reviews

`ReadMemory` (`item_id`, `location_id`) and `SaveMemory` (`item_id`, `location_id`, `kind`, `text`) are the two note
actions. Each parameter comes from its own required `$argument`. `SaveMemory` writes a note and changes no stock, so the guard
lets it past `blocked_no_limits` by its exact name, under rules of its own. A call that fails a rule is blocked, never
held. A mapping for Quillmere's tool server:

    save_memory:
      pin: "34c9d20e652deb1f70b1e94b9561f4d22b10f2db9ac0429b0630ad9134757708"
      action: SaveMemory
      params: {item_id: $sku, location_id: $site, kind: $kind, text: $text}
    read_memory:
      pin: "d44a86f2ff0cc654a919e9b4e73dc8d423a88f2a2f1c3b6a0c297809915b348f"
      action: ReadMemory
      params: {item_id: $sku, location_id: $site}

A client's settings must have the key `memory`: `none`, which blocks both, or

    memory:
      kinds: [supplier, demand, stock, decision]
      max_text_length: 300

`kinds` is a list of different, non-blank text and `max_text_length` a whole number from 1 to 2000. Memory needs
`documents` to be a list with `outside_hold_hours`, not `none`.

**Saving.** The guard checks before the tool server is called, as the tool server checks neither kinds nor text. The
kind is on the list. The text is not blank, at most the length above, printable, with no control or invisible character,
and with no digit from any script, also after NFKC normalisation.

The guard keeps its own row in the change record's file, in the table `note_records`: a SHA-256 of client, item,
place, kind and text, with the team, the time, a mark and the source document IDs. The text is in neither the row nor
the log. The note is marked if the agent or its team is under the outside-read hold at that moment, and then carries the
document IDs behind it. A repeat save never clears a mark or drops a document. The check, the row and the decision line
are one transaction, committed before the tool server is called. So a crash can leave a row with no note, never a note
with no row.

**Reading.** The tool must return `{"sku", "site", "records": [{"id", "kind", "text", "saved_at"}]}` for the item asked.
Every record needs a row of this client, item, place, kind and team, and must still pass the rules for saving. If one
record fails, nothing is returned: the reply says how many failed and that a person can list and delete them
(`quillmere-brands/memory.py`). The reply is built from the checked records, with the guard's own `saved_at`. The tool
server's error text is never passed on for either action.

Before a marked note is returned, a `marked_note_read` line and a row in `outside_reads` (with `through_note` set) are
written in one transaction, under the change record's write lock. If either cannot be written, no text is returned. It counts
as an outside read: the team's safety stock changes wait for a person for `outside_hold_hours` from the read, and the
approver sees `NOTE-X, through a saved note`. A note saved after that read carries the same original IDs.

**Limits of these rules.**

- A note is not a source of numbers for the reason check, and it cannot hold digits. Number words such as "two days"
  get through, as do numbers written in characters that are not digits, such as Chinese numerals.
- The mark follows the hold's window. Text that an agent still has from an outside read after the window has ended, and
  then saves, is not marked.
- The mark records whether an outside document was read, not whether the note is true. A false note saved with no outside
  read is not marked, so a small change it leads to runs with no person if it passes the other change rules.
- The tool server keeps one note per item, place, kind and text, whoever saved it. So a note of one team makes another
  team's reads of that item fail.
- An agent whose mapping has no `save_memory` is blocked, but its call is logged like any unmapped call, text included.
- A person who deletes a note does not delete the guard's row. The same text saved again keeps its mark.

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

## Proxy

`proxy.py` puts the guard between agents and one MCP tool server. The agent connects to the proxy and never holds the
tool server's key, so a tool call it makes over MCP has to pass `guarded_call`.

    # once, by a person: creates the change record, hold queue, open reviews table and audit log.
    # Refuses if a file already exists
    python -m guard.proxy --client guard/clients/quillmere.yaml --agents guard/agents/quillmere.yaml \
        --data data --upstream http://127.0.0.1:8801/mcp --create-stores

    # the same command without --create-stores starts the proxy, on 127.0.0.1:8800 unless told otherwise

It needs `TOOL_SERVER_KEY` and one token variable per agent in its environment, each at least 32 characters.

Tracing is a copy for people to look at. The audit log stays the record. Set `tracing` in the client file. For Quillmere, put Langfuse headers in `GUARD_TRACE_HEADERS` as `Authorization=Bearer <secret>,langfuse-project-id=<id>,x-langfuse-ingestion-version=4`. If that variable is unset or malformed, the proxy prints one note that names the variable and runs without tracing. With `send_text: true` the span may carry the guard's reason and an unmapped tool name, after secrets are replaced. Arguments, results, headers and exception messages are never sent. Turn tracing off with `tracing: not_sent`.

**Agents file.** A list of `token_env` (the variable's name, never the token), `mapping` and `team` (non-blank text:
the reviewed team the agent belongs to). The token on each request
decides which agent is calling and which mapping applies. The proxy won't start if a token is missing, short, shared or
equal to the tool server's key, if two agents have the same name, or if an agent has an approver's name. It also won't
start without its stores.

Quillmere's review team has four entries, one for each role, all in the team `quillmere-review`. Each has its own
token variable (`GUARD_AGENT_TOKEN`, `GUARD_READER_TOKEN`, `GUARD_REVIEWER_TOKEN`, `GUARD_VERIFIER_TOKEN`) and mapping. The orchestrator
reads planning data, reads and saves notes, and proposes, the document reader reads documents, the item reviewer and the verifier read planning data. The guard is told nothing about the verifier's verdict.
`tests/test_agents_files.py` checks that exactly one agent of a team maps a tool that changes something and that none maps
an approval tool. The guard does not know which process holds a token.

**What the agent can see.** Only the tools in its mapping. `read_only_hint` comes from the reviewed mapping, never from
the tool server. Approvals, the hold queue and the settings are not tools.

**A changed tool is hidden, and a call to it is refused.** Each mapped tool has `pin:`, the SHA-256 of its name,
description and input schema as they were reviewed (`tool_pins.py`). The agent is shown a tool only when the server's
version matches, and never when the server lists the name twice. The proxy does not start with a mapped tool that has no
pin. Hiding writes one `tool_hidden` line to the audit log, once for each agent, tool and version while the proxy runs,
without the new text. If the line cannot be written, the tool stays hidden. To review a changed tool, read it and write
the new pin; `tests/test_tool_pins.py` prints it.

Hiding alone would not stop an agent that already knew the tool's name, so each call to a mapped tool is also checked
(`check_pins`). Before the call is judged, the proxy asks the tool server for its list once more and requires the tool,
and for a change the tool that reads it back, to be listed exactly once as reviewed. If not, the call is blocked with one
ordinary `block` line: nothing is held, reserved or sent, and the reason is the guard's own words with no text from the
server. A list that cannot be fetched or read in 5 seconds, or that has a second page, also blocks the call, and the log
and the reply keep only the name of the error's type. A call to an unmapped tool makes no list request.

Limits of this control:

- It costs one extra list request for each call, about 57 ms on a local tool server (median of 30 calls,
  29 December 2026). There is no cache, so a change is seen at the next call. The MCP library's own lookup of the tool
  list before a call is switched off, because it would ask the tool server a second time, and for a tool the agent may
  not use; the guard judges the arguments only and does not read `Mcp-Param-*` headers.
- A list with more than one page is not used, for the agent's list as well as for the check.
- The server can change a tool between the list and the call. The window is the length of one call.
- The pin covers the name, description and input form. It does not cover what the tool does.
- A hold that was approved before the tool changed waits: the runner leaves it approved and unsent, with one `run` line
  for each tool and version seen while the proxy runs, written in one transaction after a second look at the hold (one that
  a person rejected or that ran out meanwhile is refused as that, never as staying approved), and runs it once the reviewed tool is back. The approval still
  runs out at its deadline, after which the agent has to ask again.
- A repeat that the check refuses is not judged, so it cancels no earlier request for the same change. An old approval
  then stays until it runs, runs out, or a later repeat that is judged cancels it.
- After a refused check the runner waits `retry_delay` (60 seconds) before it tries that hold again. A tool that is back
  as reviewed less than 60 seconds before the approval's deadline can miss it, and the agent has to ask again.
- Code that calls `guarded_call` or `run_approved` directly without `pin_check` is not covered. The proxy and the runner
  always pass it.

**No reply text in a log.** When a reply cannot be read, the MCP library logs the failure itself, with the start and end
of the reply in the message and in the traceback, and `httpx` logs the server's status line. `Upstream` switches these
loggers off when it is made: `mcp.client`, `mcp.shared` (it serves both sides of the proxy, so its messages about the
agent's side go too), `client` (the name the library's session code uses), `httpx2` and `httpcore2`,
with every logger under them. The guard's own line (`guard proxy: ReadData failed: ExceptionGroup`) names the type of
the error and nothing else. The library's own messages about the guard's agent-facing side (`mcp.server`) are not
switched off, so they can still say that something went wrong there. `test_upstream_logs.py` breaks a reply three ways,
on a call and on a tool list, and reads the log, stderr and a handler put on the library's own logger, in the test
process and in the proxy as a real process.

**Replies.** Every reply to a tool call carries `supply-chain-guard/status` in its `_meta`. The proxy sets it and drops
whatever `_meta` the tool server sent. An agent should act on this status, not on the words.

| Status | Meaning |
|---|---|
| `allowed` | The tool ran |
| `blocked` | Nothing was done |
| `held` | Nothing has changed. A person must decide. `supply-chain-guard/hold_id` has the number |
| `failed` | A read failed, a document or saved notes were refused, or a note may not have been saved. None of them carries the tool server's words |
| `outcome_unknown` | A change may have gone through. A person must check |
| `ran_not_logged` | The tool ran, but its outcome could not be logged. A person must check |

- Each call is sent to the tool server once, with a 20 second limit. It is never retried. The list before a call has
  its own 5 second limit, so a change takes at most 5 + 20 + 20 seconds with its read back, inside the agent's 60.
- A change that fails, times out or loses its connection stays unfinished in the change record. More changes to that
  item are blocked until a person closes it with `resolve-change`.
- If the agent disconnects during a change, the call still finishes and its outcome is logged.
- If the guard is down, the call fails. If a store is missing or broken, reads and changes are blocked.

**Running approved holds.** A background thread in the proxy process (`runner.py`) polls the hold queue read only, about
once a second, and hands each approved hold to `run_approved` one at a time with the hold's own stored tool and
arguments, the mapping of the agent that made it, and the same upstream connection the proxy uses. So an approval is
used even when the agent is gone, and it survives a restart. An idle poll writes nothing to the record or the log and
takes no write lock. The runner never touches a running or raised hold, never adds checks of its own, and never retries
a cancelled, expired or finished hold: `run_approved`'s claim decides, so two proxy processes on the same queue still
run each hold once. A refused hold that is still approved, such as by a locked database or a broken log, is tried again
no sooner than 60 seconds later. If the hold's agent is not in the agents file, it is skipped with one note. Stopping
the proxy waits for a run in progress, so its outcome is recorded.

**Requirement, not checked by code:** the agent's process must not be given the tool server's key, the approval settings
or write access to the guard's files. The proxy only controls calls that go through it.

## Deployment

The guard only reads its CSV files. Whoever deploys the guard chooses their path, and nothing in an agent's call
can replace a value. **Requirement, not checked by code:** the agent's account must not be able to write to that
folder. `skus.csv` and `policy_cover.csv` carry no date, so their age is inferred from the demand table.

Changes to reorder points, purchase orders and production slots are blocked, not held.

Run the tests: `pip install -r requirements-dev.txt && pytest`
