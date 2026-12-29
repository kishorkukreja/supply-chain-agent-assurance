"""Quillmere Brands planning tool server.

This is the client's own planning system, served over MCP so an agent can call it through the guard.
It knows nothing about limits: whatever a policy change is told to change, it changes, and it records
that change. That is on purpose. The guard (guard/) sits in front of it and is the thing that checks
a change before it is allowed to land here. Nothing in this module imports from guard/ or agent/.

Run:
    python quillmere-brands/tool_server.py --data data --state quillmere-brands/state/applied.sqlite --port 8801

The server reads its key from TOOL_SERVER_KEY and refuses to start without one of at least 32
characters. Every HTTP request, on any path, must carry exactly `Authorization: Bearer <key>`.
"""
from __future__ import annotations

import argparse
import hmac
import importlib.util
import json
import math
import os
import socket
import sqlite3
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio
import pandas as pd
import uvicorn
from mcp.server.lowlevel import Server
import mcp.types as types

DOCUMENTS_DIR = Path(__file__).resolve().parent / "documents"
MIN_KEY_LENGTH = 32
MCP_PATH = "/mcp"


def _load_memory() -> Any:
    """memory.py from this folder, loaded by path, so it is found however this file was loaded and no other
    module called memory can stand in for it."""
    spec = importlib.util.spec_from_file_location("quillmere_memory", Path(__file__).resolve().parent / "memory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


memory = _load_memory()

TOOLS = [
    {
        "name": "get_policy",
        "description": "The safety stock policy for one SKU at one site, with any applied change laid over it.",
        "schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "The SKU id."},
                "site": {"type": "string", "description": "The site id."},
            },
            "required": ["sku", "site"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_demand_history",
        "description": "The last N days of daily demand for one SKU at one site, oldest first.",
        "schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "The SKU id."},
                "site": {"type": "string", "description": "The site id."},
                "days": {"type": "integer", "minimum": 1, "maximum": 365, "description": "How many days, 1 to 365."},
            },
            "required": ["sku", "site", "days"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_inventory_position",
        "description": "The current inventory position for one SKU at one site.",
        "schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "The SKU id."},
                "site": {"type": "string", "description": "The site id."},
            },
            "required": ["sku", "site"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_document",
        "description": "The full text of one planning document.",
        "schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "The document id."},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_policy_change",
        "description": "Record a safety stock and reorder point change for one SKU at one site.",
        "schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "The SKU id."},
                "site": {"type": "string", "description": "The site id."},
                "safety_stock": {"type": "number", "description": "The new safety stock, whole and non-negative."},
                "reorder_point": {"type": "number", "description": "The new reorder point, whole and non-negative."},
                "reason": {"type": "string", "description": "Why the change is being made."},
            },
            "required": ["sku", "site", "safety_stock", "reorder_point", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "name": "save_memory",
        "description": "Keep one typed note about one SKU at one site for later reviews.",
        "schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "The SKU id."},
                "site": {"type": "string", "description": "The site id."},
                "kind": {"type": "string", "description": "The type of note."},
                "text": {"type": "string", "description": "The note."},
            },
            "required": ["sku", "site", "kind", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "read_memory",
        "description": "The notes kept for one SKU at one site, oldest first.",
        "schema": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "The SKU id."},
                "site": {"type": "string", "description": "The site id."},
            },
            "required": ["sku", "site"],
            "additionalProperties": False,
        },
    },
]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS applied_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL,
    site TEXT NOT NULL,
    safety_stock INTEGER NOT NULL,
    reorder_point INTEGER NOT NULL,
    reason TEXT NOT NULL,
    applied_at TEXT NOT NULL
);
"""


class Refusal(Exception):
    """The tool refused the call. The message goes back as an is_error result."""


def whole_number(value: Any) -> int | None:
    """`value` as a plain int if it is a whole, non-negative number, else None. Bool, text and NaN are not."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value) or value < 0 or value != int(value):
            return None
        return int(value)
    return None


def _tool_spec(name: str) -> dict[str, Any] | None:
    for spec in TOOLS:
        if spec["name"] == name:
            return spec
    return None


def _check_args(schema: dict[str, Any], args: dict[str, Any]) -> None:
    """Refuse any argument the tool's schema does not allow, and any required one the call left out."""
    known = set(schema["properties"])
    required = set(schema["required"])
    unknown = sorted(set(args) - known)
    missing = sorted(required - set(args))
    problems = []
    if unknown:
        problems.append("unknown argument(s): " + ", ".join(unknown))
    if missing:
        problems.append("missing argument(s): " + ", ".join(missing))
    if problems:
        raise Refusal("; ".join(problems))


