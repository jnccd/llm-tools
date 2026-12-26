#!/usr/bin/env python3
"""A tiny MCP server that tells the model the date and time.

Why: the model has no clock - anything it says about "today" is a guess from
training. This exposes one tool, `current_date`, which returns the real local
date/time (with timezone and weekday) and the UTC time.

Transport: MCP stdio - one JSON-RPC 2.0 message per line on stdin/stdout.
Nothing but JSON may go to stdout; diagnostics go to stderr.
"""
import datetime
import json
import sys

PROTOCOL = "2025-06-18"
SERVER = {"name": "llm-tools-time", "version": "1.0.0"}

TOOLS = [
    {
        "name": "current_date",
        "description": ("Return the current date and time on this computer: local time with its "
                        "timezone and weekday, the UTC time, and the Unix timestamp. Use this "
                        "whenever the answer depends on today's date, the day of the week, the "
                        "current year, or how much time has passed - the model has no clock of "
                        "its own and must not guess the date."),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": True,
            "idempotentHint": False,
        },
    },
]


def describe() -> str:
    local = datetime.datetime.now(datetime.datetime.now().astimezone().tzinfo)
    zone = local.tzname() or "local"
    return (
        f"Local: {local.strftime('%A, %d %B %Y, %H:%M:%S %Z')} ({zone})\n"
        f"ISO:   {local.isoformat(timespec='seconds')}\n"
        f"UTC:   {local.astimezone(datetime.timezone.utc).strftime('%A, %d %B %Y, %H:%M:%S')} UTC\n"
        f"Unix:  {int(local.timestamp())}\n"
    )


def handle(msg):
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL, "capabilities": {"tools": {}}, "serverInfo": SERVER}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") != "current_date":
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}}
        try:
            text = describe()
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}]}}
        except Exception as exc:  # noqa: BLE001 - report to the model, never crash
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"error: {exc}"}], "isError": True}}
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def main():
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            print("[llm-tools-time] ignoring a line that is not JSON", file=sys.stderr, flush=True)
            continue
        try:
            reply = handle(msg)
        except Exception as exc:  # noqa: BLE001
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32603, "message": str(exc)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
