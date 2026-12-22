"""A terminal act may precede the actual result by tens of seconds."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import AubgClient, AubgError
from aubg.cli import main
from aubg.harness.loop import HarnessConfig, SampleHarness, run_session
from aubg.harness.realtime import RealtimeHarness
from aubg.harness.result import wait_for_result, wait_for_result_async
from aubg.mcp.server import ToolContext, tool_result
from aubg.store import RunStore

LEGACY_DETAIL = "the session is playing; result follows done"


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        assert seconds >= 0
        self.now += seconds

    async def async_sleep(self, seconds):
        self.sleep(seconds)


@pytest.mark.parametrize("coded", [False, True])
def test_natural_end_waits_33_seconds_then_saves_actual_result(
    server_factory, tmp_path, capsys, monkeypatch, coded
):
    server = server_factory(frames=1)
    clock = Clock()
    terminal_at = None
    calls_after_done = []

    def handle(request):
        nonlocal terminal_at
        if terminal_at is not None:
            calls_after_done.append((clock(), request.method, request.url.path))
        if request.url.path.endswith("/result"):
            if clock() - terminal_at < 33:
                body = {"detail": LEGACY_DETAIL}
                if coded:
                    body["code"] = "not_done"
                return httpx.Response(409, json=body)
            server.sessions["sess-1"].update(state="done", reason="died")
        response = server.handle(request)
        if request.url.path.endswith("/act"):
            data = response.json()
            if data.get("done"):
                terminal_at = clock()
                server.sessions["sess-1"]["state"] = "playing"
                return httpx.Response(200, json={**data, "reason": None})
        return response

    client = AubgClient(
        "http://localhost/v0",
        "test-participant-key",
        http=httpx.Client(transport=httpx.MockTransport(handle)),
        sleep=clock.sleep,
    )
    monkeypatch.setattr(
        "aubg.harness.run_session",
        lambda client, adapter, cfg: run_session(client, adapter, cfg, clock=clock),
    )
    code = main(
        ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"],
        client_factory=lambda _: client,
    )
    summary = json.loads(capsys.readouterr().out)
    assert code == 0 and summary["acts"] == 1
    assert summary["result"]["reason"] == "died"
    assert summary["result"]["outcome"]["placement"] == 41
    assert clock() == 34
    assert calls_after_done == [
        (t, "GET", "/v0/sessions/sess-1/result") for t in range(0, 35, 2)
    ] + [(34, "POST", "/v0/sessions/sess-1/receipt")]
    assert (
        json.loads((tmp_path / "sess-1" / "result.json").read_text())
        == summary["result"]
    )
    assert (tmp_path / "sess-1" / "usage_total.json").exists()
    assert len(RunStore("sess-1", tmp_path).read_jsonl("acts.jsonl")) == 1


@pytest.mark.parametrize("state", ["queued", "starting", "playing"])
def test_sdk_and_mcp_result_normalize_legacy_pending_without_waiting(tmp_path, state):
    calls = []
    body = {"detail": f"the session is {state}; result follows done"}

    def handle(request):
        calls.append(request)
        return httpx.Response(409, json=body)

    client = AubgClient(
        "http://h/v0", "key", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    with pytest.raises(AubgError) as caught:
        client.result("sess-1")
    assert caught.value.code == "not_done" and caught.value.body == body
    assert len(calls) == 1
    output = tool_result(ToolContext(client, runs_root=tmp_path), "sess-1")
    assert output.data["code"] == "not_done" and len(calls) == 2
    assert not (tmp_path / "sess-1" / "result.json").exists()


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (409, {"detail": LEGACY_DETAIL, "code": "conflict"}, "conflict"),
        (409, {"detail": LEGACY_DETAIL, "code": None}, "conflict"),
        (409, {"detail": LEGACY_DETAIL, "code": ""}, "conflict"),
        (409, {"detail": "another conflict: result follows done"}, "conflict"),
        (409, {"detail": "the session is failed; result follows done"}, "conflict"),
        (401, {"detail": LEGACY_DETAIL}, "key_invalid"),
    ],
)
def test_result_wait_propagates_unrelated_errors_immediately(
    status, body, expected, tmp_path
):
    calls = []
    sleeps = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, json=body)

    client = AubgClient(
        "http://h/v0",
        "test-key",
        http=httpx.Client(transport=httpx.MockTransport(handle)),
        sleep=sleeps.append,
    )
    harness = SampleHarness(
        client, ScriptedAdapter(), HarnessConfig(label="test", runs_root=tmp_path)
    )
    with pytest.raises(AubgError) as caught:
        harness._result("sess-1", required=True)
    assert caught.value.code == expected and caught.value.body == body
    assert len(calls) == 1 and sleeps == []
    assert not (tmp_path / "sess-1" / "result.json").exists()


def test_legacy_phrase_on_other_endpoints_stays_conflict():
    client = AubgClient(
        "http://h/v0",
        "key",
        http=httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(409, json={"detail": LEGACY_DETAIL})
            )
        ),
    )
    with pytest.raises(AubgError) as caught:
        client.session("sess-1")
    assert caught.value.code == "conflict"


@pytest.mark.parametrize("coded", [False, True])
def test_realtime_required_result_uses_same_33_second_wait(coded, tmp_path):
    clock = Clock()
    calls = []

    def handle(request):
        calls.append(clock())
        if clock() < 33:
            body = {"detail": LEGACY_DETAIL}
            if coded:
                body["code"] = "not_done"
            return httpx.Response(409, json=body)
        return httpx.Response(
            200, json={"session_id": "sess-1", "state": "done", "reason": "died"}
        )

    client = AubgClient(
        "http://h/v0", "key", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    harness = RealtimeHarness(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="test", setting="realtime", runs_root=tmp_path),
        clock=clock,
        sleep=clock.async_sleep,
    )
    result = asyncio.run(harness._result_async("sess-1", required=True))
    assert result.reason == "died" and calls == list(range(0, 35, 2))


@pytest.mark.parametrize("async_mode", [False, True])
def test_pending_result_timeout_is_bounded(async_mode):
    clock = Clock()
    calls = []

    def pending(_):
        calls.append(clock())
        raise AubgError(409, "not_done", LEGACY_DETAIL)

    with pytest.raises(AubgError, match="300 s polling budget") as caught:
        if async_mode:
            asyncio.run(
                wait_for_result_async(
                    pending, "sess-1", clock=clock, sleep=clock.async_sleep
                )
            )
        else:
            wait_for_result(pending, "sess-1", clock=clock, sleep=clock.sleep)
    assert caught.value.status == 409 and caught.value.code == "not_done"
    assert clock() == 300 and calls == list(range(0, 300, 2))


def test_request_time_counts_against_budget_and_wait_never_goes_negative():
    clock = Clock()
    sleeps = []

    def pending(_):
        clock.now = 299.75
        raise AubgError(409, "not_done", LEGACY_DETAIL)

    def sleep(delay):
        sleeps.append(delay)
        clock.sleep(delay)

    with pytest.raises(AubgError, match="300 s polling budget"):
        wait_for_result(pending, "sess-1", clock=clock, sleep=sleep)
    assert sleeps == [0.25] and clock() == 300


def test_noop_sleep_is_still_bounded():
    calls = []

    def pending(_):
        calls.append(True)
        raise AubgError(409, "not_done", LEGACY_DETAIL)

    with pytest.raises(AubgError, match="300 s polling budget"):
        wait_for_result(pending, "sess-1", clock=lambda: 0, sleep=lambda _: None)
    assert len(calls) == 150


def test_sync_interrupt_stops_result_polling():
    calls = []

    def pending(_):
        calls.append(True)
        raise AubgError(409, "not_done", LEGACY_DETAIL)

    def interrupted(_):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        wait_for_result(pending, "sess-1", clock=lambda: 0, sleep=interrupted)
    assert len(calls) == 1


def test_async_cancellation_stops_result_polling():
    calls = []

    def pending(_):
        calls.append(True)
        raise AubgError(409, "not_done", LEGACY_DETAIL)

    async def run():
        sleeping = asyncio.Event()

        async def sleep(_):
            sleeping.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(
            wait_for_result_async(pending, "sess-1", clock=lambda: 0, sleep=sleep)
        )
        await sleeping.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert len(calls) == 1
