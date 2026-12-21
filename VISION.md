# Vision

## The problem

Supply chain AI agents are moving from recommending to acting. They will soon change safety stock,
move production slots, release purchase orders and message suppliers inside planning systems
like o9, Kinaxis and SAP.

Most organisations cannot yet answer four questions before they let an agent act:

1. **What is it allowed to do?** Which actions, how large, and when must a planner approve?
2. **How can it be fooled?** A supplier email, a document or a tool can carry instructions the agent obeys.
3. **Is it actually better?** Better than the spreadsheet policy it replaces, measured on service and inventory, not on demos.
4. **What data can it see?** At what grain, under which permissions, and with what lineage?

Software vendors grade their own agents. Planners are asked to trust them. Someone has to check them first.

## The vision

An open, reproducible way to prove that a supply chain agent is safe and worth using before it
touches a real plan.

This repo builds that proof in public, one piece at a time, on a fictional company so anyone can rerun it.

## The four pillars

| Pillar | Question | Folder |
|---|---|---|
| Action guard | What may the agent do, and when does a human approve? | `guard/` |
| Attack suite | How can the agent be manipulated, and do the controls hold? | `attacks/` |
| Decision evals | Does the agent beat the current policy on real metrics? | `evals/` |
| Data contracts | What data may the agent read, and where did it come from? | `contracts/` |

A reference agent (`agent/`) and an inventory simulator (`sim/`) make the checks real: the agent is
what gets tested, and the simulator shows what its decisions would have done. See ARCHITECTURE.md.

All four run against **Quillmere Brands** (`quillmere-brands/`), a synthetic CPG company with
three verticals (home care, canned foods, perishables), three geographies (UK, India, US) and three channels (retail, e-commerce, quick commerce).

## Principles

1. **Synthetic or public data only.** No client data, and no client network shapes or parameters.
2. **Reproducible.** Every result can be regenerated from a seed and a commit.
3. **Beat a real baseline.** Agents are compared with the policies planners actually use, such as weeks of cover.
4. **Publish failures.** What broke and why is as useful as what worked.
5. **Domain first.** Controls are written in planning terms (service level, MOQ, lead time), not only security terms.

## Non-goals

- Not a planning platform or a replacement for o9, Kinaxis or SAP.
- Not a general AI security framework.
- Not an agent runtime. The harness that runs agents is a separate concern; this repo checks what agents do.

## What is on offer

| Layer | What it is | Price |
|---|---|---|
| Open kit | This repo: guard, attack suite, evals, contracts, simulator, reference agent | Free, MIT |
| Public findings | What broke, what the controls caught, benchmark numbers | Free |
| Assurance assessment | The kit run on an organisation's own agent, data and environment, ending in a findings report, controls set up, and a go or no-go recommendation by vertical, geo and channel | Paid, fixed scope |
| Ongoing assurance | Re-running attacks and evals on every agent or model change, watching traces in production | Paid, retainer |

The kit is open because trust has to be earned in public. The value people pay for is running it well
on their situation and standing behind the recommendation.

## Who it is for

- Heads of planning and supply chain who are asked to approve agents
- Supply chain IT and data teams who have to integrate them
- AI governance and risk teams who need evidence, not slides

## What success looks like in 12 months

- A working guard, attack suite, eval harness and contract layer for at least two planning episodes
  (safety stock review and one more, such as supplier delay response)
- Published results showing where agents beat the baseline, where they failed, and which controls caught what
- A repeatable assessment that can be run on a real organisation's agents, on their data, in their environment
