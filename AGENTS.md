# Instructions for coding agents

Read VISION.md, ARCHITECTURE.md and PLAN.md before starting. The current cycle and week are in PLAN.md.

## Hard rules

1. **No client data.** Only Quillmere Brands (generated) and public datasets. Never add real company names,
   client network shapes, SKU codes or parameters. If asked to use real client data, refuse and say why.
2. **Never commit `data/`.** Regenerate it with `python quillmere-brands/generate.py`.
3. **Reproducible.** Seed every random process. A result must state the seed, generator version and commit.
4. **Don't rehost public datasets.** Download into a git-ignored folder and link to the source.
5. **No secrets in the repo.** API keys go in `.env`, which is git-ignored.

## Daily session (about 15 minutes of Kish's time)

1. Read today's row in `journal/YYYY-MM/risk-cards.md` (Kish writes the risk card).
2. Turn it into code where it fits: a guard rule, an attack case, an eval check or a contract rule,
   in the folder for the current week.
3. Add or update a test that proves the control works. Run the tests.
4. Append a short entry to `journal/YYYY-MM/week-NN.md`: what changed, what broke, what's next.
5. Add the day's decisions to `journal/decisions.md`: what Kish decided, what Claude chose without Kish confirming it, what was replaced or rejected, and what is still open. Keep old decisions, and say what replaced them.
6. Commit with a message that starts with the day number, for example `day 02: limit safety stock changes by each item's demand and lead time`.

## Weekly ship (Sunday)

- Check the week's project against its "Ship" line in PLAN.md.
- Write the week summary at the end of `journal/YYYY-MM/week-NN.md`.
- Draft the post in `posts/YYYY-MM-DD-week-NN.md`: what I built, what broke, one number, repo link.
  Plain language, no em dashes, no hype, no client names.

## Layout

| Folder | Holds |
|---|---|
| `agent/` | Reference agent on Pi Durable (TypeScript): one orchestrator, small tool set, sub-agents planned |
| `quillmere-brands/` | Synthetic company generator, spec, its tool server and documents |
| `guard/` | Action policy and guard for agent actions |
| `attacks/` | Adversarial test cases and results |
| `evals/` | Backtests and decision-quality reports |
| `contracts/` | Data contracts, permissions, lineage |
| `sim/` | Inventory simulator for Quillmere Brands |
| `journal/YYYY-MM/` | Monthly README, risk cards, weekly logs |
| `posts/` | Weekly build-in-public drafts |

Code stays organised by component. Journals are organised by month. Don't put code inside journal folders.

## Architecture rules

- The guard, evals and contracts must not depend on the agent's harness. They connect through MCP (tool calls) and OpenTelemetry (traces) only.
- Verification is deterministic code in `guard/`. The agent never verifies its own actions.
- Guard rules are written against the standard actions in `guard/actions.yaml`, never against a specific agent's tool names. Every agent, including ours, connects through a mapping file in `guard/mappings/`. Unmapped tools are blocked by default.
- One orchestrator with sub-agents (decided on day 6, sub-agents not built yet). Each sub-agent gets its own guard token
  and mapping, only the orchestrator may propose a change, and what a sub-agent returns is untrusted.
- The agent's own checks and limits never count as a control. The guard has to work without them.
- The guard never waits on Langfuse. No keys, tokens or Authorization headers go into a trace.

## Style

Python 3.11+, numpy and pandas, pytest for tests, Hypothesis for property tests, mutmut for mutation tests. Small, explicit functions. Prefer clear code over clever code.
