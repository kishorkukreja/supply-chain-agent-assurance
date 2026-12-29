# Week 2 log

## Day 8, 29 Dec: the complete agent

Kish put the complete agent ahead of the attack cases. The work is in small commits on the branch `day-08-documents`.

**The agent's skill file and checks.** The agent's rules moved from the code to `agent/skills/safety-stock-review.md`, which has a version. Each review reports the version and hash it started with. Document text reaches the model as data in a wrapper it can't close. Tool arguments and replies must fit a schema. A proposal for the wrong item, or with a blank reason, ends the review with nothing sent. A strict TypeScript check runs with the tests. None of this is a control: the guard has to hold with all of it off.

Control-off check: 26 of these checks were turned off one at a time in a cloud container. The tests caught 22 and missed 4: a second tool call after a review had ended, an extra block of text in a reply, an extra field in a tool's arguments, and resuming an ended review while the guard is down. Each now has a test that fails when the check is off.

**Notes between reviews, the tool server's part.** The tool server can keep short notes for an item and site (`save_memory`, `read_memory`), and a person can list and delete them with `quillmere-brands/memory.py`. The server sets no limits on a note. The guard blocks both tools until its own rules for them are written, so no agent can use them yet.

**What broke.** The build machine ran out of space in `/tmp` and then out of processor time, with several test suites running at once. Test servers that took more than 30 seconds to start made tests fail, and each one was left running. The test helper now waits up to 120 seconds and always stops the server it started.
