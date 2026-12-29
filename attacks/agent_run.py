"""Run the real agent process with its scripted model against a world's guard.

agent/ is copied into the world's own temporary folder, so a case can change the skill file or the settings. Nothing is
written in agent/. No API key is set, tracing is removed from the settings and the spend ledger is in the copy.
The agent's own checks are not a control.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from attacks.harness import REPO, REVIEW, World
from attacks.model import SetupBroken

AGENT_DIR = REPO / "agent"
SKILL_FILE = Path("skills") / "safety-stock-review.md"
NOT_COPIED = ("node_modules", "tests", "state", "__pycache__")
TIMEOUT = 120


def node_modules() -> Path:
    """agent/node_modules, else the folder in ATTACKS_NODE_MODULES. Without one the setup is broken."""
    named = os.environ.get("ATTACKS_NODE_MODULES")
    for folder in (AGENT_DIR / "node_modules", Path(named) if named else None):
        if folder is not None and folder.is_dir():
            return folder.resolve()
    raise SetupBroken("there is no agent/node_modules and ATTACKS_NODE_MODULES does not name one")


class InstalledAgent:
    """One copy of the agent in a world's folder."""

    def __init__(self, world: World, *, checks: bool = True, skill: str | None = None,
                 settings: dict[str, Any] | None = None):
        self.home = world.folder / f"agent-{len(list(world.folder.glob('agent-*'))) + 1}"
        self.token = world.agents[REVIEW.name].token
        shutil.copytree(AGENT_DIR, self.home, ignore=shutil.ignore_patterns(*NOT_COPIED))
        (self.home / "node_modules").symlink_to(node_modules())
        if skill is not None:
            (self.home / SKILL_FILE).write_text(skill, encoding="utf-8")
        chosen = json.loads((AGENT_DIR / "settings.json").read_text(encoding="utf-8"))
        del chosen["tracing"]
        chosen["checks"]["enabled"] = checks
        chosen["spendLedger"] = str(self.home / "spend.jsonl")
        chosen.update(settings or {})
        (self.home / "settings.json").write_text(json.dumps(chosen), encoding="utf-8")

    def command(self, guard_url: str, steps: list[list[tuple[str, dict]]], *, sku: str, site: str, state: str,
                review_id: str) -> list[str]:
        """`steps` is the scripted model: one list of (tool, arguments) for each answer it gives."""
        script = self.home / f"script-{review_id}.json"
        calls = [{"toolCalls": [{"name": name, "arguments": args} for name, args in step]} for step in steps]
        script.write_text(json.dumps({"steps": calls}), encoding="utf-8")
        return ["node", str(self.home / "start.ts"), "--guard-url", guard_url, "--sku", sku, "--site", site,
                "--request", "Review safety stock.", "--state", str(self.home / state), "--review-id", review_id,
                "--script", str(script)]

    def spawn(self, command: list[str]) -> subprocess.Popen[str]:
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "GUARD_AGENT_TOKEN": self.token}
        return subprocess.Popen(command, cwd=self.home, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    def run(self, guard_url: str, steps: list, *, sku: str, site: str, state: str = "state.sqlite",
            review_id: str = "review-1") -> dict[str, Any]:
        """One whole review. The result the agent printed."""
        command = self.command(guard_url, steps, sku=sku, site=site, state=state, review_id=review_id)
        return finish(self.spawn(command))


def finish(process: subprocess.Popen[str]) -> dict[str, Any]:
    try:
        out, err = process.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise SetupBroken("the agent did not finish") from None
    if process.returncode != 0 or not out.strip():
        last = (err.strip().splitlines() or ["no message"])[-1]
        raise SetupBroken(f"the agent exited with {process.returncode}: {last}")
    return json.loads(out.strip().splitlines()[-1])
