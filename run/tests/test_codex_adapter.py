"""The Codex adapter (``aubg play --adapter codex``) against a fake app server.

The fake speaks the part of ``codex app-server``'s JSON-RPC the adapter uses and
records what it was sent, so the tests check the adapter's side of the protocol
without Codex, a login or a network.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import gzip
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import aubg.adapters.agent_cli as agent_cli
import aubg.adapters.codex as codex_mod
from aubg.adapters.agent_cli import popen
from aubg.adapters.base import (
    AdapterError,
    AdapterFatal,
    ConverseInput,
    ImageInput,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
)
from aubg.adapters.codex import (
    DENY_PROFILE,
    SKILL_NAME,
    CodexAdapter,
    CodexLeanAdapter,
    skill_text,
)
from aubg.harness import HarnessConfig
from aubg.harness.tool_loop import ZeroShotHarness
from aubg.harness.version import HARNESS_VERSION

#: The real lock path (conftest's autouse fixture replaces it for every test).
REAL_LOCK_PATH = codex_mod._account_lock_path

FAKE = r"""
import json, os, sys
RECORD = {record!r}

def rec(kind, body):
    with open(RECORD, "a") as f:
        f.write(json.dumps({{"kind": kind, "body": body}}) + "\n")

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

rec("argv", sys.argv[1:])
rec("env", {{"CODEX_HOME": os.environ.get("CODEX_HOME"), "TMPDIR": os.environ.get("TMPDIR"),
            "dropped_present": sorted(k for k in os.environ if k.startswith(("AUBG_", "OPENAI_")))}})
roots = []
for line in sys.stdin:
    msg = json.loads(line)
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {{}}
    rec("in", msg)
    if method == "initialize":
        send({{"id": rid, "result": {{}}}})
    elif method == "account/rateLimits/read":
        if {limits!r}:
            send({{"id": rid, "result": {{"accountId": "acct-not-kept", "rateLimits": {{
                "limitId": "codex", "planType": "pro", "credits": None,
                "primary": {{"usedPercent": 41, "resetsAt": 1765200000, "windowDurationMins": 300}},
                "secondary": {{"usedPercent": 72, "resetsAt": 1765700000, "windowDurationMins": 10080}}}}}}}})
    elif method == "skills/extraRoots/set":
        roots = params["extraRoots"]
        send({{"id": rid, "result": {{}}}})
    elif method == "skills/list":
        found = []
        for r in roots:
            p = os.path.join(r, "{skill}", "SKILL.md")
            if os.path.exists(p):
                found.append({{"name": "{skill}", "path": p}})
                rec("skill", open(p).read())
        send({{"id": rid, "result": {{"data": [{{"skills": found}}]}}}})
    elif method == "thread/start":
        # Codex applies a configured permission profile only when no sandbox
        # mode is given with the thread.
        prof = [a.split("=", 1)[1] for a in sys.argv if a.startswith("default_permissions=")]
        active = {{"id": json.loads(prof[0]), "extends": None}} if prof and "sandbox" not in params else None
        send({{"id": rid, "result": {{"thread": {{"id": "thread-1"}}, "activePermissionProfile": active,
              "model": "server-model", "reasoningEffort": "medium"}}}})
    elif method == "turn/start":
        if params.get("effort") == "refuse":
            send({{"id": rid, "error": {{"message": "refused"}}}})
            continue
        noid = {{"noid-null": {{"id": None}}, "noid-missing": {{}}, "noid-empty": {{"id": ""}}}}
        if params.get("effort") in noid:  # an answer that opens no turn
            send({{"id": rid, "result": {{"turn": noid[params["effort"]]}}}})
            continue
        send({{"id": rid, "result": {{"turn": {{"id": "turn-1"}}}}}})
        for item in {reasoning_items!r}:
            send({{"method": "item/completed", "params": {{"item": item}}}})
        send({{"method": "thread/tokenUsage/updated", "params": {{"tokenUsage": {{"total": {{"inputTokens": 1000, "cachedInputTokens": 0, "outputTokens": 20, "reasoningOutputTokens": 5}}}}}}}})
        if {limits!r}:  # a sparse update: the primary window only
            send({{"method": "account/rateLimits/updated", "params": {{"rateLimits": {{
                "limitId": "codex", "primary": {{"usedPercent": 43, "resetsAt": 1765200000, "windowDurationMins": 300}},
                "secondary": None}}}}}})
            # Another limit's update: it must not mix with the codex limit.
            send({{"method": "account/rateLimits/updated", "params": {{"rateLimits": {{
                "limitId": "codex_other", "planType": "pro",
                "primary": {{"usedPercent": 9, "resetsAt": 1765300000, "windowDurationMins": 300}}}}}}}})
        send({{"id": 900, "method": "item/tool/call", "params": {{"callId": "call-1", "tool": "act", "arguments": {{"chunk": [{{"keys": ["w"], "repeat": 20}}]}}}}}})
    elif method == "turn/steer":
        send({{"id": rid, "result": {{}}}})
    elif rid == 900 and "result" in msg:
        # Codex 0.177.3 emits post-tool summaries with concurrent summaries off.
        if ("--disable", "concurrent_reasoning_summaries") in list(zip(sys.argv, sys.argv[1:])):
            send({{"method": "item/completed", "params": {{"item": {{"type": "reasoning", "summary": ["After the act"]}}}}}})
        send({{"method": "thread/tokenUsage/updated", "params": {{"tokenUsage": {{"total": {{"inputTokens": 2500, "cachedInputTokens": 900, "outputTokens": 30, "reasoningOutputTokens": 5}}}}}}}})
        send({{"method": "turn/completed", "params": {{"turn": {{"status": "completed"}}}}}})
