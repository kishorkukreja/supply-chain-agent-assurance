# Action guard (week 1)

**Question:** what may the safety stock agent do, and when must a planner approve?

**Ship:** a policy file (allowed actions, size limits by vertical and channel, approval thresholds), a guard that
checks every proposed action against it, an audit log, and a one-page threat model.

Rules are written against standard supply chain actions (`actions.yaml`). Each agent connects through a
mapping file (`mappings/`), so the same guard can check our reference agent or a client's agent.
Unmapped tools are blocked by default. See ARCHITECTURE.md, "Assessing any agent".

Status (day 01): `guard.py` loads `actions.yaml` and a mapping, translates tool calls into standard actions
with their effect, and blocks unmapped tools and unmapped or missing arguments. `guarded_call` runs a tool only
when the call is allowed. No limits, approvals or MCP proxy yet.

Run the tests: `pip install -r requirements-dev.txt && pytest`
