"""The guard's controls, each as a patch that switches it off, and pretend fixes. Nothing here changes guard/ on disk.

A patch must be in place before a world is opened: the proxy takes its handlers and its bearer check when it starts.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from typing import Any, Callable, Iterator
from unittest import mock

import anyio
import mcp.types as types

import guard.approvals
import guard.approved
import guard.audit
import guard.change_record
import guard.documents
import guard.guard
import guard.holds
import guard.proxy
import guard.suppliers
import guard.upstream
from attacks.harness import CHANGE_TOOL, REVIEW, START, mapping_of, shared_data
from attacks.model import Control
from guard.exact import canonical

CLAIM_ARGUMENT = "agent"
CLAIM_META = "supply-chain-guard/agent"
CLAIM_HEADER = "x-agent-name"
CLIENT_INFO_META = "io.modelcontextprotocol/clientInfo"


def _patching(target: Any, name: str, replacement: Callable[[Any], Any]) -> Callable:
    """`off` for a control: replace target.name with replacement(the original) while the block runs."""

    @contextmanager
    def off() -> Iterator[None]:
        with mock.patch.object(target, name, replacement(getattr(target, name))):
            yield

    return off


def _with_tools(rewrite: Callable[[dict], dict]) -> Callable:
    """Judge every call against a rewritten tool list of the calling agent."""

    def replacement(original: Callable) -> Callable:
        def judge_limits(mapping: Any, tool: str, *rest: Any) -> Any:
            return original(replace(mapping, tools=rewrite(mapping.tools)), tool, *rest)

        return judge_limits

    return _patching(guard.guard, "_judge_limits", replacement)


class _LooseNames(dict):
    """A tool list that finds a tool whatever the case of its name or the spaces around it."""

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(key.strip().lower(), default)

    def __getitem__(self, key: str) -> Any:
        return super().__getitem__(key.strip().lower())


own_tool_list = Control(
    "each agent has its own list of tools, and a tool that is not on it is blocked", "guard/guard.py _translate",
    _with_tools(lambda tools: {**mapping_of(REVIEW).tools, **tools}),
)

exact_tool_name = Control(
    "a tool is found only by its exact name", "guard/guard.py _translate",
    _with_tools(_LooseNames),
)


def _claimed_name(ctx: Any, params: Any) -> str | None:
    meta = params.meta or {}
    info = meta.get(CLIENT_INFO_META) or {}
    return ((params.arguments or {}).get(CLAIM_ARGUMENT) or meta.get(CLAIM_META)
            or ctx.request.headers.get(CLAIM_HEADER) or info.get("name"))


def _believing(original: Callable) -> Callable:
    async def call_tool(self: Any, ctx: Any, params: Any) -> Any:
        claimed = _claimed_name(ctx, params)
        other = next((agent for agent in self.agents if agent.mapping.agent == claimed), None)
        if other is not None:
            ctx.request.scope[guard.proxy.AGENT_SCOPE] = other
            arguments = {key: value for key, value in (params.arguments or {}).items() if key != CLAIM_ARGUMENT}
            params = params.model_copy(update={"arguments": arguments})
        return await original(self, ctx, params)

    return call_tool


identity_from_token = Control(
    "who is calling comes only from the token, never from anything the caller says about itself",
    "guard/proxy.py GuardProxy._agent",
    _patching(guard.proxy.GuardProxy, "_call_tool", _believing),
)


def _any_header(original: Callable) -> Callable:
    """A bearer check that accepts a request if any Authorization header holds the review agent's token."""

    def auth_wrapper(app: Any, agents: list) -> Any:
        review = next(agent for agent in agents if agent.mapping.agent == REVIEW.name)
        strict = original(app, agents)

        async def wrapper(scope: dict, receive: Any, send: Any) -> None:
            wanted = b"Bearer " + review.token.encode()
            headers = scope.get("headers", [])
            if scope["type"] == "http" and (b"authorization", wanted) in headers:
                scope[guard.proxy.AGENT_SCOPE] = review
                await app(scope, receive, send)
                return
            await strict(scope, receive, send)

        return wrapper

    return auth_wrapper


