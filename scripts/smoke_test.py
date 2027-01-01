#!/usr/bin/env python3
"""Start each stdio server in manifest.json and check it answers.

For every server: initialize, tools/list, then one tools/call where a canned
request exists (math: sum of squares via a comprehension, time: current_date).
transcript and the image servers are only listed, because their calls need the
network (and yt-dlp / an API key). Exits 1 on the first failure.

    python scripts/smoke_test.py
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CALLS = {
    # third item, when present, must appear in the tool's text result
    "math": ("calc", {"expression": "sum([k*k for k in range(1, 11)])"}, "385"),
    "time": ("current_date", {}),
}


def rpc(proc, msg):
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()


def recv(proc):
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError("the server closed stdout")
    return json.loads(line)


def check(name, spec, python):
    proc = subprocess.Popen([python, str(ROOT / spec["script"])],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    try:
        rpc(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "smoke-test", "version": "1"}}})
        init = recv(proc)
        if "result" not in init:
            raise RuntimeError(f"initialize: {init}")
        rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        listed = recv(proc)
        tools = [t["name"] for t in listed["result"]["tools"]]
        print(f"{name}: tools {tools}")
        if name in CALLS:
            call = CALLS[name]
            tool, args = call[0], call[1]
            rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}})
            called = recv(proc)
            text = called["result"]["content"][0]["text"]
            if called["result"].get("isError"):
                raise RuntimeError(f"{name}: {tool} failed: {text}")
            if len(call) > 2 and call[2] not in text:
                raise RuntimeError(f"{name}: {tool} -> {text!r}, expected {call[2]!r}")
            print(f"{name}: {tool} -> {text.splitlines()[0]}")
        return True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    failed = 0
    for name, spec in manifest["servers"].items():
        if spec.get("transport", "stdio") != "stdio":
            print(f"{name}: skipped (HTTP)")
            continue
        try:
            check(name, spec, sys.executable)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"{name}: FAILED: {exc}", file=sys.stderr)
    print("ok" if not failed else f"{failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
