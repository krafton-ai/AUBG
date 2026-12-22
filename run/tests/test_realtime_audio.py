"""PCM chronology is independent of picture loss and integer tick rounding."""

import io
import struct
import wave

import pytest

from aubg.realtime_audio import PcmBuffer


def frames(values):
    return b"".join(struct.pack("<hh", value, -value) for value in values)


def read(window):
    with wave.open(io.BytesIO(window.wav), "rb") as wav:
        return wav.getnframes(), wav.readframes(wav.getnframes())


def test_new_chunks_preserve_samples_across_lost_pictures_and_ignore_future():
    buf = PcmBuffer(32000, 2)
    buf.append(10, frames([1, 2]))
    buf.append(13, frames([3, 4, 5]))
    buf.append(15, frames([6]))
    window = buf.window(through_tick=13)
    assert (window.first_tick, window.last_tick, window.frames) == (10, 13, 5)
    assert read(window) == (5, frames([1, 2, 3, 4, 5]))
    assert not window.truncated
    assert read(buf.window(after_tick=13, through_tick=15)) == (1, frames([6]))


@pytest.mark.parametrize("hz", [20, 30])
def test_one_second_uses_sample_count_not_rounded_tick_lengths(hz):
    buf = PcmBuffer(32000, 2)
    for tick in range(hz):
        n = round((tick + 1) * 32000 / hz) - round(tick * 32000 / hz)
        buf.append(tick, b"\0" * n * 4)
    assert buf.window(through_tick=hz).frames == 32000


def test_bounded_buffer_discloses_truncation_and_reconnect_discontinuity():
    buf = PcmBuffer(4, 2, max_seconds=1)
    buf.append(0, frames([1, 2, 3]))
    buf.append(1, frames([4, 5]))
    assert buf.window(through_tick=1).truncated
    assert read(buf.window(through_tick=1)) == (2, frames([4, 5]))
    assert not buf.window(after_tick=0, through_tick=1).truncated
    buf.mark_discontinuity()
    buf.append(2, frames([6]))
    assert buf.window(after_tick=1, through_tick=2).truncated
    buf.append(3, frames([7]))
    assert not buf.window(after_tick=2, through_tick=3).truncated


def test_repeated_or_malformed_chunks_are_not_silently_resampled():
    buf = PcmBuffer(32000, 2)
    with pytest.raises(ValueError, match="complete"):
        buf.append(0, b"bad")
    buf.append(1, frames([1]))
    with pytest.raises(ValueError, match="increase"):
        buf.append(1, frames([2]))


def test_native_and_file_sound_conditions_are_separate_from_availability(tmp_path):
    from types import SimpleNamespace as NS

    from aubg.harness.loop import HarnessConfig
    from aubg.harness.realtime import RealtimeHarness
    from aubg.harness.realtime_tools import RealtimeToolHarness
    from aubg.realtime import Frame

    buf = PcmBuffer(32000, 2)
    buf.append(0, frames([1, 2]))
    rtc = NS(audio_window=buf.window)
    rules = NS(realtime=NS(audio_codec="pcm_s16le"), media=NS(audio_sample_rate=32000))
    frame = Frame(0, b"jpeg", "jpeg", 0)
    cfg = HarnessConfig(label="offline", send_audio=True)
    native = RealtimeHarness(NS(), NS(accepts_audio=True), cfg)
    wav, text = native._realtime_sound(rtc, rules, frame)
    assert wav.startswith(b"RIFF") and "2 sample frames" in text
    agent = NS(accepts_audio=False, workdir=tmp_path)
    tool = RealtimeToolHarness(NS(), agent, cfg)
    wav, text = tool._realtime_sound(rtc, rules, frame)
    assert wav is None and "sound/realtime-0-0.wav" in text
    assert (tmp_path / "sound/realtime-0-0.wav").read_bytes().startswith(b"RIFF")
    assert tool.settings().sound_files and not tool.settings().send_audio
    assert "soundfile-pcmchunks" in tool.harness_version()
    assert "sound-pcmchunks" in native.harness_version()
    off = RealtimeToolHarness(NS(), agent, HarnessConfig(label="offline"))
    assert off._realtime_sound(rtc, rules, frame) == (None, "")
    assert not off.settings().sound_files and not off.settings().send_audio


def test_sound_variant_refuses_an_adapter_with_neither_audio_nor_files():
    from types import SimpleNamespace as NS

    from aubg.harness.loop import HarnessConfig
    from aubg.harness.realtime import RealtimeHarness

    with pytest.raises(ValueError, match="sound variant needs"):
        RealtimeHarness(
            NS(),
            NS(accepts_audio=False),
            HarnessConfig(label="offline", send_audio=True),
        )


def test_client_decodes_wire_pcm_and_exposes_logged_public_window(tmp_path):
    import json

    from aubg.realtime import RealtimeClient
    from aubg.store import RunStore
    from aubg.wire.models import MediaRules, RealtimeRules
    from aubg.wire.stream import MEDIA_AUDIO, pack_media

    rtc = RealtimeClient(
        "http://example/v0",
        "test-only",
        "offline",
        rules=RealtimeRules(audio_codec="pcm_s16le"),
        media=MediaRules(),
        store=RunStore("offline", tmp_path),
    )
    rtc._on_media(pack_media(MEDIA_AUDIO, 10, frames([1, 2])))
    rtc._on_media(pack_media(MEDIA_AUDIO, 13, frames([3, 4, 5])))
    assert read(rtc.audio_window(through_tick=13)) == (5, frames([1, 2, 3, 4, 5]))
    record = json.loads(
        (tmp_path / "offline" / "acts.jsonl").read_text().splitlines()[-1]
    )
    assert record["type"] == "audio_window" and record["sample_frames"] == 5
    assert record["truncated"] is False
    assert (tmp_path / "offline/audio/stream.s16le").read_bytes() == frames(
        [1, 2, 3, 4, 5]
    )
    chunks = [
        json.loads(row)
        for row in (tmp_path / "offline/audio/chunks.jsonl").read_text().splitlines()
    ]
    assert [row["offset_bytes"] for row in chunks] == [0, 8]
    assert [row["bytes"] for row in chunks] == [8, 12]


def test_old_window_before_latest_eviction_is_still_partial():
    buf = PcmBuffer(2, 2, max_seconds=1)
    buf.append(0, frames([1, 2]))
    buf.append(1, frames([3, 4]))
    buf.append(2, frames([5, 6]))
    old = buf.window(after_tick=-1, through_tick=0)
    assert old.wav is None and old.truncated
    assert buf.window(after_tick=0, through_tick=1).truncated
    assert not buf.window(after_tick=1, through_tick=2).truncated


def test_reconnect_gap_only_marks_windows_crossing_its_boundary():
    buf = PcmBuffer(32000, 2)
    buf.append(0, frames([1]))
    buf.mark_discontinuity()
    assert not buf.window(through_tick=0).truncated
    buf.append(3, frames([2]))
    first = buf.window(after_tick=0, through_tick=3)
    assert first.truncated and read(first) == (1, frames([2]))
    buf.append(4, frames([3]))
    second = buf.window(after_tick=3, through_tick=4)
    assert not second.truncated and read(second) == (1, frames([3]))
