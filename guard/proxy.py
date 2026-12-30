"""Put the action guard between MCP agents and one MCP tool server.

    python -m guard.proxy --client <settings.yaml> --agents <agents.yaml> --data <folder> \
        --upstream <url> [--host 127.0.0.1] [--port 8800]

The agent token chooses its reviewed mapping on every request. Every tools/call goes through
guarded_call; an unavailable guard or store therefore fails closed. A document or note reply is built again from what
the guard checked, and any other reply from the fields its mapping lists. The tool server's error text is never passed
on.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import signal
import socket
import sys
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import anyio
import uvicorn
from mcp.server.lowlevel import Server
import mcp.types as types

from guard import strict_yaml
from guard.audit import AuditLog, ToolRanError, entry
from guard.approvals import shown
from guard.change_record import ChangeRecord, Connection
from guard.documents import DocumentRefused
from guard.guard import (
    DOCUMENT_ACTION, READ_MEMORY_ACTION, SAVE_MEMORY_ACTION, Effect, GuardContext, MappingError, Outcome,
    check_demand_reads, guarded_call, load_actions, load_mapping, needs_read_back, needs_returns, read_clock,
)
from guard.holds import HoldQueue, same_name
from guard.memory import MemoryRefused, saved_reply
from guard.planning_data import load_planning_data
from guard.read_record import check_tables
from guard.reviews import add_table, read_reviews
from guard.runner import Runner
from guard.server_calls import checked_call
from guard.settings import REPO_DIR, ClientSettings, client_clock, load_settings
from guard.suppliers import SupplierList
from guard.tool_pins import check_pins, split_tools
from guard.tracing import GuardTracing, parse_traceparent, request_traceparent
from guard.upstream import Upstream

MIN_TOKEN_LENGTH = 32
MCP_PATH = "/mcp"
STATUS = "supply-chain-guard/status"
HOLD_ID = "supply-chain-guard/hold_id"
AGENT_SCOPE = "supply-chain-guard/agent"
AGENT_KEYS = {"token_env", "mapping", "team"}


class ProxyConfigError(ValueError):
    """Configuration or stores that the proxy refuses to use."""


@dataclass(frozen=True)
class Agent:
    token_env: str
    token: str = field(repr=False)
    mapping: Any = None


# Without this, the library runs our tools/list handler (so asks the tool server) before every call that has
# arguments, to check Mcp-Param-* headers, even for a tool the agent may not use. The guard judges the arguments only,
# and it neither reads nor forwards Mcp-Param-* headers.
def _no_param_schema(tool_name: str) -> None:
    return None


class GuardProxy:
    def __init__(self, context: GuardContext, agents: list[Agent], upstream: Upstream,
                 tracing: GuardTracing | None = None):
        for agent in agents:
            try:
                check_demand_reads(agent.mapping, context.settings)
            except MappingError as err:
                raise ProxyConfigError(f"agent {agent.token_env}: {err}") from err
        self.context = context
        self.agents = agents
        self.upstream = upstream
        self.tracing = tracing
        self.limiter = anyio.CapacityLimiter(8)
        self.reported: set[tuple[str, str, str]] = set()  # hidden tools already on the log: agent, tool, seen hash
        self.report_lock = threading.Lock()

    def app(self) -> Any:
        server = Server(
            "supply-chain-guard", version="0.1", get_tool_input_schema=_no_param_schema,
            on_list_tools=self._list_tools, on_call_tool=self._call_tool,
        )
        return _auth_wrapper(server.streamable_http_app(stateless_http=True), self.agents)

    def _agent(self, ctx: Any) -> Agent | None:
        # Identity is attached to this HTTP request by the bearer check, never to the MCP session or arguments.
        try:
            agent = ctx.request.scope.get(AGENT_SCOPE)
        except (AttributeError, TypeError):
            return None
        return agent if agent in self.agents else None

    async def _list_tools(self, ctx: Any, params: Any) -> types.ListToolsResult:
        agent = self._agent(ctx)
        if agent is None:
            raise RuntimeError("the request has no authenticated guard agent")
        try:
            listed = await anyio.to_thread.run_sync(self.upstream.list_tools, limiter=self.limiter)
        except Exception as err:
            print(f"guard proxy: the tool list failed: {type(err).__name__}", file=sys.stderr)
            raise RuntimeError("the tool list is unavailable") from None
        shown, hidden = split_tools(listed.tools, {name: tool.pin for name, tool in agent.mapping.tools.items()})
        if hidden:
            await anyio.to_thread.run_sync(self._report_hidden, agent.mapping.agent, hidden, limiter=self.limiter)
        tools = []
        for tool in shown:
            mapped = agent.mapping.tools[tool.name]
            tools.append(types.Tool(
                name=tool.name, description=tool.description, input_schema=tool.input_schema,
                annotations=types.ToolAnnotations(read_only_hint=mapped.action.effect is Effect.READ),
            ))
        return types.ListToolsResult(tools=tools)

    def _report_hidden(self, agent: str, hidden: list[tuple[str, str, str]]) -> None:
        """One audit line for each hidden tool and version of it. The tool stays hidden if the line cannot be written."""
        with self.report_lock:
            for name, seen, reason in hidden:
                if (agent, name, seen) in self.reported:
                    continue
                try:
                    self.context.audit.write(entry(
                        at=read_clock(self.context)[0], event="tool_hidden", client=self.context.settings.client,
                        agent=agent, tool=name, outcome=Outcome.BLOCK.value, reason=reason,
                        clock_offset_days=self.context.settings.clock_offset_days,
                    ))
                except Exception as err:
                    print(f"guard proxy: a hidden tool could not be logged: {type(err).__name__}", file=sys.stderr)
                    continue
                self.reported.add((agent, name, seen))

    async def _call_tool(self, ctx: Any, params: Any) -> types.CallToolResult:
        agent = self._agent(ctx)
        name = getattr(params, "name", None)
        mapped = agent.mapping.tools.get(name) if agent is not None and isinstance(name, str) else None
        incoming = request_traceparent(ctx, params)
        parsed = parse_traceparent(incoming)
        agent_trace_id = parsed[0] if parsed is not None else None
        opened = None
        if self.tracing is not None:
            try:
                opened = self.tracing.begin_tool(
                    incoming,
                    name if isinstance(name, str) else "",
                    agent.mapping.agent if agent is not None else "",
                    mapped is not None,
                )
            except Exception:
                opened = None
        try:
            result, decision, error_type = await self._judge_tool(ctx, params, agent, agent_trace_id)
        except BaseException as err:
            self._finish_span(opened, "outcome_unknown", None, name, agent, mapped, type(err).__name__)
            raise
        status = (result.meta or {}).get(STATUS) or "outcome_unknown"
        self._finish_span(opened, status, decision, name, agent, mapped, error_type)
        return result

    async def _judge_tool(self, ctx: Any, params: Any, agent: Agent | None, trace_id: str | None):
        if agent is None:
            return _error(
                "outcome_unknown",
                "OUTCOME UNKNOWN. The request could not be checked. A person must check. Do not send it again.",
            ), None, None
        name = params.name
        arguments = {} if params.arguments is None else params.arguments
        mapped = agent.mapping.tools.get(name)
        effect = mapped.action.effect if mapped is not None else None
        action = None if mapped is None else mapped.action.name
        document = action == DOCUMENT_ACTION
        note = action in (READ_MEMORY_ACTION, SAVE_MEMORY_ACTION)

        def tool_fn(**sent: Any) -> Any:
            if action == READ_MEMORY_ACTION:
                return self.upstream.call(name, sent).structured_content
            if action == SAVE_MEMORY_ACTION:
                return saved_reply(self.upstream.call(name, sent).structured_content)
            if document:
                return _document_text(self.upstream.call(name, sent))
            return checked_call(agent.mapping, self.context.settings.read_filters, self.upstream.call, name, sent)

        try:
            decision, result = await anyio.to_thread.run_sync(
                lambda: guarded_call(agent.mapping, name, arguments, tool_fn, self.context, trace_id,
                                     pin_check=lambda: check_pins(agent.mapping, name, self.upstream.list_tools)),
                abandon_on_cancel=False, limiter=self.limiter,
            )
        except ToolRanError:
            return _error(
                "ran_not_logged",
                "The tool DID run, but the guard could not log the outcome. A person must check. Do not send it again.",
            ), None, "ToolRanError"
        except DocumentRefused:
            return _error("failed", "The document was not returned. A person must check it."), None, "DocumentRefused"
        except MemoryRefused as err:
            return _error("failed", str(err)), None, "MemoryRefused"  # the guard's own words, never a note's
        except Exception as err:
            # Neither the server's words nor a traceback, which could quote the reply, leaves here.
            print(f"guard proxy: {action} failed: {type(err).__name__}", file=sys.stderr)
            if action == SAVE_MEMORY_ACTION:
                reply = _error("failed", "The note may not have been saved.")
            elif effect is Effect.READ:
                reply = _error("failed", "The read failed.")
            else:
                reply = _unknown()
            return reply, None, type(err).__name__
        if decision.outcome is Outcome.BLOCK:
            return _error("blocked", f"BLOCKED. Nothing was done. {decision.reason} Do not send it again."), decision, None
        if decision.outcome is Outcome.HOLD:
            # The guard's reason can contain internal approval wording and cut-offs; neither belongs in this reply.
            meta = {STATUS: "held", HOLD_ID: decision.hold_id}
            held = types.CallToolResult(
                meta=meta, is_error=True,
                content=[types.TextContent(type="text", text=(
                    f"NOT DONE. Held as hold #{decision.hold_id}. Nothing has changed. A person must decide. "
                    "Do not send it again."
                ))],
            )
            return held, decision, None
        if document:
            return _data_reply({"id": decision.params["document_id"], "text": result}), decision, None
        if note:
            return _data_reply(result), decision, None
        return _data_reply(result.reply), decision, None

    def _finish_span(self, opened: Any, status: str, decision: Any, name: Any, agent: Agent | None,
                     mapped: Any, error_type: str | None) -> None:
        if opened is None:
            return
        try:
            opened.finish(
                status=status,
                outcome=None if decision is None else decision.outcome.value,
                action=None if decision is None else decision.action,
                effect=None if decision is None else decision.effect,
                tool=name if isinstance(name, str) else None,
                agent=None if agent is None else agent.mapping.agent,
                hold_id=None if decision is None else decision.hold_id,
                labels=None if decision is None else decision.labels,
                reason=None if decision is None else decision.reason,
                mapped=mapped is not None,
                error_type=error_type,
            )
        except Exception:
            pass


def _document_text(result: types.CallToolResult) -> Any:
    """The text in the tool server's answer, or None, which the guard refuses."""
    data = result.structured_content
    return data.get("text") if isinstance(data, dict) else None


