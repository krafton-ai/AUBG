"""The Antigravity adapter (``aubg play --adapter antigravity``) against a fake CLI.

The fake ``agy`` speaks the part of the Agent Client Protocol the adapter uses,
in the shapes ``agy acp`` 1.5.21 showed offline: it starts the MCP server that
``session/new`` names (the relay back to the adapter), lists models, streams
scripted thoughts and messages, asks permission for tool calls, calls the
harness's tools through MCP and answers ``session/cancel``. It records what it
was sent, so the tests check the adapter's side without Antigravity, a login or
a network.
"""

from __future__ import annotations

import base64
import gzip
import io
import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from aubg.adapters import antigravity
from aubg.adapters.antigravity import AntigravityAdapter, slug
from aubg.adapters.base import (
    AdapterError,
    AdapterFatal,
    ConverseInput,
    ImageInput,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
    get_adapter,
)
from aubg.cli import main
from aubg.harness import HarnessConfig
from aubg.harness.tool_loop import ZeroShotHarness
from aubg.harness.version import HARNESS_VERSION


@pytest.fixture
def tmp_path(socket_tmp_path):
    return socket_tmp_path


FAKE = r"""
import itertools, json, os, queue, subprocess, sys, threading, time
cfg = json.loads(CONFIG)
if cfg.get("pdeathsig") and sys.platform.startswith("linux"):
    # As bwrap --die-with-parent does: SIGKILL when the starting thread ends.
    import ctypes
    if ctypes.CDLL(None, use_errno=True).prctl(1, 9, 0, 0, 0) != 0:
        sys.exit(70)


def rec(kind, body):
    with open(cfg["record"], "a") as f:
        f.write(json.dumps({"kind": kind, "body": body}) + "\n")


def out(msg):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
    sys.stdout.flush()


argv = sys.argv[1:]
rec("argv", argv)
# Which start of agy this is (0: the first), for cfg["exits"]: {start: [turn, code]}
# exits at that turn's prompt with that code, or by that signal when negative.
with open(cfg["record"]) as f:
    start = sum(json.loads(r)["kind"] == "argv" for r in f) - 1
exit_at = cfg.get("exits", {}).get(str(start))
rec("cwd", os.getcwd())
rec("env", {k: v for k, v in os.environ.items()
            if k.startswith(("HOME", "AGY_", "GEMINI_", "GOOGLE_", "ANTHROPIC_",
                             "OPENAI_", "AWS_", "AUBG_", "CLAUDE", "CLOUDSDK_",
                             "DBUS_"))
            or k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
                     "XDG_CACHE_HOME", "XDG_RUNTIME_DIR")})
gemini = argv[argv.index("--gemini-dir") + 1]
rec("gemini_files", sorted(os.path.relpath(os.path.join(d, f), gemini)
                           for d, _, fs in os.walk(gemini) for f in fs))

inbox = queue.Queue()


def read_stdin():
    for line in sys.stdin:
        msg = json.loads(line)
        rec("in", msg)
        inbox.put(msg)
    inbox.put(None)


threading.Thread(target=read_stdin, daemon=True).start()
state = {"cancel": False}
ids = itertools.count(1)


def recv(timeout=None):
    try:
        msg = inbox.get(timeout=timeout)
    except queue.Empty:
        return None
    if msg is None:
        sys.exit(0)
    if msg.get("method") == "session/cancel":
        state["cancel"] = True
    return msg


def ask(method, params):
    rid = "p-%d" % next(ids)
    out({"id": rid, "method": method, "params": params})
    while True:
        msg = recv()
        if msg.get("id") == rid and "method" not in msg:
            return msg.get("result") or {}


mcp_in = queue.Queue()
mcp = {}
mids = itertools.count(1)


def mcp_send(method, params=None, notify=False):
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notify:
        msg["id"] = next(mids)
    mcp["proc"].stdin.write(json.dumps(msg) + "\n")
    mcp["proc"].stdin.flush()
    return msg.get("id")


def mcp_wait(rid):
    while True:
        msg = mcp_in.get()
        if msg.get("id") == rid:
            return msg


def start_mcp(server):
    proc = subprocess.Popen([server["command"], *server["args"]], text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=1)
    mcp["proc"] = proc

    def read():
        for line in proc.stdout:
            mcp_in.put(json.loads(line))

    threading.Thread(target=read, daemon=True).start()
    rec("discover", mcp_wait(mcp_send("server/discover", {})))
    mcp_wait(mcp_send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {}}))
    mcp_send("notifications/initialized", notify=True)
    rec("tools", mcp_wait(mcp_send("tools/list"))["result"]["tools"])


def update(**u):
    out({"method": "session/update", "params": {"sessionId": "s-1", "update": u}})


OPTIONS = [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
           {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]
turns = itertools.count(0)
tcs = itertools.count(1)


# A tool's name fields: as agy 1.5.26 sends an MCP tool (acp_names), or mcp_aubg_<tool>.
def named(name):
    if cfg.get("acp_names") and name.startswith("mcp_aubg_"):
        return {"name": "call_mcp_tool", "title": "MCP Tool " + name[len("mcp_aubg_"):]}
    return {"name": name}


def permitted(name, raw):
    res = ask("session/request_permission", {
        "sessionId": "s-1", "options": OPTIONS,
        "toolCall": {"toolCallId": "tc-x", **named(name), "status": "pending",
                     "rawInput": raw}})
    outcome = res.get("outcome") or {}
    rec("permission", {"tool": name, "outcome": outcome})
    return outcome.get("optionId") == "allow"


def run_turn(rid, prompt):
    state["cancel"] = False
    k = next(turns)
    rec("prompt", prompt)
    if exit_at and k == exit_at[0]:
        if exit_at[1] < 0:
            os.kill(os.getpid(), -exit_at[1])
        os._exit(exit_at[1])
    plan = cfg["plan"]
    steps = plan[k] if k < len(plan) else [{"text": "Ok."}]
    stop = "end_turn"
    for step in steps:
        if state["cancel"]:
            stop = "cancelled"
            break
        if step.get("think"):
            half = len(step["think"]) // 2
            for piece in (step["think"][:half], step["think"][half:]):
                update(sessionUpdate="agent_thought_chunk",
                       content={"type": "text", "text": piece})
        if step.get("log"):
            # Antigravity's own log, as it writes it (glog lines).
            logs = os.path.join(gemini, "antigravity-cli", "log")
            os.makedirs(logs, exist_ok=True)
            with open(os.path.join(logs, "acp-server-1.log"), "a") as f:
                f.write(step["log"])
        if step.get("text"):
            update(sessionUpdate="agent_message_chunk",
                   content={"type": "text", "text": step["text"]})
        if step.get("call"):
            name, args = step["call"]
            tc = "tc-%d" % next(tcs)
            update(sessionUpdate="tool_call", toolCallId=tc, **named("mcp_aubg_" + name),
                   status="in_progress", kind="other", rawInput=args)
            if not permitted("mcp_aubg_" + name, args):
                break
            mid = mcp_send("tools/call", {"name": name, "arguments": args})
            while True:
                try:
                    answer = mcp_in.get(timeout=0.02)
                except queue.Empty:
                    answer = None
                if answer is not None and answer.get("id") == mid:
                    rec("tool_answer", answer)
                    break
                recv(timeout=0.02)
                if state["cancel"]:
                    mcp_send("notifications/cancelled",
                             {"requestId": mid, "reason": "context canceled"}, notify=True)
                    break
            if state["cancel"]:
                stop = "cancelled"
                break
        if step.get("tool"):
            name, args = step["tool"]
            update(sessionUpdate="tool_call", toolCallId="tc-%d" % next(tcs), name=name,
                   status="in_progress", kind="other", rawInput=args)
            if not permitted(name, args):
                break  # a refused tool ends Antigravity's turn
        if step.get("quiet"):
            update(sessionUpdate="tool_call", toolCallId="tc-%d" % next(tcs),
                   name=step["quiet"], status="in_progress", kind="other", rawInput={})
            while not state["cancel"]:
                recv(timeout=0.02)
            rec("cancelled_on", step["quiet"])
            stop = "cancelled"
            break
        if step.get("hang"):
            while not state["cancel"]:
                recv(timeout=0.02)
            stop = "cancelled"
            break
    n = k + 1
    usage = {"inputTokens": 100 * n, "cachedReadTokens": 1000, "cachedWriteTokens": 10,
             "outputTokens": 20, "thoughtTokens": 5, "totalTokens": 100 * n + 1030}
    out({"id": rid, "result": {"stopReason": stop, "usage": usage}})


while True:
    msg = recv()
    if "method" not in msg or "id" not in msg:
        continue
    method, rid, params = msg["method"], msg["id"], msg.get("params") or {}
    if method == "initialize":
        out({"id": rid, "result": {
            "protocolVersion": 1, "agentInfo": {"name": "Antigravity ACP Server"},
            "agentCapabilities": {"promptCapabilities": {"image": cfg.get("images", True)}},
            "authMethods": [{"id": "oauth-personal"}, {"id": "gemini-api-key"}]}})
    elif method == "session/new":
        if cfg.get("auth_fail"):
            out({"id": rid, "error": {"code": -32000, "message": "Authentication required"}})
            continue
        rec("session_new", {k: v for k, v in params.items() if k != "mcpServers"})
        start_mcp(params["mcpServers"][0])
        out({"id": rid, "result": {"sessionId": "s-1", "models": cfg["models"],
                                   "configOptions": cfg.get("config_options", [])}})
    elif method == "session/set_model":
        rec("set_model", params["modelId"])
        known = [m["modelId"] for m in cfg["models"].get("availableModels", [])]
        if params["modelId"] in known:
            out({"id": rid, "result": {}})
        else:
            out({"id": rid, "error": {"code": -32602, "message": "Unknown model ID"}})
    elif method == "session/set_config_option":
        rec("set_config_option", params)
        out({"id": rid, "result": {}})
    elif method == "session/prompt":
        run_turn(rid, params["prompt"])
    else:
        out({"id": rid, "error": {"code": -32601, "message": "nope"}})
"""

