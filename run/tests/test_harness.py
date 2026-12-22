from __future__ import annotations

import json

import httpx
import pytest

from aubg.adapters import AdapterError, get_adapter
from aubg.adapters.base import decision_from_answer, extract_json_object
from aubg.adapters.openai_compat import OpenAICompatAdapter
from aubg.adapters.scripted import ScriptedAdapter
from aubg.harness import HarnessConfig, NotesFile, run_session
from aubg.harness.prompt import decision_schema, system_prompt
from aubg.store import RunStore
from aubg.wire.models import Usage


def test_scripted_game_end_to_end(client, server, tmp_path):
    script = [
        {
            "reasoning": "land and walk",
            "chunk": [{"keys": ["w"], "repeat": 20}],
            "notes": "plan: walk north",
        },
        {"reasoning": "turn hard right", "chunk": [{"dx": 1500, "repeat": 2}]},
        {"reasoning": "short step", "chunk": [{"keys": ["s"], "repeat": 2}]},
    ]
    adapter = ScriptedAdapter(script)
    cfg = HarnessConfig(label="scripted + sample", runs_root=tmp_path, style="json")
    summary = run_session(client, adapter, cfg)

    assert summary.acts == 3 and summary.fallbacks == 0
    assert summary.result is not None and summary.result.reason == "died"
    sid = summary.session_id
    store = RunStore(sid, tmp_path)
    acts = store.read_jsonl("acts.jsonl")
    assert [a["obs_id"] for a in acts] == ["000001", "000002", "000003"]
    assert NotesFile(store.notes_path).read().strip() == "plan: walk north"
    # The over-cap turn was split, the short act padded to the minimum.
    sent = [json.loads(b) for b in server.act_bodies]
    turn = sent[1]["chunk"]
    assert sum(e.get("dx", 0) * e.get("repeat", 1) for e in turn) == 3000
    assert sum(e.get("repeat", 1) for e in sent[2]["chunk"]) == 5
    assert all(b["reasoning_kind"] == "self_report" for b in sent)
    # The model saw the frame, then also the last chunk's contact sheet.
    assert len(adapter.calls[0].images) == 1 and len(adapter.calls[1].images) == 2
    assert "Your notes file:\nplan: walk north" in adapter.calls[1].text
    assert (tmp_path / sid / "result.json").exists()
    assert (tmp_path / "current").read_text().strip() == sid
    # Server agent info: model and harness.
    created = server.sessions[sid]["body"]
    assert created["agent"]["harness"] == "aubg-sample-harness"
    # No model was called: each act reports a cost of $0, never none.
    if any("usage" in b for b in sent):
        assert all(b["usage"]["usd_estimate"] == 0.0 for b in sent)
    assert adapter.decide(adapter.calls[0]).usage.usd_estimate == 0.0


def test_model_failure_sends_neutral_act(client, server, tmp_path):
    def broken(inp, i):
        if i == 0:
            raise AdapterError("timeout")
        return {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]}

    adapter = ScriptedAdapter(broken)
    summary = run_session(
        client, adapter, HarnessConfig(label="x", runs_root=tmp_path, style="json")
    )
    assert summary.fallbacks == 1 and summary.acts == 3
    first = json.loads(server.act_bodies[0])
    assert first["chunk"] == [
        {"keys": [], "buttons": [], "dx": 0, "dy": 0, "scroll": 0, "repeat": 5}
    ]
    assert "model call failed" in adapter.calls[1].text


