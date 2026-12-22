"""The client never asks for an opponent setting: no ``AubgClient.start``
parameter, command-line flag, harness setting, MCP tool or wire field sends
``bot_set``."""

from __future__ import annotations

import dataclasses
import inspect
import json

import pytest
from pydantic import ValidationError

from aubg.api import AubgClient
from aubg.cli import build_parser, main
from aubg.harness.loop import HarnessConfig
from aubg.mcp import server as mcp
from aubg.wire.models import SessionCreate


def _start_bodies(server) -> list[dict]:
    return [
        json.loads(r.content)
        for r in server.requests
        if r.method == "POST" and r.url.path.endswith("/sessions")
    ]


def test_a_start_sends_no_bot_set(client, server):
    client.start("m + h", client_token="tok-12345678")
    (body,) = _start_bodies(server)
    assert "bot_set" not in body


def test_the_client_api_has_no_bot_set_parameter():
    assert "bot_set" not in inspect.signature(AubgClient.start).parameters


def test_the_harness_has_no_bot_set_setting():
    assert "bot_set" not in {f.name for f in dataclasses.fields(HarnessConfig)}


@pytest.mark.parametrize("command", ["start", "play"])
def test_the_command_line_refuses_the_old_flag(command):
    sub = next(a for a in build_parser()._actions if a.dest == "command")
    parser = sub.choices[command]
    assert "bot" not in parser.format_help().lower()
    base = ["--label", "m"] if command == "start" else ["--adapter", "scripted"]
    parser.parse_args(base)  # the same command parses without the flag
    with pytest.raises(SystemExit):
        parser.parse_args([*base, "--bot-set", "b"])


def test_aubg_play_sends_no_bot_set(client, server, tmp_path):
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"]
    assert main(argv, client_factory=lambda args: client) == 0
    (body,) = _start_bodies(server)
    assert "bot_set" not in body


def test_the_mcp_start_tool_does_not_offer_it():
    assert "bot_set" not in inspect.signature(mcp.tool_start_match).parameters
    assert all("bot" not in text.lower() for text in mcp.TOOL_DESCRIPTIONS.values())


def test_the_wire_model_has_no_bot_set():
    # Servers read it with their own start model; the public schema never names it.
    assert "bot_set" not in SessionCreate.model_fields
    with pytest.raises(ValidationError):
        SessionCreate(label="m", client_token="tok-12345678", bot_set="b")  # type: ignore[call-arg]
