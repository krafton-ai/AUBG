from __future__ import annotations

import json

import pytest

from aubg.media import (
    MediaError,
    is_jpeg,
    make_wav,
    model_image,
    png_size,
    read_wav,
    slice_wav,
    step_wav,
    to_jpeg,
)
from aubg.store import RunStore, current_session, local_name
from aubg.usage import PriceTable, UsageLedger, merge_usage
from aubg.wire.models import ActReply, AudioLayout, Usage

# ------------------------------------------------------------------------ media


def test_png_size(png):
    assert png_size(png) == (8, 4)
    with pytest.raises(MediaError):
        png_size(b"nope")


def test_jpeg_conversion(png):
    pytest.importorskip("PIL")
    jpg = to_jpeg(png, quality=80)
    assert is_jpeg(jpg)
    data, mime = model_image(png)
    assert mime == "image/jpeg" and is_jpeg(data)
    assert model_image(jpg) == (jpg, "image/jpeg")


def test_wav_slicing_per_layout():
    # 4 sample frames of stereo s16le: frame i = (i, -i)
    frames = b"".join(
        i.to_bytes(2, "little", signed=True) + (-i).to_bytes(2, "little", signed=True)
        for i in range(4)
    )
    wav = make_wav(frames, sample_rate=32000, channels=2)
    info = read_wav(wav)
    assert (info.sample_rate, info.channels, info.frames) == (32000, 2, 4)
    layout = AudioLayout(
        sample_rate=32000,
        channels=2,
        steps=[
            {"step": 7, "first_sample": 0, "samples": 1},
            {"step": 8, "first_sample": 1, "samples": 3, "invalid": True},
            {"step": 9, "first_sample": 4, "samples": 2},
        ],
    )
    pieces = slice_wav(wav, layout)
    assert [p.step for p in pieces] == [7, 8, 9]
    assert pieces[0].pcm == frames[:4]
    assert pieces[1].pcm == frames[4:16] and pieces[1].invalid
    assert pieces[2].pcm == b""  # past the end: cut short
    assert read_wav(step_wav(pieces[1], layout)).frames == 3


def test_wav_layout_mismatch():
    wav = make_wav(b"\x00\x00" * 4, sample_rate=16000, channels=1)
    with pytest.raises(MediaError):
        slice_wav(wav, AudioLayout(sample_rate=32000, channels=2))
    with pytest.raises(MediaError):
        read_wav(b"not a wav")


# ------------------------------------------------------------------------ store


def test_local_name():
    assert local_name("/v0/sessions/a/files/obs-000001.png") == "obs-000001.png"
    assert local_name("https://h/x/y%20z?q=1") == "y_20z"
    assert local_name("/../") == "file"


def test_run_store(tmp_path):
    st = RunStore("sess-1", tmp_path)
    p = st.save_bytes("obs", "/v0/sessions/sess-1/files/f.png", b"x")
    assert p == tmp_path / "sess-1" / "obs" / "f.png" and p.read_bytes() == b"x"
    st.log_act({"obs_id": "000001"})
    st.log_act({"obs_id": "000002"})
    assert [r["obs_id"] for r in st.read_jsonl("acts.jsonl")] == ["000001", "000002"]
    reply = ActReply(ok=True, nominal_time_s=1.0, done=True, reason="won")
    st.save_last_reply(reply)
    assert st.load_last_reply() == reply
    assert current_session(tmp_path) is None
    st.mark_current()
    assert current_session(tmp_path) == "sess-1"
    with pytest.raises(ValueError):
        RunStore("../x", tmp_path)


def test_runs_dir_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AUBG_RUNS_DIR", str(tmp_path / "r"))
    assert RunStore("sess-2").dir == tmp_path / "r" / "sess-2"


# ------------------------------------------------------------------------ usage


def test_merge_and_ledger():
    a = Usage(provider="p", model="m", calls=1, input_tokens=100, output_tokens=10)
    b = Usage(provider="p", model="m", calls=1, input_tokens=50, cached_input_tokens=40)
    t = merge_usage(a, b)
    # b reported no output count, so the sum's is unknown, never b's as 0.
    assert t.calls == 2 and t.input_tokens == 150 and t.output_tokens is None
    assert t.cached_input_tokens == 40 and t.reasoning_tokens is None
    assert t.provider == "p"
    ledger = UsageLedger()
    ledger.add("000001", a)
    ledger.add("000002", None)
    ledger.add("000003", b)
    assert ledger.total() == t
    assert merge_usage(None, a) is a


def test_price_table(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps(
            {
                "source": "my-table",
                "models": {"m": {"input": 2.0, "cached_input": 0.5, "output": 10.0}},
            }
        )
    )
    table = PriceTable.load(path)
    u = Usage(
        model="m",
        input_tokens=1_000_000,
        cached_input_tokens=500_000,
        output_tokens=100_000,
    )
    assert table.estimate(u) == pytest.approx(0.5 * 2.0 + 0.5 * 0.5 + 0.1 * 10.0)
    priced = table.price(u)
    assert priced.price_source == "my-table" and priced.usd_estimate == pytest.approx(
        2.25
    )
    assert table.price(Usage(model="other", input_tokens=1)).usd_estimate is None
    assert table.price(u.model_copy(update={"usd_estimate": 9.0})).usd_estimate == 9.0
