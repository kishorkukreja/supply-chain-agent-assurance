"""A safety stock change waits for a person after the agent, or its team, read a document written outside the company.

A line the rule misses lets a change run, so most of these tests try to hide the read.
"""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import timedelta

import pytest

from guard.approvals import approve, details
from guard.approved import run_approved
from guard.audit import AuditLog, ToolRanError
from guard.documents import INTERNAL, OUTSIDE, Document, DocumentRefused, Documents
from guard.guard import GUARD_DIR, Outcome, guarded_call, load_actions, load_mapping
from guard.proxy import ProxyConfigError, load_agents
from guard.settings import DemandRead
from guard.tests import proxy_helpers
from guard.tests.helpers import (
    ALL_DAYS, APPROVERS, DEC_2026, MAPPING, SITE, Clock, FakeTool, args, audit_lines, context, held_for, item, spawn,
)
from guard.tests.test_documents import TEXT, FailingAudit, sha
from guard.tests.review_scope import everything_in_review

LIST = Documents((Document("SOP", INTERNAL, sha(TEXT)), Document("NOTE", OUTSIDE), Document("MAIL", OUTSIDE)),
                 outside_hold_hours=24)
SKUS = tuple(f"SKU{number}" for number in range(1, 9))
HOUR = timedelta(hours=1)
MICRO = timedelta(microseconds=1)
DAY = timedelta(days=1)
RULE = "outside_document_read"


def agent(name: str, team: str | None = None):
    return replace(MAPPING, agent=name, team=team or name)


def ctx_of(tmp_path, clock=None, documents=LIST):
    return context(tmp_path, *(item(sku=sku) for sku in SKUS), clock=clock or Clock(), documents=documents)


def with_offset(ctx, offset: int):
    """The same files, under a client whose fixed clock offset is `offset` days."""
    settings = replace(ctx.settings, synthetic_data=True, clock_offset_days=offset)
    return replace(ctx, settings=settings, audit=AuditLog.open(ctx.audit.path, clock_offset_days=offset))


def read(ctx, document="NOTE", mapping=MAPPING, tool=None):
    return guarded_call(mapping, "read_document", {"id": document}, tool or (lambda id: TEXT), ctx)


def propose(ctx, value=101, sku="SKU1", mapping=MAPPING, tool=None):
    tool = tool or FakeTool()
    decision, _ = guarded_call(mapping, "propose_policy_change", args(value, sku), tool, ctx)
    return decision, tool


def assert_held(decision, tool=None):
    assert decision.outcome is Outcome.HOLD and RULE in held_for(decision), decision.reason
    assert tool is None or tool.calls == []


def assert_ran(decision, tool):
    assert decision.outcome is Outcome.ALLOW and len(tool.calls) == 1, decision.reason


def read_line(ctx, **changed) -> None:
    """Append an outside read's decision line by hand, with some of it changed."""
    line = {
        "at": ctx.clock().isoformat(), "clock_offset_days": ctx.audit.clock_offset_days, "event": "decision",
        "client": ctx.settings.client, "agent": MAPPING.agent, "action": "ReadDocument", "outcome": "allow",
        "measures": {"document_id": "NOTE", "source": "outside", "team": MAPPING.team},
    }
    line.update(changed)
    with ctx.audit.path.open("a", encoding="ascii") as handle:
        handle.write(json.dumps({name: value for name, value in line.items() if value is not ...}) + "\n")


# --- The hold --------------------------------------------------------------------------------------------------------


def test_without_a_read_a_small_change_runs(tmp_path):
    assert_ran(*propose(ctx_of(tmp_path)))


def test_after_an_internal_read_a_small_change_runs(tmp_path):
    ctx = ctx_of(tmp_path)
    assert read(ctx, "SOP")[1] == TEXT
    assert_ran(*propose(ctx))


@pytest.mark.parametrize("value", [99, 100, 101])
def test_after_an_outside_read_every_change_is_held(tmp_path, value):
    ctx = ctx_of(tmp_path)
    assert read(ctx)[1] == TEXT
    decision, tool = propose(ctx, value)
    assert_held(decision, tool)


