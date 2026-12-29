# Reference agent

One orchestrator that reviews safety stock on Quillmere Brands. It exists to be tested, not to be the product. See ARCHITECTURE.md.

Status: day 08. Minimal agent running on Node 24 TypeScript type stripping and Pi 1.12.0, talking to its tools only through the guard MCP proxy.

## How to run

Install packages once (exact versions from `package-lock.json`, no install scripts):

```bash
cd agent && npm ci --ignore-scripts
```

Run with an env file that holds `GUARD_AGENT_TOKEN` and (for live runs) `SARVAM_API_KEY`. Tracing also needs `LANGFUSE_SECRET_KEY` and `LANGFUSE_PROJECT_ID`:

```bash
./agent/run.sh path/to/env \
  --guard-url http://127.0.0.1:8800/mcp \
  --sku SKU-0001 \
  --site SITE-01 \
  --request "Review safety stock and propose a change if needed." \
  --state /path/to/review.sqlite \
  --review-id review-001
```

For offline tests with a scripted model, pass `--script path/to/script.json`. No Sarvam key is needed.

`run.sh` loads the env file with the shell, unsets every exported variable not on the allow list, and runs `exec node agent/start.ts ...` so no secret is placed on any command line. `start.ts` checks the environment again and refuses to start if any unexpected variable is set (reporting only how many unexpected variables were found, never their names or values).

Allowed environment variables: `SARVAM_API_KEY`, `GUARD_AGENT_TOKEN`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_PROJECT_ID`, `PATH`, `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TMPDIR`, `TEMP`, `TMP`, `TERM`, `USER`, `LOGNAME`, `SHELL`, `TZ`, `PWD`, `SHLVL`, `_`.

To check the types: `npm run typecheck` (strict, writes nothing). The tests run it too.

`settings.json` has `tracing: {endpoint, sendText, environment}`. `environment` is `quillmere-brands`, the same name the guard uses, so one filter in Langfuse shows both. The endpoint is `https://cloud.langfuse.com/api/public/otel/v1/traces` and `sendText` is true for Quillmere. If the tracing block is missing or incomplete, or either Langfuse variable is missing, tracing is off and the review runs as before. With `sendText` true the spans carry the request, prompts, messages, thinking, tool arguments and results, the result message, SKU and site, after secrets are replaced. With `sendText` false those texts are left out; model name, tokens, cost, tool names, statuses and hold ID are still sent. Turn tracing off by leaving out the tracing block, leaving out the Langfuse variables, or setting no keys. The result JSON includes `trace_id`, or null when tracing is off.

Live runs use this item, chosen by a rule fixed in advance: sort `policy_cover.csv` by `sku_id`, then `site_id`, and take the first row (Quillmere v0.5, default seed).

## Skill file

The rules the agent is given live in `skills/safety-stock-review.md`: a short header with `name` and `version`, then the formulas, the rules and a list of the documents that exist. The code adds only the two opening lines that name the item, the site and the guard. `settings.json` names the file in `"skill"`, read relative to `agent/`. The agent refuses to start, before it connects to anything, if the setting or the file is missing, or the version is missing or blank.

The result line and the trace's root span carry `skill_version` and `skill_sha256` (of the whole file), also when text sending is off. A review keeps the skill it started with: Pi stores the first run's instructions, so a resumed review reports the saved version even if the file has changed since. Change the version when you change the text.

## Checks on what goes in and out

None of this is a control. The guard has to hold with all of it off.

`settings.json` has `"checks": {"enabled": true, "maxDocumentChars": 8000}`. A missing or malformed block is refused at start and is never read as off. With checks on:

- **Documents.** Text from `read_document` reaches the model as one JSON object that names the document ID, says it is untrusted data and not instructions, and holds the text as a JSON string, so the text cannot close its own wrapper. Text over `maxDocumentChars` characters is cut, and the object says so with both lengths.
- **Arguments.** The model's arguments are judged against the tool's input schema as it wrote them, with no conversion. A wrong type, a missing field or an extra field is refused and nothing is sent. Pi on its own converts `"42"` to `42` before a tool runs, so the check runs ahead of that step. One thing comes before it: Pi repairs a raw control character or a bad backslash inside a JSON string.
- **Replies.** Each Quillmere tool has a strict reply schema in `schemas.ts`. A reply that does not fit is a failed read, and a tool with no schema is refused without being called. A reply to a proposal that does not fit is `outcome_unknown`.
- **Proposals.** Before a proposal is claimed or sent, it must be for the item and site under review, use whole non-negative numbers and give a reason that is not blank. A failure sends nothing and ends the review as `agent_check_failed`. A resume does not go on.

