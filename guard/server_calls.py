"""The one way the proxy and the runner send a planning read, a change or a message to the tool server.

The agent gets back only what a reviewer listed for the tool in its mapping (guard/replies.py). A tool with no list is
not called.
"""
from __future__ import annotations

from typing import Any, Callable

from guard.guard import DATA_ACTION, MESSAGE_ACTION, ToolMapping, fill_params
from guard.replies import NOT_REVIEWED, CheckedReply, ReplyRefused, build
from guard.settings import ReadFilters

MESSAGE_REPLY = {"status": "sent"}  # whatever the server answers


def checked_call(
    mapped: ToolMapping | None, read_filters: ReadFilters, call: Callable[[str, dict], Any], name: str,
    sent: dict[str, Any],
) -> CheckedReply:
    """Send the call once. `call` is the upstream's, and its errors are raised as they are."""
    if mapped is not None and mapped.action.name == MESSAGE_ACTION:
        call(name, sent)
        return CheckedReply(dict(MESSAGE_REPLY))
    if mapped is None or mapped.returns is None:
        raise ReplyRefused(NOT_REVIEWED)
    answer = call(name, sent)
    sku, site = _asked_pair(mapped, read_filters, sent)
    return build(mapped.returns, answer.structured_content, sku, site, sent)


def _asked_pair(mapped: ToolMapping, read_filters: ReadFilters, sent: dict[str, Any]) -> tuple[Any, Any]:
    params = fill_params(mapped.params, sent)
    if mapped.action.name != DATA_ACTION:
        return params.get("sku"), params.get("site")
    filters = params.get("filters")
    if type(filters) is not dict:
        return None, None
    return filters.get(read_filters.sku), filters.get(read_filters.site)
