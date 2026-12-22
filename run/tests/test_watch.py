"""``aubg watch``: the state, the page and the local HTTP server."""

from __future__ import annotations

import http.client
import json
import threading
from typing import Any

import pytest

from aubg.store import RunStore
from aubg.watch import StateSource, WatchServer
from aubg.watch.page import render_page
from aubg.watch.server import LOOPBACK, TOKEN_HEADER
from aubg.watch.state import progress, recent_acts
from aubg.wire.models import SessionView

EVIL = '<img src=x onerror="alert(1)"> & </script><script>alert(2)</script>'


@pytest.fixture
def started(client, server, tmp_path):
    created = client.start("m + h", client_token="tok-12345678")
    store = RunStore(created.session_id, tmp_path)
    return created.session_id, store


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _view(rules_dict_factory, **over: Any) -> SessionView:
    base = {
        "session_id": "s1",
        "label": "m",
        "map": "sanhok",
        "state": "playing",
        "created": "2026-11-18T00:00:00Z",
        "wall_cap_s": 21600,
        "rules": rules_dict_factory(),
        "step": 1234,
        "acts_used": 9,
    }
    base.update(over)
    return SessionView.model_validate(base)


# ---------------------------------------------------------------------- state


def test_progress_is_words_without_game_state(rules_dict_factory):
    q = progress(_view(rules_dict_factory, state="queued", queue_position=3))
    assert q["words"] == "Queued, number 3 in line" and not q["ended"]
    p = progress(_view(rules_dict_factory, setting="realtime", region="oregon"))
    assert p["words"].startswith("Playing (realtime") and p["region"] == "oregon"
    d = progress(_view(rules_dict_factory, state="done", reason="participant_end"))
    assert d["words"] == "Ended: you stopped it" and d["ended"]
    f = progress(_view(rules_dict_factory, state="failed", reason="infra_failure"))
    assert f["words"].startswith("Failed: an infrastructure failure")
    assert progress(None, "unavailable")["state"] == "unknown"
    # No step, tick or act counts: those are game state.
    assert "1234" not in json.dumps(p) and "step" not in p


def test_recent_acts_join_acks_and_refusals(tmp_path):
    store = RunStore("s1", tmp_path)
    store.log_act({"obs_id": "000001", "reasoning": "paused one", "chunk": []})
    store.log_act({"type": "act", "act_id": "a1", "reasoning": "rt", "chunk": []})
    store.log_act({"type": "ack", "act_id": "a1", "delay_ms": 150.0})
    store.log_act({"type": "act", "act_id": "a2", "reasoning": "bad", "chunk": []})
    store.log_act(
        {"type": "refused", "act_id": "a2", "code": "unknown_key", "detail": "no"}
    )
    store.log_act({"obs_id": "000002", "error": "obs_stale", "detail": "moved on"})
    store.log_act({"type": "failed_call", "seen_tick": 3})
    store.log_act({"type": "no_act", "seen_tick": 4, "failed": True, "expired": True})
    acts = recent_acts(store)
    assert [a["status"] for a in acts] == ["refused", "refused", "played", "played"]
    assert acts[1]["detail"] == "unknown_key: no" and acts[2]["delay_ms"] == 150.0
    assert acts[3]["reasoning"] == "paused one"


def test_state_source_polls_at_most_every_3_s(client, started):
    sid, store = started
    clock = Clock()
    src = StateSource(client, sid, store, clock=clock)
    s1 = src.snapshot()
    src.snapshot()
    assert src.api_calls == 2  # one GET /sessions/{id} + one GET /me
    clock.t = 3.0
    src.snapshot()
    assert src.api_calls == 4
    assert s1["progress"]["words"] == "Queued, number 1 in line"
    assert s1["key"] == {"name": "tester", "games_left": 3, "expires_at": None}
    assert s1["latency"] is None  # paused: no latency card
    assert s1["acts"] == [] and s1["frame"] is None


