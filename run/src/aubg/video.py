"""Decode the real-time stream's complete H.264 access units in order."""

from __future__ import annotations

import io
from importlib import import_module
from typing import Any

from aubg.extra import install_hint
from aubg.media import MODEL_JPEG_QUALITY


class VideoUnavailable(ImportError):
    """Optional video packages are missing or cannot initialise a decoder."""


class VideoDecodeError(ValueError):
    """A stream access unit could not be decoded safely."""


class VideoDecoder:
    """One H.264 decoder per connection, never one per model decision.

    Complete Annex-B access units must be fed even when a model is busy. The
    packet's tick stays attached to its decoded picture, including when the
    codec delays a picture. JPEG streams pass through unchanged.
    """

    def __init__(self) -> None:
        try:
            self._av: Any = import_module("av")
            import_module("PIL.Image")
            self.reset()
        except (ImportError, OSError, ValueError) as exc:
            raise VideoUnavailable(
                "real-time video needs PyAV and Pillow, before a game starts: "
                + install_hint("realtime")
            ) from exc

    def reset(self) -> None:
        self._codec = self._av.CodecContext.create("h264", "r")
        self._codec.thread_count = 1

    def decode(self, data: bytes, codec: str, tick: int) -> tuple[int, bytes] | None:
        if codec == "jpeg":
            return tick, data
        if codec != "h264":
            raise VideoDecodeError(f"unsupported video codec: {codec}")
        try:
            packet = self._av.Packet(data)
            packet.pts = tick
            frames = self._codec.decode(packet)
            if not frames:
                return None  # headers may precede the first picture
            if len(frames) != 1:
                raise VideoDecodeError("expected one picture per video access unit")
            out = io.BytesIO()
            frames[0].to_image().save(out, format="JPEG", quality=MODEL_JPEG_QUALITY)
            if frames[0].pts is None:
                raise VideoDecodeError("decoded video picture has no tick")
            return frames[0].pts, out.getvalue()
        except (self._av.FFmpegError, OSError, ValueError) as exc:
            raise VideoDecodeError("could not decode the real-time video") from exc