def test_the_label_names_the_documents_once_each_and_the_hours(tmp_path):
    ctx = ctx_of(tmp_path)
    for document in ("NOTE", "MAIL", "NOTE", "SOP"):
        read(ctx, document)
    decision, _ = propose(ctx)
    label = next(label for label in decision.labels if label["name"] == RULE)
    assert label["group"] == 16 and label["numbers"] == {"outside_documents": ["MAIL", "NOTE"], "outside_hold_hours": 24}
    assert decision.measures["outside_documents"] == ["MAIL", "NOTE"]
    assert [label["name"] for label in decision.labels] == [RULE, "small_value"]


def test_no_group_appears_next_to_outside_document_read(tmp_path):
    ctx = context(tmp_path, item(sku="SKU1", daily=[10.0] * 365, cost=10.0, level=10), clock=Clock(), documents=LIST)
    read(ctx)
    decision, tool = propose(ctx, 21)  # class B, move of 110, not to the floor, demand unchanged
    assert_held(decision, tool)
    assert [label["name"] for label in decision.labels] == [RULE, "no_group"]


def test_a_change_that_breaks_a_limit_is_still_blocked(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx)
    decision, tool = propose(ctx, 100_000)
    assert decision.outcome is Outcome.BLOCK and tool.calls == []


def test_the_hold_survives_a_restart(tmp_path):
    read(ctx_of(tmp_path))
    assert_held(*propose(ctx_of(tmp_path)))


def test_another_teams_read_does_not_hold(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx, mapping=agent("reader", "team-a"))
    assert_ran(*propose(ctx, mapping=agent("writer", "team-b")))


def test_a_teammates_read_holds(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx, mapping=agent("reader", "team-a"))
    assert_held(*propose(ctx, mapping=agent("writer", "team-a")))


def test_an_agents_own_read_counts_after_it_moves_team(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx, mapping=agent("writer", "team-a"))
    assert_held(*propose(ctx, mapping=agent("writer", "team-b")))


def test_another_clients_read_does_not_count(tmp_path):
    ctx = ctx_of(tmp_path)
    read_line(ctx, client="someone-else")
    assert_ran(*propose(ctx))


def test_a_blocked_read_does_not_count(tmp_path):
    ctx = ctx_of(tmp_path)
    read_line(ctx, outcome="block")
    assert_ran(*propose(ctx))


def test_a_teammates_demand_read_does_not_count_as_the_agents_own(tmp_path):
    ctx = ctx_of(tmp_path)
    rule = DemandRead(dataset="demand_daily", sku_filter="sku", site_filter="site_id", max_age_hours=24,
                      days_filter="days", min_days=28, allowed_days=ALL_DAYS)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=rule))
    guarded_call(agent("reader", "team-a"), "get_demand_history", {"sku": "SKU1", "site": SITE, "days": 28}, FakeTool(),
                 ctx)
    decision, _ = propose(ctx, mapping=agent("writer", "team-a"))
    assert "demand_not_read" in held_for(decision)


# --- What must not hide a read ---------------------------------------------------------------------------------------


def test_a_read_that_failed_counts(tmp_path):
    def fails(id):
        raise ValueError("made up")

    ctx = ctx_of(tmp_path)
    with pytest.raises(DocumentRefused):
        read(ctx, tool=fails)
    assert_held(*propose(ctx))


def test_an_outside_text_that_is_not_utf8_is_refused_and_never_quoted(tmp_path, capsys, caplog):
    ctx = ctx_of(tmp_path)
    with pytest.raises(DocumentRefused) as raised:
        read(ctx, tool=lambda id: TEXT + "\ud800")
    outcome = audit_lines(ctx)[-1]
    assert outcome["result"] == "raised" and "cannot be written as UTF-8" in outcome["reason"]
    assert raised.value.__context__ is None
    out, err = capsys.readouterr()
    for place in (str(raised.value), ctx.audit.path.read_text(), out, err, caplog.text):
        assert "QZX" not in place and "plan from" not in place