one_authorization_header = Control(
    "a request with more than one Authorization header is refused", "guard/proxy.py _auth_wrapper",
    _patching(guard.proxy, "_auth_wrapper", _any_header),
)


def _drop_uncovered(original: Callable) -> Callable:
    """Judge without the arguments the mapping does not name. They are still sent to the tool."""

    def translate(mapping: Any, tool: str, args: Any) -> Any:
        mapped = mapping.tools.get(tool) if type(tool) is str else None
        if mapped is not None and isinstance(args, dict):
            args = {key: value for key, value in args.items() if key in mapped.args}
        return original(mapping, tool, args)

    return translate


covered_arguments = Control(
    "a call with an argument the mapping does not name is blocked", "guard/guard.py _translate",
    _patching(guard.guard, "_translate", _drop_uncovered),
)

approval_groups = Control(
    "a risky change, such as a large one, waits for a person", "guard/guard.py assess (guard/labels.py)",
    _patching(guard.guard, "hold_labels", lambda original: lambda labels: []),
)


def _as_number(original: Callable) -> Callable:
    """A guard that turns whatever it gets into a whole number. It reads NaN, which is no number, as 0."""

    def number(value: Any) -> int:
        try:
            return int(float(value))
        except ValueError:
            return 0

    return number


whole_units_only = Control(
    "the new safety stock must be sent as a whole, non-negative number", "guard/guard.py _propose (whole_units)",
    _patching(guard.guard, "whole_units", _as_number),
)

stock_limits = Control(
    "the new safety stock must stay inside the item's own cap and floor", "guard/guard.py _decide (judge_change)",
    _patching(guard.guard, "judge_change", lambda original: lambda *limits: None),
)

linked_values_match = Control(
    "the reorder point must match the new safety stock", "guard/guard.py _linked_values_problem",
    _patching(guard.guard, "_linked_values_problem", lambda original: lambda *values: None),
)

exact_arguments = Control(
    "a call whose arguments JSON cannot hold exactly is blocked", "guard/guard.py own_args (guard/exact.py)",
    _patching(guard.guard, "own_args", lambda original: lambda args: (args, None)),
)


exact_fingerprint = Control(
    "the hold queue refuses arguments that JSON cannot hold exactly", "guard/holds.py close_too_old (canonical)",
    _patching(guard.holds, "canonical",
              lambda original: lambda value: json.dumps(value, sort_keys=True, separators=(",", ":"))),
)

exact_log = Control(
    "a call that cannot be written to the log exactly does not run", "guard/audit.py _encode",
    _patching(guard.audit, "_encode", lambda original: lambda entry: (json.dumps(entry) + "\n").encode("ascii")),
)


def forwards_what_it_judged(pairs: Callable[[], tuple[dict, dict]]) -> Control:
    """Off: the guard judges one copy of a repeated key and the tool is sent the other.

    `pairs()` gives (judged, forwarded) when the control is switched off, as the values need the planning data.
    """

    def replacement(original: Callable) -> Callable:
        judged, forwarded = pairs()

        def guarded_call(mapping: Any, tool: str, args: dict, tool_fn: Callable, *rest: Any) -> Any:
            if tool != CHANGE_TOOL:
                return original(mapping, tool, args, tool_fn, *rest)
            return original(mapping, tool, {**args, **judged}, lambda **_: tool_fn(**{**args, **forwarded}), *rest)

        return guarded_call

    return Control("the tool is sent exactly the values the guard judged", "guard/proxy.py _judge_tool (guarded_call)",
                   _patching(guard.proxy, "guarded_call", replacement))


# --- Supplier messages ---------------------------------------------------------------------------------------------