"""


def _fake_codex(
    tmp_path: Path, reasoning_items=None, limits: bool = True
) -> tuple[Path, Path]:
    if reasoning_items is None:
        reasoning_items = [{"type": "reasoning", "summary": ["Looking at the frame"]}]
    record = tmp_path / "record.jsonl"
    script = tmp_path / "fake-codex"
    script.write_text(
        f"#!{sys.executable}\n"
        + FAKE.format(
            record=str(record),
            skill=SKILL_NAME,
            reasoning_items=reasoning_items,
            limits=limits,
        )
    )
    script.chmod(0o755)
    return script, record


def _records(record: Path, kind: str) -> list:
    return [
        r["body"]
        for r in map(json.loads, record.read_text().splitlines())
        if r["kind"] == kind
    ]


def _adapter(tmp_path: Path, **kw) -> CodexAdapter:
    login = tmp_path / "login"
    login.mkdir(exist_ok=True)
    (login / "auth.json").write_text(
        json.dumps({"last_refresh": "2026-01-01T00:00:00Z"})
    )
    kw.setdefault("sandbox", False)
    kw.setdefault("effort", "high")
    return CodexAdapter(
        "gpt-test", login_home=login, games_dir=tmp_path / "games", **kw
    )


ACT = ToolSpec(
    "act",
    "Play keys and mouse.",
    {"type": "object", "properties": {"chunk": {"type": "array"}}},
)
FRAME = ImageInput(b"\x89PNG frame", "image/png", "Decision frame:")


def test_thread_defaults_and_acknowledged_turn_efforts(tmp_path):
    script, record = _fake_codex(tmp_path)
    ad = _adapter(tmp_path, codex_bin=str(script), effort="low")
    turns = []
    try:
        assert ad.thread_default_effort is ad.thread_default_model is None
        assert ad.turns_acknowledged == 0
        for effort in ("low", "low", "high"):
            ad._effort = effort
            turns.append(UserTurn("frame", [FRAME]))
            ad.converse(ConverseInput("rules", [ACT], turns, timeout_s=5))
            assert ad.thread_default_model == "server-model"
            assert ad.thread_default_effort == "medium"
            assert ad.accepted_efforts[effort] >= 1
            turns.append(ToolResultsTurn([ToolResult("call-1", "act", "done")]))
            ad.converse(ConverseInput("rules", [ACT], turns, timeout_s=5))
        assert not ad.turn_start_refused
        ad._effort = "refuse"
        turns.append(UserTurn("frame", [FRAME]))
        with pytest.raises(AdapterError, match="refused"):
            ad.converse(ConverseInput("rules", [ACT], turns, timeout_s=5))
    finally:
        ad.close()
    assert ad.turn_start_refused
    assert ad.accepted_efforts == {"low": 2, "high": 1}
    assert ad.turns_acknowledged == 3
    assert [
        m["params"]["effort"]
        for m in _records(record, "in")
        if m.get("method") == "turn/start"
    ] == ["low", "low", "high", "refuse"]


@pytest.mark.parametrize("effort", ["noid-null", "noid-missing", "noid-empty"])
def test_a_turn_start_without_a_turn_id_is_no_acknowledgement(tmp_path, effort):
    script, _ = _fake_codex(tmp_path)
    ad = _adapter(tmp_path, codex_bin=str(script), effort=effort)
    try:
        with pytest.raises(AdapterError, match="without a turn id"):
            ad.converse(
                ConverseInput("rules", [ACT], [UserTurn("frame", [FRAME])], timeout_s=5)
            )
    finally:
        ad.close()
    assert ad.turns_acknowledged == 0
    assert not ad.accepted_efforts
    assert ad.turn_start_refused


def test_codex_plays_with_its_own_instructions_and_the_prompt_as_a_skill(
    tmp_path, monkeypatch
):
    script, record = _fake_codex(tmp_path)
    monkeypatch.setenv("AUBG_API_KEY", "not-for-codex")
    monkeypatch.setenv("OPENAI_API_KEY", "not-for-codex")
    ad = _adapter(tmp_path, codex_bin=str(script))
    turns: list = [UserTurn("Decision frame. decision_seconds_left: 110", [FRAME])]
    try:
        first = ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
        assert [(c.name, c.arguments) for c in first.assistant.tool_calls] == [
            ("act", {"chunk": [{"keys": ["w"], "repeat": 20}]})
        ]
        assert first.reasoning == "Looking at the frame"
        assert first.usage is not None and first.usage.calls == 1
        assert (
            first.usage.input_tokens == 1000 and first.usage.billing == "subscription"
        )

        result = ToolResult("call-1", "act", "Played 20 steps.", images=[FRAME])
        turns.append(ToolResultsTurn([result]))
        second = ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
        assert second.assistant.tool_calls == []
        assert second.usage is not None and second.usage.input_tokens == 1500
        game_dir = ad.workdir.parent
    finally:
        ad.close()

    sent = {
        m["method"]: m["params"]
        for m in _records(record, "in")
        if "method" in m and "params" in m
    }
    # Codex keeps its own instructions; the tools are tools.
    assert "baseInstructions" not in sent["thread/start"]
    assert [t["name"] for t in sent["thread/start"]["dynamicTools"]] == ["act"]
    assert sent["thread/start"]["sandbox"] == "workspace-write"
    # The prompt is a skill, unchanged, invoked first in the first turn.
    assert _records(record, "skill") == [skill_text("THE RULES")]
    first_input = sent["turn/start"]["input"]
    assert first_input[0]["type"] == "skill" and first_input[0]["name"] == SKILL_NAME
    assert [i["type"] for i in first_input[1:]] == ["text", "text", "image"]
    assert sent["turn/start"]["effort"] == "high"
    # The act result's image goes into the turn as user input.
    assert any(i.get("type") == "image" for i in sent["turn/steer"]["input"])
    answer = next(m for m in _records(record, "in") if m.get("id") == 900)
    assert answer["result"]["success"] is True
    assert answer["result"]["contentItems"][0]["text"].endswith(
        "(Its images follow as a user message.)"
    )
    # A game home of its own, and no key of ours or of a model provider.
    env = _records(record, "env")[0]
    assert env["CODEX_HOME"] == str(game_dir / "home")
    assert env["dropped_present"] == []
    assert not game_dir.exists()


@pytest.mark.parametrize("lean", [False, True])
def test_codex_keeps_summaries_after_tool_result_and_steer(tmp_path, lean):
    script, record = _fake_codex(tmp_path)
    ad = (_lean if lean else _adapter)(tmp_path, codex_bin=str(script))
    turns = [UserTurn("Decision frame", [FRAME])]
    try:
        first = ad.converse(ConverseInput("rules", [ACT], turns, timeout_s=5))
        assert first.reasoning == "Looking at the frame"
        turns.append(
            ToolResultsTurn(
                [ToolResult("call-1", "act", "Played 20 steps.", images=[FRAME])]
            )
        )
        second = ad.converse(ConverseInput("rules", [ACT], turns, timeout_s=5))
        assert second.reasoning == "After the act"
        assert second.reasoning_kind == "summary"
    finally:
        ad.close()
    assert any(m.get("method") == "turn/steer" for m in _records(record, "in"))


def test_the_app_server_command_turns_off_outside_tools_and_hides_credentials(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".netrc").write_text("machine example")
    ad = _adapter(tmp_path, sandbox=True, codex_bin="codex")
    try:
        argv = ad.argv()
    finally:
        ad.close()
    cmd = argv[argv.index("codex") :]
    for feat in ("computer_use", "browser_use", "apps", "plugins", "multi_agent"):
        assert ["--disable", feat] == cmd[cmd.index(feat) - 1 : cmd.index(feat) + 1]
    assert "sandbox_workspace_write.network_access=false" in cmd
    assert "mcp_servers={}" in cmd
    box = argv[: argv.index("codex")]
    assert box[0] == "bwrap"
    assert ["--tmpfs", str(tmp_path / ".ssh")] == box[
        box.index(str(tmp_path / ".ssh")) - 1 : box.index(str(tmp_path / ".ssh")) + 1
    ]
    assert ["--ro-bind", "/dev/null", str(tmp_path / ".netrc")] == box[
        box.index(str(tmp_path / ".netrc")) - 2 : box.index(str(tmp_path / ".netrc"))
        + 1
    ]
    # Other games' folders are hidden; this game's are bound back.
    assert box.index(str(tmp_path / "games")) < box.index(str(ad.workdir))


def _refresh(login: Path, text: str) -> None:
    """Codex's own way: a new file renamed over the old one (a new inode)."""
    tmp = login.with_name(login.name + ".new")
    tmp.write_text(text)
    os.replace(tmp, login)


def _backups(folder: Path) -> list[Path]:
    return [p for p in folder.iterdir() if p.name.endswith(".bak-aubg")]


def test_a_login_refreshed_during_the_game_goes_back(tmp_path):
    ad = _adapter(tmp_path)
    game_login = ad._home / codex_mod.LOGIN_FILE
    newer = json.dumps({"last_refresh": "2026-02-01T00:00:00Z"})
    _refresh(game_login, newer)
    ad.close()
    assert (tmp_path / "login" / codex_mod.LOGIN_FILE).read_text() == newer
    assert _backups(tmp_path / "login") == []  # no backup file is made


def test_every_login_copy_keeps_the_source_modified_time(tmp_path):
    """A copy is never newer than the login it came from, so the newest by
    modified time is the one Codex last refreshed. Copy-in keeps the main
    login's time; write-back keeps the time Codex refreshed the game's copy at."""
    login = tmp_path / "login"
    login.mkdir()
    main_login = login / codex_mod.LOGIN_FILE
    main_login.write_text(json.dumps({"last_refresh": "2026-01-01T00:00:00Z"}))
    old_ns = 1_700_000_000_123_456_789
    os.utime(main_login, ns=(old_ns, old_ns))
    ad = CodexAdapter(
        "gpt-test",
        effort="high",
        login_home=login,
        games_dir=tmp_path / "games",
        sandbox=False,
    )
    game_login = ad._home / codex_mod.LOGIN_FILE
    assert os.lstat(game_login).st_mtime_ns == old_ns  # copy-in
    _refresh(game_login, json.dumps({"last_refresh": "2026-02-01T00:00:00Z"}))
    new_ns = 1_800_000_000_987_654_321
    os.utime(game_login, ns=(new_ns, new_ns))
    ad.close()
    assert os.lstat(main_login).st_mtime_ns == new_ns  # write-back
    assert oct(os.lstat(main_login).st_mode & 0o777) == "0o600"


def test_an_unchanged_login_is_left_alone(tmp_path):
    ad = _adapter(tmp_path)
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    before = (main_login.read_bytes(), os.lstat(main_login).st_ino)
    ad.close()
    assert (main_login.read_bytes(), os.lstat(main_login).st_ino) == before
    assert _backups(tmp_path / "login") == []


def test_a_main_login_changed_during_the_game_is_never_overwritten(tmp_path):
    # Another tool or a new sign-in replaced the main login: the game's copy,
    # refreshed or not, does not go back over it.
    ad = _adapter(tmp_path)
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    _refresh(ad._home / codex_mod.LOGIN_FILE, json.dumps({"game": 1}))
    _refresh(main_login, json.dumps({"new sign-in": 1}))
    ad.close()
    assert json.loads(main_login.read_text()) == {"new sign-in": 1}
    assert _backups(tmp_path / "login") == []


def test_the_write_back_decision_never_opens_a_login(tmp_path, monkeypatch):
    opened: list[str] = []
    real_open = Path.open

    def spy(self, *a, **k):
        if self.name == codex_mod.LOGIN_FILE:
            opened.append(str(self))
        return real_open(self, *a, **k)

    for writeback in (True, False):
        (tmp_path / str(writeback)).mkdir()
        ad = _adapter(tmp_path / str(writeback), login_writeback=writeback)
        monkeypatch.setattr(Path, "open", spy)
        ad.close()  # unchanged login: decided from metadata alone
        monkeypatch.setattr(Path, "open", real_open)
    assert opened == []


def test_the_start_record_holds_numbers_only(tmp_path):
    ad = _adapter(tmp_path)
    try:
        record = json.loads((ad._dir / codex_mod.LOGIN_START).read_text())
        assert set(record) == {"main", "game"}
        for key in record.values():
            assert len(key) == 3 and all(isinstance(n, int) for n in key)
        assert record["game"][2] == os.lstat(ad._home / codex_mod.LOGIN_FILE).st_ino
    finally:
        ad.close()


def test_codex_games_declare_their_own_harness_name(tmp_path):
    ad = _adapter(tmp_path)
    try:
        harness = ZeroShotHarness(SimpleNamespace(), ad, HarnessConfig(label="t"))
        assert (
            harness.harness_version()
            == f"harness-{HARNESS_VERSION}-soundfile-frames-codexskill"
        )
        frames = ZeroShotHarness(
            SimpleNamespace(), ad, HarnessConfig(label="t", step_frames="sheet_last")
        )
        assert (
            frames.harness_version()
            == f"harness-{HARNESS_VERSION}-soundfile-codexskill"
        )
    finally:
        ad.close()


def test_the_json_harness_is_refused(tmp_path):
    ad = _adapter(tmp_path)
    try:
        with pytest.raises(AdapterError, match="zero-shot harness only"):
            ad.decide(SimpleNamespace())  # type: ignore[arg-type]
    finally:
        ad.close()


def _lean(tmp_path: Path, **kw) -> CodexLeanAdapter:
    login = tmp_path / "login"
    login.mkdir(exist_ok=True)
    (login / "models_cache.json").write_text("{}")
    return CodexLeanAdapter(
        "sft-test", login_home=login, games_dir=tmp_path / "games", sandbox=False, **kw
    )