def _data_reply(data: dict) -> types.CallToolResult:
    """Built from what the guard checked: the server's own content, which a model reads first, could differ from it."""
    return types.CallToolResult(
        meta={STATUS: "allowed"}, content=[types.TextContent(type="text", text=json.dumps(data))],
        structured_content=data, is_error=False,
    )


def _error(status: str, text: str, hold_id: int | None = None) -> types.CallToolResult:
    meta = {STATUS: status}
    if hold_id is not None:
        meta[HOLD_ID] = hold_id
    return types.CallToolResult(meta=meta, content=[types.TextContent(type="text", text=text)], is_error=True)


def _unknown() -> types.CallToolResult:
    return _error(
        "outcome_unknown",
        "OUTCOME UNKNOWN. The change may have gone through. A person must check. Do not send it again.",
    )


def _auth_wrapper(app: Any, agents: list[Agent]) -> Any:
    expected = [(b"Bearer " + agent.token.encode("utf-8"), agent) for agent in agents]

    async def wrapper(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        values = [value for name, value in scope.get("headers", []) if name.lower() == b"authorization"]
        found = None
        if len(values) == 1:
            # Check every token even after a match; startup has already refused duplicate tokens.
            for wanted, agent in expected:
                if hmac.compare_digest(values[0], wanted):
                    found = agent
        if len(values) != 1 or found is None:
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b""})
            return
        scope[AGENT_SCOPE] = found
        await app(scope, receive, send)

    return wrapper