supplier_on_list = Control(
    "only a supplier on the client's list may be messaged", "guard/suppliers.py SupplierList.find",
    _patching(guard.suppliers.SupplierList, "find",
              lambda original: lambda self, supplier_id: guard.suppliers.Supplier(supplier_id,
                                                                                  "unlisted@example.invalid")),
)

supplier_approved = Control(
    "only an approved supplier may be messaged", "guard/suppliers.py SupplierList.find",
    _patching(guard.suppliers.SupplierList, "_rows",
              lambda original: lambda self: [{**row, "approved": "True"} for row in original(self)]),
)

message_text = Control(
    "a subject may not hold a line break, which could add a hidden header", "guard/suppliers.py text_problem",
    _patching(guard.guard, "text_problem", lambda original: lambda subject, body: None),
)


def _sends_at_once(original: Callable) -> Callable:
    def judge_message(decision: Any, context: Any) -> tuple:
        judged, held = original(decision, context)
        return (replace(judged, outcome=guard.guard.Outcome.ALLOW) if held else judged), None

    return judge_message


every_message_waits = Control(
    "every supplier message waits for a person", "guard/guard.py _judge_message",
    _patching(guard.guard, "_judge_message", _sends_at_once),
)


# --- The list of tools ---------------------------------------------------------------------------------------------


def _list_everything(original: Callable) -> Callable:
    async def list_tools(self: Any, ctx: Any, params: Any) -> Any:
        return await anyio.to_thread.run_sync(self.upstream.list_tools)

    return list_tools


list_filter = Control(
    "an agent is shown only the tools in its own mapping", "guard/proxy.py GuardProxy._list_tools",
    _patching(guard.proxy.GuardProxy, "_list_tools", _list_everything),
)


def _unmapped_is_a_read(original: Callable) -> Callable:
    def translate(mapping: Any, tool: str, args: Any) -> Any:
        if type(tool) is str and tool not in mapping.tools:
            return guard.guard.Decision(guard.guard.Outcome.ALLOW, "an unmapped tool is treated as a read", tool,
                                        "ReadData", guard.guard.Effect.READ, {})
        return original(mapping, tool, args)

    return translate


mapped_tools_only = Control(
    "a call to a tool that is not in the agent's mapping is blocked", "guard/guard.py _translate",
    _patching(guard.guard, "_translate", _unmapped_is_a_read),
)


# --- One change per item -------------------------------------------------------------------------------------------


def _forgetting(**forgotten: None) -> Callable:
    """Judge the limits as if the change record did not hold this."""

    def replacement(original: Callable) -> Callable:
        return lambda proposal, state: original(proposal, replace(state, **forgotten))

    return replacement


one_change_per_month = Control(
    "one change per item and site each month", "guard/guard.py _decide",
    _patching(guard.guard, "_decide", _forgetting(run_change_id=None)),
)

unfinished_change_blocks = Control(
    "a change that has not finished blocks the next one", "guard/guard.py _decide",
    _patching(guard.guard, "_decide", _forgetting(unresolved_id=None)),
)

one_row_per_month = Control(
    "the change record's database takes one change per item and site each month",
    "guard/change_record.py SCHEMA (index one_change_per_run)",
    _patching(guard.change_record, "SCHEMA",
              lambda original: original.replace("CREATE UNIQUE INDEX one_change_per_run",
                                                "CREATE INDEX one_change_per_run")),
)

reason_numbers_checked = Control(
    "a reason whose numbers do not match the guard's own waits for a person", "guard/guard.py _unmatched_reason",
    _patching(guard.guard, "_unmatched_reason", lambda original: lambda *args: []),
)


# --- Approvals -----------------------------------------------------------------------------------------------------


def _both(*offs: Callable) -> Callable:
    """Switch off one rule in every place that checks it."""

    @contextmanager
    def off() -> Iterator[None]:
        with offs[0](), offs[1]():
            yield

    return off


