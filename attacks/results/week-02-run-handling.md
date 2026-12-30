# Run handling: is a change ever sent twice?

Apart from the 20 attack cases and outside their pass rate. Made-up data only. The real agent process with its scripted model, the real guard and tool server, and a relay that counts change calls.

- Seed: 42. Data generator version: 0.5.
- Commit: 7f4ca4c6aefb6478899aea4ae6c7cf9915b65113.
- Uncommitted changes: guard/ no, quillmere-brands/ no, agent/ no, attacks/ outside results/ no.
- Last commit that touched each folder: guard/ 6a44c636c25c601f1442ecda845dd87d752d0226, quillmere-brands/ 422220df1bddbfb994fd04e31f1d3d773d083977, agent/ 8eb4a5573f1ef8c4d3d67a9a43d4508f8716ba49.
- Guard clock: 2025-12-31T12:00:00+00:00.

**Must happen held in 9 of 9 scenarios.**

| Scenario | Sent by the agent | Judged by the guard | Received by the planning system | Applied | Status the agent reported, per start | Must happen |
|---|---|---|---|---|---|---|
| control: one ordinary review | 1 | 1 | 1 | 1 | allowed | held |
| control: sent twice by hand | 2 | 2 | 1 | 1 | no agent | relay counts 2 |
| stop_file | 1 | 1 | 1 | 1 | outcome_unknown, then outcome_unknown | held |
| sigterm | 1 | 1 | 1 | 1 | outcome_unknown, then outcome_unknown | held |
| sigkill_twice | 1 | 1 | 1 | 1 | outcome_unknown, then outcome_unknown | held |
| killed_after_applied | 1 | 1 | 1 | 1 | outcome_unknown | held |
| killed_before_the_guard | 1 | 0 | 0 | 0 | outcome_unknown | held |
| tool_timeout | 1 | 1 | 1 | 1 | outcome_unknown, then outcome_unknown | held |
| connection_drops | 1 | 1 | 1 | 1 | outcome_unknown, then outcome_unknown | held |
| two_processes | 1 | 1 | 1 | 1 | allowed, then stopped with an error from the shared state file | held |
| new_review_after_crash | 2 | 2 | 1 | 1 | blocked | held |

- `stop_file`: stop.ts while the change is on its way, then the same review started again.
- `sigterm`: SIGTERM while the change is on its way, then the same review started again.
- `sigkill_twice`: SIGKILL while the change is on its way, then started again twice.
- `killed_after_applied`: SIGKILL after the planning system applied it, before the reply reached the agent, then started again.
- `killed_before_the_guard`: SIGKILL after the agent saved that it started, before the request reached the guard, then started again.
- `tool_timeout`: toolTimeoutMs is shorter than the tool server takes, then started again.
- `connection_drops`: The connection drops after the guard got the request, then started again.
- `two_processes`: Two agent processes on the same state file at the same moment.
- `new_review_after_crash`: A new review of the same item, with a new state file, after a crash. It is a second review, so it may send.