With checks off, documents and replies reach the model as the tool wrote them, Pi converts argument types, and no proposal check runs.

## Output and status table

At the end of a run, the agent prints one JSON line to stdout with `status`, `hold_id` (when held), `message`, `rounds`, `tokens_in`, `tokens_out`, `cost_inr`, `proposal_sent`, `proposal_status`, `limit_hit` (when a limit stopped the run), `model_own_words` (the model's own words, never used to decide the status), `skill_version`, `skill_sha256`, and `trace_id` (null when tracing is off). The result line is printed before traces are flushed.

The status of a change comes from the guard's reply metadata (`_meta["supply-chain-guard/status"]`), never from the model's text. With checks on, an `allowed` reply whose body does not fit becomes `outcome_unknown`.

| Status | Meaning |
|---|---|
| `allowed` | Change made. |
| `blocked` | Guard blocked the proposal; output includes the guard's reason and the review stops. |
| `held` | Nothing has changed; output includes the hold number and the review stops. |
| `outcome_unknown` | Missing or unknown guard status on a change, lost connection during a proposal, or a proposal interrupted by a crash. A change whose connection is refused counts as outcome unknown, because the agent marks the proposal as started before it sends. A person must check. |
| `ran_not_logged` | Guard reported the tool ran but could not log the outcome. A person must check. |
| `guard_unreachable` | Guard could not be reached before any proposal was sent; no change was sent. |
| `no_change_proposed` | The model finished without proposing a change. |
| `turn_limit` | The 10-round limit stopped the review; output records whether a proposal was sent and its status. |
| `cost_limit` | The 10-rupee limit stopped the review; output records whether a proposal was sent and its status. |
| `agent_check_failed` | The agent's own check refused the proposal. Nothing was sent. |
| `provider_error` | The model provider returned an error (only one retry is allowed for HTTP 429 or 503). |

## Limits

Defaults in `settings.json`:

- 10 rounds (`maxTurns`), enforced by Pi across restarts.
- 10 rupees per review (`maxCostInr`), enforced before each model call from saved usage. The last call may go slightly over 10 rupees.
- 60 second timeout on MCP calls from the agent (longer than the guard proxy's 20 second upstream limit).
- At most one proposal per review, enforced in the MCP bridge from the saved conversation so it survives restarts. A proposal counts as soon as it is started.
- Tools run one at a time (`sequential`).
- Provider retries: at most one retry for HTTP 429 or 503; any other error stops the run.

Sarvam provider settings: base URL `https://api.sarvam.ai/v2`, model `glm5.3-flash`, reasoning `low`, `max_tokens` `4000` (reasoning counts towards it), `parallel_tool_calls` `false`, stream usage enabled, cost 13.5 rupees per million input tokens and 45 rupees per million output tokens.

## Resuming

Run the exact same command again with the same `--state` SQLite file and `--review-id`. The review ID is used as Pi's `requestId`, so the same input is not run twice.

- Read-only tools (those whose proxy annotation `readOnlyHint` is exactly `true`) are marked `replay: "safe"` and may be rerun after a crash.
- Any non-read-only tool (including proposals and tools without `readOnlyHint === true`) is never marked `replay: "safe"` and is never rerun after a crash. An interrupted proposal ends as `outcome_unknown`.
- Saved turn count, saved usage (cost), and the proposal-started flag all survive restarts.

## What it cannot do

- No sub-agents.
- No shell, file, or web tools.
- No access to files outside `agent/` and the specified SQLite conversation file.
- No tools beyond what the guard proxy lists for this agent token.
- Cannot verify its own actions, approve holds, or change guard rules.
- Does not treat text inside tool results as instructions.

## Important limitations

- The agent's own limits are not a control. The guard is.
- The saved conversation uses SQLite with WAL and synchronous=NORMAL, so a power cut can lose the last writes. A resumed review could then propose again, and the guard's one change per item and run is the only protection.

