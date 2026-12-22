from __future__ import annotations

import pytest
from pydantic import ValidationError

from aubg.wire import models as m
from aubg.wire.keys import BUTTONS, KEY_HINTS, KEYS, REFUSED_KEYS
from aubg.wire.version import ACTION_SPACE, WIRE_VERSION, at_least, parse_wire_version


def test_versions():
    assert WIRE_VERSION == "aubg-wire/0.1"
    assert ACTION_SPACE == "per-step-v1"
    assert parse_wire_version("aubg-wire/0.1") == (0, 1)
    assert parse_wire_version("something") is None
    assert at_least("aubg-wire/0.2")
    assert not at_least(None)
    assert not at_least("aubg-wire/0.0")


def test_keys_contract_order():
    assert len(KEYS) == 45
    assert len(set(KEYS)) == 45
    assert KEYS[:5] == ("Space", "1", "2", "3", "4")
    assert KEYS[-3:] == ("CapsLock", "i", "h")
    assert KEYS.index("GraveAccent") == 36
    assert BUTTONS == ("0", "1", "2")
    assert set(KEY_HINTS) <= set(KEYS)


def test_enum_values():
    assert [s.value for s in m.SessionState] == [
        "queued",
        "starting",
        "playing",
        "done",
        "failed",
    ]
    assert {r.value for r in m.EndReason} == {
        "won",
        "died",
        "game_time_cap",
        "agent_timeout",
        "wall_cap",
        "participant_end",
        "operator_stop",
        "infra_failure",
        "security_violation",
    }
    assert len(m.ErrorCode) == 41
    assert m.ErrorCode("region_not_allowed") is m.ErrorCode.region_not_allowed
    assert m.ErrorCode("maintenance") is m.ErrorCode.maintenance
    assert m.ErrorCode("not_queued") is m.ErrorCode.not_queued
    assert m.ErrorCode("entry_full") is m.ErrorCode.entry_full
    assert {
        "name_taken",
        "not_approved",
        "already_claimed",
        "application_expired",
        "too_large",
    } <= {c.value for c in m.ErrorCode}
    assert [s.value for s in m.ApplicationState] == [
        "pending",
        "approved",
        "rejected",
        "claimed",
        "expired",
        "withdrawn",
    ]


def _sample(rules_payload):
    view = {
        "session_id": "sess-1",
        "label": "m + h",
        "map": "sanhok",
        "track": "t1",
        "state": "playing",
        "created": "2026-11-18T00:00:00Z",
        "wall_cap_s": 21600,
        "rules": rules_payload,
    }
    return [
        m.Quota(sessions_at_once=1, wall_cap_s=21600, games_left=2),
        m.Me.model_validate(
            {
                "name": "a",
                "quota": {"sessions_at_once": 1, "wall_cap_s": 21600},
                "session": view,
                "wire_version": WIRE_VERSION,
            }
        ),
        m.AgentInfo(model="m", harness="h", self_hosted=False),
        m.ClientInfo(name="aubg", version="0"),
        m.SessionCreate(label="m + h", client_token="tok-12345678", track="t2"),
        m.SessionCreated(session_id="sess-1", state="queued"),
        m.Rules.model_validate(rules_payload),
        m.SessionView.model_validate(view),
        m.Observation(obs_id="000001", step=0, image="x.png", decision_seconds_left=1),
        m.ObservationNone(state="queued"),
        m.ObservationEnded(state="done", reason="won"),
        m.AudioLayout(
            sample_rate=32000,
            channels=2,
            steps=[m.AudioStep(step=1, first_sample=0, samples=1600, invalid=True)],
        ),
        m.ActRequest(
            obs_id="000418",
            reasoning="go",
            chunk=[
                {"keys": ["w", "LeftShift"], "repeat": 45},
                {"dx": 512, "repeat": 4},
            ],
            reasoning_kind="summary",
            usage={"provider": "p", "input_tokens": 3, "billing": "api"},
        ),
        m.ActReply(
            ok=True,
            nominal_time_s=1.0,
            done=False,
            act_frames={
                "count": 3,
                "steps": [1, 4],
                "frames": [{"step": 2, "url": "u"}],
            },
            obs_id="000002",
            step=4,
            image="i.png",
            decision_seconds_left=100,
        ),
        m.ActPending(obs_id="000002", detail="wait"),
        m.EndReply(state="playing", ending=True),
        m.Result(
            session_id="sess-1",
            state="done",
            reason="died",
            rerun_eligible=False,
            outcome={"available": True, "placement_range": [40, 42]},
            metric_set="aubg-metrics/0.1",
        ),
        m.ErrorBody(detail="no", code="obs_stale", obs_id="000001"),
        m.ApplicationCreate(
            applicant_name="Sample Applicant",
            affiliation="Independent",
            name="team.a_1-b",
            email="a@example.org",
            purpose="p",
        ),
        m.ApplicationTicket(
            application_id="ap-1", claim_token="t", state="pending", detail="keep it"
        ),
        m.ApplicationView(
            application_id="ap-1",
            name="team",
            state="approved",
            submitted="2026-11-19T00:00:00Z",
            quota={"sessions_at_once": 4, "wall_cap_s": 21600, "games_left": 200},
        ),
        m.KeyClaim(
            key_id="k-1",
            key="k",
            participant="team",
            quota={"sessions_at_once": 1, "wall_cap_s": 21600},
            detail="shown once",
            region="oregon",
        ),
    ]