def test_the_paused_model_harness_traces_each_failed_call_and_refusal_once(
    client, server, tmp_path, trace_dir
):
    script = [
        AdapterError("down"),
        {"reasoning": "bad key", "chunk": [{"keys": ["Q"], "repeat": 5}]},
        {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]},
    ]

    def answer(inp, i):
        if i >= len(script):
            return script[-1]
        if isinstance(script[i], Exception):
            raise script[i]
        return script[i]

    summary = run_session(
        client,
        ScriptedAdapter(answer),
        HarnessConfig(label="x", runs_root=tmp_path, style="json"),
    )
    assert summary.fallbacks == 2 and len(server.act_bodies) >= 3
    (path,) = trace_dir.glob("*.jsonl")
    kinds = [json.loads(line)["kind"] for line in path.read_text().splitlines()]
    # A failed call and a local refusal are traced where they happen; each
    # still sends a neutral act, so no decision is missed and there is no
    # no_act. Every request sent, the two neutral ones included, is one act
    # and one ack.
    assert {k: kinds.count(k) for k in ("failed_call", "refusal", "no_act")} == {
        "failed_call": 1,
        "refusal": 1,
        "no_act": 0,
    }
    assert kinds.count("act") == kinds.count("ack") == len(server.act_bodies)


def test_same_token_can_resume_with_implicit_attachment_disabled(
    client, server, tmp_path
):
    token = "tok-same-request"
    sid = client.start("original", client_token=token).session_id
    summary = run_session(
        client,
        ScriptedAdapter(),
        HarnessConfig(
            label="retry", client_token=token, max_acts=1, runs_root=tmp_path
        ),
    )
    assert summary.session_id == sid and summary.acts == 1
    assert summary.result.reason == "participant_end"
    assert len(server.sessions) == 1


def test_bad_answer_is_replaced_locally(client, server, tmp_path):
    adapter = ScriptedAdapter(
        [{"reasoning": "r", "chunk": [{"keys": ["Fly"], "repeat": 9}]}]
    )
    summary = run_session(
        client, adapter, HarnessConfig(label="x", runs_root=tmp_path, style="json")
    )
    assert summary.fallbacks == 3 and summary.acts == 3
    assert "invalid answer" in json.loads(server.act_bodies[0])["reasoning"]
    assert "rules.keys" in adapter.calls[1].text


def test_max_acts_ends_the_match(client, server, tmp_path):
    adapter = ScriptedAdapter()
    summary = run_session(
        client,
        adapter,
        HarnessConfig(label="x", runs_root=tmp_path, max_acts=1, style="json"),
    )
    assert summary.acts == 1
    assert summary.result.reason == "participant_end"


def test_optional_fields_dropped_when_not_announced(client, server, tmp_path):
    server.rules = {**server.rules, "optional_act_fields": []}
    run_session(
        client,
        ScriptedAdapter(),
        HarnessConfig(label="x", runs_root=tmp_path, style="json"),
    )
    for body in map(json.loads, server.act_bodies):
        assert set(body) == {"obs_id", "reasoning", "chunk"}


def test_prompt_is_built_from_rules(rules):
    text = system_prompt(rules)
    assert "Sanhok" in text and "99 bots" in text
    assert "5 to 200 steps" in text and "LeftShift: sprint" in text
    assert decision_schema(rules)["required"] == ["reasoning", "chunk"]


def test_extract_json_and_decision():
    assert extract_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json_object('Sure: {"chunk": []} done') == {"chunk": []}
    with pytest.raises(AdapterError):
        extract_json_object("no json here")
    d = decision_from_answer(
        {"reasoning": "mine", "chunk": [{}]}, provider_reasoning="theirs"
    )
    assert d.reasoning == "theirs" and d.reasoning_kind == "summary"
    d = decision_from_answer({"reasoning": "mine", "chunk": [{}]})
    assert d.reasoning == "mine" and d.reasoning_kind == "self_report"
    # No reasoning from the provider or the model: sent with none (env 3).
    d = decision_from_answer({"chunk": [{}]})
    assert d.reasoning == "" and d.reasoning_kind is None
    d = decision_from_answer({"reasoning": "  ", "chunk": [{}]}, provider_reasoning=" ")
    assert d.reasoning == "" and d.reasoning_kind is None
    with pytest.raises(AdapterError):
        decision_from_answer({"reasoning": "r", "chunk": "w"})


