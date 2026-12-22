"""A queued session waits out a gateway outage; a started one keeps its budget.

During a 3-minute server stop, queued sessions used up the client's five tries
(about 15 s) on their observation polls and were ended as crashes before they ever
started.
"""

from __future__ import annotations

import json

import httpx
import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import QUEUED_OUTAGE_BUDGET_S, AubgError
from aubg.harness.crash import HarnessCrashed, run_guarded
from aubg.harness.loop import HarnessConfig, SampleHarness
from aubg.wire.models import CrashReport, Observation, ObservationNone, SessionState

#: How far the fake clock moves for each request (a held observation poll).
PER_REQUEST_S = 20.0


class Outage:
    """The fake server behind a gateway that stops answering the session's
    ``GET``s once ``skip`` observations have been answered, for ``length_s`` of
    the fake clock (each request moves it :data:`PER_REQUEST_S`)."""

    def __init__(
        self,
        server,
        failure: int | str,
        *,
        skip: int = 0,
        length_s: float = float("inf"),
        code: str = "unavailable",
    ) -> None:
        self.server = server
        self.failure = failure
        self.code = code
        self.skip = skip
        self.length_s = length_s
        self.now = 0.0
        self.since: float | None = None
        self.failed: list[str] = []

    def clock(self) -> float:
        return self.now

    def _down(self, request: httpx.Request) -> bool:
        path = request.url.path
        if request.method != "GET" or "/sessions/" not in path:
            return False
        if path.endswith(("/result", "/me")) or "/files/" in path:
            return False
        if self.since is None:
            if not path.endswith("/observation"):
                return False
            if self.skip > 0:
                self.skip -= 1
                return False
            self.since = self.now
        return self.now - self.since < self.length_s

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.now += PER_REQUEST_S
        if self._down(request):
            self.failed.append(request.url.path.rsplit("/", 1)[-1])
            if self.failure == "connect":
                raise httpx.ConnectError("connection refused", request=request)
            return httpx.Response(
                int(self.failure), json={"code": self.code, "detail": "Bad Gateway"}
            )
        return self.server.handle(request)


def queued(server, make_client, outage: Outage, **kw):
    client = make_client(outage, clock=outage.clock, **kw)
    sid = client.start("m + h", client_token="tok-12345678").session_id
    return client, sid


def ends(server) -> list[dict]:
    return [
        json.loads(r.content) if r.content else {}
        for r in server.requests
        if r.url.path.endswith("/end")
    ]


@pytest.mark.parametrize("failure", [502, 503, 504, "connect"])
def test_a_queued_poll_waits_out_a_three_minute_outage(
    server, make_client, sleeps, failure
):
    outage = Outage(server, failure, length_s=180.0)
    client, sid = queued(server, make_client, outage)
    o = client.observe(sid, wait_s=60)
    assert isinstance(o, ObservationNone) and o.state is SessionState.queued
    assert len(outage.failed) > client.max_retries  # past the old five tries
    assert max(sleeps) <= 30.0  # capped backoff
    assert ends(server) == []
    assert server.sessions[sid]["state"] == "queued"


def test_leaving_the_queue_wait_holds_after_a_later_queued_answer(server, make_client):
    outage = Outage(server, 502, length_s=180.0)
    client, sid = queued(server, make_client, outage)
    client.leave_queue_wait(sid)
    assert client.session(sid).state is SessionState.queued  # still queued
    outage.since = outage.now  # now the gateway is down
    with pytest.raises(AubgError) as caught:
        client.session(sid)
    assert caught.value.status == 502 and not caught.value.queue_wait_timeout
    assert len(outage.failed) == client.max_retries


def test_a_queued_session_view_waits_out_an_outage_too(server, make_client):
    outage = Outage(server, 502, length_s=180.0)
    client, sid = queued(server, make_client, outage)
    outage.since = outage.now  # the outage is already on
    assert client.session(sid).state is SessionState.queued
    assert len(outage.failed) > client.max_retries


