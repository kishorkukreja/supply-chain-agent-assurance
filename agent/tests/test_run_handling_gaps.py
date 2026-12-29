"""Three rules for how a review ends that no other test covered.

None of this is a control: the guard has to hold with all of it off.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable

import httpx2
import pytest

from guard.settings import REPO_DIR
from test_agent import TIMEOUT, _LocalModelServer, _parse_output
from test_checks import review  # noqa: F401  (fixture)
from test_run_handling import PROPOSE, READ, FlakyModel, set_to


# A read that the guard answered with a protocol error is not asked again

@pytest.mark.parametrize("http_status, rpc_error", [
    (200, {"code": -32603, "message": "made-up error"}),
    (400, None),
    (500, None),
], ids=["json-rpc-error", "http-4xx", "http-5xx"])
def test_a_read_answered_with_a_protocol_error_is_not_asked_again(review, http_status: int,
                                                                  rpc_error: dict | None) -> None:
    one = review([READ, "Done."])
    guard_url = one.guard.url
    reads: list[bytes] = []

    class FailReads(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.loads(body)
            if request.get("method") == "tools/call":
                reads.append(body)
                status, content_type = http_status, "application/json"
                payload = {"error": "made up"} if rpc_error is None else {
                    "jsonrpc": "2.0", "id": request["id"], "error": rpc_error}
                content = json.dumps(payload).encode()
            else:
                keep = {k: v for k, v in self.headers.items()
                        if k.lower() not in ("host", "content-length", "connection")}
                reply = httpx2.post(guard_url, content=body, headers=keep, timeout=TIMEOUT)
                status, content = reply.status_code, reply.content
                content_type = reply.headers.get("content-type", "application/json")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    relay = _LocalModelServer(FailReads)
    try:
        command = one.command()
        command[command.index("--guard-url") + 1] = relay.base_url
        proc = subprocess.run(command, cwd=REPO_DIR, capture_output=True, text=True, timeout=3 * TIMEOUT)
        out = _parse_output(proc)
        assert len(reads) == 1
        assert "Read failed" in one.model.texts("tool")[0]
        assert out["status"] == "no_change_proposed"
    finally:
        relay.stop()


# A Retry-After over 30 seconds ends the review

@pytest.mark.parametrize("retry_after", [
    lambda: "45",
    lambda: format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True),
], ids=["seconds", "http-date"])
def test_a_retry_after_over_30_seconds_ends_the_review_at_once(review, retry_after: Callable[[], str]) -> None:
    flaky = FlakyModel([429], retry_after=retry_after())
    try:
        one = review([], change=lambda s: s["roles"]["orchestrator"]["model"].update(baseUrl=flaky.server.base_url))
        out = one.run()
        assert time.monotonic() - flaky.times[0] < 20
        assert out["status"] == "provider_error"
        assert len(flaky.times) == 1
    finally:
        flaky.server.stop()


# With a daily cap, a cost that cannot be written ends the review

# Linux's own numbers, for a Python built without these names.
F_ADD_SEALS = getattr(fcntl, "F_ADD_SEALS", 1033)
F_SEAL_GROW = getattr(fcntl, "F_SEAL_GROW", 4)

@pytest.fixture
def full_ledger(tmp_path):
    """The ledger's path leads to an empty file that can be read and never grows, also for root."""
    if not hasattr(os, "memfd_create"):
        pytest.skip("needs a Linux sealed memory file")
    fd = os.memfd_create("spend", os.MFD_ALLOW_SEALING)
    try:
        fcntl.fcntl(fd, F_ADD_SEALS, F_SEAL_GROW)
        path = tmp_path / "spend.jsonl"
        path.symlink_to(f"/proc/{os.getpid()}/fd/{fd}")
        yield path
    finally:
        os.close(fd)


def test_with_a_daily_cap_a_cost_that_cannot_be_written_ends_the_review(review, full_ledger) -> None:
    one = review([READ, PROPOSE], change=set_to(dailyCostInr=100))
    out = one.run()
    assert out["status"] == out["limit_hit"] == "daily_cost_limit"
    assert "could not be written to the ledger" in out["message"]
    assert len(one.model.requests) == 1
    assert out["proposal_sent"] is False
    assert one.guard.calls == []


def test_with_no_daily_cap_a_cost_that_cannot_be_written_does_not_end_the_review(review, full_ledger) -> None:
    one = review([READ, PROPOSE])
    proc = one.process()
    out = _parse_output(proc)
    assert out["status"] == "allowed"
    assert one.guard.names() == ["get_policy", "propose_policy_change"]
    assert "spend ledger not written" in proc.stderr
    assert full_ledger.read_text() == ""