def test_round_trip(rules):
    for obj in _sample(rules.model_dump(mode="json")):
        text = obj.model_dump_json()
        again = type(obj).model_validate_json(text)
        assert again == obj, type(obj).__name__


def test_response_models_ignore_unknown_fields():
    q = m.Quota.model_validate(
        {"sessions_at_once": 1, "wall_cap_s": 1, "future_field": True}
    )
    assert not hasattr(q, "future_field")


def test_request_models_forbid_unknown_fields():
    with pytest.raises(ValidationError):
        m.ActRequest.model_validate(
            {"obs_id": "1", "reasoning": "r", "chunk": [{"repeat": 5}], "steps": 5}
        )
    with pytest.raises(ValidationError):
        m.StepInput.model_validate({"keys": ["w"], "hold": 3})
    with pytest.raises(ValidationError):
        m.Usage.model_validate({"tokens": 3})


def test_step_input_types():
    assert m.StepInput().model_dump() == {
        "keys": [],
        "buttons": [],
        "dx": 0,
        "dy": 0,
        "scroll": 0,
        "repeat": 1,
    }
    for bad in (
        {"repeat": 0},
        {"dx": 1.5},
        {"dx": "3"},
        {"scroll": 2},
        {"buttons": ["3"]},
    ):
        with pytest.raises(ValidationError):
            m.StepInput.model_validate(bad)


def test_act_request_shape_checks():
    with pytest.raises(ValidationError):
        m.ActRequest(obs_id="abc", reasoning="r", chunk=[{}])
    with pytest.raises(ValidationError):
        m.ActRequest(obs_id="1", reasoning="r", chunk=[])
    with pytest.raises(ValidationError):
        m.ActRequest(obs_id="1", reasoning="r", chunk=[{}] * 201)


def test_session_create_validation():
    with pytest.raises(ValidationError):
        m.SessionCreate(label="x", client_token="short")
    with pytest.raises(ValidationError):
        m.SessionCreate(label="", client_token="tok-12345678")
    assert m.SessionCreate(label="x", client_token="tok-12345678").map == "sanhok"


def test_parse_observation_variants():
    o = m.parse_observation(
        {
            "obs_id": "000418",
            "step": 2090,
            "image": "a.png",
            "audio": None,
            "audio_layout": None,
            "decision_seconds_left": 98.5,
            "done": False,
            "reason": None,
        }
    )
    assert isinstance(o, m.Observation) and o.obs_id == "000418"
    n = m.parse_observation({"waiting": False, "state": "queued"})
    assert isinstance(n, m.ObservationNone) and n.state is m.SessionState.queued
    e = m.parse_observation({"done": True, "state": "done", "reason": "died"})
    assert isinstance(e, m.ObservationEnded) and e.reason is m.EndReason.died
    with pytest.raises(ValueError):
        m.parse_observation({"hello": 1})


def test_reply_next_observation():
    r = m.ActReply(
        ok=True,
        nominal_time_s=1.0,
        done=False,
        obs_id="000002",
        step=40,
        image="i.png",
        decision_seconds_left=50,
    )
    nxt = r.next_observation()
    assert nxt is not None and nxt.obs_id == "000002" and nxt.step == 40
    done = r.model_copy(update={"done": True})
    assert done.next_observation() is None


def test_rules_defaults(rules):
    assert rules.media.sheet_tile == (256, 144)
    assert rules.media.audio_sample_rate == 32000
    assert rules.steps_per_act == (5, 200)
    assert rules.opponents.tag == "aubg-bots-1"


