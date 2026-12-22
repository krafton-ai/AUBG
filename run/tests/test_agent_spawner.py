"""Agent processes start from one long-lived thread (``agent_cli.popen``).

``bwrap --die-with-parent`` sets PR_SET_PDEATHSIG (SIGKILL), which Linux sends
when the *thread* that started the process ends. The real-time harness runs
each agent turn on a thread of its own, so an agent started in a turn died as
that turn ended (2026-12-10 trial rows r14 and r14b)."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from aubg.adapters import agent_cli
from aubg.adapters.agent_cli import popen, spawner_thread

ADAPTERS = Path(agent_cli.__file__).parent


def _in_thread(fn):
    """``fn()`` in a short-lived thread, which has ended when this returns."""
    box: list = []
    t = threading.Thread(target=lambda: box.append(fn()))
    t.start()
    t.join()
    assert not t.is_alive()
    return box[0]


def test_popen_runs_on_the_spawner_thread_whichever_thread_calls_it(monkeypatch):
    seen: list[threading.Thread] = []

    class FakePopen:
        def __init__(self, args, **kwargs):
            seen.append(threading.current_thread())
            self.args = args
            self.kwargs = kwargs

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    a = _in_thread(lambda: popen(["a"], cwd="/x"))
    b = _in_thread(lambda: popen(["b"]))
    c = popen(["c"])
    assert (a.args, a.kwargs, b.args, c.args) == (["a"], {"cwd": "/x"}, ["b"], ["c"])
    spawner = spawner_thread()
    assert seen == [spawner, spawner, spawner]
    assert spawner.is_alive() and spawner.name == "aubg-agent-spawn"


def test_an_error_in_a_spawn_is_raised_in_the_caller_and_the_spawner_lives_on():
    spawner = spawner_thread()
    errors: list[OSError] = []

    def start_missing() -> None:
        try:
            popen(["/nonexistent/aubg-agent"])
        except FileNotFoundError as exc:
            errors.append(exc)

    _in_thread(lambda: start_missing())
    assert len(errors) == 1
    assert spawner_thread() is spawner and spawner.is_alive()
    proc = popen([sys.executable, "-c", "pass"])
    assert proc.wait(timeout=30) == 0


def test_no_adapter_starts_a_process_except_through_popen():
    """Every agent process (and its bwrap) starts through ``agent_cli.popen``."""
    found = [
        p.name
        for p in sorted(ADAPTERS.glob("*.py"))
        # The standalone namespace child starts its CLI from its main thread,
        # after the host-side bwrap was launched through agent_cli.popen.
        if p.name not in {"agent_cli.py", "isolation_child.py"}
        and "Popen(" in p.read_text("utf-8")
    ]
    assert found == []


HELPER = r"""
import ctypes, subprocess, sys, threading
from aubg.adapters.agent_cli import popen

mode, marker = sys.argv[1], sys.argv[2]


def pdeathsig():  # as bwrap --die-with-parent sets on itself
    ctypes.CDLL(None, use_errno=True).prctl(1, 9, 0, 0, 0)


start = popen if mode == "spawner" else subprocess.Popen
box = []
t = threading.Thread(target=lambda: box.append(start(
    [sys.executable, "-c", "import time; time.sleep(60)  # " + marker],
    stdin=subprocess.DEVNULL, preexec_fn=pdeathsig)))
t.start()
t.join()
try:
    box[0].wait(timeout=1)
    print("dead", box[0].returncode)
except subprocess.TimeoutExpired:
    print("alive", box[0].pid)
"""


def _gone(pid: int, marker: str) -> bool:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return marker.encode() not in cmd or stat.rsplit(")", 1)[1].split()[0] == "Z"


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="PR_SET_PDEATHSIG is Linux only"
)
def test_a_pdeathsig_child_outlives_its_calling_thread_and_dies_with_the_process():
    def run(mode: str) -> tuple[str, str, str]:
        marker = uuid.uuid4().hex
        out = subprocess.run(
            [sys.executable, "-c", HELPER, mode, marker],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout.split()
        return out[0], out[1], marker

    # The kernel rule itself: started from a thread that ends, it is killed.
    assert run("direct")[:2] == ("dead", "-9")
    # Through the spawner it lives on after its calling thread ends ...
    state, pid, marker = run("spawner")
    assert state == "alive"
    # ... and dies when the process that started it has exited.
    deadline = time.monotonic() + 5
    while not _gone(int(pid), marker) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _gone(int(pid), marker)
