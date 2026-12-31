"""Compact MCP response framing and byte accounting."""

import json
from contextvars import ContextVar

MAX_RESPONSE = 12 * 1024
MIN_RESPONSE = 512
FORMAT = "some-vault-some-mcp/format"
response_overhead = ContextVar("response_overhead", default=0)
rpc_request_id = ContextVar("rpc_request_id", default=0)
server_meta = ContextVar("server_meta", default=None)


def json_text(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def wire_result(text, kind=None, uri=None, *, is_error=False):
    if uri is None:
        wire = {"content": [{"type": "text", "text": text}], "isError": is_error or kind == "error"}
        item = wire
    else:
        item = {"uri": uri, "mimeType": "text/plain", "text": text}
        wire = {"contents": [item]}
    if kind:
        item["_meta"] = {FORMAT: kind}
    # The SDK adds these fields after dispatch only on modern connections.
    if meta := server_meta.get():
        wire.setdefault("_meta", {}).update(meta)
        wire["resultType"] = "complete"
        if uri is not None:
            wire.update(ttlMs=0, cacheScope="private")
    return wire


def wire_size(text, kind=None, uri=None):
    return len(json_text(wire_result(text, kind, uri)).encode()) + response_overhead.get()


def fits(payload: dict, budget: int = MAX_RESPONSE) -> bool:
    return wire_size(json_text(payload)) <= budget