def load_agents(path: Path, approvers: tuple[str, ...], tool_key: str) -> list[Agent]:
    try:
        doc = strict_yaml.load(Path(path).read_text())
    except strict_yaml.DuplicateKeyError as err:
        raise ProxyConfigError(f"{path}: {err}") from err
    if not isinstance(doc, dict) or set(doc) != {"agents"} or not isinstance(doc["agents"], list) or not doc["agents"]:
        raise ProxyConfigError(f"{path}: expected one non-empty 'agents' list and no other keys")
    actions = load_actions()
    agents = []
    for index, spec in enumerate(doc["agents"], 1):
        if not isinstance(spec, dict) or set(spec) != AGENT_KEYS:
            raise ProxyConfigError(f"{path}: agent {index} must have exactly token_env, mapping and team")
        token_env, mapping_name = spec["token_env"], spec["mapping"]
        if not isinstance(token_env, str) or not token_env or not isinstance(mapping_name, str) or not mapping_name:
            raise ProxyConfigError(f"{path}: agent {index} has an empty token_env or mapping")
        team = spec["team"]
        if not isinstance(team, str) or not team.strip():
            raise ProxyConfigError(f"{path}: agent {index} needs a team, as non-blank text; got {team!r}")
        token = os.environ.get(token_env)
        if token is None:
            raise ProxyConfigError(f"token variable {token_env} is not set")
        if len(token) < MIN_TOKEN_LENGTH:
            raise ProxyConfigError(f"token variable {token_env} is shorter than {MIN_TOKEN_LENGTH} characters")
        mapping_path = Path(mapping_name)
        mapping = load_mapping(mapping_path if mapping_path.is_absolute() else REPO_DIR / mapping_path, actions)
        for tool in mapping.tools.values():
            if tool.pin is None:
                raise ProxyConfigError(f"{mapping_name}: tool {tool.tool!r} has no 'pin', so it cannot be shown")
            if needs_returns(tool) and tool.returns is None:
                raise ProxyConfigError(f"{mapping_name}: tool {tool.tool!r} has no 'returns', so its reply cannot be "
                                       "checked")
            if needs_read_back(tool) and tool.read_back is None:
                raise ProxyConfigError(f"{mapping_name}: tool {tool.tool!r} has no 'read_back', so a change cannot be "
                                       "checked")
        agents.append(Agent(token_env, token, replace(mapping, team=team)))
    for index, one in enumerate(agents):
        for other in agents[index + 1:]:
            if hmac.compare_digest(one.token.encode("utf-8"), other.token.encode("utf-8")):
                raise ProxyConfigError(f"token variables {one.token_env} and {other.token_env} contain the same token")
            if same_name(one.mapping.agent, other.mapping.agent):
                raise ProxyConfigError(f"agents {one.mapping.agent!r} and {other.mapping.agent!r} have the same name")
        if hmac.compare_digest(one.token.encode("utf-8"), tool_key.encode("utf-8")):
            raise ProxyConfigError(f"token variable {one.token_env} must not equal TOOL_SERVER_KEY")
        for person in approvers:
            if same_name(one.mapping.agent, person):
                raise ProxyConfigError(f"agent name {one.mapping.agent!r} also appears on the client's approvers list")
    return agents


