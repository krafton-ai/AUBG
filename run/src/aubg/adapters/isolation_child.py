"""Namespace-local TCP to Unix bridge; run as a standalone standard-library script."""

from __future__ import annotations

import os
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading


class Bridge(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.connect("/run/agent-egress.sock")
                while True:
                    ready, _, _ = select.select([self.request, upstream], [], [], 300)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        target = upstream if source is self.request else self.request
                        target.sendall(data)
        except OSError:
            return


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    with Server(("127.0.0.1", 43117), Bridge) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        child = subprocess.Popen(sys.argv[1:], env=dict(os.environ))
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda number, frame: child.send_signal(number))
        return child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
