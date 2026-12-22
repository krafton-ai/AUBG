"""A paused game the sample harness crashes in is ended with a crash report."""

from __future__ import annotations

import json

import httpx
import pytest

from aubg.adapters.scripted import ScriptedAdapter
from aubg.api import AubgError
from aubg.cli import main
from aubg.harness.crash import HarnessCrashed, crash_report, run_guarded
from aubg.harness.loop import HarnessConfig, SampleHarness
from aubg.watch.state import progress
from aubg.wire.models import CrashReport, EndRequest, SessionView

STEP = {"reasoning": "hold", "chunk": [{"repeat": 5}]}


def crashing_adapter(after: int = 1) -> ScriptedAdapter:
    """Plays ``after`` decisions, then raises a plain bug (not a model failure)."""

    def script(_inp, i):
        if i >= after:
            raise KeyError("missing_slot")
        return STEP

    return ScriptedAdapter(script)


class EndCapture:
    """The fake server, with each end's body kept and an optional answer."""

    def __init__(self, server, *, refuse_crash: bool = False, note: str | None = None):
        self.server = server
        self.refuse_crash = refuse_crash
        self.note = note
        self.ends: list[dict] = []

    def handle(self, request):
        if request.url.path.endswith("/end"):
            body = json.loads(request.content) if request.content else {}
            self.ends.append(body)
            if self.refuse_crash and "crash" in body:
                return httpx.Response(
                    422, json={"code": "bad_request", "detail": "unknown field"}
                )
            reply = self.server.handle(request)
            if self.note is not None:
                data = json.loads(reply.content)
                data["end_note"] = self.note
                return httpx.Response(reply.status_code, json=data)
            return reply
        return self.server.handle(request)


def harness(client, adapter, tmp_path) -> SampleHarness:
    return SampleHarness(
        client, adapter, HarnessConfig(label="crash", runs_root=tmp_path)
    )


def crashed(h: SampleHarness):
    """``run_guarded(h)`` must end the game and raise; the summary it carries."""
    with pytest.raises(HarnessCrashed) as caught:
        run_guarded(h)
    assert caught.value.__cause__ is not None
    assert str(caught.value) == caught.value.summary.crash
    return caught.value.summary


def test_a_crash_ends_the_game_with_a_report(server, make_client, tmp_path):
    cap = EndCapture(server, note="We read this end as a client crash.")
    summary = crashed(harness(make_client(cap), crashing_adapter(1), tmp_path))
    (end,) = cap.ends
    report = CrashReport.model_validate(end["crash"])
    assert report.error == "KeyError" and report.act == 1
    assert report.message == "'missing_slot'"
    assert report.client.startswith("aubg ") and report.phase
    assert summary.acts == 1 and summary.crash is not None
    assert summary.crash.startswith("Your client crashed at act 1: KeyError")
    assert summary.crash.endswith("We read this end as a client crash.")
    assert "crashed: KeyError" in summary.errors
    assert summary.result is not None and summary.result.reason == "participant_end"


def test_an_old_server_that_refuses_the_report_still_ends_the_game(
    server, make_client, tmp_path
):
    cap = EndCapture(server, refuse_crash=True)
    summary = crashed(harness(make_client(cap), crashing_adapter(1), tmp_path))
    assert ["crash" in e for e in cap.ends] == [True, False]
    assert server.sessions["sess-1"]["state"] == "done"
    assert summary.crash is not None and "aubg result sess-1" in summary.crash


def test_a_failed_crash_end_is_said_and_never_raised(server, make_client, tmp_path):
    original = server.handle

    def handle(request):
        if request.url.path.endswith("/end"):
            return httpx.Response(400, json={"code": "bad_request", "detail": "no"})
        return original(request)

    server.handle = handle
    summary = crashed(harness(make_client(server), crashing_adapter(1), tmp_path))
    assert "ends by itself" in (summary.crash or "")
    assert "the crash end was not sent: AubgError" in summary.errors


def answering(server, path: str, answers: list[tuple[int, str]]):
    """The fake server, with the next requests to ``path`` answered from
    ``answers`` (status, code), then as usual."""
    original = server.handle

    def handle(request):
        if request.url.path.endswith(path) and answers:
            status, code = answers.pop(0)
            return httpx.Response(status, json={"code": code, "detail": "x"})
        return original(request)

    server.handle = handle
    return server


def ends(server) -> list[dict]:
    return [
        json.loads(r.content) if r.content else {}
        for r in server.requests
        if r.url.path.endswith("/end")
    ]


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "key_invalid"),
        (403, "key_revoked"),
        (404, "not_found"),
        (503, "maintenance"),
        (409, "not_playing"),
    ],
)
def test_an_answer_that_leaves_nothing_to_end_is_raised_without_an_end(
    server, make_client, tmp_path, status, code
):
    """The key or the session is refused, the game is over, or the server stops
    it itself (maintenance): the error is raised as before, with no end."""
    answering(server, "/observation", [(status, code)] * 10)
    h = harness(make_client(server), ScriptedAdapter(), tmp_path)
    with pytest.raises(AubgError) as caught:
        run_guarded(h)
    assert (caught.value.status, caught.value.code) == (status, code)
    assert ends(server) == []


