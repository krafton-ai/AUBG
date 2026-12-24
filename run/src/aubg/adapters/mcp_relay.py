"""Relay one stdio MCP connection to a Unix socket (the agent CLI adapters' tools).

The agent CLI (Claude Code, Antigravity) starts this file as its ``aubg`` MCP
server: it reads the agent's JSON-RPC lines on stdin and writes the answers on
stdout. The adapter process listens on the socket and serves the protocol
there, so the harness's tool calls reach the harness. Standard library only: it
runs as a plain script (``python -I mcp_relay.py <socket>``), without importing
the client package. On Windows, where Python has no Unix socket, it is started as
``python -I mcp_relay.py --port-file <file>``: the file holds the adapter's port on this
computer and the game's secret, which goes first. Neither is on the command line.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading

PORT_FILE = "--port-file"


def _connect(argv: list[str]) -> socket.socket:
    if argv[0] != PORT_FILE:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.connect(argv[0])
        return conn
    with open(argv[1], encoding="utf-8") as f:
        where = json.load(f)
    conn = socket.create_connection(("127.0.0.1", int(where["port"])), timeout=10)
    conn.settimeout(None)
    conn.sendall(where["secret"].encode() + b"\n")
    return conn


def _to_stdout(conn: socket.socket) -> None:
    out = sys.stdout.buffer
    while True:
        try:
            data = conn.recv(65536)
        except OSError:
            break
        if not data:
            break
        out.write(data)
        out.flush()
    # The adapter closed the socket: the game is over, so this server is too.
    os._exit(0)


def main(argv: list[str]) -> int:
    if len(argv) != (2 if argv[:1] == [PORT_FILE] else 1):
        sys.stderr.write("usage: mcp_relay.py [--port-file] <path>\n")
        return 2
    try:
        conn = _connect(argv)
    except OSError as exc:
        sys.stderr.write(f"mcp_relay: cannot reach {argv[-1]}: {exc}\n")
        return 1
    reader = threading.Thread(target=_to_stdout, args=(conn,), daemon=True)
    reader.start()
    try:
        for line in sys.stdin.buffer:
            conn.sendall(line)
    except OSError:
        pass
    try:
        conn.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    reader.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
