"""Progress is terminal-only; retries and game ownership stay unchanged."""

from __future__ import annotations

import io
import json
import logging
import threading
from types import SimpleNamespace

import httpx
import pytest

from aubg import progress
from aubg.api import AubgClient, AubgError
from aubg.cli import main
from aubg.mcp.server import ToolContext, tool_start_match


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def terminal(monkeypatch):
    """Run heartbeat ticks explicitly, never sleep or start a real thread."""
    clock = Clock()
    sink = io.StringIO()
    instances = []

    class Event:
        stopped = False
        ticks = 0

        def set(self):
            self.stopped = True

        def wait(self, delay):
            if self.stopped or not self.ticks:
                return True
            self.ticks -= 1
            clock.advance(delay)
            return False

    class Thread:
        started = joined = False

        def __init__(self, **kwargs):
            pass

        def start(self):
            self.started = True

        def join(self):
            assert instances[-1].stop.stopped
            self.joined = True

    monkeypatch.setattr(
        progress, "threading", SimpleNamespace(Event=Event, Thread=Thread)
    )

    def factory():
        handler = progress.PlayProgress(clock=clock, stream=sink)
        instances.append(handler)
        return handler

    monkeypatch.setattr("aubg.cli.PlayProgress", factory)
    return SimpleNamespace(clock=clock, sink=sink, instances=instances, factory=factory)


def play(client, tmp_path, *extra):
    return main(
        ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted", *extra],
        client_factory=lambda args: client,
    )


def test_cold_start_reports_before_request_and_during_held_request(
    terminal, server, tmp_path, capsys
):
    bodies = []
    sleeps = []
    empty = False

    def handler(request):
        nonlocal empty
        if request.method == "POST" and request.url.path == "/v0/sessions":
            assert "waiting for the start response" in terminal.sink.getvalue()
            bodies.append(request.content)
            if len(bodies) <= 3:
                # Four heartbeat ticks while this request has not returned.
                reporter = terminal.instances[-1]
                reporter.stop.ticks = 4
                reporter._heartbeat()
                terminal.clock.advance(10)
                return httpx.Response(
                    503,
                    json={
                        "code": "unavailable",
                        "detail": "your game machine is starting (a few minutes)",
                        "opaque": "PAYLOAD_SECRET",
                    },
                    headers={"Retry-After": "20"},
                )
        if request.url.path.endswith("/observation") and not empty:
            empty = True
            return httpx.Response(200, json={"waiting": False, "state": "playing"})
        return server.handle(request)

    def sleep(delay):
        sleeps.append(delay)
        terminal.clock.advance(delay)

    client = AubgClient(
        "http://localhost/v0",
        "test-participant-key",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleep,
    )
    assert play(client, tmp_path) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["acts"] == 3
    text = terminal.sink.getvalue()
    assert "[aubg 0:30] Waiting for the start response." in text
    assert "[aubg 2:00] Waiting for the start response." in text
    assert "[aubg 2:10] Start attempt 1/5 failed: HTTP 503" in text
    assert "[aubg 4:40] Start attempt 2/5 failed: HTTP 503" in text
    assert "[aubg 7:10] Start attempt 3/5 failed: HTTP 503" in text
    assert text.count("Retrying in 20 s.") == 3
    assert sleeps == [20, 20, 20]
    assert len(set(bodies)) == 1
    assert "Game sess-1 returned state queued; waiting for the first frame." in text
    assert "Waiting for the first frame. Server state: playing." in text
    assert text.count("First frame received.") == 1
    assert "Act 3 completed." in text and "Waiting for the result." in text
    assert all(
        secret not in text
        for secret in ("test-participant-key", "PAYLOAD_SECRET", "http://")
    )
    reporter = terminal.instances[-1]
    assert reporter.worker.started and reporter.worker.joined and reporter.stop.stopped
    assert reporter not in progress.logger.handlers


@pytest.mark.parametrize(
    "retry_after, expected", [("7", 7), ("99", 60), ("-2", 0), ("bad", 1)]
)
def test_start_retry_reports_actual_delay_and_safe_detail(
    terminal, retry_after, expected
):
    attempts = []
    sleeps = []

    def handler(request):
        attempts.append(request)
        return httpx.Response(
            429,
            json={
                "detail": "slow AUTH_SECRET HTTPS://media.invalid/?signed=SECRET https://media.invalid/?signed=SECOND"
            },
            headers={"Retry-After": retry_after},
        )

    client = AubgClient(
        "http://localhost/v0",
        "AUTH_SECRET",
        max_retries=2,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=sleeps.append,
    )
    client._me_checked = True
    with terminal.factory(), pytest.raises(AubgError):
        client.start("label")
    text = terminal.sink.getvalue()
    assert f"Retrying in {expected:g} s." in text
    assert text.count("Retrying") == 1 and len(attempts) == 2
    assert sleeps == [expected]
    assert "AUTH_SECRET" not in text and "signed=SECRET" not in text
    assert "signed=SECOND" not in text and "https://" not in text.lower()


