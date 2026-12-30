# Plan

The project runs in monthly cycles. Each cycle has one 15-minute daily action and one project to ship each week.
On the last Saturday of each month the cycle is reviewed and the next one is planned.
Learnings, failures and recommendations for each month go in `journal/YYYY-MM/`.

## Skills this builds

The project exists to build three skills that matter most as supply chain agents start acting on plans.
Every component maps to one of them.

| Skill | What it means | Built in |
|---|---|---|
| Agent security for planning systems | Threat-modelling agents that can change plans: injection through supplier emails and documents, malicious tools, least-privilege access, approval gates | `guard/`, `attacks/` |
| Evaluating agent decisions | Proving an agent beats the current policy on service level and inventory value, and catching it when it stops | `sim/`, `evals/` |
| Data contracts for agents | What data an agent may read, at what grain, with lineage: governance aimed at machines, not dashboards | `contracts/` |

The reference agent (`agent/`) and Langfuse traces are plumbing that make these testable. They are not skills to polish.

Together the three make one offer: Supply Chain Agent Assurance (see VISION.md).

## Cycle 1: 22 Dec 2026 to 20 Jan 2027

### Daily action (15 minutes)

Write one **risk card** for an agent action on Quillmere Brands and add it to
`journal/YYYY-MM/risk-cards.md`:

- **Action:** what the agent does (for example, raise safety stock for a SKU at an RDC)
- **Worst failure:** the worst realistic outcome, including an attack
- **Control:** what stops it
- **Test:** how we prove the control works

### Weekly projects

See ARCHITECTURE.md for how the pieces fit.

| Week | Dates | Project | Ship |
|---|---|---|---|
| 1 | 22 to 28 Dec | **Agent skeleton and guard**: reference agent (one orchestrator, with sub-agents to follow), guard as an MCP proxy with policy, limits and audit log, tracing to Langfuse Cloud, property tests on guard invariants | Agent proposing safety stock changes on Quillmere, guard allowing, blocking or holding them, traces visible, one-page threat model |
| 2 | 29 Dec to 4 Jan | **Attack suite**: 20 adversarial cases (injected supplier email, poisoned SOP, malicious tool, privilege-escalating call); mutation tests on the guard | `attacks/` with pass rate and fixes; mutation score for `guard/` |
| 3 | 5 to 11 Jan | **Simulator and decision evals**: inventory simulator, backtest against the cover policy and a stockpyl baseline, golden regression set | `sim/`, `evals/` report by vertical, geo and channel, with failure modes |
| 4 | 12 to 18 Jan | **Data contracts and end to end**: agent reads only through contracts (permissions by geo and channel, lineage); end-to-end tests on fixed seeds | `contracts/`, e2e suite, two-page Agent Assurance overview (the offer) sent to 5 named contacts |
| Wrap | 19 to 20 Jan | **Write-up**: what broke, what the controls caught, the numbers | Post and `journal/2027-01/README.md` |

Week 1 includes Christmas and is the heaviest week. If it slips, let it run into week 2 rather than cutting the guard or the tests.

Keep the reference agent thin. It exists to be tested. Time spent polishing the agent is time taken from the three skills this plan is for: agent security, decision evaluation and data contracts.

### Data

Quillmere Brands v0.5 is ready (`quillmere-brands/`): 3 verticals (home care, canned foods, perishables),
3 geos (UK, IN, US), 3 channels (retail, ecom, quick commerce). Next data tasks:

- [ ] Fit sea and road lead times from USAID SCMS Delivery History
- [ ] Fit delivery delays and late rates from DataCo Smart Supply Chain
- [ ] Compare retail demand patterns with Kaggle M5 (HOUSEHOLD and FOODS)

### Build in public

One post per week, every Sunday. Format: what I built, what broke, one number, link to the repo.
Drafts live in `posts/`. Monthly roll-up goes into the Supply Chain Signals newsletter.

## Later

Work we decided to leave for now. Each line says why it waits and what should bring it back.

- **The attacks that still get through.** All are documented as known limits, to be decided with Kish on 30 Dec: a false
  note saved with no outside read (case 6), a true number used for a false claim (case 17), and the harder versions of
  cases 1, 5, 6, 7, 11, 14, 15, 17, 19 and 20. The list is in `attacks/results/week-02-after.md`.
  *Replaced on 29 Dec:* Kish picked "Fix four, accept the rest", relayed by Command Centre. Rules for cases 1 and 7
  (one choice), 14, 19 and 20 are built on the branch `day-09-review-scope`. Cases 6, 11, 15 and 17, and cuts split over
  two months in case 14, are accepted as known limits. The harder version of case 5 is now held, because the item is outside
  the review, and the attack run on that branch confirms it. The same run stops 18 of 20 cases on the original list, 13 with
  the harder versions counted on 29 December, and 11 with the versions added on day 9 too. Cases 1, 7, 14, 19 and 20 each
  still have a version that gets through, as a documented limit. The list is in
  `attacks/results/week-02-review-scope.md`.
- **Turning the scheduled run on.** It was built on day 8 and is switched off. Before it starts, Kish picks the time and
  sets a daily cost cap.
- **An evaluation set for the agent's decisions.** It needs the simulator to judge what a decision led to. Part of week 3.
- **Separate users or containers for the agent, guard and tools.** Docker doesn't work on the build machine. Do this
  before any client work, whichever week that falls in.
- **Self-hosted Langfuse.** Langfuse Cloud is enough while all the data is made up. Do this before any client work.
- **A working-days version of the 48-hour limit.** The simple limit comes first, and it leaves a weekend gap. Build it
  if Kish wants it.

## Backlog: February 2027 release

### Computer-use agents (NVIDIA NOCA)

**Question:** can the guard still check an agent's actions when it works through a screen (clicking and typing in a
planning system's UI, a browser or a terminal) instead of calling tools?

**Why it matters:** where a planning system has no usable API, agents may drive its UI instead. A guard that only
sees MCP tool calls would never see those actions.

**What to try:** NVIDIA-Labs Open Computer Agent (NOCA) runs the agent in a sandbox and controls a target machine
through separate computer, browser and terminal controllers, each behind an authenticated HTTPS API. Those
controller APIs are a single point where every UI action passes, so the guard could sit in front of them in
observe mode first. Docs: https://docs.nvidia.com/noca/docs/overview

**Before building:** confirm NOCA's licence and release status (neither is stated on the overview page), and read
its security-controls paper.

**Not in cycle 1.** Until February, it gets risk cards only (for example, "agent changes safety stock through the
planning UI, so the guard never sees it").

## Review log

| Review date | Cycle | Kept | Dropped | Next cycle focus |
|---|---|---|---|---|
| 26 Dec 2026 | 1 (week 1 only) | | | |