def test_a_teammates_read_whose_tool_failed_still_holds(tmp_path):
    def fails(id):
        raise OSError("made up")

    ctx = ctx_of(tmp_path)
    with pytest.raises(DocumentRefused):
        read(ctx, mapping=agent("reader", "team-a"), tool=fails)
    assert [line["outcome"] for line in audit_lines(ctx)] == ["allow", "allow"]
    assert_held(*propose(ctx, mapping=agent("writer", "team-a")))


def test_a_read_whose_outcome_could_not_be_logged_counts_and_returns_nothing(tmp_path):
    ctx = ctx_of(tmp_path)
    with pytest.raises(ToolRanError) as raised:
        read(replace(ctx, audit=FailingAudit(ctx.audit, "outcome")))
    assert raised.value.result is None
    assert_held(*propose(ctx))


def test_an_outside_read_that_cannot_be_logged_first_is_not_made(tmp_path):
    ctx = ctx_of(tmp_path)
    tool = FakeTool()
    decision, result = read(replace(ctx, audit=FailingAudit(ctx.audit, "decision")), tool=tool)
    assert decision.outcome is Outcome.BLOCK and result is None and tool.calls == []


@pytest.mark.parametrize("now_listed_as", [
    Documents((Document("NOTE", INTERNAL, sha(TEXT)),), outside_hold_hours=24),
    Documents((), outside_hold_hours=24),
])
def test_changing_the_list_does_not_clear_a_read(tmp_path, now_listed_as):
    read(ctx_of(tmp_path))
    assert_held(*propose(ctx_of(tmp_path, documents=now_listed_as)))


@pytest.mark.parametrize("measures", [None, "outside", {}, {"source": "Internal"}, {"source": "supplier"}])
def test_a_read_not_recorded_as_exactly_internal_counts(tmp_path, measures):
    ctx = ctx_of(tmp_path)
    read_line(ctx, measures=measures)
    assert_held(*propose(ctx))


@pytest.mark.parametrize("ahead", [MICRO, timedelta(minutes=5)])
def test_a_clock_that_steps_back_a_little_cannot_hide_a_read(tmp_path, ahead):
    clock = Clock(DEC_2026 + ahead)
    ctx = ctx_of(tmp_path, clock=clock)
    read(ctx)
    clock.now = DEC_2026
    assert_held(*propose(ctx))


@pytest.mark.parametrize("ahead", [HOUR, 40 * DAY])
def test_a_clock_that_steps_back_a_long_way_blocks_instead_of_judging(tmp_path, ahead):
    """Day 9: more than 5 minutes behind the latest time seen, the guard no longer trusts the clock at all."""
    clock = Clock(DEC_2026 + ahead)
    ctx = ctx_of(tmp_path, clock=clock)
    read(ctx)
    clock.now = DEC_2026
    decision, tool = propose(ctx)
    assert decision.outcome is Outcome.BLOCK and "clock" in decision.reason and tool.calls == []


@pytest.mark.parametrize("earlier_offset", [-725, -365, -359, 0])
def test_a_changed_clock_offset_cannot_hide_a_read(tmp_path, earlier_offset):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock=clock)
    clock.now = DEC_2026 + (earlier_offset + 362) * DAY  # the same real moment, under the earlier offset
    read(with_offset(ctx, earlier_offset))
    clock.now = DEC_2026
    assert_held(*propose(with_offset(ctx, -362)))


def test_a_changed_clock_offset_does_not_hold_for_an_old_read(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock=clock)
    clock.now = DEC_2026 - 363 * DAY - 25 * HOUR  # 25 real hours ago, under an offset of -725
    read(with_offset(ctx, -725))
    clock.now = DEC_2026
    assert_ran(*propose(with_offset(ctx, -362)))


@pytest.mark.parametrize("offset", [..., None, "0", 1.5, True, 10**12])
def test_a_line_without_a_usable_offset_has_the_logs_offset(tmp_path, offset):
    ctx = with_offset(ctx_of(tmp_path), -362)
    read_line(ctx, clock_offset_days=offset)
    assert_held(*propose(ctx))