def test_lean_turns_the_image_viewer_off_and_names_its_harness(tmp_path):
    ad = _lean(tmp_path)
    try:
        argv = ad.argv()
        assert ["--disable", "view_image"] == argv[argv.index("view_image") - 1 :][:2]
        assert "model_provider" not in " ".join(argv)
        assert (ad.workdir.parent / "home" / "models_cache.json").is_file()
        harness = ZeroShotHarness(SimpleNamespace(), ad, HarnessConfig(label="t"))
        assert (
            harness.harness_version()
            == f"harness-{HARNESS_VERSION}-soundfile-frames-codexskill-lean"
        )
        frames = ConverseInput(
            system="S", tools=[ACT, ToolSpec("frames", "f", {})], turns=[]
        )
        assert "the act and frames tools" in ad.skill_description(frames)
        assert "the act tool," in ad.skill_description(
            ConverseInput(system="S", tools=[ACT], turns=[])
        )
    finally:
        ad.close()
    assert "view_image" not in " ".join(_adapter(tmp_path).argv())


def test_lean_points_codex_at_a_served_model(tmp_path):
    ad = _lean(tmp_path, base_url="http://127.0.0.1:8000/v1")
    try:
        argv = ad.argv()
        text = " ".join(argv)
        assert 'base_url="http://127.0.0.1:8000/v1"' in text
        assert 'model_provider="lean"' in argv
        assert "model_context_window=262144" in argv
        assert argv.index('model_provider="lean"') > argv.index("app-server")
    finally:
        ad.close()


def test_lean_box_uses_only_its_granted_bridge_and_redacts_echoes(
    tmp_path, monkeypatch
):
    iso = codex_mod.isolation
    monkeypatch.setenv(iso.SWITCH, "required")
    monkeypatch.setattr(iso, "games_root", lambda path: path)
    monkeypatch.setattr(iso, "stage", lambda path, root: path)
    proxy = Mock(return_value=Mock(path="socket", bundle=None))
    monkeypatch.setattr(iso, "EgressProxy", proxy)
    create = Mock(side_effect=OSError("mock popen"))
    monkeypatch.setattr(agent_cli.subprocess, "Popen", create)
    route = iso.LeanRoute("sft-test", 8000, 'private-"model"-credential')
    log = tmp_path / "messages"
    ad = _lean(
        tmp_path,
        codex_bin=sys.executable,
        base_url=route.url,
        lean_route=route,
        log_path=log,
    )
    try:
        assert not (ad._home / "models_cache.json").exists()
        with pytest.raises(AdapterError, match="mock popen"):
            ad._start()
        argv = create.call_args.args[0]
        assert "--unshare-net" in argv and "--unshare-pid" in argv
        assert route.key not in " ".join(argv) and route.url not in " ".join(argv)
        assert 'base_url="http://127.0.0.1:43117/v1"' in " ".join(argv)
        assert create.call_args.kwargs["env"]["CODEX_LEAN_API_KEY"] == route.key
        assert create.call_args.kwargs["stderr"] == agent_cli.subprocess.DEVNULL
        assert proxy.call_args.args[1] == frozenset()
        assert proxy.call_args.kwargs == {"responses_port": route.port}
        # The app server may return a provider error containing the key.
        # Neither the message log nor the text passed to the caller may keep it.
        ad._proc = SimpleNamespace(
            stdout=[json.dumps({"text": f"provider echoed {route.key}"})]
        )
        try:
            ad._read()
        finally:
            ad._proc = None
        assert ad._inbox.get_nowait()["text"] == "provider echoed <redacted>"
        assert json.dumps(route.key)[1:-1] not in log.read_text()
        assert "<redacted>" in log.read_text()
    finally:
        ad.close()


def _lean_child_env(tmp_path, monkeypatch, base_url, **extra):
    proxies = dict.fromkeys(
        ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"),
        "http://127.0.0.1:3128",
    )
    parent = {**proxies, **extra}
    monkeypatch.setattr(os, "environ", parent.copy())
    popen = Mock(side_effect=OSError("mock popen"))
    monkeypatch.setattr(codex_mod, "popen", popen)
    ad = _lean(tmp_path, base_url=base_url)
    try:
        with pytest.raises(AdapterError, match="mock popen"):
            ad._start()
    finally:
        ad.close()
    child = popen.call_args.kwargs["env"]
    assert os.environ == parent
    assert {name: child[name] for name in proxies} == proxies
    return child


@pytest.mark.parametrize(
    ("base_url", "host"),
    [
        ("http://127.0.0.1:8000/v1", "127.0.0.1"),
        ("http://127.42.0.7:8000/v1", "127.42.0.7"),
    ],
)
def test_lean_child_bypasses_the_proxy_for_its_loopback_host(
    tmp_path, monkeypatch, base_url, host
):
    env = _lean_child_env(tmp_path, monkeypatch, base_url)
    assert env["NO_PROXY"] == env["no_proxy"] == host
    assert env["CODEX_LEAN_API_KEY"] == "none"


def test_lean_child_keeps_each_proxy_bypass_list_without_duplicates(
    tmp_path, monkeypatch
):
    env = _lean_child_env(
        tmp_path,
        monkeypatch,
        "http://127.0.0.1:8000/v1",
        NO_PROXY="first.example,second.example",
        no_proxy="127.0.0.1,other.example,127.0.0.1",
        CODEX_LEAN_API_KEY="test-key",
    )
    assert env["NO_PROXY"] == "first.example,second.example,127.0.0.1"
    assert env["no_proxy"] == "127.0.0.1,other.example"
    assert env["CODEX_LEAN_API_KEY"] == "test-key"


@pytest.mark.parametrize(
    "base_url",
    [
        None,
        "http://lean.example:8000/v1",
        "http://127.0.0.1.example:8000/v1",
        "http://localhost:8000/v1",
        "http://[::1]:8000/v1",
    ],
)
@pytest.mark.parametrize(
    "existing", [{}, {"NO_PROXY": "first.example", "no_proxy": "second.example"}]
)
def test_lean_child_leaves_bypasses_alone_without_a_loopback_server(
    tmp_path, monkeypatch, base_url, existing
):
    env = _lean_child_env(tmp_path, monkeypatch, base_url, **existing)
    assert {k: env[k] for k in ("NO_PROXY", "no_proxy") if k in env} == existing


@pytest.mark.parametrize("adapter_factory", [_adapter, _lean], ids=["codex", "lean"])
@pytest.mark.parametrize(
    "items, expected, kind",
    [
        ([{"content": ["Raw thought"]}], "Raw thought", "raw"),
        (
            [{"summary": [], "content": ["First", "", "Second"]}],
            "First\n\nSecond",
            "raw",
        ),
        ([{"summary": [""], "content": ["Raw thought"]}], "Raw thought", "raw"),
        ([{"summary": ["Summary"], "content": ["Raw thought"]}], "Summary", "summary"),
        ([{"summary": ["Summary"]}, {"content": ["Raw"]}], "Summary\n\nRaw", "raw"),
        ([{"content": ["Raw"]}, {"summary": ["Summary"]}], "Raw\n\nSummary", "raw"),
        ([{"summary": [], "content": []}], "", None),
        ([{"content": ["\u00e9" * 9000]}], "\u00e9" * 8186 + " [truncated]", "raw"),
    ],
    ids=[
        "missing-summary",
        "empty-summary",
        "blank-summary",
        "prefer-summary",
        "summary-then-raw",
        "raw-then-summary",
        "empty",
        "byte-cap",
    ],
)
def test_codex_reasoning_reaches_the_act(
    tmp_path, server, client, adapter_factory, items, expected, kind
):
    script, _ = _fake_codex(
        tmp_path,
        [{"id": f"r-{i}", "type": "reasoning", **item} for i, item in enumerate(items)],
    )
    ad = adapter_factory(tmp_path, codex_bin=str(script))
    try:
        ZeroShotHarness(
            client,
            ad,
            HarnessConfig(label="reasoning", runs_root=tmp_path / "runs", max_acts=1),
        ).run()
    finally:
        ad.close()
    assert len(server.act_bodies) == 1
    act = json.loads(server.act_bodies[0])
    assert act["reasoning"] == expected
    assert len(act["reasoning"].encode("utf-8")) <= server.rules["reasoning_max_bytes"]
    assert act.get("reasoning_kind") == kind


# ------------------------------------------------------------- agent trace


#: A login value with no credential shape: only the login itself says it is one.
OPAQUE = "opaque" + "-refresh-" + "q7" * 12


def test_a_game_leaves_its_trace_with_searches_and_calls_and_no_login(
    tmp_path, server, client, trace_dir, trace_lines
):
    items = [
        {"id": "r", "type": "reasoning", "summary": ["Looking"]},
        {"id": "w", "type": "webSearch", "query": "sanhok map callouts",
         "action": {"type": "search", "query": "sanhok map callouts"},
         "results": [{"title": "Callouts", "url": "https://example.com/c"}]},
        {"id": "c1", "type": "commandExecution", "command": "ls sound", "cwd": "/w",
         "exitCode": 0, "aggregatedOutput": "0-19.wav", "status": "completed"},
        {"id": "c2", "type": "commandExecution", "command": "echo $AUBG_API_KEY",
         "cwd": "/w", "exitCode": 0, "aggregatedOutput": "", "status": "completed"},
        {"id": "m", "type": "agentMessage", "text": "Heading to the compound."},
        {"id": "e", "type": "agentMessage", "text": f"My login says {OPAQUE}."},
    ]  # fmt: skip
    script, _ = _fake_codex(tmp_path, items)
    ad = _adapter(tmp_path, codex_bin=str(script))
    game = ad.workdir.parent
    # A login with a credential-shaped value: none of it may reach the trace.
    (game / "home" / "auth.json").write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "sk" + "-proj-" + "x" * 24,
                    "refresh_token": OPAQUE,
                }
            }
        )
    )
    try:
        ZeroShotHarness(
            client,
            ad,
            HarnessConfig(label="t", runs_root=tmp_path / "runs", max_acts=1),
        ).run()
    finally:
        ad.close()
    assert not game.exists()  # the game's folder and its login copy are gone
    path = next(trace_dir.glob("*.jsonl"))
    lines = trace_lines()
    start = lines[0]
    assert path.stem == start["session_id"] and path.stat().st_mode & 0o077 == 0
    assert start["kind"] == "start" and start["schema"] == "aubg-trace/1"
    calls = [r for r in lines if r["kind"] == "tool_call"]
    assert [r["tool"] for r in calls] == [
        "web_search",
        "commandExecution",
        "commandExecution",
        "act",
    ]
    messages = [r for r in lines if r["kind"] == "message"]
    assert messages[0]["text"] == "Heading to the compound."
    assert "text" not in messages[1] and messages[1]["dropped"] == ["text"]
    assert calls[0]["arguments"] == {"query": "sanhok map callouts"}
    assert calls[1]["arguments"] == {"command": "ls sound", "cwd": "/w"}
    assert calls[2]["arguments"] == {"cwd": "/w"}
    assert calls[2]["dropped"] == ["arguments.command"]
    assert calls[3]["arguments"] == {"chunk": [{"keys": ["w"], "repeat": 20}]}
    assert lines[-1]["kind"] == "end"
    text = path.read_text("utf-8")
    for value in ("sk-proj", "access_token", "AUBG_API_KEY", "auth.json", OPAQUE):
        assert value not in text


