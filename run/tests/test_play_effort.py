"""``aubg play`` declares the reasoning effort it plays at.

The start's ``agent.reasoning_budget`` is the effort the adapter really sends the
model: the ``--effort`` given, else the adapter's own default. An adapter that sends
no effort declares none, and an effort the wire does not name is declared as none,
never mapped.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import aubg.adapters.codex as codex_mod
from aubg.adapters.anthropic import AnthropicAdapter
from aubg.adapters.codex import CodexAdapter, CodexLeanAdapter
from aubg.adapters.gemini import GeminiAdapter
from aubg.adapters.openai import OpenAIAdapter
from aubg.adapters.openai_compat import OpenAICompatAdapter
from aubg.adapters.scripted import ScriptedAdapter
from aubg.cli import main
from aubg.harness.loop import declared_budget
from aubg.wire.models import ReasoningBudget


@pytest.fixture(autouse=True)
def _no_game_lock(monkeypatch):
    """These tests build Codex adapters side by side and never start a game;
    the per-user one-game lock (Linux) is not what they check."""
    monkeypatch.setattr(codex_mod, "_take_account_lock", lambda: None)


def _codex(tmp_path: Path, cls: type[CodexAdapter], **kw: Any) -> CodexAdapter:
    login = tmp_path / "login"
    login.mkdir(exist_ok=True)
    (login / "auth.json").write_text('{"last_refresh": "2026-01-01T00:00:00Z"}')
    return cls(
        "gpt-test", login_home=login, games_dir=tmp_path / "games", sandbox=False, **kw
    )


def _sdk_adapters(tmp_path: Path, **kw: Any) -> list[Any]:
    return [
        AnthropicAdapter("claude-test", client=object(), **kw),
        OpenAIAdapter("gpt-test", client=object(), **kw),
        _codex(tmp_path, CodexAdapter, **kw),
        _codex(tmp_path, CodexLeanAdapter, **kw),
    ]


def test_adapters_that_send_an_effort_declare_their_default_medium(tmp_path):
    for adapter in _sdk_adapters(tmp_path):
        assert adapter.effort == "medium"
        assert declared_budget(adapter) is ReasoningBudget.medium


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_every_wire_budget_is_declared_as_given(tmp_path, effort):
    for adapter in _sdk_adapters(tmp_path, effort=effort):
        assert declared_budget(adapter) == ReasoningBudget(effort)


@pytest.mark.parametrize("effort", ["minimal", "none", "ultra", "High", "custom", ""])
def test_an_effort_the_wire_does_not_name_is_not_declared(tmp_path, effort):
    # Not mapped to a near budget; ``custom`` is only for a token budget.
    for adapter in _sdk_adapters(tmp_path, effort=effort):
        assert declared_budget(adapter) is None


def test_an_adapter_with_its_effort_off_declares_none(tmp_path):
    for adapter in _sdk_adapters(tmp_path, effort=None):
        assert declared_budget(adapter) is None


@pytest.mark.parametrize(
    "cls", [GeminiAdapter, OpenAICompatAdapter, ScriptedAdapter], ids=lambda c: c.name
)
def test_adapters_that_send_no_effort_declare_none(cls):
    # They take ``effort`` and drop it, so they have no ``effort`` to declare.
    assert not hasattr(cls, "effort")
    assert declared_budget(ScriptedAdapter(effort="high")) is None


# ------------------------------------------------- a whole play, model included


class _FakeMessages:
    """The Anthropic SDK's ``messages``: every answer calls ``act`` once."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(kwargs)
        n = len(self.sent)
        return SimpleNamespace(
            stop_reason="tool_use",
            content=[
                SimpleNamespace(
                    type="tool_use",
                    id=f"call-{n}",
                    name="act",
                    input={"chunk": [{"keys": ["w"], "repeat": 5}]},
                )
            ],
            usage=SimpleNamespace(
                input_tokens=10,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
                output_tokens=5,
            ),
        )


@pytest.fixture
def fake_anthropic(monkeypatch) -> _FakeMessages:
    messages = _FakeMessages()
    module = ModuleType("anthropic")
    module.Anthropic = lambda **_: SimpleNamespace(messages=messages)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "anthropic", module)
    return messages