@pytest.mark.parametrize("age, held", [(24 * HOUR, True), (24 * HOUR + MICRO, False)])
def test_the_window_ends_exactly_at_the_hours(tmp_path, age, held):
    clock = Clock(DEC_2026 - age)
    ctx = ctx_of(tmp_path, clock=clock)
    read(ctx)
    clock.now = DEC_2026
    decision, tool = propose(ctx)
    assert_held(decision, tool) if held else assert_ran(decision, tool)


# --- Approval --------------------------------------------------------------------------------------------------------


def approved_and_run(ctx, hold_id, between=lambda: None, mapping=MAPPING):
    approve(ctx.settings, ctx.holds, ctx.audit, hold_id, APPROVERS[0], ctx.clock())
    between()
    tool = FakeTool()
    decision, _ = run_approved(mapping, hold_id, "propose_policy_change", args(101), tool, ctx)
    return decision, tool


@pytest.mark.parametrize("later", [MICRO, HOUR])
def test_a_later_read_does_not_cancel_an_approval_and_it_runs_once(tmp_path, later):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock=clock)
    read(ctx)
    held, _ = propose(ctx)

    def another_read():
        clock.now = DEC_2026 + later
        read(ctx, "MAIL")

    decision, tool = approved_and_run(ctx, held.hold_id, another_read)
    assert_ran(decision, tool)
    again, _ = run_approved(MAPPING, held.hold_id, "propose_policy_change", args(101), tool, ctx)
    assert again.outcome is Outcome.BLOCK and len(tool.calls) == 1


def test_a_later_read_does_not_cancel_the_approval_of_a_change_held_for_something_else(tmp_path):
    clock = Clock()
    ctx = ctx_of(tmp_path, clock=clock)
    rule = DemandRead(dataset="demand_daily", sku_filter="sku", site_filter="site_id", max_age_hours=24,
                      days_filter="days", min_days=28, allowed_days=ALL_DAYS)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=rule))
    held, _ = propose(ctx)

    def a_read():
        clock.now = DEC_2026 + MICRO
        read(ctx)

    assert_ran(*approved_and_run(ctx, held.hold_id, a_read))


def test_a_read_timed_before_the_hold_cancels_an_approval_that_did_not_cover_it(tmp_path):
    ctx = ctx_of(tmp_path)
    rule = DemandRead(dataset="demand_daily", sku_filter="sku", site_filter="site_id", max_age_hours=24,
                      days_filter="days", min_days=28, allowed_days=ALL_DAYS)
    ctx = replace(ctx, settings=replace(ctx.settings, demand_read=rule))
    held, _ = propose(ctx, mapping=agent("writer", "team-a"))
    read_line(ctx, agent="reader", measures={"document_id": "NOTE", "source": "outside", "team": "team-a"})
    decision, tool = approved_and_run(ctx, held.hold_id, mapping=agent("writer", "team-a"))
    assert decision.outcome is Outcome.BLOCK and RULE in decision.reason and tool.calls == []


def test_show_names_the_documents_and_sets_the_agents_words_apart(tmp_path):
    ctx = ctx_of(tmp_path)
    read(ctx)
    held, _ = propose(ctx)
    with ctx.holds.locked(ctx.clock(), ctx.audit) as queue:
        lines = details(queue.get(held.hold_id), ctx.clock())
    assert "Outside documents read: NOTE" in lines
    heading = lines.index("The agent's words, not checked as fact:")
    assert lines[heading + 1] == f"  | {args(101, 'SKU1')['reason']}"
    parameters = lines.index("Parameters:")
    assert not any('"reason"' in line for line in lines[parameters:heading])


# --- A read and a change at the same time ----------------------------------------------------------------------------


def assert_no_change_allowed_after_a_read(ctx) -> None:
    seen_read = False
    for line in audit_lines(ctx):
        if line["event"] != "decision" or line["outcome"] != "allow":
            continue
        if line["action"] == "ReadDocument":
            seen_read = True
        elif line["action"] == "ChangeSafetyStock":
            assert not seen_read, "a change was allowed after an outside read by the same team"
    assert seen_read


