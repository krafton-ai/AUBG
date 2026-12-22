"""Every place a participant names something the boards show says not to put
personal information in it: the CLI's --help, the MCP start tool's parameters and
the wire models' field descriptions (and so the committed wire schema)."""

from __future__ import annotations

import inspect
from typing import Any, get_args

import pytest

from aubg.cli import build_parser
from aubg.mcp import server as mcp
from aubg.wire.models import (
    PUBLIC_NAME_NOTICE,
    AgentInfo,
    ApplicationCreate,
    SessionCreate,
)
from aubg.wire.schema import json_schema


def test_the_notice_says_do_not_enter_personal_information():
    assert "Shown publicly." in PUBLIC_NAME_NOTICE
    assert "Do not enter personal information" in PUBLIC_NAME_NOTICE


def _subparser(name: str):
    sub = next(a for a in build_parser()._actions if a.dest == "command")
    return sub.choices[name]


@pytest.mark.parametrize(
    ("command", "flags"),
    [
        ("start", ("--label", "--model", "--harness", "--harness-version")),
        ("play", ("--label", "--model")),
    ],
)
def test_cli_help_carries_the_notice(command, flags):
    parser = _subparser(command)
    helps = {
        opt: action.help for action in parser._actions for opt in action.option_strings
    }
    for flag in flags:
        assert PUBLIC_NAME_NOTICE in (helps[flag] or ""), flag
    # And argparse prints it (no format string trips over the text).
    assert "Do not enter personal information" in " ".join(parser.format_help().split())


class _FakeServer:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.tools: dict[str, Any] = {}

    def add_tool(self, fn: Any, *, name: str, **kwargs: Any) -> None:
        self.tools[name] = fn


def _descriptions(fn: Any) -> dict[str, str]:
    out = {}
    for name, param in inspect.signature(fn, eval_str=True).parameters.items():
        for meta in get_args(param.annotation)[1:]:
            description = getattr(meta, "description", None)
            if description:
                out[name] = description
    return out


def test_mcp_start_match_parameters_carry_the_notice(monkeypatch):
    monkeypatch.setattr(mcp, "_sdk", lambda: (_FakeServer, object))
    server = mcp.build_server(mcp.ToolContext(object()))
    described = _descriptions(server.tools["start_match"])
    for param in ("label", "model", "harness", "harness_version"):
        assert PUBLIC_NAME_NOTICE in described.get(param, ""), param


@pytest.mark.parametrize(
    ("model", "fields"),
    [
        (ApplicationCreate, ("name",)),
        (SessionCreate, ("label",)),
        (AgentInfo, ("model", "harness", "harness_version")),
    ],
)
def test_wire_field_descriptions_carry_the_notice(model, fields):
    props = json_schema()["$defs"][model.__name__]["properties"]
    for field in fields:
        assert PUBLIC_NAME_NOTICE in (model.model_fields[field].description or "")
        assert PUBLIC_NAME_NOTICE in props[field].get("description", ""), field


def test_the_label_says_never_a_persons_name():
    assert "never a person's name" in (
        SessionCreate.model_fields["label"].description or ""
    )