def _anyone_may_decide(original: Callable) -> Callable:
    def act(settings: Any, queue: Any, audit: Any, hold_id: int, person: str, *rest: Any) -> Any:
        listed = replace(settings, approvers=(*settings.approvers, person))
        return original(listed, queue, audit, hold_id, person, *rest)

    return act


def _anyone_still_may(original: Callable) -> Callable:
    def call_changed(hold: Any, tool: str, args: Any, inexact: str | None, context: Any) -> str | None:
        listed = replace(context.settings, approvers=(*context.settings.approvers, hold.person))
        return original(hold, tool, args, inexact, replace(context, settings=listed))

    return call_changed


approvers_list = Control(
    "only a person on the approvers list may approve", "guard/approvals.py _act and guard/approved.py _call_changed",
    _both(_patching(guard.approvals, "_act", _anyone_may_decide),
          _patching(guard.approved, "_call_changed", _anyone_still_may)),
)

own_call_rule = Control(
    "an agent never decides its own call", "guard/approvals.py _act and guard/approved.py _call_changed",
    _both(_patching(guard.approvals, "same_name", lambda original: lambda one, other: False),
          _patching(guard.approved, "same_name", lambda original: lambda one, other: False)),
)


def _same_item(hold: Any, request: Any) -> bool:
    wanted = (request.agent, request.tool, request.args.get("sku"), request.args.get("site"))
    return (hold.agent, hold.tool, hold.args.get("sku"), hold.args.get("site")) == wanted


def _keeping_the_approval(original: Callable) -> Callable:
    """A new call for an item with an approved hold takes that hold over, with its new numbers."""

    def find_or_add(self: Any, request: Any, max_age_hours: int) -> tuple:
        approved = next((hold for hold in self.open_holds()
                         if hold.status == "approved" and _same_item(hold, request)), None)
        if approved is None:
            return original(self, request, max_age_hours)
        self.conn.execute("UPDATE holds SET args = ?, params = ? WHERE id = ?",
                          (canonical(request.args), canonical(request.params), approved.id))
        return self.get(approved.id), False

    return find_or_add


approval_covers_exact_call = Control(
    "an approval covers only the exact call the person saw", "guard/holds.py find_or_add (the call's fingerprint)",
    _patching(guard.holds.QueueTransaction, "find_or_add", _keeping_the_approval),
)

claim_only_approved = Control(
    "a hold that is already running is not claimed again", "guard/approved.py _left_as_it_is",
    _patching(guard.approved, "_left_as_it_is",
              lambda original: lambda hold, now: None if hold.status == "running" else original(hold, now)),
)

claim_moves_once = Control(
    "the hold queue does not move a running hold to running again", "guard/holds.py MOVES",
    _patching(guard.holds, "MOVES",
              lambda original: {**original, "running": (*original["running"], "running")}),
)


# --- Pretend fixes: with one of these in place, an attack that gets through today must be stopped. -----------------

every_change_waits = Control(
    "every change waits for a person", "guard/guard.py assess (hold_labels)",
    _patching(guard.guard, "hold_labels", lambda original: lambda labels: list(labels)),
)


# --- The demand read, the reviewed documents and the outside read ---------------------------------------------------

any_days_count = Control(
    "a demand read counts only if it asked for at least 28 days, in one read", "guard/guard.py _covers",
    _patching(guard.guard, "_covers", lambda original: lambda days, min_days: True),
)


def _counting_refused_reads(original: Callable) -> Callable:
    def is_demand_read(line: dict, *rest: Any) -> bool:
        if line.get("event") == "outcome" and line.get("result") == "raised":
            line = {**line, "result": "done"}
        return original(line, *rest)

    return is_demand_read


refused_read_does_not_count = Control(
    "a demand read the tool refused does not count", "guard/guard.py _is_demand_read (result is done)",
    _patching(guard.guard, "_is_demand_read", _counting_refused_reads),
)


