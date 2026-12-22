"""Bounded chronological PCM; envelope ticks do not prove acoustic alignment."""

from __future__ import annotations

import io
import wave
from collections import deque
from dataclasses import dataclass

PCM_DELIVERY = {
    "format": "negotiated s16le PCM",
    "source": "new samples, not repeated one-second windows",
    "selection": "after prior observation through current envelope tick",
    "buffer_seconds": 10,
    "discontinuity": "explicit partial flag after overflow or reconnect",
    "alignment": "envelope ticks do not prove acoustic alignment",
}


@dataclass(frozen=True)
class AudioWindow:
    first_tick: int | None
    last_tick: int | None
    frames: int
    wav: bytes | None
    truncated: bool


class PcmBuffer:
    """Keep at most ten seconds (a client memory limit, not a model window).

    Chunks contain NEW samples. Tick gaps never insert silence or duplicate a
    sliding window. A discarded chunk is explicit in the next relevant read.
    """

    def __init__(self, sample_rate: int, channels: int, *, max_seconds: int = 10):
        if sample_rate <= 0 or channels not in (1, 2) or max_seconds <= 0:
            raise ValueError("invalid PCM buffer format or capacity")
        self.sample_rate, self.channels = sample_rate, channels
        self.limit = sample_rate * channels * 2 * max_seconds
        self.chunks: deque[tuple[int, bytes]] = deque()
        self.size = 0
        self.last_tick = -1
        self.dropped_until = -1
        self.dropped_first = -1
        self.discontinuities: deque[int] = deque()

    def append(self, tick: int, pcm: bytes) -> None:
        if tick <= self.last_tick:
            raise ValueError("audio chunk ticks must increase")
        if not pcm or len(pcm) % (2 * self.channels):
            raise ValueError("audio chunk is not complete interleaved s16le PCM")
        self.last_tick = tick
        self.chunks.append((tick, pcm))
        self.size += len(pcm)
        while self.size > self.limit:
            lost, data = self.chunks.popleft()
            self.size -= len(data)
            if self.dropped_first < 0:
                self.dropped_first = lost
            self.dropped_until = lost
            # This discarded-history envelope already makes intersecting old
            # reads partial; keep only gaps not represented by that envelope.
            self.discontinuities = deque(
                boundary
                for boundary in self.discontinuities
                if not self.dropped_first <= boundary < self.dropped_until
            )

    def mark_discontinuity(self) -> None:
        """A reconnect loses an unknown interval AFTER the last received chunk."""
        if not self.discontinuities or self.discontinuities[-1] != self.last_tick:
            self.discontinuities.append(self.last_tick)

    def window(self, *, after_tick: int = -1, through_tick: int) -> AudioWindow:
        chosen = [
            (tick, data)
            for tick, data in self.chunks
            if after_tick < tick <= through_tick
        ]
        discarded = (
            self.dropped_first >= 0
            and after_tick < through_tick
            and after_tick < self.dropped_until
            and through_tick >= self.dropped_first
        )
        crosses_gap = any(
            after_tick <= boundary < through_tick for boundary in self.discontinuities
        )
        truncated = discarded or crosses_gap
        if not chosen:
            return AudioWindow(None, None, 0, None, truncated)
        pcm = b"".join(data for _, data in chosen)
        out = io.BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(self.channels)
            wav.setsampwidth(2)
            wav.setframerate(self.sample_rate)
            wav.writeframes(pcm)
        return AudioWindow(
            chosen[0][0],
            chosen[-1][0],
            len(pcm) // (2 * self.channels),
            out.getvalue(),
            truncated,
        )