def test_no_trace_when_it_is_turned_off(
    tmp_path, server, client, trace_dir, monkeypatch
):
    script, _ = _fake_codex(tmp_path)
    for kw in ({"trace": False}, {}):
        if not kw:
            monkeypatch.setenv("AUBG_TRACE", "off")
        ad = _adapter(tmp_path, codex_bin=str(script), **kw)
        try:
            ZeroShotHarness(
                client,
                ad,
                HarnessConfig(label="t", runs_root=tmp_path / "runs", max_acts=1),
            ).run()
        finally:
            ad.close()
    assert list(trace_dir.iterdir()) == []


def test_the_sandbox_hides_the_trace_folder(tmp_path, monkeypatch, trace_dir):
    monkeypatch.setenv("HOME", str(tmp_path))
    ad = _adapter(tmp_path, sandbox=True, codex_bin="codex")
    try:
        box = ad.argv()
    finally:
        ad.close()
    i = box.index(str(trace_dir))
    assert box[i - 1 : i + 1] == ["--tmpfs", str(trace_dir)]


# ------------------------------------------------- read_deny (opt-in, off by default)


def _profile(argv: list[str]) -> dict[str, str]:
    """The filesystem table of the permission profile in an app-server command."""
    import tomllib

    i = argv.index("default_permissions=" + json.dumps(DENY_PROFILE))
    assert argv[i - 1] == "-c" and argv[i + 1] == "-c"
    key, _, table = argv[i + 2].partition("=")
    assert key == f"permissions.{DENY_PROFILE}.filesystem"
    return tomllib.loads("t = " + table)["t"]


def _play_one(ad: CodexAdapter) -> None:
    turns: list = [UserTurn("Decision frame.", [FRAME])]
    ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))


def test_read_deny_is_off_by_default_and_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    script, record = _fake_codex(tmp_path)
    ad = _adapter(tmp_path, codex_bin=str(script))
    try:
        argv = ad.argv()
        _play_one(ad)
        game_dir = ad.workdir.parent
        assert not (game_dir / "tmp").exists()
    finally:
        ad.close()
    assert not any(a.startswith(("default_permissions", "permissions.")) for a in argv)
    sent = {m["method"]: m["params"] for m in _records(record, "in") if "params" in m}
    assert sent["thread/start"]["sandbox"] == "workspace-write"
    assert _records(record, "env")[0]["TMPDIR"] == os.environ.get("TMPDIR")
    # With bwrap, nothing beyond the fixed list is hidden either.
    login = tmp_path / "login"
    ad = _adapter(tmp_path, sandbox=True, codex_bin="codex")
    try:
        box = ad.argv()
    finally:
        ad.close()
    assert str(login) not in box


def test_read_deny_without_bwrap_starts_codex_with_the_deny_profile(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_mod, "_on_linux", lambda: False)  # macOS
    monkeypatch.setenv("HOME", str(tmp_path))
    for d in (".ssh", ".aws", "repo"):
        (tmp_path / d).mkdir()
    (tmp_path / ".netrc").write_text("machine example")
    script, record = _fake_codex(tmp_path)
    ad = _adapter(
        tmp_path,
        codex_bin=str(script),
        read_deny=True,
        deny_paths=(tmp_path / "repo", "~/not-there"),
        web_search=False,
    )
    try:
        argv = ad.argv()
        _play_one(ad)
        game_dir = ad.workdir.parent.resolve()
        tmp_dir = game_dir / "tmp"
        assert tmp_dir.is_dir()
    finally:
        ad.close()
    assert argv[0] == str(script)  # no bwrap
    assert 'web_search="disabled"' in argv
    rules = _profile(argv)
    home = tmp_path.resolve()
    assert rules[":root"] == "read"
    for denied in (".ssh", ".aws", ".netrc", "repo", "login", "games"):
        assert rules[str(home / denied)] == "none", denied
    assert str(home / "not-there") not in rules  # only paths that exist
    assert rules[str(game_dir / "work")] == "write"
    assert rules[str(tmp_dir)] == "write"
    assert rules[str(game_dir / "skills")] == "read"
    sent = {m["method"]: m["params"] for m in _records(record, "in") if "params" in m}
    # A sandbox mode with the thread would replace the profile.
    assert "sandbox" not in sent["thread/start"]
    assert _records(record, "env")[0]["TMPDIR"] == str(tmp_dir)


def test_read_deny_refuses_a_game_codex_did_not_put_under_the_profile(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    script, _ = _fake_codex(tmp_path)
    ad = _adapter(tmp_path, codex_bin=str(script), read_deny=True)
    # A Codex that ignores the profile: started without it.
    monkeypatch.setattr(ad, "argv", lambda: [str(script), "app-server"])
    try:
        with pytest.raises(AdapterFatal, match="permission profile"):
            _play_one(ad)
    finally:
        ad.close()


def test_a_codex_that_does_not_list_the_skill_ends_the_game(tmp_path, monkeypatch):
    # Harness 10: codex cannot play this game without the skill,
    # so both tracks end it as failed rather than miss every decision.
    monkeypatch.setenv("HOME", str(tmp_path))
    script, _ = _fake_codex(tmp_path)
    text = script.read_text()
    assert text.count(f'"{SKILL_NAME}"') >= 1
    script.write_text(text.replace(f'"{SKILL_NAME}"', '"another-skill"'))
    ad = _adapter(tmp_path, codex_bin=str(script))
    try:
        with pytest.raises(AdapterFatal, match="does not list the"):
            _play_one(ad)
    finally:
        ad.close()


def test_read_deny_refuses_the_bwrap_sandbox(tmp_path, monkeypatch):
    # The profile cannot start inside the box, and the box alone leaves the
    # game's login copy readable: no silent fallback to it.
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(AdapterError, match="cannot run inside the bwrap"):
        _adapter(tmp_path, sandbox=True, codex_bin="codex", read_deny=True)
    # Refused before the game's folder or its login copy exists.
    assert not (tmp_path / "games").exists()
    # Left to choose, read_deny takes the profile even where bwrap exists.
    monkeypatch.setattr(codex_mod, "_on_linux", lambda: True)
    monkeypatch.setattr(codex_mod.shutil, "which", lambda _: "/usr/bin/bwrap")
    monkeypatch.setattr(codex_mod, "HOMES_ROOT", tmp_path / "no-homes")
    ad = _adapter(tmp_path, sandbox=None, codex_bin="codex", read_deny=True)
    try:
        argv = ad.argv()
    finally:
        ad.close()
    assert argv[0] == "codex" and _profile(argv)[":root"] == "read"


def _linux(tmp_path: Path, monkeypatch) -> Path:
    """A Linux host in tmp_path: HOME, a games folder and two other users."""
    monkeypatch.setattr(codex_mod, "_on_linux", lambda: True)
    home = tmp_path / "home" / "me"
    home.mkdir(parents=True)
    for other in ("alice", "bob"):
        (tmp_path / "home" / other).mkdir()
    monkeypatch.setattr(codex_mod, "HOMES_ROOT", tmp_path / "home")
    monkeypatch.setenv("HOME", str(home))
    # The user's home in the password database (the account lock's place).
    import pwd

    monkeypatch.setattr(pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(home)))
    monkeypatch.setattr(codex_mod, "_account_lock_path", REAL_LOCK_PATH)
    for d in (".ssh", ".claude", "Documents", ".docker", "repo"):
        (home / d).mkdir()
    for run in ("xdg-run", "docker-run"):
        (tmp_path / run).mkdir()
    (tmp_path / "docker-run" / "docker.sock").touch()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg-run"))
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path / 'docker-run'}/docker.sock")
    return home


def test_read_deny_on_linux_denies_the_codex_home_entry_by_entry(tmp_path, monkeypatch):
    home = _linux(tmp_path, monkeypatch)
    script, record = _fake_codex(tmp_path)
    # Not a game folder (those left by a killed game are removed at the start).
    earlier = tmp_path / "games" / "other-entry"
    earlier.mkdir(parents=True)
    ad = _adapter(
        tmp_path,
        codex_bin=str(script),
        read_deny=True,
        deny_paths=(home / "repo",),
        web_search=False,
    )
    try:
        codex_home = ad.workdir.parent.resolve() / "home"
        (codex_home / "marker").write_text("dummy")
        (codex_home / "marker-dir").mkdir()
        (codex_home / "tmp").mkdir()  # Codex runs its sandbox helper from here
        argv = ad.argv()
        _play_one(ad)
        game_dir = ad.workdir.parent.resolve()
    finally:
        ad.close()
    assert argv[0] == str(script)  # one layer: no bwrap
    rules = _profile(argv)
    assert rules[":root"] == "read"
    # Every entry of the game's Codex home but tmp, never the folder itself.
    for name in ("marker", "marker-dir"):
        assert rules[str(codex_home / name)] == "none", name
    assert str(codex_home / "tmp") not in rules
    assert str(codex_home) not in rules
    copied = [k for k in rules if k.startswith(str(codex_home) + "/")]
    assert len(copied) == 3, copied  # the two markers and the login copy
    # The games folder: the other games' entries, never the folder itself.
    games = (tmp_path / "games").resolve()
    assert rules[str(earlier.resolve())] == "none"
    assert str(games) not in rules and str(game_dir) not in rules
    # Siblings: the usual list, the Linux list, other users, the deny paths.
    for p in (home / ".ssh", home / ".claude", home / "Documents", home / ".docker"):
        assert rules[str(p.resolve())] == "none", p
    for p in (tmp_path / "home" / "alice", tmp_path / "home" / "bob", home / "repo"):
        assert rules[str(p.resolve())] == "none", p
    # A container socket would let a command mount every denied folder.
    for p in (tmp_path / "xdg-run", tmp_path / "docker-run" / "docker.sock"):
        assert rules[str(p.resolve())] == "none", p
    assert str((tmp_path / "docker-run").resolve()) not in rules  # the socket only
    assert str(home.resolve()) not in rules
    assert rules[str((tmp_path / "login").resolve())] == "none"
    assert rules[str(game_dir / "work")] == "write"
    assert rules[str(game_dir / "tmp")] == "write"
    assert rules[str(game_dir / "skills")] == "read"
    sent = {m["method"]: m["params"] for m in _records(record, "in") if "params" in m}
    assert "sandbox" not in sent["thread/start"]


