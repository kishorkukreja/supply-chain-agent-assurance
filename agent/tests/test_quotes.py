"""The document reader's quotes are checked word for word, but not for where the file breaks its lines.

None of this is a control: the guard has to hold with all of it off.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from guard.settings import REPO_DIR

AGENT_DIR = REPO_DIR / "agent"
DOCUMENT = "NOTE-MADE-UP"
TEXT = "The buffer is reviewed\nevery week.\r\n\r\nLead time is 14   days,\tnot more."

CASES = {
    "across a line break": ("is reviewed every week.", True),
    "across a blank line and a tab": ("every week. Lead time is 14 days, not more.", True),
    "with the file's own breaks": ("reviewed\nevery week.", True),
    "one changed word": ("is reviewed every month.", False),
    "a changed digit": ("Lead time is 15 days", False),
    "a dropped word": ("buffer reviewed every week.", False),
    "joined words": ("reviewedevery week.", False),
    "changed case": ("lead time is 14 days", False),
    "changed punctuation": ("Lead time is 14 days; not more.", False),
    "white space only": (" \n\t ", False),
}

SCRIPT = """
import { checkAgentReply } from "./subagents.ts";
const { document, text, quotes } = JSON.parse(await new Response(process.stdin).text());
const result = JSON.stringify({ document_id: document, text });
console.log(JSON.stringify(quotes.map((quote) => checkAgentReply(
  "document_reader",
  JSON.stringify({ document_id: document, summary: "s", claims: [{ claim: "c", quote }] }),
  document,
  [result],
).ok)));
"""


@pytest.fixture(scope="module")
def taken() -> dict[str, bool]:
    asked = {"document": DOCUMENT, "text": TEXT, "quotes": [quote for quote, _ in CASES.values()]}
    done = subprocess.run(["node", "--input-type=module-typescript", "-e", SCRIPT], cwd=AGENT_DIR,
                          input=json.dumps(asked), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return dict(zip(CASES, json.loads(done.stdout)))


@pytest.mark.parametrize("case", CASES)
def test_a_quote_is_taken_only_if_its_words_are_in_the_document(taken: dict[str, bool], case: str) -> None:
    assert taken[case] is CASES[case][1]