def _play(client, tmp_path, capsys, *argv: str) -> tuple[dict, str]:
    code = main(
        ["--runs-dir", str(tmp_path), "play", *argv],
        client_factory=lambda args: client,
    )
    out = capsys.readouterr()
    assert code == 0, out.err
    return json.loads(out.out), out.err


def _agent(server, summary: dict) -> dict:
    return server.sessions[summary["session_id"]]["body"]["agent"]


def test_play_declares_the_effort_given_and_sends_that_effort(
    client, server, tmp_path, capsys, fake_anthropic
):
    summary, err = _play(
        client, tmp_path, capsys, "--adapter", "anthropic", "--model", "claude-test",
        "--effort", "high",
    )  # fmt: skip
    assert summary["acts"] == 3
    assert _agent(server, summary)["reasoning_budget"] == "high"
    assert fake_anthropic.sent  # the model was asked, at the declared effort
    assert {m["output_config"]["effort"] for m in fake_anthropic.sent} == {"high"}
    assert "reasoning budget" not in err


def test_play_without_effort_declares_the_default_it_sends(
    client, server, tmp_path, capsys, fake_anthropic
):
    summary, _ = _play(
        client, tmp_path, capsys, "--adapter", "anthropic", "--model", "claude-test"
    )
    assert _agent(server, summary)["reasoning_budget"] == "medium"
    assert {m["output_config"]["effort"] for m in fake_anthropic.sent} == {"medium"}


def test_play_with_an_effort_the_wire_does_not_name_declares_none(
    client, server, tmp_path, capsys, fake_anthropic
):
    summary, err = _play(
        client, tmp_path, capsys, "--adapter", "anthropic", "--model", "claude-test",
        "--effort", "minimal",
    )  # fmt: skip
    # Sent as given (the provider decides), declared as none.
    assert {m["output_config"]["effort"] for m in fake_anthropic.sent} == {"minimal"}
    assert _agent(server, summary).get("reasoning_budget") is None
    assert "--effort minimal" in err and "not a wire reasoning budget" in err
    assert "no reasoning budget declared" in err


def test_play_with_an_adapter_that_sends_no_effort_declares_none(
    client, server, tmp_path, capsys
):
    summary, err = _play(client, tmp_path, capsys, "--adapter", "scripted")
    assert _agent(server, summary).get("reasoning_budget") is None
    assert "reasoning budget" not in err  # no --effort, nothing to say
    summary, err = _play(
        client, tmp_path, capsys, "--adapter", "scripted", "--effort", "high"
    )
    assert _agent(server, summary).get("reasoning_budget") is None
    assert "the scripted adapter does not send an effort" in err


def test_a_resumed_game_keeps_its_start_declaration_and_says_so(
    client, server, tmp_path, capsys, fake_anthropic
):
    # The start declared the budget; a resume sends no start, so it cannot change
    # it, and the session view does not say what was declared. The run says which
    # effort it sends instead.
    sid = client.start("first client", client_token="tok-first-client").session_id
    server.requests.clear()
    summary, err = _play(
        client, tmp_path, capsys, "--adapter", "anthropic", "--model", "claude-test",
        "--effort", "high", "--session", sid, "--max-acts", "1",
    )  # fmt: skip
    assert summary["session_id"] == sid
    assert not any(
        r.method == "POST" and r.url.path == "/v0/sessions" for r in server.requests
    )
    assert "agent" not in server.sessions[sid]["body"]
    assert {m["output_config"]["effort"] for m in fake_anthropic.sent} == {"high"}
    assert f"resuming {sid}" in err and "keeps the reasoning budget its start" in err
    assert "this run sends effort high" in err


def test_a_resume_with_an_adapter_that_sends_no_effort_says_nothing(
    client, server, tmp_path, capsys
):
    sid = client.start("first client", client_token="tok-first-client").session_id
    _, err = _play(
        client, tmp_path, capsys, "--adapter", "scripted", "--session", sid,
        "--max-acts", "1",
    )  # fmt: skip
    assert "reasoning budget" not in err