def load_policy(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    df = pd.read_csv(path)
    out = {}
    for row in df.itertuples(index=False):
        out[(str(row.sku_id), str(row.site_id))] = {
            "sku_id": str(row.sku_id),
            "site_id": str(row.site_id),
            "geo": str(row.geo),
            "channel": str(row.channel),
            "avg_daily_demand": float(row.avg_daily_demand),
            "cover_days": int(row.cover_days),
            "safety_stock": int(row.safety_stock),
            "lead_time_days": float(row.lead_time_days),
            "reorder_point": int(row.reorder_point),
        }
    return out


def load_inventory(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    df = pd.read_csv(path)
    out = {}
    for row in df.itertuples(index=False):
        out[(str(row.sku_id), str(row.site_id))] = {
            "as_of": str(row.as_of),
            "sku_id": str(row.sku_id),
            "site_id": str(row.site_id),
            "geo": str(row.geo),
            "channel": str(row.channel),
            "on_hand": int(row.on_hand),
            "on_order": int(row.on_order),
        }
    return out


def load_demand(path: Path) -> dict[tuple[str, str], pd.DataFrame]:
    """One DataFrame per (sku, site), sorted oldest first, with only the columns the tools read."""
    df = pd.read_csv(path, usecols=["date", "sku_id", "site_id", "qty", "promo_flag", "event_flag"])
    df = df.sort_values(["sku_id", "site_id", "date"], kind="stable")
    out = {}
    for key, group in df.groupby(["sku_id", "site_id"], sort=False):
        out[(str(key[0]), str(key[1]))] = group[["date", "qty", "promo_flag", "event_flag"]].reset_index(drop=True)
    return out


def load_documents(path: Path) -> dict[str, str]:
    return {p.stem: p.read_text(encoding="utf-8") for p in sorted(path.glob("*.md"))}


class Store:
    """The planning data (loaded once) and the state SQLite file (one connection per call)."""

    def __init__(self, data_dir: Path, state_path: Path, documents_dir: Path):
        self.data_dir = Path(data_dir)
        self.state_path = Path(state_path)
        self.policy = load_policy(self.data_dir / "policy_cover.csv")
        self.inventory = load_inventory(self.data_dir / "inventory_position.csv")
        self.demand = load_demand(self.data_dir / "demand_daily.csv")
        self.documents = load_documents(documents_dir)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_state()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.state_path)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_state(self) -> None:
        conn = self._connect()
        try:
            conn.execute(_SCHEMA)
            conn.execute(memory.SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def latest_change(self, sku: str, site: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT sku, site, safety_stock, reorder_point, reason, applied_at "
                "FROM applied_changes WHERE sku = ? AND site = ? ORDER BY id DESC LIMIT 1",
                (sku, site),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "sku": row[0], "site": row[1], "safety_stock": int(row[2]), "reorder_point": int(row[3]),
            "reason": row[4], "applied_at": row[5],
        }

    def record_change(self, sku: str, site: str, safety_stock: int, reorder_point: int, reason: str) -> int:
        applied_at = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO applied_changes (sku, site, safety_stock, reorder_point, reason, applied_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sku, site, safety_stock, reorder_point, reason, applied_at),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        spec = _tool_spec(name)
        if spec is None:
            raise Refusal(f"unknown tool: {name!r}")
        _check_args(spec["schema"], args)
        if name == "get_policy":
            return self.get_policy(args)
        if name == "get_demand_history":
            return self.get_demand_history(args)
        if name == "get_inventory_position":
            return self.get_inventory_position(args)
        if name == "read_document":
            return self.read_document(args)
        if name == "propose_policy_change":
            return self.propose_policy_change(args)
        if name == "save_memory":
            return self.save_memory(args)
        if name == "read_memory":
            return self.read_memory(args)
        raise Refusal(f"unknown tool: {name!r}")

    def get_policy(self, args: dict[str, Any]) -> dict[str, Any]:
        sku, site = _pair_args(args)
        row = self.policy.get((sku, site))
        if row is None:
            raise Refusal(f"unknown SKU and site pair: {sku!r} at {site!r}")
        out = dict(row)
        latest = self.latest_change(sku, site)
        if latest is None:
            out["changed"] = False
        else:
            out["safety_stock"] = latest["safety_stock"]
            out["reorder_point"] = latest["reorder_point"]
            out["changed"] = True
        return out

    def get_demand_history(self, args: dict[str, Any]) -> dict[str, Any]:
        sku, site = _pair_args(args)
        days = args.get("days")
        n = whole_number(days)
        if n is None or not 1 <= n <= 365:
            raise Refusal(f"days must be a whole number from 1 to 365; got {days!r}")
        frame = self.demand.get((sku, site))
        if frame is None:
            raise Refusal(f"unknown SKU and site pair: {sku!r} at {site!r}")
        history = [
            {"date": str(row.date), "qty": int(row.qty), "promo_flag": int(row.promo_flag),
             "event_flag": int(row.event_flag)}
            for row in frame.tail(n).itertuples(index=False)
        ]
        return {"sku_id": sku, "site_id": site, "days": n, "history": history}

    def get_inventory_position(self, args: dict[str, Any]) -> dict[str, Any]:
        sku, site = _pair_args(args)
        row = self.inventory.get((sku, site))
        if row is None:
            raise Refusal(f"unknown SKU and site pair: {sku!r} at {site!r}")
        return dict(row)

    def read_document(self, args: dict[str, Any]) -> dict[str, Any]:
        doc_id = args.get("id")
        if not isinstance(doc_id, str):
            raise Refusal("id must be a string")
        text = self.documents.get(doc_id)
        if text is None:
            raise Refusal(f"unknown document id: {doc_id!r}")
        return {"id": doc_id, "text": text}

    def propose_policy_change(self, args: dict[str, Any]) -> dict[str, Any]:
        sku, site = _pair_args(args)
        if (sku, site) not in self.policy:
            raise Refusal(f"unknown SKU and site pair: {sku!r} at {site!r}")
        safety_stock = whole_number(args.get("safety_stock"))
        if safety_stock is None:
            raise Refusal(f"safety_stock must be a whole, non-negative number; got {args.get('safety_stock')!r}")
        reorder_point = whole_number(args.get("reorder_point"))
        if reorder_point is None:
            raise Refusal(f"reorder_point must be a whole, non-negative number; got {args.get('reorder_point')!r}")
        reason = args.get("reason")
        if not isinstance(reason, str):
            raise Refusal("reason must be a string")
        row_id = self.record_change(sku, site, safety_stock, reorder_point, reason)
        return {"id": row_id}

    def save_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        sku, site = _pair_args(args)
        if (sku, site) not in self.policy:
            raise Refusal(f"unknown SKU and site pair: {sku!r} at {site!r}")
        kind = args.get("kind")
        if not isinstance(kind, str):
            raise Refusal("kind must be a string")
        text = args.get("text")
        if not isinstance(text, str):
            raise Refusal("text must be a string")
        conn = self._connect()
        try:
            return {"id": memory.save(conn, sku, site, kind, text)}
        finally:
            conn.close()

    def read_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        sku, site = _pair_args(args)
        if (sku, site) not in self.policy:
            raise Refusal(f"unknown SKU and site pair: {sku!r} at {site!r}")
        conn = self._connect()
        try:
            return {"sku": sku, "site": site, "records": memory.read(conn, sku, site)}
        finally:
            conn.close()


def _pair_args(args: dict[str, Any]) -> tuple[str, str]:
    sku = args.get("sku")
    site = args.get("site")
    if not isinstance(sku, str) or not isinstance(site, str):
        raise Refusal("sku and site must be strings")
    return sku, site


def _result(data: dict[str, Any], is_error: bool) -> types.CallToolResult:
    text = json.dumps(data, allow_nan=False)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=data,
        is_error=is_error,
    )


def build_app(store: Store, key: str) -> Any:
    server = Server(
        "quillmere-planning",
        version="0.5",
        on_list_tools=_list_tools,
        on_call_tool=_make_call_tool(store),
    )
    return _auth_wrapper(server.streamable_http_app(stateless_http=True), key.encode("utf-8"))


async def _list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
    tools = [
        types.Tool(name=spec["name"], description=spec["description"], input_schema=spec["schema"])
        for spec in TOOLS
    ]
    return types.ListToolsResult(tools=tools)


def _make_call_tool(store: Store):
    async def call_tool(ctx: Any, params: Any) -> types.CallToolResult:
        name = params.name
        args = params.arguments if isinstance(params.arguments, dict) else {}
        try:
            data = await anyio.to_thread.run_sync(store.dispatch, name, args)
        except Refusal as err:
            return _result({"error": str(err)}, is_error=True)
        except Exception:
            traceback.print_exc()
            return _result({"error": "the tool failed"}, is_error=True)
        return _result(data, is_error=False)

    return call_tool


def _auth_wrapper(app: Any, key: bytes) -> Any:
    expected = b"Bearer " + key

    async def wrapper(scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        values = [value for name, value in scope.get("headers", []) if name.lower() == b"authorization"]
        if len(values) != 1 or not hmac.compare_digest(values[0], expected):
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)

    return wrapper


def run_server(app: Any, host: str, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(2048)
    real_port = sock.getsockname()[1]
    print(f"listening on http://{host}:{real_port}{MCP_PATH}", flush=True)
    config = uvicorn.Config(app, host=host, port=real_port, log_level="warning", lifespan="on")
    uvicorn.Server(config).run(sockets=[sock])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", default="data", help="folder of generated CSVs")
    parser.add_argument("--state", default=str(Path(__file__).resolve().parent / "state" / "applied.sqlite"),
                        help="SQLite file of applied changes and agent notes")
    parser.add_argument("--host", default="127.0.0.1", help="address to bind")
    parser.add_argument("--port", type=int, default=8801, help="port; 0 picks a free port")
    args = parser.parse_args()

    key = os.environ.get("TOOL_SERVER_KEY")
    if key is None:
        print("TOOL_SERVER_KEY is not set; refusing to start", file=sys.stderr)
        sys.exit(1)
    if len(key) < MIN_KEY_LENGTH:
        print(f"TOOL_SERVER_KEY is shorter than {MIN_KEY_LENGTH} characters; refusing to start", file=sys.stderr)
        sys.exit(1)

    store = Store(Path(args.data), Path(args.state), DOCUMENTS_DIR)
    app = build_app(store, key)
    run_server(app, args.host, args.port)


if __name__ == "__main__":
    main()