@pytest.mark.parametrize(("status", "code"), [(500, "internal"), (503, "unavailable")])
def test_a_server_failure_past_the_retries_ends_the_game_with_its_report(
    server, make_client, tmp_path, status, code
):
    """The server failed every try: the game is ended with a report built from
    that answer, which the server can confirm from its own records. The game has
    started (the failures answer its first act): a queued session waits out a
    gateway failure instead (``test_queued_outage.py``)."""
    answering(server, "/act", [(status, code)] * 100)
    h = harness(make_client(server, max_retries=2), ScriptedAdapter(), tmp_path)
    summary = crashed(h)
    (end,) = ends(server)
    report = CrashReport.model_validate(end["crash"])
    assert (report.error, report.act) == ("AubgError", 0)
    assert report.message == f"{status} {code}: x"
    assert summary.crash is not None
    assert summary.crash.startswith(
        f"Your client crashed at act 0: AubgError: {status}"
    )
    assert server.sessions["sess-1"]["reason"] == "participant_end"


@pytest.mark.parametrize("status", [500, 502, 503, 504, 429])
def test_a_passing_server_failure_is_retried(server, make_client, tmp_path, status):
    answering(server, "/observation", [(status, "internal")])
    summary = run_guarded(harness(make_client(server), ScriptedAdapter(), tmp_path))
    assert summary.crash is None and ends(server) == []
    assert summary.result is not None and summary.result.reason == "died"


@pytest.mark.parametrize("code", ["obs_stale", "obs_expired", "act_in_flight"])
def test_a_refused_act_is_observed_again_never_a_crash(
    server, make_client, tmp_path, code
):
    answering(server, "/act", [(409, code)] * 3)
    summary = run_guarded(harness(make_client(server), ScriptedAdapter(), tmp_path))
    assert summary.crash is None and ends(server) == []
    assert summary.result is not None and summary.result.reason == "died"


def test_a_crash_before_the_game_started_is_raised(server, make_client, tmp_path):
    h = harness(make_client(server), ScriptedAdapter(), tmp_path)

    def broken_start() -> str:
        raise RuntimeError("no game")

    h._start = broken_start  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        run_guarded(h)
    assert not any(r.url.path.endswith("/end") for r in server.requests)


def test_the_report_masks_paths_addresses_and_secrets():
    secret = "sk-" + "a1B2" * 10
    try:
        raise OSError(
            f"open /srv/someone/agent/keys.txt failed; url https://h.example/x?k=1"
            f" api_key={secret} D:\\work\\me\\x.py \x00 caf\u00e9\nsecond line"
        )
    except OSError as exc:
        report = crash_report(exc, acts=-3)
    assert report.error == "OSError" and report.act == 0
    for leaked in ("/srv", "someone", "h.example", secret, "work", "second line"):
        assert leaked not in report.message
    assert "<path>" in report.message and "<url>" in report.message
    assert "<redacted>" in report.message
    assert report.message.isascii() and len(report.message) <= 240
    assert report.phase == ""  # raised outside the client package


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("call failed: Authorization: Bearer abcdefghijklmnop", "abcdefghijklmnop"),
        ("bad header bearer=short1", "short1"),
        ("login failed, password is hunter2", "hunter2"),
        ("x-api-key qwerty is wrong", "qwerty"),
        ("no access for sk-abc123def456ghi7", "abc123def456ghi7"),
        ("mail me at someone@example.org", "someone"),
        ("Cookie: session=1", "session=1"),
        ("env DB_PASSWORD=hunter2 missing", "hunter2"),
        ("OPENAI_API_KEY=short not set", "short"),
        ("MY_SECRET: s3cr3t", "s3cr3t"),
        ("KeyError: zz-abcdefghijklmnopqrstuvwxyzabcdef", "abcdefghijklmnopqrstuvwxyz"),
    ],
)
def test_a_credential_never_leaves_in_the_message(text, secret):
    report = crash_report(RuntimeError(text), acts=1)
    assert secret not in report.message
    assert "<redacted>" in report.message or "<email>" in report.message


def test_a_plain_message_is_kept():
    report = crash_report(KeyError("missing_slot"), acts=2)
    assert report.message == "'missing_slot'"


def test_the_end_request_takes_an_optional_report():
    assert EndRequest().model_dump(exclude_none=True) == {}
    with pytest.raises(ValueError):
        CrashReport(error="")
    with pytest.raises(ValueError):
        CrashReport.model_validate({"error": "E", "extra": 1})


def test_play_exits_1_and_says_the_crash(
    server, make_client, tmp_path, capsys, monkeypatch
):
    def broken(self, *args, **kwargs):
        raise ValueError("bad state")

    # The zero-shot tool loop (the CLI's default style) and the JSON loop alike.
    monkeypatch.setattr(ScriptedAdapter, "decide", broken)
    monkeypatch.setattr(ScriptedAdapter, "converse", broken)
    code = main(
        ["--runs-dir", str(tmp_path), "play", "--adapter", "scripted"],
        client_factory=lambda _: make_client(server),
    )
    out = capsys.readouterr()
    assert code == 1
    assert json.loads(out.out)["crash"].startswith("Your client crashed at act 0")
    assert "aubg: Your client crashed at act 0: ValueError: bad state" in out.err
    # The full error stays on this machine: its traceback is printed.
    assert "Traceback (most recent call last)" in out.err
    assert "ValueError: bad state" in out.err


def test_watch_and_result_show_the_end_note(rules_dict_factory):
    view = SessionView.model_validate(
        {
            "session_id": "s1",
            "label": "m",
            "map": "sanhok",
            "state": "failed",
            "reason": "infra_failure",
            "created": "2026-11-18T00:00:00Z",
            "wall_cap_s": 21600,
            "rules": rules_dict_factory(),
            "end_note": "This game does not count.",
        }
    )
    assert progress(view)["words"].endswith(". This game does not count.")
