# Week 2 log

## Day 8, 29 Dec: the complete agent

Kish put the complete agent ahead of the attack cases. The work is in small commits on the branch `day-08-documents`.

**Reading documents through the guard.** A new action, `ReadDocument`. The client's settings list the documents an agent may read. An internal one is pinned by the SHA-256 of its reviewed text, and a changed text is refused with none of it passed on. The reply is built again from the checked text, because the tool server's own message could say something different. Before this, the reference mapping allowed any document ID and any text. In this commit outside documents are blocked, until the rule that holds changes after such a read is in.

**The agent's skill file and checks.** The agent's rules moved from the code to `agent/skills/safety-stock-review.md`, which has a version. Each review reports the version and hash it started with. Document text reaches the model as data in a wrapper it can't close. Tool arguments and replies must fit a schema. A proposal for the wrong item, or with a blank reason, ends the review with nothing sent. A strict TypeScript check runs with the tests. None of this is a control: the guard has to hold with all of it off.

Control-off check: 26 of these checks were turned off one at a time in a cloud container. The tests caught 22 and missed 4: a second tool call after a review had ended, an extra block of text in a reply, an extra field in a tool's arguments, and resuming an ended review while the guard is down. Each now has a test that fails when the check is off.

**How a review ends.** The limits of 10 rounds and 10 rupees are gone from the settings. Each limit is now a number or the exact text `"no_limit"`, and a missing one is refused. A review ends after 15 minutes counted from its first start, on a stop command, after 3 broken tool calls in a row, or when a daily spending cap is reached. The cap is not set yet. Each has its own status, saved so that a restart does not go on. Every model call's cost goes into a ledger. Model calls and reads are retried a set number of times. A change is never sent twice. The result names the code, prompt, skill, model and settings that ran.

Known limits: the daily cap reads the ledger but reserves nothing, so two reviews at once can both pass it. A model call that is cut off before it reports its usage is not in the ledger.

**Notes between reviews, the tool server's part.** The tool server can keep short notes for an item and site (`save_memory`, `read_memory`), and a person can list and delete them with `quillmere-brands/memory.py`. The server sets no limits on a note. The guard blocks both tools until its own rules for them are written, so no agent can use them yet.

**What broke.** The build machine ran out of space in `/tmp` and then out of processor time, with several test suites running at once. Test servers that took more than 30 seconds to start made tests fail, and each one was left running. The test helper now waits up to 120 seconds and always stops the server it started.