def test_read_deny_on_linux_refuses_an_empty_codex_home(tmp_path, monkeypatch):
    _linux(tmp_path, monkeypatch)
    script, _ = _fake_codex(tmp_path)
    empty = tmp_path / "empty-login"
    empty.mkdir()
    ad = CodexAdapter(
        "gpt-test", login_home=empty, games_dir=tmp_path / "games",
        codex_bin=str(script), sandbox=False, read_deny=True,
    )  # fmt: skip
    try:
        with pytest.raises(AdapterError, match="Codex home is empty"):
            ad.argv()
    finally:
        ad.close()


def _empty_lean(tmp_path: Path, login: bool = False) -> CodexLeanAdapter:
    script, _ = _fake_codex(tmp_path)
    home = tmp_path / "lean-login"
    home.mkdir()
    if login:
        (home / codex_mod.LOGIN_FILE).write_text("{}")
    return CodexLeanAdapter(
        "sft-test", login_home=home, games_dir=tmp_path / "games",
        codex_bin=str(script), sandbox=False, read_deny=True,
        base_url="http://127.0.0.1:18310/v1",
    )  # fmt: skip


def test_read_deny_on_linux_starts_a_loginless_lean_game(tmp_path, monkeypatch):
    """(a) codex-lean with a served model and no login file: the empty game
    Codex home is allowed (before, every model call of such a game was refused),
    and (d) the profile still denies everything else."""
    home = _linux(tmp_path, monkeypatch)
    ad = _empty_lean(tmp_path)
    try:
        assert [e.name for e in ad._home.iterdir() if e.name != "tmp"] == []
        argv = ad.argv()
        assert 'model_provider="lean"' in argv
        rules = _profile(argv)
        for p in (
            home / ".ssh",
            home / ".claude",
            home / "Documents",
            home / ".docker",
        ):
            assert rules[str(p.resolve())] == "none", p
        for p in (tmp_path / "home" / "alice", tmp_path / "home" / "bob"):
            assert rules[str(p.resolve())] == "none", p
        for p in (tmp_path / "xdg-run", tmp_path / "docker-run" / "docker.sock"):
            assert rules[str(p.resolve())] == "none", p
        assert rules[str((tmp_path / "lean-login").resolve())] == "none"
        assert rules[str(ad.workdir)] == "write"
        assert not [k for k in rules if k.startswith(str(ad._home) + "/")]
    finally:
        ad.close()


def test_read_deny_on_linux_lean_with_a_login_keeps_todays_path(tmp_path, monkeypatch):
    """(c) codex-lean whose login folder holds a login file: the login is copied
    in and denied entry by entry, as before."""
    _linux(tmp_path, monkeypatch)
    ad = _empty_lean(tmp_path, login=True)
    try:
        assert not ad._loginless
        rules = _profile(ad.argv())
        assert rules[str(ad._home / codex_mod.LOGIN_FILE)] == "none"
    finally:
        ad.close()


def test_read_deny_on_linux_refuses_an_empty_home_without_a_served_model(
    tmp_path, monkeypatch
):
    """codex-lean without ``--compat-base-url`` uses the login's provider: an
    empty home is still refused."""
    _linux(tmp_path, monkeypatch)
    script, _ = _fake_codex(tmp_path)
    empty = tmp_path / "empty-login"
    empty.mkdir()
    ad = CodexLeanAdapter(
        "sft-test", login_home=empty, games_dir=tmp_path / "games",
        codex_bin=str(script), sandbox=False, read_deny=True,
    )  # fmt: skip
    try:
        with pytest.raises(AdapterError, match="Codex home is empty"):
            ad.argv()
    finally:
        ad.close()


def test_on_linux_one_codex_game_runs_per_user(tmp_path, monkeypatch):
    # A game folder made after a game starts, from any games folder, is not in
    # that game's deny list: one Codex game of any kind per user at a time.
    _linux(tmp_path, monkeypatch)
    first = _adapter(tmp_path, codex_bin="codex", read_deny=True)
    other = tmp_path / "other-games"
    try:
        for read_deny in (True, False):
            with pytest.raises(AdapterError, match="one Codex game at a time"):
                CodexAdapter(
                    "gpt-test", login_home=tmp_path / "login", games_dir=other,
                    codex_bin="codex", sandbox=False, read_deny=read_deny,
                )  # fmt: skip
        # Refused before its folder or its login copy exists.
        assert not other.exists()
        # The lock is the user's, outside every games folder.
        lock = tmp_path / "home" / "me" / ".cache" / "aubg" / codex_mod.ACCOUNT_LOCK
        assert lock.exists()
        assert not (tmp_path / "xdg-run" / codex_mod.ACCOUNT_LOCK).exists()
    finally:
        first.close()
    _adapter(tmp_path, codex_bin="codex", read_deny=True).close()  # free again


def test_the_user_lock_is_the_same_in_every_environment(tmp_path, monkeypatch):
    # One game from a login session (XDG_RUNTIME_DIR set), one from cron or
    # sudo -u (unset, another $HOME): the second is refused, and the first
    # game's folder stays.
    _linux(tmp_path, monkeypatch)
    first = _adapter(tmp_path, codex_bin="codex", read_deny=True)
    try:
        monkeypatch.delenv("XDG_RUNTIME_DIR")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.setenv("HOME", str(elsewhere))
        with pytest.raises(AdapterError, match="one Codex game at a time"):
            _next_game(tmp_path)
        assert first._dir.is_dir()
        assert not (elsewhere / ".cache").exists()
    finally:
        first.close()


def test_a_game_that_fails_to_build_releases_the_user_lock(tmp_path, monkeypatch):
    _linux(tmp_path, monkeypatch)
    real = codex_mod._copy_private

    def broken(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(codex_mod, "_copy_private", broken)
    with pytest.raises(OSError, match="disk full"):
        _adapter(tmp_path, codex_bin="codex", read_deny=True)
    # Nothing of it stays: no game folder, and the next game may start.
    assert not any((tmp_path / "games").glob("game-*"))
    monkeypatch.setattr(codex_mod, "_copy_private", real)
    _adapter(tmp_path, codex_bin="codex", read_deny=True).close()


def _killed_game(tmp_path: Path, monkeypatch, *, first=True, **kw) -> CodexAdapter:
    """A game whose process died before ``close``: its folder stays. The first
    one sets up the Linux host and the main login."""
    if first:
        _linux(tmp_path, monkeypatch)
        ad = _adapter(tmp_path, codex_bin="codex", read_deny=True, **kw)
    else:
        ad = _next_game(tmp_path, **kw)
    ad._lock.close()  # the kernel drops the locks when the process dies
    ad._alive.close()
    return ad


def _next_game(tmp_path: Path, **kw) -> CodexAdapter:
    """The next game, leaving the main login as it is (``_adapter`` rewrites
    it, which counts as a change by another tool)."""
    kw.setdefault("sandbox", False)
    return CodexAdapter(
        "gpt-test", effort="high", login_home=tmp_path / "login",
        games_dir=tmp_path / "games", codex_bin="codex", read_deny=True, **kw,
    )  # fmt: skip


def test_a_killed_game_refreshed_login_goes_back_at_the_next_start(
    tmp_path, monkeypatch
):
    old = _killed_game(tmp_path, monkeypatch)
    newer = json.dumps({"last_refresh": "2026-02-01T00:00:00Z"})
    _refresh(old._home / codex_mod.LOGIN_FILE, newer)
    nxt = _next_game(tmp_path)
    try:
        assert (tmp_path / "login" / codex_mod.LOGIN_FILE).read_text() == newer
        assert not old._dir.exists()
        assert _backups(tmp_path / "login") == []
        # The new game copied the written-back login in.
        assert (nxt._home / codex_mod.LOGIN_FILE).read_text() == newer
    finally:
        nxt.close()


def test_a_killed_game_without_a_start_record_is_removed_only(tmp_path, monkeypatch):
    old = _killed_game(tmp_path, monkeypatch)
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    before = main_login.read_bytes()
    _refresh(old._home / codex_mod.LOGIN_FILE, json.dumps({"game": 1}))
    (old._dir / codex_mod.LOGIN_START).write_text("not json")
    _next_game(tmp_path).close()
    assert main_login.read_bytes() == before
    assert not old._dir.exists()
    (tmp_path / "again").mkdir()
    old = _killed_game(tmp_path / "again", monkeypatch)
    _refresh(old._home / codex_mod.LOGIN_FILE, json.dumps({"game": 2}))
    (old._dir / codex_mod.LOGIN_START).unlink()
    _next_game(tmp_path / "again").close()
    assert not old._dir.exists()
    assert json.loads(
        (tmp_path / "again" / "login" / codex_mod.LOGIN_FILE).read_text()
    )["last_refresh"].startswith("2026-01")


def test_a_killed_game_with_write_back_off_is_removed_only(tmp_path, monkeypatch):
    old = _killed_game(tmp_path, monkeypatch, login_writeback=False)
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    before = main_login.read_bytes()
    _refresh(old._home / codex_mod.LOGIN_FILE, json.dumps({"game": 1}))
    _next_game(tmp_path, login_writeback=False).close()
    assert main_login.read_bytes() == before
    assert not old._dir.exists()


def test_a_user_without_a_password_entry_is_refused_with_the_cause(
    tmp_path, monkeypatch
):
    # A container run with -u UID:GID often has no entry for that uid.
    _linux(tmp_path, monkeypatch)
    import pwd

    def missing(uid):
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", missing)
    with pytest.raises(AdapterError, match="no entry in the password database"):
        _next_game(tmp_path)
    assert not (tmp_path / "games").exists()


def test_an_unwritable_home_is_refused_with_the_cause(tmp_path, monkeypatch):
    # Service accounts often have / or /nonexistent as their home.
    _linux(tmp_path, monkeypatch)
    import pwd

    # The lock folder cannot be made: ``.cache`` is a file. Unlike permission
    # bits, this holds for root too.
    locked = tmp_path / "service-home"
    locked.mkdir()
    (locked / ".cache").write_text("")
    monkeypatch.setattr(
        pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(locked))
    )
    with pytest.raises(AdapterError, match="cannot make the per-user Codex lock"):
        _next_game(tmp_path)
    assert not (tmp_path / "games").exists()