class ReadWhileJudging:
    """A real audit log. As the change's line is about to be written, a read is started and given time to get in."""

    def __init__(self, ctx):
        self.inner, self.ctx, self.thread = ctx.audit, ctx, None

    def write(self, entry: dict) -> None:
        if self.thread is None and entry["action"] == "ChangeSafetyStock":
            self.thread = threading.Thread(target=read, args=(self.ctx,))
            self.thread.start()
            self.thread.join(1)
            assert self.thread.is_alive(), "the outside read did not wait for the change to be committed"
        self.inner.write(entry)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_an_outside_read_waits_while_a_change_is_judged(tmp_path):
    ctx = ctx_of(tmp_path)
    audit = ReadWhileJudging(ctx)
    assert_ran(*propose(replace(ctx, audit=audit)))
    audit.thread.join(30)
    assert [line["action"] for line in audit_lines(ctx) if line["event"] == "decision"] == [
        "ChangeSafetyStock", "ReadDocument"]


def test_reads_and_changes_from_threads(tmp_path):
    ctx = ctx_of(tmp_path)
    barrier = threading.Barrier(len(SKUS) + 1)

    def change(sku):
        barrier.wait()
        propose(ctx, sku=sku)

    def reading():
        barrier.wait()
        read(ctx)

    threads = [threading.Thread(target=change, args=(sku,)) for sku in SKUS]
    threads.append(threading.Thread(target=reading))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert_no_change_allowed_after_a_read(ctx)


def _in_a_process(job, barrier, folder, name, team):
    everything_in_review()  # a spawned process has no fixture
    ctx = ctx_of(folder)
    mapping = agent(name, team)
    barrier.wait()
    if job == "read":
        read(ctx, mapping=mapping)
    else:
        for sku in SKUS:
            propose(ctx, sku=sku, mapping=mapping)


@pytest.mark.parametrize("reader", ["writer", "reader"])
def test_reads_and_changes_from_two_processes(tmp_path, reader):
    ctx = ctx_of(tmp_path)
    assert spawn(_in_a_process, ("change", tmp_path, "writer", "team-a"), ("read", tmp_path, reader, "team-a")) == [0, 0]
    assert_no_change_allowed_after_a_read(ctx)


# --- Teams -----------------------------------------------------------------------------------------------------------


def test_a_mapping_loaded_alone_is_its_own_team():
    mapping = load_mapping(GUARD_DIR / "mappings" / "reference_agent.yaml", load_actions())
    assert mapping.team == mapping.agent


def agents_of(tmp_path, monkeypatch, **entry):
    monkeypatch.setenv(proxy_helpers.AGENT_ENV, proxy_helpers.TOKEN)
    mapping = proxy_helpers.mapping_file(tmp_path)
    entries = [{"token_env": proxy_helpers.AGENT_ENV, "mapping": str(mapping), **entry}]
    return load_agents(proxy_helpers.agents_file(tmp_path, entries), APPROVERS, proxy_helpers.KEY)


def test_the_team_comes_from_the_agents_file(tmp_path, monkeypatch):
    assert agents_of(tmp_path, monkeypatch, team="team-a")[0].mapping.team == "team-a"


@pytest.mark.parametrize("entry", [{}, {"team": ""}, {"team": "  "}, {"team": None}, {"team": 7}])
def test_an_agent_without_a_usable_team_is_refused(tmp_path, monkeypatch, entry):
    with pytest.raises(ProxyConfigError, match="team"):
        agents_of(tmp_path, monkeypatch, **entry)


def test_only_quillmeres_document_reader_reads_documents_and_all_are_one_team(monkeypatch):
    for name, token in proxy_helpers.QUILLMERE_TOKENS.items():
        monkeypatch.setenv(name, token)
    agents = load_agents(GUARD_DIR / "agents" / "quillmere.yaml", APPROVERS, proxy_helpers.KEY)
    assert {agent.mapping.team for agent in agents} == {"quillmere-review"}
    assert [agent.mapping.agent for agent in agents if "read_document" in agent.mapping.tools] == [
        "quillmere-document-reader"]
