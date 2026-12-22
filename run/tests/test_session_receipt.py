"""Exercise both harness entry paths without starting a model process."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from aubg import __version__, receipt
from aubg.adapters import isolation
from aubg.harness import HarnessConfig, RunSummary, realtime_tools, run_session
from aubg.harness.realtime_tools import RealtimeToolHarness
from aubg.harness.tool_loop import ZeroShotHarness
from aubg.wire.models import Setting


class Agent:
    name = "codex"
    provider = "example"
    model = "model-x"
    effort = "high"
    plays_decide = False
    harness_wrapper = "skill"

    def converse(self, *args):
        pytest.fail("no model calls")


@pytest.fixture
def mock_stream(monkeypatch):
    # These tests replace run_async and never open a connection. Keep testing
    # receipt delivery even in the standalone install without the realtime extra.
    def install(stream):
        monkeypatch.setattr(realtime_tools, "_require_websockets", lambda: None)
        monkeypatch.setattr(RealtimeToolHarness, "run_async", stream)

    return install


@pytest.mark.parametrize(
    "setting,track", [(Setting.standard, "track1"), (Setting.realtime, "track2")]
)
@pytest.mark.parametrize("name", ["codex", "codex-lean"])
def test_one_receipt_after_play(
    client, server, tmp_path, monkeypatch, mock_stream, setting, track, name
):
    binary = tmp_path / "program"
    binary.write_bytes(b"initial")
    binary.chmod(0o700)
    agent = Agent()
    agent.name = name
    if name == "codex-lean":
        agent._lean_route = SimpleNamespace(
            key="synthetic-private-model-key", port=18320
        )
        agent._base_url = "http://127.0.0.1:18320/v1"
    agent._codex = str(binary)
    agent.harness_wrapper += isolation.WRAPPER_SUFFIX
    monkeypatch.setenv(isolation.SWITCH, "required")
    cfg = HarnessConfig(label="fixture", setting=setting)

    def play(harness):
        sid = harness._start()
        binary.write_bytes(b"other")
        agent.accepted_efforts = {"high": 2}
        return RunSummary(sid)

    async def stream(harness):
        return play(harness)

    monkeypatch.setattr(ZeroShotHarness, "run", play)
    mock_stream(stream)
    token = receipt.checked_cli.set(
        (str(binary), "1.2.3") if track == "track1" else None
    )
    try:
        summary = run_session(client, agent, cfg)
    finally:
        receipt.checked_cli.reset(token)
    (sent,) = [r for r in server.requests if r.url.path.endswith("/receipt")]
    assert sent.url.path == f"/v0/sessions/{summary.session_id}/receipt"
    assert sent.method == "POST"
    data = json.loads(sent.content)
    assert data["session_id"] == summary.session_id
    assert data["schema"] == "aubg-session-receipt/1"
    assert data["track_id"] == track
    assert data["adapter"] == name
    assert b"synthetic-private-model-key" not in sent.content
    assert b"127.0.0.1" not in sent.content and b'"port"' not in sent.content
    assert str(binary).encode() not in sent.content
    assert data["model"] == {"requested": "model-x", "applied": None}
    assert data["cli"]["sha256"] == hashlib.sha256(b"initial").hexdigest()
    assert data["client"]["version"] == __version__
    assert len(data["client"]["tree_sha256"]) == 64
    assert data["isolation"] == {"mode": "required", "wrapper_suffix": "-isolated1"}
    assert data["effort"]["requested"] == data["effort"]["accepted"] == "high"
    assert "applied model" in data["effort"]["why"]
    if track == "track1":
        assert data["cli"]["release"] == "1.2.3"
    else:
        assert data["cli"]["release"] is None
        assert "CLI release" in data["effort"]["why"]


def test_echoes_are_not_inferred(monkeypatch):
    monkeypatch.delenv(isolation.SWITCH, raising=False)
    agent = SimpleNamespace(
        name="claude-code",
        model="m",
        effort="high",
        reported_model="model-y",
        cli_release="1.2.3",
    )
    launch = receipt.Launch.capture(agent, isolation.SWITCH)
    launch.session_id = "s1"
    data = launch.receipt(agent, "track1", "1")
    assert data["model"]["applied"] == "model-y"
    assert data["effort"]["accepted"] is None
    assert "effort acceptance not reported" in data["effort"]["why"]
    assert data["cli"]["sha256"] is None
    assert data["isolation"] == {"mode": None, "wrapper_suffix": None}


@pytest.mark.parametrize(
    "selections,accepted",
    [([], None), ([("m", "high")], "high"), ([("m", "high"), ("m", "low")], None)],
)
def test_only_acknowledged_selections_count(selections, accepted):
    agent = SimpleNamespace(
        name="antigravity",
        model="m",
        effort="high",
        selections=selections,
        sessions_started=len(selections),
    )
    data = receipt.Launch.capture(agent, isolation.SWITCH).receipt(agent, "track2", "1")
    assert data["effort"]["accepted"] == accepted
    assert data["model"]["applied"] is None
    assert data["effort"]["why"]


@pytest.mark.parametrize("setting", [Setting.standard, Setting.realtime])
def test_resume_does_not_stamp_another_launch(
    client, server, monkeypatch, mock_stream, setting
):
    def resume(harness):
        return RunSummary(harness._start())

    async def stream(harness):
        return resume(harness)

    monkeypatch.setattr(ZeroShotHarness, "run", resume)
    mock_stream(stream)
    cfg = HarnessConfig(label="fixture", setting=setting, session_id="prior-game")
    assert run_session(client, Agent(), cfg).session_id == "prior-game"
    assert not [r for r in server.requests if r.url.path.endswith("/receipt")]


@pytest.mark.parametrize("failed", [False, True])
def test_failure_to_post_never_changes_the_outcome(
    client, monkeypatch, mock_stream, failed
):
    calls = []

    def upload(data):
        calls.append(data)
        raise OSError("unavailable")

    async def stream(harness):
        sid = harness._start()
        if failed:
            raise RuntimeError("play failed")
        return RunSummary(sid)

    monkeypatch.setattr(client, "send_receipt", upload)
    mock_stream(stream)
    cfg = HarnessConfig(label="fixture", setting=Setting.realtime)
    if failed:
        with pytest.raises(RuntimeError, match="play failed"):
            run_session(client, Agent(), cfg)
    else:
        assert run_session(client, Agent(), cfg).session_id == "sess-1"
    assert [data["session_id"] for data in calls] == ["sess-1"]