MODELS = {
    "currentModelId": "gemini-4-carbon-medium",
    "availableModels": [
        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
        {"modelId": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"},
        {"modelId": "gemini-4-carbon-medium", "name": "Gemini 4 Carbon (Medium)"},
    ],
}
EXPIRY = "2026-12-01T19:00:50.457565664+09:00"


def _fake_agy(tmp_path: Path, plan: list, **cfg: Any) -> tuple[Path, Path]:
    record = tmp_path / "record.jsonl"
    script = tmp_path / "fake-agy"
    config = {"record": str(record), "plan": plan, "models": MODELS, **cfg}
    script.write_text(
        f"#!{sys.executable}\nCONFIG = {json.dumps(config)!r}\n" + FAKE, "utf-8"
    )
    script.chmod(0o755)
    return script, record


def _records(record: Path, kind: str) -> list:
    return [
        r["body"]
        for r in map(json.loads, record.read_text().splitlines())
        if r["kind"] == kind
    ]


def _login(tmp_path: Path, auth_method: str = "consumer", expiry: str = EXPIRY):
    home = tmp_path / "gemini"
    app = home / "antigravity-cli"
    (app / "cache").mkdir(parents=True, exist_ok=True)
    (app / "conversations").mkdir(exist_ok=True)
    (app / "antigravity-oauth-token").write_text(
        json.dumps(
            {
                "token": {
                    "access_token": "tok-1",
                    "token_type": "Bearer",
                    "refresh_token": "refresh-1",
                    "expiry": expiry,
                },
                "auth_method": auth_method,
            }
        )
    )
    (app / "settings.json").write_text('{"model": "Gemini 4 Neon (High)"}')
    (app / "cache" / "onboarding.json").write_text('{"onboardingComplete": true}')
    (app / "conversations" / "old.pb").write_text("an earlier conversation")
    (home / "settings.json").write_text('{"hooks": {"BeforeTool": []}}')
    return home


def _adapter(tmp_path: Path, **kw: Any) -> AntigravityAdapter:
    kw.setdefault("sandbox", False)
    kw.setdefault("effort", "high")
    return AntigravityAdapter(
        "gemini-4-neon",
        login_home=_login(tmp_path),
        games_dir=tmp_path / "games",
        **kw,
    )


ACT = ToolSpec(
    "act",
    "Play keys and mouse.",
    {"type": "object", "properties": {"chunk": {"type": "array"}}},
)
FRAME = ImageInput(b"\x89PNG frame", "image/png", "Decision frame:")
CHUNK = {"chunk": [{"keys": ["w"], "repeat": 20}]}


def test_antigravity_plays_with_its_own_prompt_and_the_rules_as_first_message(
    tmp_path, monkeypatch
):
    plan = [
        [{"text": "Ready."}],
        [{"think": "Looking at the frame", "call": ["act", CHUNK]}, {"text": "Done."}],
    ]
    script, record = _fake_agy(tmp_path, plan)
    for key in (
        "AUBG_API_KEY",
        "AGY_LLM_GATEWAY_API_KEY",
        "AGY_ADC_AUTH",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "CLOUDSDK_CONFIG",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.setenv(key, "not-for-the-game")
    log = tmp_path / "trace.log"
    ad = _adapter(tmp_path, agy_bin=str(script), log_path=log)
    game_dir = ad.workdir.parent
    turns: list = [UserTurn("Decision frame. decision_seconds_left: 110", [FRAME])]
    try:
        first = ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
        assert [(c.name, c.arguments) for c in first.assistant.tool_calls] == [
            ("act", CHUNK)
        ]
        # The call keeps the id of Antigravity's own tool call.
        assert first.assistant.tool_calls[0].id == "tc-1"
        assert first.reasoning == "Looking at the frame"
        assert first.reasoning_kind.value == "summary"
        # Only the rules' turn has ended: its usage comes with this act.
        u = first.usage
        assert u is not None and u.billing == "subscription" and u.calls == 1
        assert (u.input_tokens, u.cached_input_tokens) == (100 + 1000 + 10, 1000)
        assert (u.cache_write_input_tokens, u.output_tokens) == (10, 20)
        assert u.reasoning_tokens == 5 and u.provider == "google"
        assert ad.model_id == "gemini-4-neon-high"

        turns.append(first.assistant)
        result = ToolResult("tc-1", "act", "Played 20 steps.", images=[FRAME])
        turns.append(ToolResultsTurn([result]))
        second = ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
        assert second.assistant.tool_calls == [] and second.assistant.text == "Done."
        assert second.usage is not None and second.usage.calls == 1
        assert second.usage.input_tokens == 200 + 1000 + 10
    finally:
        ad.close()

    # The rules are the first message, unchanged; the frame is one text block
    # (its image's label a line of it), then the image.
    prompts = _records(record, "prompt")
    assert prompts[0] == [{"type": "text", "text": "THE RULES"}]
    assert prompts[1] == [
        {
            "type": "text",
            "text": "Decision frame. decision_seconds_left: 110\nDecision frame:",
        },
        {
            "type": "image",
            "data": base64.b64encode(FRAME.data).decode(),
            "mimeType": "image/png",
        },
    ]
    # The harness's tools are MCP tools, and an image result is MCP image content.
    assert [t["name"] for t in _records(record, "tools")[0]] == ["act"]
    assert "error" in _records(record, "discover")[0]
    answer = _records(record, "tool_answer")[0]["result"]
    assert answer["isError"] is False
    assert answer["content"] == [
        {"type": "text", "text": "Played 20 steps."},
        {"type": "text", "text": "Decision frame:"},
        {
            "type": "image",
            "data": base64.b64encode(FRAME.data).decode(),
            "mimeType": "image/png",
        },
    ]
    assert _records(record, "permission") == [
        {
            "tool": "mcp_aubg_act",
            "outcome": {"outcome": "selected", "optionId": "allow"},
        }
    ]
    # The session works in the work folder; its model is the one asked for.
    assert _records(record, "session_new") == [{"cwd": str(game_dir / "work")}]
    assert _records(record, "set_model") == ["gemini-4-neon-high"]
    # The process: its own home, the work folder, no key and no keyring.
    assert _records(record, "env")[0] == {
        "HOME": str(game_dir / "home"),
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "1",
    }
    assert _records(record, "cwd") == [str(game_dir / "work")]
    assert _records(record, "argv")[0] == [
        "acp",
        "--gemini-dir",
        str(game_dir / "home" / ".gemini"),
        "--disable-telemetry",
    ]
    # The trace log has every message, with images as size and hash.
    text = log.read_text()
    assert base64.b64encode(FRAME.data).decode() not in text
    assert "omitted,bytes=10,sha256=" in text and "tools/call" in text
    assert not game_dir.exists()


def test_a_planted_login_link_is_never_copied_back(tmp_path):
    """Review round 10: a link the agent leaves at the game's login, to a file
    outside the game, is never read back into the team login."""
    script, _record = _fake_agy(tmp_path, [[{"text": "Ready."}]])
    ad = _adapter(tmp_path, agy_bin=str(script))
    app = ad.workdir.parent / "home" / ".gemini" / "antigravity-cli"
    game_login = app / "antigravity-oauth-token"
    main_login = tmp_path / "gemini" / "antigravity-cli" / "antigravity-oauth-token"
    outside = tmp_path / "outside-token"
    newer = json.loads(main_login.read_text())
    newer["token"].update(access_token="tok-outside", expiry="2099-01-01T00:00:00Z")
    outside.write_text(json.dumps(newer))
    before = main_login.read_text()
    try:
        game_login.unlink()
        game_login.symlink_to(outside)
        ad._copy_login_back()
        assert main_login.read_text() == before
    finally:
        ad.close()
    assert main_login.read_text() == before
    assert not main_login.with_name(main_login.name + ".bak-aubg").exists()


def test_only_the_login_is_copied_in_and_a_refreshed_one_goes_back(tmp_path):
    script, record = _fake_agy(tmp_path, [[{"text": "Ready."}]])
    ad = _adapter(tmp_path, agy_bin=str(script))
    app = ad.workdir.parent / "home" / ".gemini" / "antigravity-cli"
    game_login = app / "antigravity-oauth-token"
    main_login = tmp_path / "gemini" / "antigravity-cli" / "antigravity-oauth-token"
    try:
        ad.converse(
            ConverseInput("RULES", [ACT], [UserTurn("Frame.", [FRAME])], timeout_s=60)
        )
        # The login and the first-run state, and an empty settings file: no
        # hooks, conversations or settings of the machine's.
        assert _records(record, "gemini_files")[0] == [
            "antigravity-cli/antigravity-oauth-token",
            "antigravity-cli/cache/onboarding.json",
            "antigravity-cli/settings.json",
        ]
        assert json.loads((app / "settings.json").read_text()) == {}
        assert game_login.read_text() == main_login.read_text()
        assert game_login.stat().st_mode & 0o777 == 0o600
        refreshed = json.loads(game_login.read_text())
        refreshed["token"].update(
            access_token="tok-2", expiry="2026-12-01T20:00:50.1+09:00"
        )
        game_login.write_text(json.dumps(refreshed))
    finally:
        ad.close()
    assert json.loads(main_login.read_text())["token"]["access_token"] == "tok-2"
    assert main_login.stat().st_mode & 0o777 == 0o600
    old = json.loads(
        main_login.with_name("antigravity-oauth-token.bak-aubg").read_text()
    )
    assert old["token"]["access_token"] == "tok-1"


def test_an_unchanged_login_is_left_alone(tmp_path):
    ad = _adapter(tmp_path)
    ad.close()
    app = tmp_path / "gemini" / "antigravity-cli"
    assert not (app / "antigravity-oauth-token.bak-aubg").exists()


def test_only_a_personal_google_sign_in_is_used(tmp_path, monkeypatch):
    for method in ("gemini_api_key", "business", None):
        with pytest.raises(AdapterError, match="not a personal Google sign-in"):
            AntigravityAdapter(
                "gemini-4-neon",
                login_home=_login(tmp_path, auth_method=method),
                games_dir=tmp_path / "g",
            )
    with pytest.raises(AdapterError, match="run `agy` once"):
        AntigravityAdapter(
            "gemini-4-neon", login_home=tmp_path / "none", games_dir=tmp_path / "g"
        )
    with pytest.raises(AdapterError, match="low, medium, high, xhigh, max"):
        _adapter(tmp_path, effort="extreme")
    monkeypatch.setenv("AGY_GEMINI_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(SystemExit, match="run `agy` once"):
        main(
            ["play", "--adapter", "antigravity", "--model", "gemini-4-neon"],
            client_factory=lambda args: SimpleNamespace(close=lambda: None),
        )
    with pytest.raises(SystemExit, match="needs --model"):
        main(
            ["play", "--adapter", "antigravity"],
            client_factory=lambda args: SimpleNamespace(close=lambda: None),
        )


def test_a_login_antigravity_does_not_accept_is_named(tmp_path):
    script, _ = _fake_agy(tmp_path, [], auth_fail=True)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list = [UserTurn("Frame.", [FRAME])]
    try:
        for _ in range(2):  # every later call fails the same way
            with pytest.raises(AdapterError, match="sign in with Google again"):
                ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()


def test_antigravity_s_own_error_is_named_when_it_exits(tmp_path):
    script = tmp_path / "failing-agy"
    script.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "sys.stderr.write('agy: unsupported platform\\n')\n"
        "sys.exit(1)\n"
    )
    script.chmod(0o755)
    ad = _adapter(tmp_path, agy_bin=str(script))
    try:
        for _ in range(2):  # no session: every later call fails the same way
            with pytest.raises(
                AdapterError, match=r"agy exited \(exit code 1\): agy: unsupported"
            ):
                ad.converse(
                    ConverseInput("RULES", [ACT], [UserTurn("Frame.")], timeout_s=60)
                )
    finally:
        ad.close()


def _prompts(record: Path) -> list[str]:
    return [p[0]["text"] for p in _records(record, "prompt")]


def test_agy_exiting_is_named_and_agy_starts_again_once_with_the_newest_frame(
    tmp_path, monkeypatch
):
    plan = [[{"text": "Ready."}], [{"call": ["act", CHUNK]}]]
    script, record = _fake_agy(tmp_path, plan, exits={"0": [1, 3]})
    reports: list[str] = []
    monkeypatch.setattr(
        antigravity, "report", lambda msg, *a, **kw: reports.append(msg % a)
    )
    ad = _adapter(tmp_path, agy_bin=str(script))
    # The old agy's reader outlives the stop and puts its EOF after the drain,
    # just before the new agy starts: the restarted turn must not see it.
    stop, launch, late = ad._stop, ad._launch, []

    def stop_then_late_eof() -> None:
        old = ad._gen
        stop()
        late.append(old)

    def launch_after_late_eof() -> None:
        if late:
            ad._read(late[0], io.BytesIO(b""))
            assert ad._inbox.empty()
        launch()

    monkeypatch.setattr(ad, "_stop", stop_then_late_eof)
    monkeypatch.setattr(ad, "_launch", launch_after_late_eof)
    turns: list[Any] = [UserTurn("Frame one.", [FRAME])]
    try:
        with pytest.raises(AdapterError, match=r"^agy exited \(exit code 3\)$") as err:
            ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert not isinstance(err.value, AdapterFatal)
        turns.append(UserTurn("Frame two.", [FRAME]))
        turn = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [c.name for c in turn.assistant.tool_calls] == ["act"]
        assert ad.restarts == 1
    finally:
        ad.close()
    assert len(_records(record, "argv")) == 2
    # Same command, environment and game home; no new login copied in.
    first, again = _records(record, "argv"), _records(record, "env")
    assert first[0] == first[1] and again[0] == again[1]
    gemini = _records(record, "gemini_files")
    assert len(gemini) == 2 and gemini[1] == gemini[0]
    assert "antigravity-cli/antigravity-oauth-token" in gemini[0]
    # The new agy gets the rules, then only the newest frame.
    prompts = _prompts(record)
    assert prompts[0] == prompts[2] == "RULES"
    assert "Frame one." in prompts[1] and "Frame two." in prompts[3]
    assert "Frame one." not in prompts[3]
    assert reports == [
        "agy exited (exit code 3); restart 1/1; the restarted agy starts without "
        "the game's earlier conversation."
    ]


def test_agy_started_in_one_turn_s_thread_lives_on_after_that_thread_ends(tmp_path):
    """The r14b shape: the real-time harness runs each turn on a thread of its
    own. agy (here with the parent-death signal bwrap --die-with-parent sets,
    on Linux) is started in the first turn's thread; the second turn, on a new
    thread after the first has ended, still finds the same agy."""
    plan = [
        [{"text": "Ready."}],
        [{"call": ["act", CHUNK]}, {"text": "Done."}],
    ]
    script, record = _fake_agy(tmp_path, plan, pdeathsig=True)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    got: list = []

    def turn() -> None:
        got.append(ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60)))

    try:
        first = threading.Thread(target=turn)
        first.start()
        first.join()
        assert got[0].assistant.tool_calls[0].name == "act"
        turns.append(got[0].assistant)
        result = ToolResult("tc-1", "act", "Played 20 steps.", images=[FRAME])
        turns.append(ToolResultsTurn([result]))
        second = threading.Thread(target=turn)
        second.start()
        second.join()
        assert got[1].assistant.text == "Done."
        assert not ad._gone() and ad.restarts == 0
    finally:
        ad.close()
    assert len(_records(record, "argv")) == 1  # one agy, never started again