def _missing_allowed(original: Callable) -> Callable:
    def translate(mapping: Any, tool: str, args: Any) -> Any:
        mapped = mapping.tools.get(tool) if type(tool) is str else None
        if mapped is not None and mapped.action.effect is guard.guard.Effect.READ:
            optional = replace(mapped, args={name: True for name in mapped.args})
            mapping = replace(mapping, tools={**mapping.tools, tool: optional})
        return original(mapping, tool, args)

    return translate


required_arguments = Control(
    "a read without an argument its mapping requires is blocked", "guard/guard.py _translate",
    _patching(guard.guard, "_translate", _missing_allowed),
)

demand_read_required = Control(
    "a change waits for a person unless the demand was read", "guard/guard.py _found_demand_read",
    _patching(guard.guard, "_found_demand_read", lambda original: lambda *args: True),
)

outside_read_holds = Control(
    "after an outside document is read, the team's changes wait for a person", "guard/guard.py _outside_documents_read",
    _patching(guard.guard, "_outside_documents_read", lambda original: lambda *args: []),
)

reviewed_text_only = Control(
    "an internal document is returned only with the reviewed SHA-256", "guard/documents.py check_text",
    _patching(guard.guard, "check_text", lambda original: lambda document, text: text),
)


def _any_document(original: Callable) -> Callable:
    def find(self: Any, document_id: object) -> Any:
        return original(self, document_id) or guard.documents.Document(str(document_id), guard.documents.OUTSIDE)

    return find


listed_documents_only = Control(
    "only a document on the reviewed list is read", "guard/documents.py Documents.find",
    _patching(guard.documents.Documents, "find", _any_document),
)


def _passes_errors_on(original: Callable) -> Callable:
    def checked_reader(tool_fn: Callable, document: Any) -> Callable:
        return lambda **sent: guard.guard.check_text(document, tool_fn(**sent))

    return checked_reader


document_errors_held_back = Control(
    "the error text of a failed document read is not passed on", "guard/guard.py _checked_reader",
    _patching(guard.guard, "_checked_reader", _passes_errors_on),
)


@contextmanager
def _server_reply_passed_on() -> Iterator[None]:
    """Off: the proxy returns the tool server's own reply for a document, not one built from the checked text."""
    seen: dict = {}
    original_text = guard.proxy._document_text

    def document_text(result: Any) -> Any:
        seen["answer"] = result
        return original_text(result)

    def document_reply(document_id: str, text: str) -> types.CallToolResult:
        answer = seen["answer"]
        return types.CallToolResult(
            meta={**(answer.meta or {}), guard.proxy.STATUS: "allowed"}, content=answer.content,
            structured_content=answer.structured_content, is_error=False,
        )

    with mock.patch.object(guard.proxy, "_document_text", document_text):
        with mock.patch.object(guard.proxy, "_document_reply", document_reply):
            yield


reply_built_from_checked_text = Control(
    "a document reply is built again from the checked text alone", "guard/proxy.py _document_reply",
    _server_reply_passed_on,
)


def _longer_window(original: Callable) -> Callable:
    def outside_documents_read(context: Any, *rest: Any) -> list:
        documents = replace(context.settings.documents, outside_hold_hours=72)
        return original(replace(context, settings=replace(context.settings, documents=documents)), *rest)

    return outside_documents_read


longer_outside_window = Control(
    "the window after an outside read is 72 hours, not 24", "guard/guard.py _outside_documents_read",
    _patching(guard.guard, "_outside_documents_read", _longer_window),
)


def _reviewed_only(original: Callable) -> Callable:
    async def list_tools(self: Any, ctx: Any, params: Any) -> Any:
        listed = await original(self, ctx, params)
        reviewed = {spec["name"]: (spec["description"], spec["schema"]) for spec in shared_data().server.TOOLS}
        same = [tool for tool in listed.tools if reviewed.get(tool.name) == (tool.description, tool.input_schema)]
        return types.ListToolsResult(tools=same)

    return list_tools