def test_realtime_latency_from_the_stream_stats(client, started):
    sid, store = started
    store.write_json("latency.json", {"region": "seoul", "rtt_ms_p50": 12.0})
    src = StateSource(client, sid, store)
    src._view = None  # as if the server did not answer
    src._fetched_at = 0.0
    src.poll_s = 1e9
    lat = src.snapshot()["latency"]
    assert lat["measured"] and lat["rtt_ms_p50"] == 12.0 and lat["region"] == "seoul"


# ----------------------------------------------------------------------- page


def test_page_escapes_model_text(client, started):
    sid, store = started
    store.log_act({"obs_id": "000001", "reasoning": EVIL, "chunk": []})
    state = StateSource(client, sid, store).snapshot()
    page = render_page(state, token="tok", nonce="n0nce")
    assert "<img src=x" not in page and "<script>alert" not in page
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in page
    # Updates use textContent only; the page never builds HTML from data.
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page
    assert page.count('<script nonce="n0nce">') == 1
    assert 'name="viewport"' in page and "max-width:720px" in page
    assert page.count('class="tip"') == 5  # a "?" on every card


# --------------------------------------------------------------------- server


@pytest.fixture
def served(client, started):
    sid, store = started
    srv = WatchServer(StateSource(client, sid, store), port=0)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    yield srv, sid, store
    srv.shutdown()
    srv.server_close()
    t.join()


def _req(srv, method, path, *, host=None, headers=None):
    conn = http.client.HTTPConnection(LOOPBACK, srv.port, timeout=5)
    h = {"Host": host or f"{LOOPBACK}:{srv.port}", **(headers or {})}
    conn.request(method, path, headers=h)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp, body


def test_binds_loopback_only(served):
    srv, _, _ = served
    assert srv.server_address[0] == "127.0.0.1"
    assert srv.url == f"http://127.0.0.1:{srv.port}/"


def test_page_state_and_frame(served, png):
    srv, sid, store = served
    resp, body = _req(srv, "GET", "/")
    assert resp.status == 200 and sid in body.decode()
    assert "default-src 'none'" in resp.getheader("Content-Security-Policy")
    resp, _ = _req(srv, "GET", "/api/state")
    assert resp.status == 403  # no token
    tok = {TOKEN_HEADER: srv.token}
    resp, body = _req(srv, "GET", "/api/state", headers=tok)
    assert resp.status == 200 and json.loads(body)["session_id"] == sid
    resp, _ = _req(srv, "GET", f"/frame?k={srv.token}")
    assert resp.status == 404
    store.save_latest_frame(b"\xff\xd8\xff" + b"jpeg", "jpeg", 10)
    resp, body = _req(srv, "GET", f"/frame?k={srv.token}")
    assert resp.status == 200 and resp.getheader("Content-Type") == "image/jpeg"
    assert body.startswith(b"\xff\xd8\xff")
    resp, _ = _req(srv, "GET", "/frame?k=wrong")
    assert resp.status == 403


def test_other_hosts_are_refused(served):
    srv, _, _ = served
    resp, _ = _req(srv, "GET", "/", host="attacker.example")
    assert resp.status == 403
    resp, _ = _req(
        srv, "POST", "/api/stop", host="attacker.example", headers={TOKEN_HEADER: "x"}
    )
    assert resp.status == 403


def test_stop_calls_end(served, server):
    srv, sid, _ = served
    resp, _ = _req(srv, "POST", "/api/stop")
    assert resp.status == 403 and server.sessions[sid]["state"] == "queued"
    resp, body = _req(srv, "POST", "/api/stop", headers={TOKEN_HEADER: srv.token})
    out = json.loads(body)
    assert resp.status == 200 and out["ok"] is True
    assert server.sessions[sid]["reason"] == "participant_end"
    assert any(r.url.path.endswith(f"/{sid}/end") for r in server.requests)
    resp, body = _req(srv, "GET", "/api/state", headers={TOKEN_HEADER: srv.token})
    state = json.loads(body)
    assert state["progress"]["words"] == "Ended: you stopped it"
    assert state["stop_requested"] is True