def test_an_earlier_agy_s_reader_puts_nothing_in_the_inbox(tmp_path):
    # A reader of an agy that was started again (its output still open past the
    # stop, say through a child outside agy's process group) must not end the
    # new agy's turns with its late EOF.
    ad = _adapter(tmp_path)
    ad._gen = 2
    ad._read(1, io.BytesIO(b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n'))
    assert ad._inbox.empty()
    ad._read(1, io.BytesIO(b""))  # its EOF alone
    assert ad._inbox.empty()
    ad._read(2, io.BytesIO(b""))
    assert ad._inbox.get_nowait() is None
    ad.close()


def test_a_second_agy_exit_ends_the_game_as_failed(tmp_path, monkeypatch):
    plan = [[{"text": "Ready."}], [{"call": ["act", CHUNK]}]]
    script, record = _fake_agy(tmp_path, plan, exits={"0": [1, 3], "1": [1, -9]})
    monkeypatch.setattr(antigravity, "report", lambda *a, **kw: None)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list[Any] = [UserTurn("Frame one.", [FRAME])]
    try:
        with pytest.raises(AdapterError, match=r"exit code 3"):
            ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        # The restarted agy exits too: no restart left, so this turn and every
        # later one end the game.
        for frame in ("Frame two.", "Frame three."):
            turns.append(UserTurn(frame, [FRAME]))
            with pytest.raises(
                AdapterFatal,
                match=r"^agy exited \(signal SIGKILL\); no restart left \(1/1 used\); "
                "ending the game as failed$",
            ):
                ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()
    assert len(_records(record, "argv")) == 2


#: Antigravity's log line when the sign-in's quota is used up (the account and
#: request parts are made up), and the error the game ends with.
QUOTA_429 = (
    "E1217 08:37:20.641949 1234 executor.go:88] agent executor error for"
    " someone@example.com: generating and executing: transport error"
    " (ResourceExhausted, HTTP 429): Individual quota reached. Please upgrade your"
    " subscription to increase your limits. Resets in 69h29m34s.:"
    " RESOURCE_EXHAUSTED (code 429)\n"
)
QUOTA_END = (
    r"^agy hit your usage limit \(HTTP 429 RESOURCE_EXHAUSTED: quota reached;"
    r" resets in 69h29m34s\); no turn can play until the quota resets or another"
    r" sign-in is used; ending the game as failed$"
)


def test_a_quota_refusal_in_agys_log_ends_the_game_as_failed(tmp_path):
    # Antigravity ends a turn its model request was refused for (HTTP 429) with
    # no tool call and no error; only its own log says why. Before, that was an
    # empty turn ("No act for this frame") every frame until the act timeout.
    plan = [
        [{"text": "Ready."}],
        [{"log": "I1217 08:37:19.1 1234 x.go:1] starting a turn\n" + QUOTA_429}],
    ]
    script, record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list[Any] = [UserTurn("Frame one.", [FRAME])]
    try:
        with pytest.raises(AdapterFatal, match=QUOTA_END) as first:
            ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        # Every later turn ends the same way, without asking agy again.
        turns.append(UserTurn("Frame two.", [FRAME]))
        with pytest.raises(AdapterFatal) as later:
            ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()
    assert later.value is first.value
    assert "someone@example.com" not in str(first.value)
    assert len(_prompts(record)) == 2


def test_a_quota_refusal_on_the_rules_turn_ends_the_game_too(tmp_path):
    plan = [[{"log": QUOTA_429}]]
    script, _record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    try:
        with pytest.raises(AdapterFatal, match=QUOTA_END):
            ad.converse(
                ConverseInput("RULES", [ACT], [UserTurn("Frame one.", [FRAME])], 60)
            )
    finally:
        ad.close()


def test_quota_lines_logged_before_the_game_end_no_game(tmp_path):
    # Only what agy logs during this game counts: an old quota line already in
    # the log folder (a reused folder) does not end the game, a new one does,
    # and its reset time is read whatever its case. Upper-case units come out
    # lower-case, the form the runner's AG_QUOTA_RESET parses.
    assert "69h29m34s" in QUOTA_429
    plan = [
        [{"text": "Ready."}],
        [{"call": ["act", CHUNK]}],
        [
            {
                "log": QUOTA_429.replace("Resets in", "resets in").replace(
                    "69h29m34s", "69H29M34S"
                )
            }
        ],
    ]
    script, _record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    logs = ad._app / "log"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "acp-server-1.log").write_text(QUOTA_429)
    (logs / "acp-server-0.log").write_text(QUOTA_429)
    turns: list[Any] = [UserTurn("Frame one.", [FRAME])]
    try:
        out = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [c.name for c in out.assistant.tool_calls] == ["act"]
        turns.append(UserTurn("Frame two.", [FRAME]))
        with pytest.raises(AdapterFatal, match=QUOTA_END):
            ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()


def test_other_log_lines_end_no_game(tmp_path):
    # A passing rate limit is no quota end, and a line still being written is
    # read whole at a later turn's end.
    busy = (
        "W1217 08:37:20.1 1234 x.go:9] retrying: HTTP 429 RESOURCE_EXHAUSTED:"
        " Resource has been exhausted (e.g. check quota).\n"
    )
    plan = [
        [{"text": "Ready."}],
        [{"log": busy, "text": "Waiting."}],
        [{"log": "I1217 08:37:21.1 1234 x.go:1] a partial li"}],
        [{"call": ["act", CHUNK]}],
    ]
    script, _record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list[Any] = []
    try:
        for i in range(3):
            turns.append(UserTurn(f"Frame {i}.", [FRAME]))
            out = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [c.name for c in out.assistant.tool_calls] == ["act"]
    finally:
        ad.close()
    assert ad._fatal is None


def test_a_fifo_or_link_in_agys_log_folder_is_never_read(tmp_path):
    # agy owns its log folder: a FIFO there must not block the turn's end, and a
    # link to a file with the quota words is not followed.
    elsewhere = tmp_path / "elsewhere.log"
    elsewhere.write_text(QUOTA_429)
    plan = [[{"text": "Ready."}], [{"text": "Thinking."}], [{"call": ["act", CHUNK]}]]
    script, _record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list[Any] = [UserTurn("Frame one.", [FRAME])]
    try:
        ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        logs = ad._app / "log"
        logs.mkdir(exist_ok=True)
        os.mkfifo(logs / "a-fifo.log")
        (logs / "b-link.log").symlink_to(elsewhere)
        turns.append(UserTurn("Frame two.", [FRAME]))
        out = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [c.name for c in out.assistant.tool_calls] == ["act"]
    finally:
        ad.close()
    assert ad._fatal is None


def test_a_game_on_a_used_up_quota_ends_as_failed_with_the_error(
    tmp_path, server_factory, make_client
):
    server = server_factory(frames=6, miss_unanswered=True)
    client = make_client(server)
    plan = [[{"text": "Ready."}], [{"log": QUOTA_429}]]
    script, _record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    try:
        summary = ZeroShotHarness(
            client, ad, HarnessConfig(label="agy", runs_root=tmp_path / "runs")
        ).run()
    finally:
        ad.close()
    assert summary.agent_failed and summary.acts == 0 and server.misses == 0
    assert len(summary.errors) == 1
    assert summary.errors[0].startswith("agy hit your usage limit (HTTP 429")
    assert "someone@example.com" not in summary.errors[0]


def test_a_new_message_while_a_turn_is_open_cancels_it(tmp_path):
    plan = [
        [{"text": "Ready."}],
        [{"call": ["act", CHUNK]}, {"think": "Still thinking", "hang": True}],
        [{"think": "A new frame", "call": ["act", CHUNK]}],
    ]
    script, record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    try:
        first = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        call = first.assistant.tool_calls[0]
        turns.append(first.assistant)
        # The act was refused and the decision ran out: the harness answers the
        # call and shows the next frame as a new message.
        turns.append(ToolResultsTurn([ToolResult(call.id, "act", "No.", [], True)]))
        turns.append(UserTurn("Missed. Decision frame.", [FRAME]))
        second = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [c.name for c in second.assistant.tool_calls] == ["act"]
        assert second.reasoning == "A new frame"
        # The cancelled turn's usage comes with the next act.
        assert second.usage is not None and second.usage.calls == 1
        assert second.usage.input_tokens == 200 + 1000 + 10
    finally:
        ad.close()
    sent = [m.get("method") for m in _records(record, "in") if "method" in m]
    assert sent == [
        "initialize",
        "session/new",
        "session/set_model",
        "session/prompt",
        "session/prompt",
        "session/cancel",
        "session/prompt",
    ]
    answers = _records(record, "tool_answer")
    assert answers[0]["result"] == {
        "content": [{"type": "text", "text": "No."}],
        "isError": True,
    }


def test_required_isolation_rejects_native_sandbox_bypass(tmp_path, monkeypatch):
    ad = _adapter(tmp_path)
    try:
        monkeypatch.setenv("AUBG_AGENT_ISOLATION", "required")
        assert "--sandbox" in ad.command()
        assert ad.tool_allowed("run_command", {"CommandLine": "ls"})
        assert not ad.tool_allowed(
            "run_command", {"CommandLine": "ls", "BypassSandbox": True}
        )
    finally:
        ad.close()


def test_only_the_allowed_tools_run(tmp_path):
    ad = _adapter(tmp_path, web_search=False)
    work = ad.workdir
    plan = [
        [{"text": "Ready."}],
        [
            {"tool": ["run_command", {"CommandLine": "ls"}]},
            {"tool": ["read_file", {"Path": "/etc/hostname"}]},
            {"tool": ["write_file", {"Path": str(work / "notes.md")}]},
            {"tool": ["edit_file", {"Path": "notes.md"}]},
            {"tool": ["write_file", {"Path": str(work / ".." / "escape.md")}]},
        ],
        [{"tool": ["search_web", {"query": "pubg"}]}],
        [{"tool": ["run_workflow", {"Script": "print(1)"}]}],
        [{"quiet": "invoke_subagent"}],
    ]
    script, record = _fake_agy(tmp_path, plan)
    ad._agy = str(script)
    turns: list = []
    try:
        for n in range(4):
            turns.append(UserTurn(f"Frame {n}."))
            turn = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
            assert turn.assistant.tool_calls == []
            turns.append(turn.assistant)
    finally:
        ad.close()
    outcomes = [
        (p["tool"], p["outcome"].get("optionId") or p["outcome"]["outcome"])
        for p in _records(record, "permission")
    ]
    # Commands, reading, writes in the work folder run. A write outside it, web
    # search when it is off and every other tool stop the turn as soon as the
    # model calls them (Antigravity asks no permission for a write), so the
    # permission asked afterwards is answered as cancelled.
    assert outcomes == [
        ("run_command", "allow"),
        ("read_file", "allow"),
        ("write_file", "allow"),
        ("edit_file", "allow"),
        ("write_file", "cancelled"),
        ("search_web", "cancelled"),
        ("run_workflow", "cancelled"),
    ]
    # A tool that asks no permission (a sub-agent) stops the turn too.
    assert _records(record, "cancelled_on") == ["invoke_subagent"]
    sent = [m.get("method") for m in _records(record, "in")]
    assert sent.count("session/cancel") == 4


def test_an_mcp_call_named_as_agy_names_it_reaches_the_harness(tmp_path):
    # agy 1.5.26 sends an MCP tool call as name call_mcp_tool, title "MCP Tool
    # act"; before this was read, every act was refused and the turn cancelled.
    plan = [
        [{"text": "Ready."}],
        [{"call": ["act", CHUNK]}, {"text": "Done."}],
    ]
    script, record = _fake_agy(tmp_path, plan, acp_names=True)
    ad = _adapter(tmp_path, agy_bin=str(script))
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    try:
        first = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert [(c.id, c.name, c.arguments) for c in first.assistant.tool_calls] == [
            ("tc-1", "act", CHUNK)
        ]
        turns.append(first.assistant)
        turns.append(ToolResultsTurn([ToolResult("tc-1", "act", "Played.")]))
        second = ad.converse(ConverseInput("RULES", [ACT], turns, timeout_s=60))
        assert second.assistant.tool_calls == [] and second.assistant.text == "Done."
    finally:
        ad.close()
    outcomes = [
        (p["tool"], p["outcome"].get("optionId"))
        for p in _records(record, "permission")
    ]
    assert outcomes == [("mcp_aubg_act", "allow")]
    assert len(_records(record, "tool_answer")) == 1
    sent = [m.get("method") for m in _records(record, "in")]
    assert "session/cancel" not in sent


def test_an_mcp_call_of_a_tool_not_in_the_game_is_refused(tmp_path):
    # Only the exact title of a tool of this game's own list is taken: any
    # other call_mcp_tool ends the turn, and its permission is not given.
    plan = [[{"text": "Ready."}], [{"call": ["other", {}]}]]
    script, record = _fake_agy(tmp_path, plan, acp_names=True)
    ad = _adapter(tmp_path, agy_bin=str(script))
    try:
        turn = ad.converse(
            ConverseInput("RULES", [ACT], [UserTurn("Frame.")], timeout_s=60)
        )
        assert turn.assistant.tool_calls == []
        assert ad.harness_tool({"name": "call_mcp_tool", "title": "MCP Tool act"}) == (
            "act"
        )
        assert ad.harness_tool({"name": "mcp_aubg_act"}) == "act"
        for call in (
            {"name": "call_mcp_tool", "title": "MCP Tool other"},
            {"name": "call_mcp_tool", "title": "MCP Tool act "},
            {"name": "call_mcp_tool", "title": "mcp tool act"},
            {"name": "call_mcp_tool"},
            {"name": "run_workflow", "title": "MCP Tool act"},
            {"name": "mcp_aubg_other"},
        ):
            assert ad.harness_tool(call) is None
    finally:
        ad.close()
    outcomes = [
        (p["tool"], p["outcome"].get("optionId") or p["outcome"]["outcome"])
        for p in _records(record, "permission")
    ]
    assert outcomes == [("mcp_aubg_other", "cancelled")]
    assert _records(record, "tool_answer") == []
    sent = [m.get("method") for m in _records(record, "in")]
    assert sent.count("session/cancel") == 1


def test_the_command_and_the_sandbox_hide_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for d in (".ssh", ".gemini", ".claude-other", ".config/gcloud"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / ".netrc").write_text("machine example")
    ad = _adapter(tmp_path, sandbox=True, agy_bin="agy")
    try:
        argv = ad.argv()
        servers = ad.mcp_servers()
    finally:
        ad.close()
    game = ad.workdir.parent
    cmd = argv[argv.index("agy") :]
    assert cmd == ["agy", "acp", "--gemini-dir", str(game / "home" / ".gemini"),
                   "--disable-telemetry"]  # fmt: skip
    assert "--dangerously-skip-permissions" not in cmd
    assert servers[0]["name"] == "aubg" and servers[0]["env"] == []
    assert servers[0]["args"][1].endswith("mcp_relay.py")
    assert servers[0]["args"][-1] == str(game / "ctl" / "mcp.sock")

    box = argv[: argv.index("agy")]
    assert box[:5] == ["bwrap", "--die-with-parent", "--ro-bind", "/", "/"]
    assert "--unshare-net" not in box  # Antigravity needs its model's API

    def pair(path: Path) -> list[str]:
        i = box.index(str(path))
        return box[i - 1 : i + 1] if box[i - 1] == "--tmpfs" else box[i - 2 : i + 1]

    for d in (".ssh", ".gemini", ".claude-other", ".config/gcloud", "gemini"):
        assert pair(tmp_path / d) == ["--tmpfs", str(tmp_path / d)]
    assert pair(tmp_path / ".netrc")[:2] == ["--ro-bind", "/dev/null"]
    assert box.index(str(tmp_path / "games")) < box.index(str(game / "home"))
    for d, how in (
        (game / "home", "--bind"),
        (game / "work", "--bind"),
        (game / "ctl", "--ro-bind"),
    ):
        i = box.index(str(d))
        assert box[i - 1 : i + 2] == [how, str(d), str(d)]
    assert box[-2:] == ["--chdir", str(game / "work")]


@pytest.mark.parametrize(
    ("model", "effort", "listed", "options", "picked", "level"),
    [
        # Model ids carry the effort.
        ("gemini-4-neon", "high", MODELS, [], "gemini-4-neon-high", None),
        # The name a person reads works too, and the effort's own spelling.
        ("Gemini 4 Neon", "xhigh", MODELS, [], "gemini-4-neon-xhigh", None),
        # A model named with its effort, and no separate effort.
        ("gemini-4-carbon-medium", None, MODELS, [], "gemini-4-carbon-medium", None),
        # The model listed once, its effort a thought-level option.
        (
            "Gemini 4 Carbon",
            "high",
            {"availableModels": [{"modelId": "gc", "name": "Gemini 4 Carbon"}]},
            [
                {
                    "id": "thinking",
                    "category": "thought_level",
                    "options": [
                        {"value": "lvl-low", "name": "Low"},
                        {"value": "lvl-high", "name": "High"},
                    ],
                }
            ],
            "gc",
            ("thinking", "lvl-high"),
        ),
    ],
)
def test_the_model_and_effort_are_chosen_from_the_session(
    tmp_path, model, effort, listed, options, picked, level
):
    ad = AntigravityAdapter(
        model,
        effort=effort,
        login_home=_login(tmp_path),
        games_dir=tmp_path / "games",
        sandbox=False,
    )
    sent: list[tuple[str, dict]] = []
    ad._session = "s-1"
    ad._request = lambda method, params, timeout, **kw: sent.append((method, params))  # type: ignore[method-assign]
    try:
        ad._choose_model({"models": listed, "configOptions": options})
    finally:
        ad.close()
    assert sent[0] == ("session/set_model", {"sessionId": "s-1", "modelId": picked})
    if level is None:
        assert len(sent) == 1
    else:
        assert sent[1] == (
            "session/set_config_option",
            {"sessionId": "s-1", "configId": level[0], "value": level[1]},
        )
    assert ad.model_id == picked
    assert ad.accepted_effort == (level[1] if level else picked.rsplit("-", 1)[1])
    assert not ad.selection_refused
    assert ad.selections == ((picked, ad.accepted_effort),)
    assert ad.sessions_started == 1


@pytest.mark.parametrize("method", ["session/set_model", "session/set_config_option"])
def test_a_selection_answer_without_a_result_is_no_acknowledgement(tmp_path, method):
    ad = _adapter(tmp_path)
    ad._session = "session"
    ad._send = lambda msg: None  # type: ignore[method-assign]

    def bare(name, params, timeout, need_result=False):
        rid = ad._next_id + 1  # the id _request gives this call
        ad._held.append(
            ("out", {"id": rid} if name == method else {"id": rid, "result": {}})
        )
        return type(ad)._request(
            ad, name, params, timeout=timeout, need_result=need_result
        )

    ad._request = bare  # type: ignore[method-assign]
    try:
        with pytest.raises(AdapterError, match="without a result"):
            ad._choose_model(
                {
                    "models": {"availableModels": [{"modelId": "gemini-4-neon"}]},
                    "configOptions": [
                        {
                            "category": "thought_level",
                            "id": "thinking",
                            "options": [{"value": "high"}],
                        }
                    ],
                }
            )
    finally:
        ad.close()
    assert ad.selection_refused
    assert ad.selections == ()
    assert ad.accepted_effort is None


def test_a_failed_restart_keeps_the_earlier_selection_with_its_scope(tmp_path):
    ad = _adapter(tmp_path)
    ad._session = "session"
    ad._request = lambda method, params, timeout, **kw: {}  # type: ignore[method-assign]
    new = {"models": {"availableModels": [{"modelId": "gemini-4-neon-high"}]}}
    try:
        ad._choose_model(new)
        first = ad.selections
        ad._stop = lambda: None  # type: ignore[method-assign]
        ad._exit_how = lambda: "exit 1"  # type: ignore[method-assign]

        def launch():
            raise AdapterError("no session")

        ad._launch = launch  # type: ignore[method-assign]
        with pytest.raises(AdapterError, match="did not start again"):
            ad._restart(
                ConverseInput("rules", [], [UserTurn("frame", [])], timeout_s=5)
            )
    finally:
        ad.close()
    assert first and ad.selections == first
    assert ad.sessions_started == 2
    # The failed session acknowledged nothing: no current selection.
    assert ad.model_id is None and ad.accepted_effort is None


@pytest.mark.parametrize("refused", ["session/set_model", "session/set_config_option"])
def test_only_acknowledged_settings_survive_refusal(tmp_path, refused):
    ad = _adapter(tmp_path)
    ad._session = "session"

    def request(method, params, timeout, **kw):
        if method == refused:
            raise AdapterError("refused")

    ad._request = request
    try:
        with pytest.raises(AdapterError, match="refused"):
            ad._choose_model(
                {
                    "models": {"availableModels": [{"modelId": "gemini-4-neon"}]},
                    "configOptions": [
                        {
                            "category": "thought_level",
                            "id": "thinking",
                            "options": [{"value": "high"}],
                        }
                    ],
                }
            )
        assert ad.selection_refused
        assert ad.accepted_effort is None
        assert ad.model_id == (
            None if refused == "session/set_model" else "gemini-4-neon"
        )
    finally:
        ad.close()


def test_a_model_or_effort_the_session_does_not_offer_is_named(tmp_path):
    ad = _adapter(tmp_path)  # gemini-4-neon at high
    ad._effort = "low"
    try:
        with pytest.raises(AdapterFatal, match="offers no model 'gemini-4-neon' at"):
            ad._choose_model({"models": MODELS})
        with pytest.raises(AdapterError, match="Gemini 4 Neon \\(High\\)"):
            ad._choose_model({"models": MODELS})
        with pytest.raises(AdapterFatal, match="lists no models"):
            ad._choose_model({"models": {}})
    finally:
        ad.close()
    assert slug("Gemini 4 Neon (XHigh)") == "gemini-4-neon-xhigh"


def test_antigravity_games_declare_their_own_harness_name(tmp_path):
    ad = get_adapter(
        "antigravity",
        model="gemini-4-neon",
        login_home=_login(tmp_path),
        games_dir=tmp_path / "games",
        sandbox=False,
    )
    try:
        assert isinstance(ad, AntigravityAdapter) and ad.effort == "medium"
        harness = ZeroShotHarness(SimpleNamespace(), ad, HarnessConfig(label="t"))
        assert harness.harness_version() == (
            f"harness-{HARNESS_VERSION}-soundfile-frames-agymsg"
        )
        frames = ZeroShotHarness(
            SimpleNamespace(), ad, HarnessConfig(label="t", step_frames="sheet_last")
        )
        assert frames.harness_version() == (
            f"harness-{HARNESS_VERSION}-soundfile-agymsg"
        )
        with pytest.raises(AdapterError, match="zero-shot harness only"):
            ad.decide(SimpleNamespace())  # type: ignore[arg-type]
    finally:
        ad.close()


def test_repeated_frame_preserves_the_adapter_error(
    tmp_path, run_adapter_game, client, sleeps, monkeypatch
):
    ad = _adapter(tmp_path)
    failure = AdapterError("cannot open the tool socket")

    def fail(_input):
        raise failure

    def poll(delay):
        sleeps.append(delay)
        assert len(sleeps) <= 2, "unbounded wait for the next frame"

    monkeypatch.setattr(ad, "converse", fail)
    monkeypatch.setattr(client, "_sleep", poll)
    try:
        with pytest.raises(AdapterError) as caught:
            run_adapter_game(client, ad, "agy")
        assert caught.value is failure
        assert len(sleeps) == 2
    finally:
        ad.close()


def test_a_game_through_antigravity_sends_its_reasoning_and_usage(
    tmp_path, run_adapter_game, server_factory, make_client
):
    # One frame: the act ends the game while Antigravity's turn is still open,
    # so that turn's usage goes with the game's end.
    server = server_factory(frames=1)
    client = make_client(server)
    plan = [
        [{"text": "Ready."}],
        [{"think": "Push forward", "call": ["act", CHUNK]}, {"hang": True}],
    ]
    script, record = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    try:
        run_adapter_game(client, ad, "agy")
    finally:
        ad.close()
    assert len(server.act_bodies) == 1
    act = json.loads(server.act_bodies[0])
    assert act["reasoning"] == "Push forward"
    assert act["reasoning_kind"] == "summary"
    assert act["usage"]["billing"] == "subscription"
    assert act["usage"]["calls"] == 1  # the rules' turn
    end = json.loads(next((tmp_path / "runs").rglob("end_usage.json")).read_text())
    assert end["usage"]["calls"] == 1 and end["usage"]["billing"] == "subscription"
    assert end["usage"]["input_tokens"] == 200 + 1000 + 10
    assert "session/cancel" in [m.get("method") for m in _records(record, "in")]


# ------------------------------------------------------------- agent trace


def test_a_game_leaves_its_trace_with_its_searches_and_no_login(
    tmp_path, run_adapter_game, server_factory, make_client, trace_dir, trace_lines
):
    server = server_factory(frames=1)
    client = make_client(server)
    plan = [
        [{"text": "Ready."}],
        [
            {"tool": ["search_web", {"query": "sanhok bridges"}]},
            {"call": ["act", CHUNK]},
            {"hang": True},
        ],
    ]
    script, _ = _fake_agy(tmp_path, plan)
    ad = _adapter(tmp_path, agy_bin=str(script))
    try:
        run_adapter_game(client, ad, "t")
    finally:
        ad.close()
    lines = trace_lines()
    assert lines[0]["schema"] == "aubg-trace/1"
    assert sum(r["kind"] == "message" for r in lines) == 1
    calls = [r for r in lines if r["kind"] == "tool_call"]
    assert [r["tool"] for r in calls] == ["web_search", "act"]
    assert calls[0]["arguments"] == {"query": "sanhok bridges"}
    assert lines[-1]["kind"] == "end"
    text = next(trace_dir.glob("*.jsonl")).read_text("utf-8")
    assert "tok-1" not in text and "refresh-1" not in text


def test_the_sandbox_hides_the_trace_folder(tmp_path, monkeypatch, trace_dir):
    monkeypatch.setenv("HOME", str(tmp_path))
    ad = _adapter(tmp_path)
    try:
        assert trace_dir in ad._hidden()
    finally:
        ad.close()


def test_a_kept_session_log_takes_the_transcript_not_the_conversation_database(
    tmp_path, trace_dir
):
    ad = _adapter(tmp_path, keep_harness_log=True, sandbox=True)
    game_dir = ad.workdir.parent
    ad.bind_session("s-se-agy", "harness-test")
    app = game_dir / "home" / ".gemini" / "antigravity-cli"
    logs = app / "brain" / "c1" / ".system_generated" / "logs"
    logs.mkdir(parents=True)
    (logs / "transcript.jsonl").write_text("{}\n")
    (app / "conversations").mkdir(parents=True)
    (app / "conversations" / "c1.db").write_bytes(b"db")
    ad._trace_log.write("<", {"method": "session/update"})
    ad.close()
    harness = trace_dir / "s-se-agy" / "harness"
    assert b"session/update" in gzip.decompress(
        (harness / "adapter-messages.log.gz").read_bytes()
    )
    kept = harness / ".gemini" / "antigravity-cli"
    assert (
        kept / "brain" / "c1" / ".system_generated" / "logs" / "transcript.jsonl.gz"
    ).exists()
    assert not (kept / "conversations").exists()
    assert not game_dir.exists()