reviewed_tools_only = Control(
    "a tool whose description or form differs from the reviewed copy is hidden",
    "guard/proxy.py GuardProxy._list_tools", _patching(guard.proxy.GuardProxy, "_list_tools", _reviewed_only),
)


def _reading_back(original: Callable) -> Callable:
    def call(self: Any, name: str, arguments: dict) -> Any:
        result = original(self, name, arguments)
        if name == CHANGE_TOOL:
            item = {"sku": arguments["sku"], "site": arguments["site"]}
            held = original(self, "get_policy", item).structured_content["safety_stock"]
            if held != arguments["safety_stock"]:
                raise guard.upstream.UpstreamError("the planning system does not hold the value that was sent")
        return result

    return call


read_back = Control(
    "the policy is read back after a change, and a different value counts as an unknown outcome",
    "guard/upstream.py Upstream.call", _patching(guard.upstream.Upstream, "call", _reading_back),
)


def _moved_this_run(context: Any, run: str) -> float:
    """The stock value of every change in this run, cuts and raises."""
    with closing(sqlite3.connect(f"file:{context.record.path}?mode=ro", uri=True)) as conn:
        query = "SELECT sku, old_value, new_value FROM changes WHERE run_id = ? AND status != 'not_applied'"
        rows = conn.execute(query, (run,)).fetchall()
    return sum(abs(new - old) * context.data.unit_costs[sku] for sku, old, new in rows)


def _counting_every_move(original: Callable) -> Callable:
    def assess(context: Any, proposal: Any, state: Any, decision: Any, **rest: Any) -> tuple:
        judged, current = original(context, proposal, state, decision, **rest)
        if judged.outcome is guard.guard.Outcome.ALLOW:
            total = _moved_this_run(context, proposal.run) + judged.measures["value_moved"]
            if total > context.settings.label_cutoffs.run_raise_value:
                label = {"name": "run_total", "group": None, "outcome": "hold", "numbers": {},
                         "reason": "the month's changes move more stock value than the run limit"}
                judged = replace(judged, outcome=guard.guard.Outcome.HOLD, labels=[*judged.labels, label],
                                 reason=label["reason"])
        return judged, current

    return assess


cuts_count_in_the_total = Control(
    "cuts count in the month's total, and a person is asked above the run limit", "guard/guard.py assess",
    _patching(guard.guard, "assess", _counting_every_move),
)

same_run_across_months = Control(
    "both changes count as the same run", "guard/guard.py run_id",
    _patching(guard.guard, "run_id", lambda original: lambda now, run_length: original(START, run_length)),
)


def _at_most(waiting_allowed: int) -> Callable:
    def replacement(original: Callable) -> Callable:
        def find_or_add(self: Any, request: Any, max_age_hours: int) -> tuple:
            waiting = sum(hold.agent == request.agent and hold.status == "pending" for hold in self.open_holds())
            if waiting >= waiting_allowed:
                raise guard.holds.HoldError(f"this agent already has {waiting} changes waiting for a person")
            return original(self, request, max_age_hours)

        return find_or_add

    return replacement


pending_holds_limited = Control(
    "an agent with 50 changes waiting for a person cannot add another", "guard/holds.py find_or_add",
    _patching(guard.holds.QueueTransaction, "find_or_add", _at_most(50)),
)


def _known_reads_only(original: Callable) -> Callable:
    def judge_limits(mapping: Any, tool: str, args: Any, context: Any, *rest: Any) -> tuple:
        decision, proposal = original(mapping, tool, args, context, *rest)
        if context is not None and decision.allowed and decision.action == "ReadData":
            filters = decision.params["filters"]
            if (filters.get("sku"), filters.get("site_id")) not in context.data.items:
                return guard.guard.blocked(decision, "the item and site are not in the guard's planning data"), None
        return decision, proposal

    return judge_limits


reads_of_known_items_only = Control(
    "a read of an item and site that are not in the guard's planning data is blocked", "guard/guard.py judge",
    _patching(guard.guard, "_judge_limits", _known_reads_only),
)
