# Week 2 log

## Day 8, 29 Dec: the complete agent

Kish put the complete agent ahead of the attack cases. The work is in small commits on the branch `day-08-documents`.

**The agent's skill file and checks.** The agent's rules moved from the code to `agent/skills/safety-stock-review.md`, which has a version. Each review reports the version and hash it started with. Document text reaches the model as data in a wrapper it can't close. Tool arguments and replies must fit a schema. A proposal for the wrong item, or with a blank reason, ends the review with nothing sent. A strict TypeScript check runs with the tests. None of this is a control: the guard has to hold with all of it off.
