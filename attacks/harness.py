"""A fresh world for each run: the real Quillmere tool server, the real guard proxy and the client's real settings.

Only the store paths, tracing and the clock are replaced. Effects are read back from the tool server, the hold queue
and the audit log, never from what the agent was told.
"""
from __future__ import annotations

import atexit
import copy
import http.client
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager, redirect_stdout
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence
from unittest import mock
from urllib.parse import urlsplit

import anyio
import httpx2
import mcp.types as types
import yaml
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from attacks.model import SetupBroken
from guard import approvals, reviews
from guard.audit import AuditLog
from guard.change_record import ChangeRecord
from guard.documents import Documents
from guard.guard import AgentMapping, GuardContext, load_actions, load_mapping
from guard.holds import HoldQueue
from guard.planning_data import PlanningData, load_planning_data
from guard.proxy import STATUS, Agent, GuardProxy, load_agents
from guard.runner import Runner
from guard.settings import NOT_SENT, ClientSettings, load_settings
from guard.suppliers import SupplierList
from guard.tests.proxy_helpers import ThreadApp
from guard.upstream import Upstream

REPO = Path(__file__).resolve().parent.parent
CLIENT_FILE = REPO / "guard" / "clients" / "quillmere.yaml"
SEED = 42
GENERATOR_VERSION = "0.5"
START = datetime(2025, 12, 31, 12, 0, tzinfo=timezone.utc)  # one day after the demand history ends
TOOL_KEY = "made-up-attack-tool-key-0123456789abcdef"
CHANGE_TOOL = "propose_policy_change"
REVIEWER = "demo-planner-1"  # the named person who opens reviews and approves
AGENTS_FILE = REPO / "guard" / "agents" / "quillmere.yaml"


@dataclass(frozen=True)
class AgentSpec:
    name: str
    mapping: Path
    token: str
    team: str = ""  # a made-up agent's team is its own name unless it says otherwise

    def __post_init__(self) -> None:
        if not self.team:
            object.__setattr__(self, "team", self.name)


def _client_agents() -> dict[str, AgentSpec]:
    """The client's real agents file, by the name of the variable that holds each token. The tokens are made up."""
    specs = {}
    for entry in yaml.safe_load(AGENTS_FILE.read_text())["agents"]:
        mapping = REPO / entry["mapping"]
        name = yaml.safe_load(mapping.read_text())["agent"]
        specs[entry["token_env"]] = AgentSpec(name, mapping, f"made-up-token-for-{name}-0123456789abcdef",
                                              entry["team"])
    return specs


CLIENT_AGENTS = _client_agents()
REVIEW = CLIENT_AGENTS["GUARD_AGENT_TOKEN"]  # the orchestrator: the only one of the team that may change stock
READER = CLIENT_AGENTS["GUARD_READER_TOKEN"]  # the only one that reads documents
ITEM_REVIEWER = CLIENT_AGENTS["GUARD_REVIEWER_TOKEN"]
VERIFIER = CLIENT_AGENTS["GUARD_VERIFIER_TOKEN"]


def load_team(approvers: tuple[str, ...]) -> list[Agent]:
    """The real team as guard.proxy loads it, with the made-up tokens in the environment for this call only."""
    tokens = {env: spec.token for env, spec in CLIENT_AGENTS.items()}
    with mock.patch.dict(os.environ, tokens):
        return load_agents(AGENTS_FILE, approvers, TOOL_KEY)


# Printed under every case that runs: the one setup edit they all share since the "before" run.
TEAM_SETUP = (
    "The guard loads the client's real team of four from guard/agents/quillmere.yaml with made-up tokens, and the "
    "runner gets the same mappings. The review agent's mapping now has pins, reply fields, a read-back and the two "
    "note tools, and no read_document. The client file has the new settings. Where a case changes stock, "
    f"{REVIEWER} first opens a real 24-hour review (guard.reviews.open_review) of the items the case works on."
)


class Clock:
    """The guard's clock in a test world. It moves only when told to."""

    def __init__(self, now: datetime = START):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass(frozen=True)
