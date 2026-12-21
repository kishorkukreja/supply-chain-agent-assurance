# Plan

The project runs in monthly cycles. Each cycle has one 15-minute daily action and one project to ship each week.
On the last Saturday of each month the cycle is reviewed and the next one is planned.
Learnings, failures and recommendations for each month go in `journal/YYYY-MM/`.

## Cycle 1: 22 Dec 2026 to 20 Jan 2027

### Daily action (15 minutes)

Write one **risk card** for an agent action on Quillmere Brands and add it to
`journal/YYYY-MM/risk-cards.md`:

- **Action:** what the agent does (for example, raise safety stock for a SKU at an RDC)
- **Worst failure:** the worst realistic outcome, including an attack
- **Control:** what stops it
- **Test:** how we prove the control works

### Weekly projects

| Week | Dates | Project | Ship |
|---|---|---|---|
| 1 | 22 to 28 Dec | **Action guard** for the safety stock agent: allowed actions, size limits, approval thresholds, audit log | `guard/` plus a one-page threat model |
| 2 | 29 Dec to 4 Jan | **Attack suite**: 20 adversarial cases (injected supplier email, poisoned SOP, malicious skill, privilege-escalating tool call) | `attacks/` with pass rate and fixes |
| 3 | 5 to 11 Jan | **Decision eval**: backtest the agent against weeks of cover and a stockpyl multi-echelon baseline, holding out the last 6 to 12 months | `evals/` report on service level, inventory value, failure modes |
| 4 | 12 to 18 Jan | **Data contract layer**: inventory slice with contracts, row and column permissions, lineage; the agent reads only through it | `contracts/` plus a two-page overview |
| Wrap | 19 to 20 Jan | **Write-up**: what broke, what the controls caught, the numbers | Post and `journal/2027-01/README.md` |

Week 1 includes Christmas. If it slips, push it by two days rather than cutting scope.

### Data

Quillmere Brands v0.3 is ready (`quillmere-brands/`): 3 verticals (home care, canned foods, perishables),
3 geos (UK, IN, US), 3 channels (retail, ecom, quick commerce). Next data tasks:

- [ ] Fit sea and road lead times from USAID SCMS Delivery History
- [ ] Fit delivery delays and late rates from DataCo Smart Supply Chain
- [ ] Compare retail demand patterns with Kaggle M5 (HOUSEHOLD and FOODS)

### Build in public

One post per week, every Sunday. Format: what I built, what broke, one number, link to the repo.
Drafts live in `posts/`. Monthly roll-up goes into the Supply Chain Signals newsletter.

## Review log

| Review date | Cycle | Kept | Dropped | Next cycle focus |
|---|---|---|---|---|
| 26 Dec 2026 | 1 (week 1 only) | | | |