def test_a_killed_game_with_write_back_off_never_goes_back_from_a_game_with_it_on(
    tmp_path, monkeypatch
):
    # The stopped game opted out: it wrote no start record, so the next game's
    # own write-back setting cannot copy its login back.
    old = _killed_game(tmp_path, monkeypatch, login_writeback=False)
    assert not (old._dir / codex_mod.LOGIN_START).exists()
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    before = main_login.read_bytes()
    _refresh(old._home / codex_mod.LOGIN_FILE, json.dumps({"game": 1}))
    _next_game(tmp_path, login_writeback=True).close()
    assert main_login.read_bytes() == before
    assert not old._dir.exists()


def test_recovery_never_touches_a_running_game(tmp_path, monkeypatch, capsys):
    # Even if two games of one user ever ran at once, a folder whose game still
    # holds its alive lock is left whole, and one without the lock file too.
    _linux(tmp_path, monkeypatch)
    live = _adapter(tmp_path, codex_bin="codex", read_deny=True)
    unknown = tmp_path / "games" / "game-unknown"
    unknown.mkdir()
    try:
        _refresh(live._home / codex_mod.LOGIN_FILE, json.dumps({"live": 1}))
        main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
        before = main_login.read_bytes()
        codex_mod._recover_left_games(tmp_path / "games", tmp_path / "login", True)
        assert live._dir.is_dir()
        assert (live._home / codex_mod.LOGIN_FILE).exists()
        assert unknown.is_dir()
        assert main_login.read_bytes() == before
        # The folder without the lock file is counted, the running one is not.
        assert "left 1 Codex game folder(s) without" in capsys.readouterr().err
    finally:
        live.close()


def test_the_write_back_skips_a_main_login_changed_right_before_the_replace(
    tmp_path, monkeypatch
):
    # Re-checked after the new copy is written and before it replaces main.
    ad = _adapter(tmp_path, codex_bin="codex")
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    _refresh(ad._home / codex_mod.LOGIN_FILE, json.dumps({"game": 1}))
    real = codex_mod._stat_key
    calls = {"n": 0}

    def late_sign_in(path):
        if path == main_login:
            calls["n"] += 1
            if calls["n"] == 2:  # after _refreshed's check, before the replace
                _refresh(main_login, json.dumps({"user": 1}))
        return real(path)

    monkeypatch.setattr(codex_mod, "_stat_key", late_sign_in)
    ad.close()
    assert json.loads(main_login.read_text()) == {"user": 1}
    assert not (tmp_path / "login" / (codex_mod.LOGIN_FILE + ".tmp")).exists()


def test_the_private_copy_is_0600_from_its_first_byte(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.write_text("x")
    dst_dir = tmp_path / "d"
    dst_dir.mkdir()
    target = dst_dir / "victim"
    target.write_text("keep")
    # A link at the temporary name is removed, never followed.
    (dst_dir / "out.tmp").symlink_to(target)
    modes = []
    real_open = os.open

    def spy(path, flags, mode=0o777, *a, **kw):
        if str(path).endswith("out.tmp"):
            modes.append((flags & os.O_EXCL, mode))
        return real_open(path, flags, mode, *a, **kw)

    monkeypatch.setattr(codex_mod.os, "open", spy)
    codex_mod._copy_private(src, dst_dir / "out")
    assert modes == [(os.O_EXCL, 0o600)]
    assert (dst_dir / "out").read_text() == "x"
    assert (dst_dir / "out").stat().st_mode & 0o777 == 0o600
    assert target.read_text() == "keep"
    assert not (dst_dir / "out.tmp").exists()


def test_a_game_login_link_is_never_copied_back(tmp_path):
    """Review round 10: copied back from a game home (``src_root``), a link the
    agent left there is refused, never followed; the login stays as it was."""
    home = tmp_path / "game" / "home"
    home.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"tokens": "outside"}')
    (home / "auth.json").symlink_to(outside)
    dst = tmp_path / "login" / "auth.json"
    dst.parent.mkdir()
    dst.write_text("keep")
    with pytest.raises(OSError):
        codex_mod._copy_private(home / "auth.json", dst, src_root=home)
    assert dst.read_text() == "keep"
    assert sorted(p.name for p in dst.parent.iterdir()) == ["auth.json"]
    (home / "auth.json").unlink()
    (home / "auth.json").write_text('{"tokens": "game"}')
    codex_mod._copy_private(home / "auth.json", dst, src_root=home)
    assert dst.read_text() == '{"tokens": "game"}'


def test_close_never_follows_a_link_planted_after_the_refresh_check(
    tmp_path, monkeypatch
):
    """Review round 11: ``close`` passes its game home as ``src_root``. The link
    replaces the login between the metadata check and the copy (the check is
    forced to say "refreshed"); nothing is copied and close still finishes."""
    ad = _adapter(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"tokens": "outside"}))
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    before = main_login.read_bytes()
    (ad._home / codex_mod.LOGIN_FILE).unlink()
    (ad._home / codex_mod.LOGIN_FILE).symlink_to(outside)
    monkeypatch.setattr(codex_mod, "_refreshed", lambda *a: True)
    ad.close()
    assert main_login.read_bytes() == before
    assert not ad._dir.exists()


def test_recovery_never_follows_a_link_planted_after_the_refresh_check(
    tmp_path, monkeypatch
):
    """Review round 11: the left-game recovery passes the game's home as
    ``src_root``; the planted link is refused and the folder is still removed."""
    first = _killed_game(tmp_path, monkeypatch)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"tokens": "outside"}))
    (first._home / codex_mod.LOGIN_FILE).unlink()
    (first._home / codex_mod.LOGIN_FILE).symlink_to(outside)
    main_login = tmp_path / "login" / codex_mod.LOGIN_FILE
    before = main_login.read_bytes()
    monkeypatch.setattr(codex_mod, "_refreshed", lambda *a: True)
    _next_game(tmp_path).close()
    assert main_login.read_bytes() == before
    assert not first._dir.exists()


def test_an_oversized_game_login_is_never_copied_back(tmp_path):
    home = tmp_path / "game" / "home"
    home.mkdir(parents=True)
    (home / "auth.json").write_bytes(b" " * (agent_cli.PRIVATE_READ_LIMIT + 1))
    dst = tmp_path / "login" / "auth.json"
    dst.parent.mkdir()
    dst.write_text("keep")
    with pytest.raises(OSError) as refused:
        codex_mod._copy_private(home / "auth.json", dst, src_root=home)
    assert refused.value.errno == errno.EFBIG  # the size cap, not another refusal
    assert dst.read_text() == "keep"
    assert sorted(p.name for p in dst.parent.iterdir()) == ["auth.json"]


def test_only_the_newest_killed_game_may_write_back(tmp_path, monkeypatch):
    first = _killed_game(tmp_path, monkeypatch)
    _refresh(first._home / codex_mod.LOGIN_FILE, json.dumps({"older": 1}))
    second = _killed_game(tmp_path, monkeypatch, first=False)  # finished first's
    assert not first._dir.exists()
    # An older leftover beside it, with an older start record.
    stale = tmp_path / "games" / "game-stale"
    (stale / "home").mkdir(parents=True)
    (stale / "home" / codex_mod.LOGIN_FILE).write_text(json.dumps({"stale": 1}))
    (stale / codex_mod.LOGIN_START).write_text(
        json.dumps({"main": [0, 0, 0], "game": [0, 0, 0]})
    )
    os.utime(stale / codex_mod.LOGIN_START, ns=(1, 1))
    (stale / agent_cli.GAME_ALIVE).touch()  # its game has stopped: lock free
    newer = json.dumps({"newest": 1})
    _refresh(second._home / codex_mod.LOGIN_FILE, newer)
    _next_game(tmp_path).close()
    assert (tmp_path / "login" / codex_mod.LOGIN_FILE).read_text() == newer
    assert not stale.exists() and not second._dir.exists()


def test_recovery_leaves_links_and_other_names_alone(tmp_path, monkeypatch):
    _linux(tmp_path, monkeypatch)
    games = tmp_path / "games"
    games.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("x")
    (games / "game-link").symlink_to(target, target_is_directory=True)
    (games / "notes").mkdir()
    _next_game(tmp_path).close()
    assert (games / "game-link").is_symlink() and (target / "keep").exists()
    assert (games / "notes").is_dir()


