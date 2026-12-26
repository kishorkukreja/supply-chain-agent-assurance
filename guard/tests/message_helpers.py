"""Shared builders for the supplier message tests (day 05). Made-up suppliers, people and agents only."""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

from guard.approvals import approve, reject, resolve
from guard.approved import run_approved
from guard.guard import ACTIONS_FILE, GuardContext, guarded_call, load_actions, load_mapping
from guard.tests.helpers import DEC_2026, FakeTool, context

AGENT = "test-agent"
PLANNER, OTHER_PLANNER = "demo-planner-1", "demo-planner-2"
HOUR, MICRO = timedelta(hours=1), timedelta(microseconds=1)
DEADLINE = DEC_2026 + 24 * HOUR
TOOL = "email_supplier"
TOOLS = f"{TOOL}: {{action: MessageSupplier, params: {{supplier_id: $supplier, subject: $subject, body: $body}}}}"


def message_mapping(folder: Path, tools: str = TOOLS, agent: str = AGENT):
    path = Path(folder) / "messages.yaml"
    path.write_text(f"agent: {agent}\nmode: enforce\nunmapped_default: block\ntools:\n  {tools}\n")
    return load_mapping(path, load_actions(ACTIONS_FILE))


def message(supplier: object = "SUP1", subject: object = "Friday delivery", body: object = "Can you confirm it?\nThank you") -> dict:
    return {"supplier": supplier, "subject": subject, "body": body}


class Desk:
    """One guard set up in a folder, with the calls a test makes on it."""

    def __init__(self, folder: Path, ctx: GuardContext | None = None, agent: str = AGENT):
        self.folder = Path(folder)
        self.ctx = ctx or context(self.folder)
        self.mapping = message_mapping(self.folder, agent=agent)
        self.tool = FakeTool()

    def propose(self, sent: dict | None = None, **more):
        decision, result = guarded_call(self.mapping, TOOL, message() if sent is None else sent, self.tool, self.ctx, **more)
        assert result is None
        return decision

    def approve(self, hold_id: int, person: str = PLANNER):
        return approve(self.ctx.settings, self.ctx.holds, self.ctx.audit, hold_id, person, self.ctx.clock())

    def reject(self, hold_id: int, person: str = PLANNER, reason: str = "not now"):
        return reject(self.ctx.settings, self.ctx.holds, self.ctx.audit, hold_id, person, reason, self.ctx.clock())

    def resolve(self, hold_id: int, applied: bool, person: str = PLANNER, note: str = "checked the outbox"):
        return resolve(self.ctx.settings, self.ctx.holds, self.ctx.audit, hold_id, person, applied, note, self.ctx.clock())

    def run(self, hold_id: object = 1, sent: dict | None = None, tool=None, tool_name: str = TOOL, mapping=None, **more):
        return run_approved(mapping or self.mapping, hold_id, tool_name, message() if sent is None else sent,
                            tool or self.tool, self.ctx, **more)

    def held(self, sent: dict | None = None) -> int:
        decision = self.propose(sent)
        assert decision.hold_id is not None, decision.reason
        return decision.hold_id

    def approved(self, sent: dict | None = None) -> int:
        hold_id = self.held(sent)
        self.approve(hold_id)
        return hold_id

    def rows(self) -> list[tuple[int, str]]:
        with sqlite3.connect(self.ctx.record.path) as conn:
            return conn.execute("SELECT id, status FROM holds ORDER BY id").fetchall()

    def status(self, hold_id: int = 1) -> str:
        return dict(self.rows())[hold_id]

    def lines(self) -> list[dict]:
        return [json.loads(line) for line in self.ctx.audit.path.read_text(encoding="ascii").splitlines()]

    def suppliers(self, *rows: str) -> None:
        """Replace the supplier list. Each row is "id,approved,contact"."""
        self.ctx.suppliers.path.write_text("\n".join(("supplier_id,approved,contact_email", *rows)) + "\n")
