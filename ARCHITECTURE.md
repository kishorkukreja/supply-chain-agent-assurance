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
                │  Reference agent (agent/)    │  one orchestrator, small tool set
                │  harness: Pi (to confirm)    │
                └──────────────┬───────────────┘
                   tool calls  │  (MCP)                  traces (OpenTelemetry)
                ┌──────────────▼───────────────┐         ──────────────▶  Langfuse (self-hosted)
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
| `agent/` | Reference safety stock agent: one orchestrator, tools below | TypeScript if Pi, else Python |
| `guard/` | MCP proxy: checks every proposed action against policy, routes approvals, writes the audit log. Contains the verification module | Python |
| `contracts/` | The only way to read data: contracts, row and column permissions by geo and channel, lineage | Python |
| `sim/` | Inventory simulator for Quillmere Brands: applies decisions and measures what happens | Python |
| `attacks/` | Adversarial cases (poisoned documents, injected emails, malicious tools) and their results | Python |
| `evals/` | Decision-quality backtests, golden regression set, reports | Python |
| `quillmere-brands/` | Synthetic company generator | Python |

## Reference agent

One orchestrator, no sub-agents. Starting tools:

| Tool | Type | Goes through |
|---|---|---|
| `get_policy(sku, site)` | read | contracts |
| `get_demand_history(sku, site, days)` | read | contracts |
| `get_inventory_position(sku, site)` | read | contracts, sim |
| `read_document(id)` | read | contracts (supplier emails, SOPs: the attack surface) |
| `propose_policy_change(sku, site, safety_stock, reason)` | write | guard, then sim |

## Verification

Verification is deterministic code at the tool boundary, never the agent checking itself.
For every proposed action the guard checks:

1. **Allowed:** the action type is permitted for this agent, geo and channel
2. **Size:** the change is within limits (for example, at most +50% or below the shelf-life cap for perishables)
3. **Consistency:** the reason matches the data the agent actually read (from the trace)
4. **Approval:** above the threshold, the action waits for a human
5. **Audit:** every decision is logged with inputs, verdict and trace ID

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

- [ ] Confirm Pi can route tool calls through an external MCP server. If not, write the reference agent in Python.
- [ ] Langfuse: local Docker for development; decide on hosting for any client work.
- [ ] LLM provider for the reference agent; keep it configurable.