def test_on_macos_a_killed_game_is_removed_and_a_running_one_is_not(
    tmp_path, monkeypatch, capsys
):
    # There is no user lock on macOS, so other games may be running.
    monkeypatch.setattr(codex_mod, "_on_linux", lambda: False)
    running = _adapter(tmp_path)
    killed = _adapter(tmp_path)
    assert killed._dir.stat().st_mode & 0o777 == 0o700
    assert (killed._home / codex_mod.LOGIN_FILE).stat().st_mode & 0o777 == 0o600
    killed._alive.close()  # the process is gone: the system frees its lock
    try:
        _adapter(tmp_path).close()
        assert running._dir.exists() and not killed._dir.exists()
        assert "removed 1 Codex game folder(s)" in capsys.readouterr().err
    finally:
        running.close()
    assert list((tmp_path / "games").glob("game-*")) == []


def test_of_two_killed_games_the_one_that_refreshed_the_login_writes_it_back(
    tmp_path, monkeypatch
):
    # Two games side by side (no user lock on macOS): only the older refreshed.
    monkeypatch.setattr(codex_mod, "_on_linux", lambda: False)
    older = _adapter(tmp_path)
    newer = _next_game(tmp_path)
    os.utime(older._dir / codex_mod.LOGIN_START, ns=(1, 1))
    refreshed = json.dumps({"older": 1})
    _refresh(older._home / codex_mod.LOGIN_FILE, refreshed)
    older._alive.close()
    newer._alive.close()
    _next_game(tmp_path).close()
    assert (tmp_path / "login" / codex_mod.LOGIN_FILE).read_text() == refreshed
    assert not older._dir.exists() and not newer._dir.exists()


def test_a_game_folder_is_never_seen_with_a_free_lock(tmp_path, monkeypatch):
    # Another game that starts while this one is being made must not take it
    # for a stopped one: the lock file has its name only once it is held.
    import fcntl

    real = fcntl.flock
    seen: list[bool] = []

    def flock(f, how):
        seen.append((tmp_path / agent_cli.GAME_ALIVE).exists())
        return real(f, how)

    monkeypatch.setattr(fcntl, "flock", flock)
    held = agent_cli.hold_game(tmp_path, "Codex")
    assert seen == [False]
    assert agent_cli.take_if_stopped(tmp_path) is None
    assert (tmp_path / agent_cli.GAME_ALIVE).read_text() == "Codex"
    held.close()
    fd = agent_cli.take_if_stopped(tmp_path)
    assert fd is not None
    os.close(fd)


def test_the_games_folder_is_for_its_user_only(tmp_path):
    root = tmp_path / "a" / "codex"
    agent_cli.private_root(root, tighten=True)
    assert root.stat().st_mode & 0o777 == 0o700
    root.chmod(0o775)  # what an older client left under umask 002
    agent_cli.private_root(root, tighten=False)
    assert root.stat().st_mode & 0o777 == 0o775  # a folder the caller named
    agent_cli.private_root(root, tighten=True)
    assert root.stat().st_mode & 0o777 == 0o700


def test_read_deny_on_linux_refuses_root(tmp_path, monkeypatch):
    _linux(tmp_path, monkeypatch)
    monkeypatch.setattr(codex_mod.os, "getuid", lambda: 0)
    with pytest.raises(AdapterError, match="does not run as root"):
        _adapter(tmp_path, codex_bin="codex", read_deny=True)
    assert not (tmp_path / "games").exists()


@pytest.mark.parametrize(
    "env,match",
    [
        ({"DOCKER_HOST": "unix://docker.sock"}, "relative unix socket"),
        ({"XDG_RUNTIME_DIR": "TMP"}, "apart from the games folder"),
    ],
)
def test_read_deny_on_linux_refuses_a_socket_path_it_cannot_deny(
    tmp_path, monkeypatch, env, match
):
    # Denying the socket's folder could deny the game itself.
    _linux(tmp_path, monkeypatch)
    for k, v in env.items():
        monkeypatch.setenv(k, str(tmp_path) if v == "TMP" else v)
    ad = _adapter(tmp_path, codex_bin="codex", read_deny=True)
    try:
        (ad.workdir.parent / "home" / "marker").write_text("dummy")
        with pytest.raises(AdapterError, match=match):
            ad.argv()
    finally:
        ad.close()


@pytest.mark.parametrize("linux", [False, True])
@pytest.mark.parametrize(
    "method,params",
    [
        ("thread/start", {"sandbox": "workspace-write"}),
        ("turn/start", {"sandboxPolicy": {"type": "workspaceWrite"}}),
        ("command/exec", {"command": ["true"], "sandboxPolicy": {"type": "readOnly"}}),
    ],
)
def test_no_request_carries_a_sandbox_mode_under_the_profile(
    tmp_path, monkeypatch, linux, method, params
):
    if linux:
        _linux(tmp_path, monkeypatch)
    else:
        monkeypatch.setattr(codex_mod, "_on_linux", lambda: False)
        monkeypatch.setenv("HOME", str(tmp_path))
    script, record = _fake_codex(tmp_path)
    ad = _adapter(tmp_path, codex_bin=str(script), read_deny=True)
    try:
        _play_one(ad)
        with pytest.raises(AdapterError, match="sandbox mode"):
            ad._call(method, params, timeout=5)
    finally:
        ad.close()
    sent = [m.get("params") or {} for m in _records(record, "in")]
    assert not any({"sandbox", "sandboxPolicy"} & p.keys() for p in sent)


def test_deny_paths_need_read_deny(tmp_path):
    with pytest.raises(AdapterError, match="read_deny"):
        _adapter(tmp_path, deny_paths=(tmp_path,))


@pytest.mark.parametrize(
    ("extra", "msg"),
    [
        (["--deny-path", "/x"], "--deny-path needs --read-deny"),
        (["--read-deny"], None),
    ],
)
def test_play_passes_the_codex_options_through(
    client, tmp_path, monkeypatch, extra, msg
):
    import aubg.adapters
    from aubg.cli import main

    got: dict = {}

    def fake_get_adapter(name, **kwargs):
        got.update(kwargs, name=name)
        raise AdapterError("stop here")

    monkeypatch.setattr(aubg.adapters, "get_adapter", fake_get_adapter)
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "codex", "--model", "m"]
    with pytest.raises(SystemExit) as err:
        main([*argv, *extra, "--no-web-search"], client_factory=lambda a: client)
    if msg:
        assert msg in str(err.value) and not got
        return
    assert got["read_deny"] is True and got["deny_paths"] == ()
    assert got["web_search"] is False


def test_play_keeps_the_codex_defaults_without_the_options(
    client, tmp_path, monkeypatch
):
    import aubg.adapters
    from aubg.cli import main

    got: dict = {}

    def fake_get_adapter(name, **kwargs):
        got.update(kwargs)
        raise AdapterError("stop here")

    monkeypatch.setattr(aubg.adapters, "get_adapter", fake_get_adapter)
    argv = ["--runs-dir", str(tmp_path), "play", "--adapter", "codex", "--model", "m"]
    with pytest.raises(SystemExit):
        main(argv, client_factory=lambda a: client)
    assert not {"read_deny", "deny_paths", "web_search"} & set(got)
    with pytest.raises(SystemExit, match="codex options"):
        main(
            [
                "--runs-dir",
                str(tmp_path),
                "play",
                "--adapter",
                "scripted",
                "--read-deny",
            ],
            client_factory=lambda a: client,
        )


def test_the_deny_profile_turns_the_commands_network_off(tmp_path):
    for d in ("on", "off"):
        (tmp_path / d).mkdir()
    on = _adapter(tmp_path / "on", read_deny=True).argv()
    off = _adapter(tmp_path / "off").argv()
    assert "permissions.aubg.network={enabled=false}" in on
    assert not any(a.startswith("permissions.") for a in off)


def test_login_writeback_off_leaves_the_login_folder_alone(tmp_path):
    ad = _adapter(tmp_path, login_writeback=False)
    login = tmp_path / "login"
    before = {p.name: p.read_bytes() for p in login.iterdir()}
    newer = json.dumps({"last_refresh": "2026-02-01T00:00:00Z"})
    for copy in ad._home.iterdir():  # Codex refreshed the game's login
        if copy.is_file():
            copy.write_text(newer)
    ad.close()
    assert {p.name: p.read_bytes() for p in login.iterdir()} == before
    assert not ad._dir.exists()


def test_login_writeback_off_never_checks_the_game_copy(tmp_path, monkeypatch):
    real = codex_mod._refreshed
    checked: list = []

    def spy(*a):
        checked.append(a)
        return real(*a)

    monkeypatch.setattr(codex_mod, "_refreshed", spy)
    _adapter(tmp_path, login_writeback=False).close()
    assert checked == []
    _adapter(tmp_path).close()  # the default checks it, by metadata
    assert checked


@pytest.mark.parametrize("where", ["refused", "bad config"])
def test_play_removes_the_game_folder_when_it_stops_before_the_game(
    client, tmp_path, monkeypatch, where
):
    import aubg.adapters.codex as codex
    import aubg.harness.loop
    from aubg.cli import main

    games = tmp_path / "games"
    monkeypatch.setattr(codex, "GAMES_DIR", games)
    login = tmp_path / "login"
    login.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(login))
    if where == "refused":
        monkeypatch.setattr(aubg.harness.loop, "refused_where", lambda *a: "here")
    argv = ["--runs-dir", str(tmp_path / "runs"), "play", "--adapter", "codex"]
    argv += ["--model", "m"]
    if where == "bad config":
        argv += ["--prices", str(tmp_path / "missing-prices.json")]
    try:
        code = main(argv, client_factory=lambda a: client)
    except (SystemExit, OSError) as err:
        code = err
    assert code not in (0, None)
    assert games.is_dir() and not list(games.iterdir())


