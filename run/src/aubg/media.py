"""Frames and sound: PNG -> JPEG for model input, WAV slicing per step.

JPEG conversion needs the optional ``pillow`` package (the client's ``media``
extra); everything else uses the standard library.
"""

from __future__ import annotations

import io
import struct
import wave
from collections.abc import Callable
from dataclasses import dataclass

from aubg.extra import install_hint
from aubg.wire.models import AudioLayout

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class MediaError(ValueError):
    pass


def is_png(data: bytes) -> bool:
    return data.startswith(PNG_SIGNATURE)


def is_jpeg(data: bytes) -> bool:
    return data[:3] == b"\xff\xd8\xff"


def whole_picture(data: bytes) -> bool:
    """Whether ``data`` is a PNG or JPEG file with its end. Not a full decode: it
    finds a file that is empty, cut or something else."""
    if is_png(data):
        return data[-8:-4] == b"IEND"
    return is_jpeg(data) and data.rstrip(b"\0").endswith(b"\xff\xd9")


def read_picture(read: Callable[[str], bytes], ref: str) -> bytes:
    """The picture file ``ref``, read once more when it came broken: a broken
    file cannot be shown to a model, and would end the game."""
    data = read(ref)
    return data if whole_picture(data) else read(ref)


def png_size(data: bytes) -> tuple[int, int]:
    """(width, height) from a PNG header."""
    if not is_png(data) or len(data) < 24 or data[12:16] != b"IHDR":
        raise MediaError("not a PNG file")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def have_pillow() -> bool:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


#: The JPEG quality of every picture the model gets, on both tracks: a paused
#: frame converted here and a real-time frame decoded from the video stream
#: (``aubg.video``). One value, so this last step cannot drift apart. The two
#: pictures are not the same quality: a real-time frame was already compressed
#: once by the video stream before this JPEG step, a paused frame was not.
MODEL_JPEG_QUALITY = 85


def to_jpeg(
    png: bytes, *, quality: int = MODEL_JPEG_QUALITY, max_width: int | None = None
) -> bytes:
    """Convert an image to JPEG. Requires pillow."""
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise MediaError(
            f"JPEG conversion needs pillow: {install_hint('media')}"
        ) from exc
    with Image.open(io.BytesIO(png)) as im:
        im = im.convert("RGB")
        if max_width and im.width > max_width:
            h = round(im.height * max_width / im.width)
            im = im.resize((max_width, h))
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=quality)
        return out.getvalue()


def model_image(data: bytes, *, quality: int = MODEL_JPEG_QUALITY) -> tuple[bytes, str]:
    """Bytes and MIME type to hand to a model: JPEG when pillow is present."""
    if is_jpeg(data):
        return data, "image/jpeg"
    if have_pillow():
        return to_jpeg(data, quality=quality), "image/jpeg"
    return data, "image/png"


# ------------------------------------------------------------------------ audio


@dataclass(frozen=True)
class WavAudio:
    sample_rate: int
    channels: int
    sample_width: int
    pcm: bytes

    @property
    def frames(self) -> int:
        return len(self.pcm) // (self.channels * self.sample_width)

    @property
    def duration_s(self) -> float:
        return self.frames / self.sample_rate if self.sample_rate else 0.0


@dataclass(frozen=True)
class StepAudio:
    step: int
    pcm: bytes
    invalid: bool


def read_wav(data: bytes) -> WavAudio:
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            return WavAudio(
                sample_rate=w.getframerate(),
                channels=w.getnchannels(),
                sample_width=w.getsampwidth(),
                pcm=w.readframes(w.getnframes()),
            )
    except (wave.Error, EOFError) as exc:
        raise MediaError(f"not a WAV file: {exc}") from exc


def make_wav(pcm: bytes, *, sample_rate: int = 32000, channels: int = 2) -> bytes:
    """Wrap interleaved 16-bit PCM as a WAV file."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return out.getvalue()


def slice_wav(data: bytes, layout: AudioLayout) -> list[StepAudio]:
    """Cut a WAV into the per-step pieces its ``AudioLayout`` describes.

    ``first_sample`` and ``samples`` count sample frames (one value per
    channel). Pieces past the end of the file are cut short.
    """
    wav = read_wav(data)
    if wav.sample_rate != layout.sample_rate or wav.channels != layout.channels:
        raise MediaError(
            f"layout says {layout.sample_rate} Hz x{layout.channels}, file is "
            f"{wav.sample_rate} Hz x{wav.channels}"
        )
    frame_bytes = wav.channels * wav.sample_width
    out = []
    for s in layout.steps:
        a = max(0, s.first_sample) * frame_bytes
        b = a + max(0, s.samples) * frame_bytes
        out.append(StepAudio(step=s.step, pcm=wav.pcm[a:b], invalid=s.invalid))
    return out


def step_wav(piece: StepAudio, layout: AudioLayout) -> bytes:
    """One step's sound as its own WAV file."""
    return make_wav(piece.pcm, sample_rate=layout.sample_rate, channels=layout.channels)