def test_transport_error_does_not_log_exception_or_change_error_json(
    terminal, tmp_path, capsys
):
    def handler(request):
        raise httpx.ConnectError("OPAQUE_TRANSPORT_SECRET", request=request)

    client = AubgClient(
        "http://localhost/v0",
        "key",
        max_retries=2,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=lambda _: None,
    )
    client._me_checked = True
    assert play(client, tmp_path) == 1
    assert json.loads(capsys.readouterr().out) == {
        "ok": False,
        "status": 0,
        "code": "connection_error",
        "detail": "OPAQUE_TRANSPORT_SECRET",
    }
    text = terminal.sink.getvalue()
    assert "connection failed. Retrying in 1 s." in text
    assert "OPAQUE_TRANSPORT_SECRET" not in text
    assert "returned state" not in text
    assert terminal.instances[-1].worker.joined


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_progress_cleanup_on_every_exit(terminal, client, tmp_path, monkeypatch, error):
    handlers = list(progress.logger.handlers)
    root = logging.getLogger()
    root_state = (root.level, list(root.handlers))

    def fail(**kwargs):
        raise error()

    monkeypatch.setattr("aubg.adapters.get_adapter", lambda *a, **kw: fail(**kw))
    with pytest.raises(error):
        play(client, tmp_path)
    reporter = terminal.instances[-1]
    assert reporter.stop.stopped and reporter.worker.joined
    assert progress.logger.handlers == handlers
    assert (root.level, root.handlers) == root_state


def test_heartbeat_follows_latest_phase_and_elapsed(terminal):
    with terminal.factory() as reporter:
        terminal.clock.advance(17)
        progress.report(
            "Waiting for the first frame.", phase="Waiting for the first frame."
        )
        reporter.stop.ticks = 2
        reporter._heartbeat()
        progress.report("Waiting for the result.", phase="Waiting for the result.")
        reporter.stop.ticks = 1
        reporter._heartbeat()
    text = terminal.sink.getvalue()
    assert "[aubg 0:47] Waiting for the first frame." in text
    assert "[aubg 1:47] Waiting for the result." in text
    assert "ETA" not in text


def test_real_worker_is_stopped_and_joined_on_interrupt(monkeypatch):
    entered = threading.Event()
    stopped = threading.Event()

    class ControlledEvent:
        def wait(self, delay):
            assert delay == 30.0
            entered.set()
            return stopped.wait(2.0)

        def set(self):
            stopped.set()

    # Exercise a real worker, but wake it by event rather than waiting 30 seconds.
    monkeypatch.setattr(
        progress,
        "threading",
        SimpleNamespace(Event=ControlledEvent, Thread=threading.Thread),
    )
    reporter = progress.PlayProgress(stream=io.StringIO())
    with pytest.raises(KeyboardInterrupt), reporter:
        assert entered.wait(2.0)
        assert reporter.worker.is_alive()
        raise KeyboardInterrupt()
    assert stopped.is_set()
    assert not reporter.worker.is_alive()
    assert reporter not in progress.logger.handlers


def test_sdk_mcp_and_other_commands_stay_silent(
    terminal, client, server, tmp_path, capsys
):
    # No CLI play handler, even if an embedding app configures root logging.
    root_sink = io.StringIO()
    handler = logging.StreamHandler(root_sink)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        server.inject = [503]
        client.me()
        tool_start_match(ToolContext(client, runs_root=tmp_path), "model + harness")
        assert main(["me"], client_factory=lambda _: client) == 0
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    out = capsys.readouterr()
    assert json.loads(out.out)["name"] == "tester"
    assert out.err == "" and terminal.sink.getvalue() == ""
    assert "Requesting a game" not in root_sink.getvalue()
    assert "Retrying" not in root_sink.getvalue()
    assert terminal.instances == []


def test_explicit_resume_and_repeated_commands_do_not_duplicate_output(
    terminal, client, tmp_path, capsys
):
    sid = client.start("original").session_id
    assert play(client, tmp_path, "--session", sid) == 0
    json.loads(capsys.readouterr().out)
    text = terminal.sink.getvalue()
    assert f"Resuming game {sid}" in text and "Requesting a game" not in text
    assert play(client, tmp_path) == 0
    json.loads(capsys.readouterr().out)
    assert terminal.sink.getvalue().count("Preparing to play.") == 2
    assert all(
        r.worker.joined and r not in progress.logger.handlers
        for r in terminal.instances
    )


def test_repeated_model_failures_are_counted_not_silent(monkeypatch, tmp_path):
    from aubg.adapters.base import AdapterError
    from aubg.harness import loop

    said: list[str] = []
    monkeypatch.setattr(loop, "report", lambda text, *a, **_: said.append(text % a))

    class Bare:
        _adapter_errors: set[str] = set()
        _model_failures = 0

    for _ in range(9):
        loop.SampleHarness._model_failed(Bare, AdapterError("refused"))  # type: ignore[arg-type]
    assert said == [
        "Model call failed: refused",
        *(f"Model calls failed so far: {n}. Last: refused" for n in (2, 4, 8)),
    ]
