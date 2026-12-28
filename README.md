# Supply Chain Agent Assurance

Proving that supply chain AI agents are safe and worth using before they touch a real plan.
Built in public, on a fictional company, so anyone can rerun every result.

- **Why:** [VISION.md](VISION.md)
- **How it fits together:** [ARCHITECTURE.md](ARCHITECTURE.md)
- **What's happening now:** [PLAN.md](PLAN.md)
- **What I learned each month:** [journal/](journal/)

## The four checks

| Check | Question | Status |
|---|---|---|
| [Action guard](guard/) | What may the agent do, and when must a planner approve? | Week 1. Running as an MCP proxy, threat model to come |
| [Attack suite](attacks/) | How can the agent be manipulated, and do the controls hold? | Week 2 |
| [Decision evals](evals/) | Does the agent beat the current policy on service and inventory? | Week 3 |
| [Data contracts](contracts/) | What data may the agent read, and where did it come from? | Week 4 |

## The test company: Quillmere Brands

A synthetic CPG company with **3 verticals** (home care, canned foods, perishables), **3 geographies**
(UK, India, US) and **3 channels** (retail, e-commerce, quick commerce): 5 plants, 3 central DCs, 15 demand
nodes, cross-border sea lanes and 3 years of daily demand. Details in [quillmere-brands/SPEC.md](quillmere-brands/SPEC.md).

```bash
cd quillmere-brands
pip install numpy pandas
python generate.py            # writes data/ in about 2 seconds, seed 42
```

## Ground rules

- Synthetic or public data only. No client data, names or engagements.
- Every result is reproducible from a seed and a commit.
- Agents are compared against the policies planners actually use.
- Failures are published, not hidden.

## Follow along

A short post every week: what I built, what broke, one number. Drafts in [posts/](posts/).

## Licence

Code: MIT. Public datasets referenced here keep their own licences and are linked, not rehosted.
