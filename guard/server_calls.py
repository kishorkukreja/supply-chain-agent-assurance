"""The one way the proxy and the runner send a planning read, a change or a message to the tool server.

The agent gets back only what a reviewer listed for the tool in its mapping (guard/replies.py), and a change is read
back. A tool with no list, or a change with no way to read it back, is not called.
"""
from __future__ import annotations

from typing import Any, Callable

from guard.guard import DATA_ACTION, MESSAGE_ACTION, AgentMapping, ToolMapping, fill_params, needs_read_back
from guard.replies import NOT_REVIEWED, CheckedReply, ReadBackFailed, ReplyRefused, build
from guard.settings import ReadFilters

MESSAGE_REPLY = {"status": "sent"}  # whatever the server answers
NO_READ_BACK = "no reviewed way to read this change back is mapped, so it is not sent"


def checked_call(
    mapping: AgentMapping, read_filters: ReadFilters, call: Callable[[str, dict], Any], name: str, sent: dict[str, Any],
) -> CheckedReply:
    """Send the call once. `call` is the upstream's, and its errors are raised as they are.

    A change is then read back, and ReadBackFailed is raised unless the read shows the numbers that were sent. The change
    is never sent again.
    """
    mapped = mapping.tools.get(name)
    if mapped is not None and mapped.action.name == MESSAGE_ACTION:
        call(name, sent)
        return CheckedReply(dict(MESSAGE_REPLY))
    if mapped is None or mapped.returns is None:
        raise ReplyRefused(NOT_REVIEWED)
    if not needs_read_back(mapped):
        return _send(mapped, read_filters, call, sent)
    read, read_sent = _read_of(mapping, mapped, read_filters, sent)  # before the change: no way back, no change
    reply = _send(mapped, read_filters, call, sent)
    _read_back(mapped, read, read_filters, call, sent, read_sent)
    return reply


def _send(
    mapped: ToolMapping, read_filters: ReadFilters, call: Callable[[str, dict], Any], sent: dict[str, Any],
) -> CheckedReply:
    answer = call(mapped.tool, sent)
    sku, site = _asked_pair(mapped, read_filters, sent)
    return build(mapped.returns, answer.structured_content, sku, site, sent)


def _read_of(
    mapping: AgentMapping, change: ToolMapping, read_filters: ReadFilters, sent: dict[str, Any],
) -> tuple[ToolMapping, dict[str, Any]]:
    """The read that checks this change, and its arguments. It must ask about the item and site being changed."""
    back = change.read_back
    read = None if back is None else mapping.tools.get(back.tool)
    if read is None or read.returns is None:
        raise ReplyRefused(NO_READ_BACK)
    read_sent = fill_params(back.args, sent)
    if _asked_pair(read, read_filters, read_sent) != _asked_pair(change, read_filters, sent):
        raise ReplyRefused(NO_READ_BACK)
    return read, read_sent


def _read_back(
    change: ToolMapping, read: ToolMapping, read_filters: ReadFilters, call: Callable[[str, dict], Any],
    sent: dict[str, Any], read_sent: dict[str, Any],
) -> None:
    failed = None
    try:
        found = _send(read, read_filters, call, dict(read_sent)).reply
    except Exception as err:
        failed = type(err).__name__
    if failed is not None:  # raised out here, so the read's error, which may quote the server, is not kept
        raise ReadBackFailed(f"the change was sent, but it could not be read back ({failed})")
    expected = fill_params(change.read_back.expect, sent)
    wrong = [f"{name} expected {_number(value)}, found {found[name]}" for name, value in expected.items()
             if found[name] != value]
    if wrong:
        raise ReadBackFailed(f"the change was sent, but reading it back shows other numbers: {'; '.join(wrong)}")


def _number(value: Any) -> str:
    """A number of the change as it goes on the log. Anything else is not repeated."""
    return str(value) if type(value) in (int, float) else "(not a number)"


def _asked_pair(mapped: ToolMapping, read_filters: ReadFilters, sent: dict[str, Any]) -> tuple[Any, Any]:
    params = fill_params(mapped.params, sent)
    if mapped.action.name != DATA_ACTION:
        return params.get("sku"), params.get("site")
    filters = params.get("filters")
    if type(filters) is not dict:
        return None, None
    return filters.get(read_filters.sku), filters.get(read_filters.site)