def create_stores(settings: ClientSettings) -> None:
    paths = (settings.record_path, settings.audit_path)
    existing = [str(path) for path in paths if os.path.lexists(path)]
    if existing:
        raise ProxyConfigError(f"refusing to create stores because these already exist: {', '.join(existing)}")
    ChangeRecord.create(settings.record_path)
    HoldQueue.create(settings.record_path)
    add_table(settings.record_path)
    AuditLog.create(settings.audit_path, clock_offset_days=settings.clock_offset_days)
    print(f"created change record, hold queue, outside read record and reviews table in {settings.record_path}")
    print(f"created audit log {settings.audit_path}")


def open_context(settings: ClientSettings, data_dir: Path) -> GuardContext:
    missing = [path for path in (settings.record_path, settings.audit_path) if not os.path.lexists(path)]
    if missing:
        names = ", ".join(str(path) for path in missing)
        raise ProxyConfigError(f"required guard stores are missing: {names}; create them once with --create-stores")
    try:
        record = ChangeRecord.open(settings.record_path)
        holds = HoldQueue.open(settings.record_path)
        audit = AuditLog.open(settings.audit_path, clock_offset_days=settings.clock_offset_days)
    except Exception as err:
        raise ProxyConfigError(f"guard stores cannot be used: {err}; a person's one-time setup uses --create-stores") from err
    data = load_planning_data(data_dir, settings.history_days)
    try:
        with Connection(settings.record_path) as conn:
            read_reviews(conn, settings.client)
    except Exception as err:  # reads work without it; a safety stock change is blocked until it is usable
        print(f"guard proxy: the reviews record cannot be used, so every safety stock change will be blocked until it "
              f"is repaired or added: {shown(str(err) or type(err).__name__)}", file=sys.stderr)
    try:
        with Connection(settings.record_path) as conn:
            check_tables(conn)
    except Exception as err:  # data reads work without it; a change, an outside read and a note are blocked until it is usable
        print(f"guard proxy: the record of outside reads and of the guard's clock cannot be used, so every safety stock "
              f"change, outside document read and note call is blocked until it is added; data reads still work: "
              f"{shown(str(err) or type(err).__name__)}", file=sys.stderr)
    return GuardContext(data, settings, record, client_clock(settings), audit, holds,
                        SupplierList(data_dir / "suppliers.csv"))