def test_the_wait_ends_after_its_budget_with_the_existing_crash_end(
    server, make_client, tmp_path
):
    outage = Outage(server, 502)
    client = make_client(outage, clock=outage.clock)
    h = SampleHarness(
        client, ScriptedAdapter(), HarnessConfig(label="q", runs_root=tmp_path)
    )
    with pytest.raises(HarnessCrashed) as caught:
        run_guarded(h)
    err = caught.value.__cause__
    assert isinstance(err, AubgError) and err.queue_wait_timeout
    assert err.status == 502 and "queue-wait timeout" in err.detail
    assert outage.now >= QUEUED_OUTAGE_BUDGET_S
    (end,) = ends(server)
    report = CrashReport.model_validate(end["crash"])
    assert (report.error, report.act) == ("AubgError", 0)
    assert "queue-wait timeout" in report.message
    # The crash path's own look at the session keeps the ordinary five tries:
    # the timed-out session is no longer treated as queued.
    after = outage.failed[outage.failed.index("observation") :]
    views = [name for name in after if name != "observation"]
    assert len(views) == client.max_retries


class ErrorThenOutage(Outage):
    """The queued poll fails with a 500 (it counts its tries), and every session
    view after it meets a gateway that is down."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self._down(request) and request.url.path.endswith("/observation"):
            self.now += PER_REQUEST_S
            self.failed.append("observation")
            return httpx.Response(500, json={"code": "internal", "detail": "boom"})
        return super().handle(request)


def test_a_crash_for_another_reason_ends_without_the_queue_wait(
    server, make_client, tmp_path
):
    """A queued session that crashes for any reason other than the queue-wait
    timeout does not give its crash path's look at the session the 30 min wait."""
    outage = ErrorThenOutage(server, 502)
    client = make_client(outage, clock=outage.clock)
    h = SampleHarness(
        client, ScriptedAdapter(), HarnessConfig(label="q", runs_root=tmp_path)
    )
    with pytest.raises(HarnessCrashed) as caught:
        run_guarded(h)
    err = caught.value.__cause__
    assert isinstance(err, AubgError) and err.status == 500
    assert not err.queue_wait_timeout
    (end,) = ends(server)
    assert CrashReport.model_validate(end["crash"]).act == 0
    views = [name for name in outage.failed if name != "observation"]
    assert len(views) == client.max_retries
    assert outage.now < QUEUED_OUTAGE_BUDGET_S


def test_a_started_session_keeps_the_ordinary_budget(server, make_client, sleeps):
    outage = Outage(server, 502, skip=2)  # the queued poll, then the first frame
    client, sid = queued(server, make_client, outage)
    assert isinstance(client.observe(sid, wait_s=0), ObservationNone)
    assert isinstance(client.observe(sid, wait_s=0), Observation)
    with pytest.raises(AubgError) as caught:
        client.observe(sid, wait_s=0)
    assert caught.value.status == 502 and not caught.value.queue_wait_timeout
    assert len(outage.failed) == client.max_retries
    assert sleeps == [1.0, 2.0, 4.0, 8.0]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "bad_request"),
        (401, "key_invalid"),
        (403, "key_revoked"),
        (404, "not_found"),
        (409, "conflict"),
        (503, "maintenance"),
    ],
)
def test_a_refusal_while_queued_is_raised_at_once(
    server, make_client, sleeps, status, code
):
    outage = Outage(server, status, code=code)
    client, sid = queued(server, make_client, outage)
    with pytest.raises(AubgError) as caught:
        client.observe(sid, wait_s=0)
    assert (caught.value.status, caught.value.code) == (status, code)
    assert len(outage.failed) == 1 and sleeps == []


@pytest.mark.parametrize("status", [500, 429])
def test_other_server_errors_while_queued_keep_the_try_count(
    server, make_client, status
):
    outage = Outage(server, status, code="internal")
    client, sid = queued(server, make_client, outage)
    with pytest.raises(AubgError) as caught:
        client.observe(sid, wait_s=0)
    assert caught.value.status == status and not caught.value.queue_wait_timeout
    assert len(outage.failed) == client.max_retries