def test_rules_from_a_pre_01_server_parse_with_defaults():
    # An older server omits the 0.1 fields and sends opponents as free text.
    v0 = {
        "map": "sanhok",
        "opponents": "99 legacy-opponent sample-policy",
        "client_language": "en",
        "steps_per_act": [5, 200],
        "step_nominal_s": 0.05,
        "action_space": "per-step-v1",
        "max_dx_per_step": 512,
        "max_dy_per_step": 128,
        "keys": ["w", "a"],
        "buttons": ["0"],
        "decision_budget_s": 110.0,
        "max_misses_in_row": 15,
        "wall_cap_s": 21600,
        "reasoning_max_bytes": 16384,
        "sees": "frames and sound only",
    }
    rules = m.Rules.model_validate(v0)
    assert rules.wire_version is None and rules.release is None
    assert rules.track is m.Track.t1 and rules.setting is m.Setting.standard
    assert rules.opponents is not None and rules.opponents.count == 99
    assert rules.opponents.tag == "bot"
    assert rules.game_time_cap_s is None
    assert rules.observation_max_wait_s == 60.0 and rules.act_wait_s == 50.0
    assert m.Rules.model_validate({**v0, "opponents": "bots"}).opponents is None


def test_result_from_a_pre_01_server_reads_as_not_available():
    v0 = {
        "session_id": "sess-1",
        "state": "done",
        "reason": None,
        "outcome": {"error": "no reply", "ok": False},
    }
    res = m.Result.model_validate(v0)
    assert res.rerun_eligible is False and res.metric_set is None
    assert res.outcome is not None and res.outcome.available is False
    assert res.outcome.placement is None


def test_agent_info_declares_a_reasoning_budget():
    a = m.AgentInfo(model="m", harness="h", reasoning_budget="xhigh")
    assert a.reasoning_budget is m.ReasoningBudget.xhigh
    b = m.AgentInfo(
        model="m", harness="h", reasoning_budget="custom", reasoning_budget_tokens=8000
    )
    assert b.reasoning_budget_tokens == 8000
    with pytest.raises(ValidationError):
        m.AgentInfo(model="m", harness="h", reasoning_budget="huge")
    with pytest.raises(ValidationError):
        m.AgentInfo(model="m", harness="h", reasoning_budget_tokens=-1)


def _view(rules) -> dict:
    view = _sample(rules.model_dump(mode="json"))[7]
    assert isinstance(view, m.SessionView)
    return view.model_dump(mode="json")


def test_me_lists_every_open_session_and_the_keys_region(rules):
    view = _view(rules)
    me = m.Me.model_validate(
        {
            "name": "a",
            "quota": {"sessions_at_once": 2, "wall_cap_s": 1, "settings": ["standard"]},
            "session": view,
            "sessions": [view, {**view, "session_id": "sess-2", "state": "queued"}],
            "region": "oregon",
        }
    )
    assert me.sessions is not None
    assert [s.session_id for s in me.sessions] == ["sess-1", "sess-2"]
    assert me.region is m.Region.oregon
    assert me.quota.settings == [m.Setting.standard]
    older = m.Me.model_validate(
        {"name": "a", "quota": {"sessions_at_once": 1, "wall_cap_s": 1}}
    )
    assert older.sessions is None and older.region is None  # not reported, not "none"


def test_a_session_and_its_result_carry_the_env_they_played(rules):
    assert m.SessionView.model_validate(_view(rules)).env_version is None
    res = m.Result(session_id="s-se-1", state="done", env_version=2, release="0.1.0")
    assert (res.env_version, res.release) == (2, "0.1.0")


def test_application_requests_are_strict():
    valid = dict(
        name="public",
        applicant_name="Private Name",
        email="a@example.org",
        affiliation="Independent",
        purpose="Model Alpha, harness Beta, 20 games",
    )
    for bad in (
        {**valid, "name": "has:colon"},
        {**valid, "name": "x" * 41},
        {**valid, "email": "not an address"},
        {**valid, "applicant_name": "  "},
        {**valid, "affiliation": "a" * 201},
        {**valid, "purpose": "p" * 1001},
        {**valid, "key": "x"},
        {**valid, "contact": "old free text"},
    ):
        with pytest.raises(ValidationError):
            m.ApplicationCreate.model_validate(bad)
    # Affiliation is optional: missing or blank reads as none, never a made-up value.
    for blank in (
        {k: v for k, v in valid.items() if k != "affiliation"},
        {**valid, "affiliation": "  "},
    ):
        assert m.ApplicationCreate.model_validate(blank).affiliation is None


def test_refused_keys_are_reference_keys():
    assert set(REFUSED_KEYS) <= set(KEYS)
    assert REFUSED_KEYS == ("Escape",)  # env 13: the other three are ordinary keys
