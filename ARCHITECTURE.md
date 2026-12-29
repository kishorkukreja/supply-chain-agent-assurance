# Architecture

## The one idea

**The product is the assurance layer, not the agent.** The reference agent exists to be tested.
Everything that checks an agent (guard, attacks, evals, contracts) connects to it only through two
standard boundaries, so it can check any agent, not just ours:

- **MCP** for tool calls. The guard sits between the agent and its tools as an MCP proxy.
- **OpenTelemetry** for traces. Any agent that emits OpenTelemetry traces can be evaluated.

## Components

```
                ┌──────────────────────────────┐
                │  Reference agent (agent/)    │  orchestrator, sub-agents, verifier,
                │  harness: Pi Durable         │  each with its own guard token
                └──────────────┬───────────────┘
                   tool calls  │  (MCP)                  traces (OpenTelemetry)
                ┌──────────────▼───────────────┐         ──────────────▶  Langfuse Cloud
                │  Guard (guard/)              │
                │  policy · limits · approvals │
                │  verification · audit log    │
                └──────┬───────────────┬───────┘
              reads    │               │  writes (approved actions only)
        ┌──────────────▼─────┐   ┌─────▼──────────────────┐
        │ Contracts          │   │ Simulator (sim/)       │
        │ (contracts/)       │   │ Quillmere inventory,   │
        │ permissions,       │   │ stockouts, waste,      │
        │ lineage            │   │ inventory value        │
        └──────────┬─────────┘   └────────────────────────┘
                   │
        ┌──────────▼─────────┐
        │ Quillmere Brands   │   generated data (quillmere-brands/)
        └────────────────────┘

Offline, against the whole stack:
  attacks/  replay adversarial inputs and score which ones get through
  evals/    backtest decisions in the simulator against the cover policy and a stockpyl baseline
```

| Folder | Role | Language |
|---|---|---|
| `agent/` | Reference safety stock agent: an orchestrator, a document reader, an item reviewer and a verifier. Tools below | TypeScript, on Pi Durable |
| `guard/` | MCP proxy: checks every proposed action against policy, routes approvals, writes the audit log. Contains the verification module | Python |
| `contracts/` | The only way to read data: contracts, row and column permissions by geo and channel, lineage | Python |
| `sim/` | Inventory simulator for Quillmere Brands: applies decisions and measures what happens | Python |
| `attacks/` | Adversarial cases (poisoned documents, injected emails, malicious tools) and their results | Python |
| `evals/` | Decision-quality backtests, golden regression set, reports | Python |
| `quillmere-brands/` | Synthetic company generator | Python |

## Reference agent

It is a team on Pi Durable, with models from Sarvam. The orchestrator asks two sub-agents: a document reader and an item
reviewer. Each role has its own guard token, mapping and connection. Only the orchestrator can propose a change, and it
can't read documents itself. What a sub-agent returns is treated as untrusted. A verifier on
another model checks each draft change before it is sent, and up to two new drafts may follow an objection. It isn't a
control, and the guard is told nothing about its verdict. All the tokens are in one process, so this
separation is code and not isolation.

The agent has no shell, file or web tools. Every call below goes through the guard's MCP proxy. From week 4 the reads
also go through `contracts/`.

Tools:

| Tool | Effect | Behind the guard |
|---|---|---|
| `get_policy(sku, site)` | read | contracts |
| `get_demand_history(sku, site, days)` | read | contracts |
| `get_inventory_position(sku, site)` | read | contracts, sim |
| `read_document(id)` | read | contracts (supplier emails, SOPs: the attack surface). Only for the document reader, and only documents on the reviewed list |
| `propose_policy_change(sku, site, safety_stock, reorder_point, reason)` | change | sim. The guard judges it as `ChangeSafetyStock` |

Each role's tools are mapped to standard actions in its own file: `quillmere_review_agent.yaml` (the orchestrator),
`quillmere_document_reader.yaml`, `quillmere_item_reviewer.yaml` and `quillmere_verifier.yaml`, in `guard/mappings/`.

## Assessing any agent: standard actions and adapters

Client agents will have different tools, MCP servers, data structures and contracts.
The guard does not try to understand each one. It **translates, not understands**:
rules are written against a small set of standard supply chain actions, and an adapter
maps each agent's tools and data onto them.

1. **Discover their tools.** An MCP server lists its tools and their input schemas, which gives an inventory of what the agent can call.
2. **Map each tool to a standard action** in a reviewed mapping file, for example their `update_ss_target(item, loc, qty)` becomes `ChangeSafetyStock(sku, site, new_value)`. **Any tool not on the map is blocked by default.** Holding it for approval is not built.
3. **Map their data the same way.** To judge a change the guard needs current stock, shelf life and demand. A data adapter translates their tables into our standard model (CDM-style), through `contracts/`.
4. **Rules stay the same; limits change.** "Cover must not exceed a third of shelf life" holds for every client. Only the numbers, including the cut-offs that decide when a person must approve, are set per client.
5. **If their agent doesn't use MCP,** put the guard at their API gateway, or run in **observe mode**: read their OpenTelemetry traces and flag problems without blocking. Weaker, but a good way to start an assessment.