def test_registry_and_unknown_adapter():
    assert isinstance(get_adapter("scripted"), ScriptedAdapter)
    with pytest.raises(AdapterError):
        get_adapter("nope")


def test_openai_compat_adapter_against_mock(rules):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        body = {
            "choices": [
                {
                    "message": {
                        "content": '{"reasoning": "own", "chunk": [{"keys": ["w"], "repeat": 9}]}',
                        "reasoning_content": "raw thoughts",
                    }
                }
            ],
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 80,
                "completion_tokens_details": {"reasoning_tokens": 60},
            },
        }
        return httpx.Response(200, json=body)

    from aubg.adapters.base import DecisionInput, ImageInput

    adapter = OpenAICompatAdapter(
        "open-model",
        base_url="http://127.0.0.1:9/v1",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    d = adapter.decide(
        DecisionInput(
            system="sys",
            text="turn",
            images=[ImageInput(b"x", "image/png", "f")],
            rules=rules,
        )
    )
    assert d.reasoning == "raw thoughts" and d.reasoning_kind == "raw"
    assert d.chunk == [{"keys": ["w"], "repeat": 9}]
    assert d.usage.input_tokens == 1200 and d.usage.reasoning_tokens == 60
    assert d.usage.billing == "self_hosted"
    msg = seen[0]["messages"][1]["content"]
    assert msg[-1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_openai_compat_requires_url(monkeypatch):
    monkeypatch.delenv("OPENAI_COMPAT_BASE_URL", raising=False)
    with pytest.raises(AdapterError):
        OpenAICompatAdapter("m")


_STAMPS = ("obs_received_s", "model_request_s", "model_end_s", "act_sent_s", "reply_s")


class _TimedAdapter(ScriptedAdapter):
    """A scripted adapter that also reports token usage and adapter timing."""

    def decide(self, inp):
        d = super().decide(inp)
        d.usage = Usage(
            provider="scripted",
            model=self.model,
            calls=1,
            input_tokens=1200,
            cached_input_tokens=1000,
            output_tokens=80,
            reasoning_tokens=40,
        )
        d.first_token_s = 0.25
        d.retries = 1
        return d


def test_acts_record_timing_and_tokens(client, server, tmp_path):
    summary = run_session(
        client,
        _TimedAdapter(),
        HarnessConfig(label="x", runs_root=tmp_path, style="json"),
    )
    store = RunStore(summary.session_id, tmp_path)
    anchor = json.loads((tmp_path / summary.session_id / "timing.json").read_text())
    assert anchor["version"] == "aubg-act-timing/1" and anchor["clock"] == "monotonic"
    assert anchor["anchor_wall_unix"] > 0
    acts = store.read_jsonl("acts.jsonl")
    assert len(acts) == summary.acts == 3
    for rec in acts:
        t = rec["timing"]
        stamps = [t[k] for k in _STAMPS]
        assert stamps == sorted(stamps) and stamps[0] >= 0
        assert t["model_s"] == pytest.approx(
            t["model_end_s"] - t["model_request_s"], abs=1e-3
        )
        assert t["first_token_s"] == 0.25 and t["retries"] == 1
        assert "model_failed" not in t
        assert rec["tokens"] == {
            "input_tokens": 1200,
            "cached_input_tokens": 1000,
            "output_tokens": 80,
            "reasoning_tokens": 40,
        }
    # The next frame arrives with the act reply, so it is stamped then.
    assert acts[1]["timing"]["obs_received_s"] == acts[0]["timing"]["reply_s"]


def test_timing_marks_a_failed_model_call(client, server, tmp_path):
    def broken(inp, i):
        if i == 0:
            raise AdapterError("timeout")
        return {"reasoning": "ok", "chunk": [{"keys": ["w"], "repeat": 5}]}

    summary = run_session(
        client,
        ScriptedAdapter(broken),
        HarnessConfig(label="x", runs_root=tmp_path, style="json"),
    )
    acts = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    assert acts[0]["timing"]["model_failed"] is True
    assert "tokens" not in acts[0]  # the scripted adapter reports no tokens
    assert all("model_failed" not in a["timing"] for a in acts[1:])
    # Adapters that cannot see them leave the adapter-only fields out.
    assert all("first_token_s" not in a["timing"] for a in acts)


def test_an_act_reply_that_ends_without_a_reason_still_ends_cleanly(
    client, server, tmp_path
):
    # The server answered the act the game ended in before the outcome
    # was in (reason null); the result carries the decided end.
    server.act_end_reason = None
    script = [{"reasoning": "walk", "chunk": [{"keys": ["w"], "repeat": 5}]}] * 3
    summary = run_session(
        client,
        ScriptedAdapter(script),
        HarnessConfig(label="s + h", runs_root=tmp_path, style="json"),
    )
    assert summary.acts == 3
    assert summary.result is not None and summary.result.reason == "died"
    acts = RunStore(summary.session_id, tmp_path).read_jsonl("acts.jsonl")
    assert (acts[-1]["done"], acts[-1]["reason"]) == (True, None)


class _ZeroShotOnly:
    """An adapter like the agent-CLI ones: ``decide`` is not implemented."""

    name = "codex"
    provider = "openai"
    model = "m"
    plays_decide = False

    def decide(self, inp):  # pragma: no cover - must never be called
        raise AssertionError("decide was called")


@pytest.mark.parametrize(
    ("setting", "style", "where"),
    [
        ("realtime", "zero-shot", "the realtime setting"),
        ("standard", "json", "the json harness style"),
    ],
)
def test_an_adapter_without_decide_is_refused_before_a_game(
    client, server, tmp_path, setting, style, where
):
    cfg = HarnessConfig(label="m + h", runs_root=tmp_path, setting=setting, style=style)
    with pytest.raises(AdapterError, match=f"cannot play {where}"):
        run_session(client, _ZeroShotOnly(), cfg)
    assert server.sessions == {}


def test_the_agent_cli_adapters_say_they_cannot_decide():
    from aubg.adapters.antigravity import AntigravityAdapter
    from aubg.adapters.claude_code import ClaudeCodeAdapter
    from aubg.adapters.codex import CodexAdapter, CodexLeanAdapter
    from aubg.harness.loop import plays_decide

    for cls in (CodexAdapter, CodexLeanAdapter, ClaudeCodeAdapter, AntigravityAdapter):
        assert cls.plays_decide is False, cls
    assert plays_decide(ScriptedAdapter()) is True


def test_adapter_error_texts_are_reported_once_capped_and_cut(
    client, server, tmp_path, monkeypatch
):
    from aubg.harness import loop

    seen: list[str] = []
    monkeypatch.setattr(loop, "report", lambda msg, *a, **k: seen.append(msg % a))
    texts = iter(["", "x" * 2000] + [f"e{i}" for i in range(30)] + ["e0"])

    def script(inp, i):
        raise AdapterError(next(texts))

    h = loop.SampleHarness(
        client,
        ScriptedAdapter(script),
        HarnessConfig(label="m + h", runs_root=tmp_path),
    )
    for _ in range(33):
        assert h._decide(None) is None  # type: ignore[arg-type]
    assert seen[0] == "Model call failed: AdapterError"  # an empty text: the class
    assert (
        len(seen[1].encode()) <= len("Model call failed: ") + loop.MAX_ERROR_TEXT_BYTES
    )
    distinct = [line for line in seen if line.startswith("Model call failed: ")]
    assert len(distinct) == loop.MAX_DISTINCT_ERRORS
    # Past the cap, and for repeats, only the count at a power of two.
    assert [line for line in seen if line not in distinct] == [
        "Model calls failed so far: 32. Last: e29"
    ]
    assert seen.count("Model call failed: e0") == 1