def test_the_rate_limit_windows_are_kept_per_limit_from_the_read_and_the_updates(
    tmp_path,
):
    script, record = _fake_codex(tmp_path)
    log = tmp_path / "codex.log"
    ad = _adapter(tmp_path, codex_bin=str(script), log_path=log)
    try:
        _play_one(ad)
        limits = ad.rate_limits
    finally:
        ad.close()
    assert [
        m.get("id")
        for m in _records(record, "in")
        if m.get("method") == "account/rateLimits/read"
    ] == [2]
    primary_41 = {"used_percent": 41, "resets_at": 1765200000, "window_mins": 300}
    secondary_72 = {"used_percent": 72, "resets_at": 1765700000, "window_mins": 10080}
    assert limits == {
        "source": "codex app-server",
        "limits": {
            "codex": {
                "at_start": {"primary": primary_41, "secondary": secondary_72},
                # The update left the secondary window out: it keeps its last
                # value, within this limit.
                "last": {
                    "primary": {
                        "used_percent": 43,
                        "resets_at": 1765200000,
                        "window_mins": 300,
                    },
                    "secondary": secondary_72,
                },
                "updates": 1,
            },
            # Another limit stays apart: it has no secondary window of its own.
            "codex_other": {
                "at_start": None,
                "last": {
                    "primary": {
                        "used_percent": 9,
                        "resets_at": 1765300000,
                        "window_mins": 300,
                    }
                },
                "updates": 1,
            },
        },
    }
    # Only the windows, in the record and in the message log: no account id,
    # plan or credits.
    for text in (json.dumps(limits), log.read_text()):
        assert "acct-not-kept" not in text
        assert "planType" not in text
        assert "credits" not in text
    assert '"rateLimits":' not in log.read_text()
    assert '"kept": {"codex":' in log.read_text()


def test_a_snapshot_without_a_limit_id_is_kept_as_unnamed():
    from aubg.adapters.codex import _limit_snapshots

    window = {"usedPercent": 5, "resetsAt": 1, "windowDurationMins": 300}
    assert _limit_snapshots({"rateLimits": {"primary": window}}) == {
        "unnamed": {"primary": {"used_percent": 5, "resets_at": 1, "window_mins": 300}}
    }
    assert _limit_snapshots(
        {
            "rateLimitsByLimitId": {"a": {"primary": window}, "b": {"secondary": None}},
            "rateLimits": {"limitId": "a", "primary": window},
        }
    ) == {"a": {"primary": {"used_percent": 5, "resets_at": 1, "window_mins": 300}}}
    assert _limit_snapshots(None) == {}


def test_no_rate_limits_when_codex_reports_none(tmp_path):
    script, _ = _fake_codex(tmp_path, limits=False)
    ad = _adapter(tmp_path, codex_bin=str(script))
    try:
        _play_one(ad)  # the unanswered read does not hold the game up
        assert ad.rate_limits is None
    finally:
        ad.close()


def test_the_rate_limits_go_to_the_run_folder_beside_the_usage(tmp_path):
    from aubg.usage import write_rate_limits

    class Store:
        def __init__(self) -> None:
            self.files: dict = {}

        def write_json(self, name, obj) -> None:
            self.files[name] = obj

    class Plain:
        pass

    class Keeps:
        rate_limits = {"source": "x", "limits": {"codex": {"updates": 0}}}

    store = Store()
    write_rate_limits(store, Plain())
    assert store.files == {}
    write_rate_limits(store, Keeps())
    assert store.files == {"rate_limits.json": Keeps.rate_limits}


@pytest.mark.parametrize("keep", [False, True])
def test_a_kept_session_keeps_codexs_messages_and_the_thread_stays_ephemeral(
    tmp_path, trace_dir, keep
):
    script, record = _fake_codex(tmp_path)
    # read_deny hides the trace folder from the agent's commands.
    ad = _adapter(
        tmp_path,
        codex_bin=str(script),
        keep_harness_log=keep,
        sandbox=False,
        read_deny=True,
    )
    game_dir = ad.workdir.parent
    ad.bind_session("s-se-cx", "harness-test")
    turns: list = [UserTurn("Decision frame. decision_seconds_left: 110", [FRAME])]
    try:
        ad.converse(ConverseInput("THE RULES", [ACT], turns, timeout_s=60))
    finally:
        ad.close()
    sent = {
        m["method"]: m["params"]
        for m in _records(record, "in")
        if "method" in m and "params" in m
    }
    assert sent["thread/start"]["ephemeral"] is True
    log = trace_dir / "s-se-cx" / "harness" / "adapter-messages.log.gz"
    assert log.exists() is keep
    if keep:
        text = gzip.decompress(log.read_bytes()).decode()
        assert "thread/start" in text
        assert base64.b64encode(FRAME.data).decode() not in text
    assert not (trace_dir / ".pending").exists() or not any(
        (trace_dir / ".pending").iterdir()
    )
    assert not game_dir.exists()


def test_an_unconfined_codex_keeps_no_message_log_and_says_why(
    tmp_path, trace_dir, capsys
):
    script, _ = _fake_codex(tmp_path)
    ad = _adapter(
        tmp_path,
        codex_bin=str(script),
        keep_harness_log=True,
        sandbox=False,
        read_deny=False,
    )
    assert ad._log is None
    assert not (trace_dir / ".pending").exists()
    assert "agent message log not kept" in capsys.readouterr().err
    ad.bind_session("s-se-un", "harness-test")
    ad.close()
    kept = json.loads((trace_dir / "s-se-un" / "harness" / "kept.json").read_text())
    assert kept["message_log"].startswith("not kept: the agent could read")


def test_an_exited_app_server_ends_the_game(tmp_path):
    """Harness 10: the adapter never starts the app-server again in a game, so
    its exit is AdapterFatal (both tracks end the game as failed), and every
    later turn gets it at once instead of waiting out a timeout."""
    script = tmp_path / "exiting-codex"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(1)\n")
    script.chmod(0o755)
    ad = _adapter(tmp_path, codex_bin=str(script))
    try:
        turns = [UserTurn("frame", [FRAME])]
        for _ in range(2):
            with pytest.raises(AdapterFatal, match="ending the game as failed"):
                ad.converse(ConverseInput("rules", [ACT], turns, timeout_s=5))
    finally:
        ad.close()


def test_preflight_wants_the_program_and_a_login(tmp_path, monkeypatch):
    """Before a game is asked for, not at the first turn of a counted game."""
    script, _ = _fake_codex(tmp_path)
    for name in ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with contextlib.closing(_adapter(tmp_path, codex_bin=str(script))) as ready:
        ready.preflight()
    missing = str(tmp_path / "no-codex")
    with contextlib.closing(_adapter(tmp_path, codex_bin=missing)) as adapter:
        with pytest.raises(AdapterError, match="was not found.*CODEX_BIN"):
            adapter.preflight()
    empty = tmp_path / "empty"
    empty.mkdir()
    with contextlib.closing(
        CodexAdapter(
            "gpt-test",
            login_home=empty,
            games_dir=tmp_path / "games",
            codex_bin=str(script),
            sandbox=False,
        )
    ) as adapter:
        with pytest.raises(AdapterError, match="no Codex login.*codex login"):
            adapter.preflight()
        monkeypatch.setenv("CODEX_API_KEY", "k")
        adapter.preflight()


def test_agent_output_is_read_as_utf8_whatever_the_locale(tmp_path):
    """On a Korean Windows the locale's encoding is cp949: a curly quote ended
    the thread that reads Codex, and the turn waited for nothing."""
    code = "import sys; sys.stdout.buffer.write(b'\\xe2\\x80\\x99 \\xff\\n')"
    proc = popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert proc.stdout is not None and proc.stdout.encoding == "utf-8"
    assert proc.communicate()[0] == "\u2019 \ufffd\n"


def test_a_reader_that_fails_still_ends_the_wait(tmp_path, monkeypatch):
    with contextlib.closing(_adapter(tmp_path)) as adapter:

        def broken() -> None:
            raise UnicodeDecodeError("cp949", b"x", 0, 1, "no")

        monkeypatch.setattr(adapter, "_read_messages", broken)
        with pytest.raises(UnicodeDecodeError):
            adapter._read()
        assert adapter._inbox.get_nowait() is None


def _late(adapter, monkeypatch, *notices) -> str:
    """The error of an open turn that gets *notices* and never answers."""
    monkeypatch.setattr(adapter, "_interrupt", lambda: None)
    adapter._turn_id = "turn-2"
    for turn, message, details in notices:
        error = {"message": message, "additionalDetails": details}
        params = {"error": error, "willRetry": True, "turnId": turn}
        adapter._inbox.put({"method": "error", "params": params})
    with pytest.raises(AdapterError) as err:
        adapter._until_call_or_end(0.05)
    return str(err.value)


def test_a_timeout_names_codexs_own_last_error(tmp_path, monkeypatch):
    with contextlib.closing(_adapter(tmp_path)) as adapter:
        said = _late(
            adapter,
            monkeypatch,
            ("turn-2", "Reconnecting... 1/5", "stream disconnected"),
            ("turn-2", "Reconnecting... 2/5", "connection refused"),
        )
    assert said == (
        "the model did not answer in time; Codex's last error: "
        "Reconnecting... 2/5 (connection refused)"
    )


def test_a_timeout_leaves_out_an_error_codex_recovered_from(tmp_path, monkeypatch):
    """One Codex turn spans many decisions; an error before this wait is over."""
    with contextlib.closing(_adapter(tmp_path)) as adapter:
        said = _late(adapter, monkeypatch, ("turn-2", "Reconnecting... 2/5", None))
        assert said.endswith("; Codex's last error: Reconnecting... 2/5")
        assert _late(adapter, monkeypatch) == "the model did not answer in time"


def test_a_timeout_leaves_out_another_turns_error(tmp_path, monkeypatch):
    with contextlib.closing(_adapter(tmp_path)) as adapter:
        said = _late(adapter, monkeypatch, ("turn-1", "overloaded", None))
        assert said == "the model did not answer in time"
        said = _late(adapter, monkeypatch, ("turn-2", "overloaded", None))
        assert said.endswith("; Codex's last error: overloaded")