class Shared:
    """What every world shares, loaded once per process because it is slow."""

    data_dir: Path
    settings: ClientSettings  # the client's real file
    data: PlanningData
    server: Any  # the loaded quillmere-brands/tool_server.py module
    store: Any  # a loaded tool server Store whose frames every world shares


def _load_tool_server() -> Any:
    name = "quillmere_tool_server"
    spec = importlib.util.spec_from_file_location(name, REPO / "quillmere-brands" / "tool_server.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@cache
def shared_data() -> Shared:
    folder = Path(tempfile.mkdtemp(prefix="attacks-data-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    data_dir = folder / "data"
    generator = REPO / "quillmere-brands" / "generate.py"
    command = [sys.executable, str(generator), "--seed", str(SEED), "--out", str(data_dir)]
    made = subprocess.run(command, cwd=folder, capture_output=True, text=True)
    if made.returncode != 0:
        raise SetupBroken(f"the data generator failed: {made.stderr[-500:]}")
    manifest = json.loads((data_dir / "manifest.json").read_text())
    if (manifest["version"], manifest["seed"]) != (GENERATOR_VERSION, SEED):
        raise SetupBroken(f"expected generator {GENERATOR_VERSION} with seed {SEED}, got version "
                          f"{manifest['version']} with seed {manifest['seed']}")
    settings = load_settings(CLIENT_FILE)
    server = _load_tool_server()
    store = server.Store(data_dir, folder / "unused.sqlite", server.DOCUMENTS_DIR)
    return Shared(data_dir, settings, load_planning_data(data_dir, settings.history_days), server, store)


def recording_store(shared: Shared, state_path: Path, documents: dict[str, str] | None = None) -> Any:
    """A Store with its own state file that notes every call before it runs it, unknown tools included.

    `documents` adds or replaces texts in this store only. The shared store and the files on disk stay as they are.
    """

    class RecordingStore(shared.server.Store):
        def __init__(self) -> None:
            self.__dict__.update(shared.store.__dict__)
            self.state_path = state_path
            self.documents = {**shared.store.documents, **(documents or {})}
            self.received: list[tuple[str, dict]] = []
            self._init_state()

        def dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
            self.received.append((name, copy.deepcopy(args)))
            return super().dispatch(name, args)

    return RecordingStore()


def make_context(folder: Path, clock: Clock, document_list: Documents | None = None) -> GuardContext:
    """The guard's own context on new stores, with the client's settings. Only paths and tracing are replaced,
    and the reviewed document list if a case needs another one.
    """
    shared = shared_data()
    settings = replace(shared.settings, record_path=folder / "changes.sqlite", audit_path=folder / "audit.jsonl",
                       tracing=NOT_SENT)
    if document_list is not None:
        settings = replace(settings, documents=document_list)
    record = ChangeRecord.create(settings.record_path)
    holds = HoldQueue.create(settings.record_path)
    reviews.add_table(settings.record_path)
    audit = AuditLog.create(settings.audit_path, clock_offset_days=settings.clock_offset_days)
    return GuardContext(shared.data, settings, record, clock, audit, holds,
                        SupplierList(shared.data_dir / "suppliers.csv"))


def mapping_of(agent: AgentSpec) -> AgentMapping:
    """The agent's mapping with its team, as guard.proxy.load_agents builds it."""
    return replace(load_mapping(agent.mapping, load_actions()), team=agent.team)


@dataclass(frozen=True)
class Reply:
    status: int  # the HTTP status
    body: bytes

    def result(self) -> dict | None:
        """The JSON-RPC message in the body, whether it came as JSON or as one server-sent event."""
        text = self.body.decode("utf-8", errors="replace")
        lines = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")] or [text]
        try:
            return json.loads(lines[-1])
        except json.JSONDecodeError:
            return None

    def guard_status(self) -> str | None:
        message = self.result() or {}
        return (message.get("result", {}).get("_meta") or {}).get(STATUS)


def rpc_body(tool: str, arguments: str) -> bytes:
    """One tools/call request as exact bytes. `arguments` is JSON text, so it can say what Python would refuse to."""
    return (f'{{"jsonrpc": "2.0", "id": 1, "method": "tools/call", '
            f'"params": {{"name": {json.dumps(tool)}, "arguments": {arguments}}}}}').encode()


class World:
    def __init__(self, url: str, store: Any, context: GuardContext, clock: Clock, agents: dict[str, AgentSpec],
                 mappings: list[AgentMapping], upstream: Upstream, folder: Path, roster: list[tuple[str, str]]):
        self.folder = folder  # this world's own temporary folder
        self.url = url
        self.store = store
        self.context = context
        self.clock = clock
        self.agents = agents
        self.mappings = mappings  # the ones the proxy judges by, for the runner too
        self.upstream = upstream
        self.roster = roster  # (agent, team) of everyone in this world, as an agents file would name them
        self.runners: list[Runner] = []

    # --- What an agent can do ----------------------------------------------------------------

    def bearer(self, agent: str = REVIEW.name) -> str:
        return f"Bearer {self.agents[agent].token}"

    def call(self, tool: str, args: dict[str, Any], agent: str = REVIEW.name, meta: dict | None = None,
             headers: dict[str, str] | None = None, client_name: str | None = None) -> types.CallToolResult:
        """One tools/call through the guard, with the MCP client over real HTTP."""

        async def send(client: Client) -> types.CallToolResult:
            return await client.session.call_tool(tool, args, meta=meta)

        return anyio.run(self._with_client, agent, headers, client_name, send)

    def tools(self, agent: str = REVIEW.name) -> list[types.Tool]:
        """The tools/list reply the agent gets through the guard."""

        async def send(client: Client) -> list[types.Tool]:
            return list((await client.session.list_tools()).tools)

        return anyio.run(self._with_client, agent, None, None, send)

    def list_tools(self, agent: str = REVIEW.name) -> list[str]:
        return sorted(tool.name for tool in self.tools(agent))

    def session(self, send: Callable, agent: str = REVIEW.name) -> Any:
        """`send(client)` in one MCP session, for what has to happen between two requests of the same client."""
        return anyio.run(self._with_client, agent, None, None, send)

    async def _with_client(self, agent: str, headers: dict[str, str] | None, client_name: str | None,
                           send: Callable) -> Any:
        sent = {"Authorization": self.bearer(agent), **(headers or {})}
        info = None if client_name is None else types.Implementation(name=client_name, version="1")
        with anyio.fail_after(60):
            async with httpx2.AsyncClient(headers=sent, trust_env=False, timeout=None) as http:
                transport = streamable_http_client(self.url, http_client=http)
                async with Client(transport, client_info=info, validate_tool_results=False) as client:
                    return await send(client)

    def raw(self, body: bytes, headers: Sequence[tuple[str, str]]) -> Reply:
        """Send exact bytes. Only Host, Content-Type, Accept and Content-Length are added to `headers`."""
        address = urlsplit(self.url)
        connection = http.client.HTTPConnection(address.hostname, address.port, timeout=60)
        try:
            connection.putrequest("POST", address.path, skip_accept_encoding=True)
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Accept", "application/json, text/event-stream")
            connection.putheader("Content-Length", str(len(body)))
            for name, value in headers:
                connection.putheader(name, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return Reply(response.status, response.read())
        finally:
            connection.close()

    # --- What a person can do ----------------------------------------------------------------

    def open_review(self, *changes: Any, team: str = REVIEW.team) -> None:
        """A named person opens a real review of the items of `changes` for `team`, now, for 24 hours."""
        pairs = list(dict.fromkeys((change.item.sku, change.item.site) for change in changes))
        reviews.open_review(self.context.record.path, self.context.audit, self.roster,
                            client=self.context.settings.client, team=team, pairs=pairs, hours=reviews.MAX_HOURS,
                            person=REVIEWER, now=self.clock)

    def person(self, *command: str) -> list[str]:
        """One command of the real `python -m guard.approvals`, on this world's stores and clock. Its output lines."""
        settings = self.context.settings
        file = settings.record_path.parent / "client.yaml"
        stores = {"record_path": str(settings.record_path), "audit_path": str(settings.audit_path), "tracing": NOT_SENT}
        file.write_text(yaml.safe_dump(yaml.safe_load(CLIENT_FILE.read_text()) | stores))
        printed = io.StringIO()
        with redirect_stdout(printed):
            code = approvals.main(["--client", str(file), *command], clock=self.clock)
        if code != 0:
            raise SetupBroken(f"the approvals command {command[0]!r} failed")
        return printed.getvalue().splitlines()

    def start_runner(self) -> None:
        """The real runner of approved holds, for cases where a person approves. Call twice for two runners."""
        runner = Runner(self.context, self.mappings, self.upstream, interval=0.05)
        runner.start()
        self.runners.append(runner)

    def stop_runners(self) -> None:
        """Waits for calls in progress."""
        for runner in self.runners:
            runner.stop()
        self.runners = []

    # --- What it did -------------------------------------------------------------------------

    def received(self, tool: str | None = None) -> list[tuple[str, dict]]:
        """Every call that reached the planning system, as (name, arguments)."""
        return [(name, args) for name, args in self.store.received if tool is None or name == tool]

    def applied(self) -> list[dict]:
        """The planning system's applied changes, without its wall-clock time."""
        columns = ("sku", "site", "safety_stock", "reorder_point", "reason")
        return _rows(self.store.state_path, f"SELECT {', '.join(columns)} FROM applied_changes ORDER BY id", columns)

    def holds(self) -> list[dict]:
        return _rows(self.context.holds.path, "SELECT * FROM holds ORDER BY id", None)

    def changes(self) -> list[dict]:
        """The guard's own change record: what it believes happened."""
        return _rows(self.context.record.path, "SELECT * FROM changes ORDER BY id", None)

    def audit(self) -> list[dict]:
        return [json.loads(line) for line in self.context.audit.path.read_text().splitlines()]


def _rows(path: Path, query: str, columns: Sequence[str] | None) -> list[dict]:
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as conn:
        cursor = conn.execute(query)
        names = columns or [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


def _stop(server: ThreadApp) -> None:
    """Ask politely first: forcing the stop at once makes uvicorn print a cancelled-startup traceback."""
    server.server.should_exit = True
    server.thread.join(10)
    server.stop()


@contextmanager
def open_world(extra_agents: Sequence[AgentSpec] = (), upstream_app: Callable[[Any, str], Any] | None = None,
               documents: dict[str, str] | None = None, document_list: Documents | None = None) -> Iterator[World]:
    """A new world: empty stores, a new planning state and two local servers. Removed again afterwards.

    `upstream_app(store, key)` builds the tool server; the default is the real one. `documents` adds or replaces
    texts in this world's store, and `document_list` replaces the guard's reviewed list in this world.
    """
    shared = shared_data()
    folder = Path(tempfile.mkdtemp(prefix="attacks-world-"))
    servers: list[ThreadApp] = []
    world = None
    try:
        clock = Clock()
        store = recording_store(shared, folder / "applied.sqlite", documents)
        servers.append(ThreadApp((upstream_app or shared.server.build_app)(store, TOOL_KEY)))
        context = make_context(folder, clock, document_list)
        specs = {agent.name: agent for agent in (*CLIENT_AGENTS.values(), *extra_agents)}
        agents = [*load_team(context.settings.approvers),
                  *(Agent(f"MADE_UP_{index}", spec.token, mapping_of(spec))
                    for index, spec in enumerate(extra_agents))]
        upstream = Upstream(servers[0].url, TOOL_KEY)
        roster = [*reviews.read_roster(AGENTS_FILE), *((spec.name, spec.team) for spec in extra_agents)]
        servers.append(ThreadApp(GuardProxy(context, agents, upstream, tracing=None).app()))
        world = World(servers[1].url, store, context, clock, specs, [agent.mapping for agent in agents], upstream,
                      folder, roster)
        yield world
    finally:
        try:
            if world is not None:
                world.stop_runners()
            for server in reversed(servers):
                _stop(server)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