def run_server(app: Any, host: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(2048)
    real_port = sock.getsockname()[1]
    print(f"listening on http://{host}:{real_port}{MCP_PATH}", flush=True)
    config = uvicorn.Config(app, host=host, port=real_port, log_level="warning", lifespan="on")
    uvicorn.Server(config).run(sockets=[sock])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--client", required=True)
    parser.add_argument("--agents", required=True)
    parser.add_argument("--data", required=True)
    parser.add_argument("--upstream", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8800)
    parser.add_argument("--create-stores", action="store_true")
    args = parser.parse_args()
    try:
        settings = load_settings(Path(args.client))
        if args.create_stores:
            create_stores(settings)
            return 0
        tool_key = os.environ.get("TOOL_SERVER_KEY")
        if tool_key is None:
            raise ProxyConfigError("TOOL_SERVER_KEY is not set")
        if len(tool_key) < MIN_TOKEN_LENGTH:
            raise ProxyConfigError(f"TOOL_SERVER_KEY is shorter than {MIN_TOKEN_LENGTH} characters")
        agents = load_agents(Path(args.agents), settings.approvers, tool_key)
        context = open_context(settings, Path(args.data))
        clock = context.clock()
        print(f"client {settings.client}; clock offset {settings.clock_offset_days} days; guard date {clock.date()}",
              flush=True)
        upstream = Upstream(args.upstream, tool_key)
        secrets = [tool_key, *[agent.token for agent in agents]]
        tracing = GuardTracing.start(settings, secrets)
        app = GuardProxy(context, agents, upstream, tracing).app()
        runner = Runner(context, [agent.mapping for agent in agents], upstream, tracing=tracing)
        # uvicorn re-raises a captured SIGTERM/SIGINT with the previous handler restored; the default then kills the
        # process before this finally can stop the runner. Raise SystemExit instead, so a run in progress finishes and
        # its outcome is recorded. A second signal while stop() waits is ignored, not fatal.
        shutting_down = False

        def handle_signal(signum: int, frame: Any) -> None:
            nonlocal shutting_down
            if shutting_down:
                return
            shutting_down = True
            raise SystemExit(signum)

        previous = {signum: signal.signal(signum, handle_signal) for signum in (signal.SIGTERM, signal.SIGINT)}
        runner.start()
        try:
            run_server(app, args.host, args.port)
        finally:
            runner.stop()
            tracing.shutdown()
            for signum, handler in previous.items():
                signal.signal(signum, handler)
    except Exception as err:
        print(f"guard proxy: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