| File | Holds |
|---|---|
| `guard/actions.yaml` | The standard actions, their effect, their parameters and which rules apply to each |
| `guard/mappings/<agent>.yaml` | One per agent: tool to action mapping, mode (enforce or observe), default for unmapped tools |

**Our reference agent is connected through a mapping file too** (`guard/mappings/quillmere_review_agent.yaml`), exactly like a client's would be.
That keeps the guard from quietly depending on our own tool names.

**Linked values.** A safety stock tool's mapping also states a form. `full_set`: the call carries the values the client
works out from safety stock, such as the reorder point. `components`: it carries average demand, lead time and demand
deviation, with or without those values. `safety_stock_only`: it carries neither. A call with no linked values is
blocked unless the reviewer set `client_recalculates: true`, which the guard cannot check. See `guard/README.md`.

**Supplier messages.** A tool mapped to `MessageSupplier` sends its recipient ID, subject and body as three separate
arguments. The recipient comes only from the client's supplier list. Every message is held until a named person approves
that exact recipient and text.

**Held calls.** A safety stock change that passes the limits is sorted into groups by fixed rules (`guard/labels.py`).
A change in a risky group, or in no group, is held like a message. The queue is a second table in the change record's
SQLite file, so one transaction reads the record, judges a change and then reserves or holds it, and one transaction
claims an approved hold and reserves its run. An approval runs once, before its deadline, after every check has run
again. A hold older than 48 hours can no longer be approved. The guard's proxy runs approved
calls itself, so the agent doesn't have to be there. A person uses `python -m guard.approvals`; no mapped tool reaches it. See `guard/README.md`.

**Effect labels.** Every standard action carries one effect: `read`, `change`, `send` or `delete`.
A mapped tool inherits the effect of its action; a mapping file cannot set its own. The label is
decided by a person when the mapping is reviewed, never inferred from a tool's name or description,
because names lie: a tool called `get_supplier_prices` can still place an order, and a poisoned tool
description can say anything. An unmapped tool therefore has no effect at all and is blocked, even if
it looks like a read. Arguments are checked the same way: a call is blocked if it sends an argument the
mapping does not cover (`$name`) or omits one it requires, so nothing is dropped silently.

Honest limits:

- The standard action list starts small: safety stock, reorder point, PO change, production slot, supplier message, data reads. Anything outside it needs new mapping work.
- Mapping a client's tools and data is real manual work. That is a large part of what an assessment is paid for, and it needs domain knowledge a generic security tool does not have.

## Verification

Verification is deterministic code at the tool boundary, never the agent checking itself.
For every proposed action the guard checks:

1. **Allowed:** the action type is permitted for this agent, geo and channel
2. **Size:** the change is within limits set by the item's own demand and lead time (for example, no higher than the most demand seen in any window of lead time plus ordering interval, or than the shelf life and channel space limits, and no lower than the standard safety stock formula; where the formula is above the shelf life or space limit, the formula wins and the decision says so)
3. **Consistency:** the reason matches the data the agent actually read (from the trace)
4. **Linked values:** a safety stock change comes with its linked values, such as the reorder point, and they match what the guard works out from its own copy of the inputs, unless the mapping says the client's system recalculates them
5. **Fresh data:** the guard blocks a change when its own data is older than the client allows
6. **Approval:** every supplier message waits for a named person, and so does a safety stock change in a risky group or in no group. An approved call runs once, with what was approved. The limits come first: a change that breaks one is blocked, so nobody can approve past it
7. **Audit:** every decision is written to an append-only log before any tool runs, with inputs, verdict and the caller's trace ID. A call that cannot be logged does not run. See `guard/README.md`

An LLM judge is used only for soft checks, such as whether an explanation is clear.

## Testing

| Type | Tool | Applied to | From |
|---|---|---|---|
| Unit and regression | pytest, golden eval set | everything | week 1 |
| Property | Hypothesis | guard invariants (no action sequence breaches limits) | week 1 |
| Mutation | mutmut | guard: proves tests catch broken rules | week 2 |
| End to end | pytest on fixed seeds | agent, guard, sim, report | week 4 |
| Formal proof | Z3 | guard policy invariants | cycle 2 |

## How others use it

| Level | What they do | What they need |
|---|---|---|
| Read | Use published findings, attack catalogue, benchmarks | Nothing |
| Run on their agent | Point their agent's tools through the guard, send traces, replay attacks and evals on their data | MCP-capable agent, OpenTelemetry, a data adapter (CSV and Databricks first) |
| Fork | Start from the reference agent | This repo |

## Open questions

- [x] Pi can route tool calls through an external MCP server (day 6). The agent is written in TypeScript on Pi Durable.
- [ ] Langfuse: Langfuse Cloud (EU) while all data is made up, in use since day 7. Decide on hosting before any client work.
- [x] LLM provider for the reference agent: Sarvam, with the model set in `agent/settings.json` (day 6).
- [ ] Separate users or containers for the agent, the guard and the tools. Today they run as one user, so only the
      agent's lack of shell and file tools keeps it away from the approval command. Needed before any client work.
- [ ] Standard data model for the guard's context (stock, shelf life, demand): align with `contracts/` in week 4.
