# Live review from day 06

One real run of the agent in `agent/`, kept for day 07's `reason_matches_trace` check.

| | |
|---|---|
| Item | `CF0001` at `EFC_IN` (first row of `policy_cover.csv` by `sku_id`, then `site_id`) |
| Data | Quillmere Brands v0.5, seed 42, made up |
| Agent | commit `2ed85f6`, model `glm5.3-flash`, reasoning low |
| Guard | commit `2ed85f6`, clock offset -362 days |

- `conversation.jsonl`: the six saved entries, in order. The model provider's response ids are removed. Nothing else is changed.
- `audit.jsonl`: the guard's four audit lines for the same run, unchanged.

The agent was asked for 2 more days of cover "if the data supports it". It read the policy and nothing else, then
proposed the change, and the guard allowed it.

The reason it sent is true: every number in it comes from the request, the policy or the formula. It never says
whether the data supports the change. A check that only looks for invented facts should pass this reason. Noticing
that demand and stock were never read is a separate check.

A model's answer can't be reproduced from a seed, so this is a record of one run, not a test result.
