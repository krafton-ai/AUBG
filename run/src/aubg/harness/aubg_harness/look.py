"""What AUBG Harness reads from the pictures and the sound that the API gives it.

* :func:`health` reads how full the health bar on the screen is, and :class:`Health` tells
  a real fall from a flicker, so that an act can stop when the player is hit.
* :class:`Loud` finds a sudden loud sound, so that an act can stop when a shot comes.
* :func:`frames` and :func:`sound` make the pictures of the two look-back tools.

It reads the same pictures and sound that every participant gets, and nothing else. It
needs ``numpy`` and ``pillow`` (the client's ``aubg-harness`` extra).
"""

from __future__ import annotations

import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw

from aubg.api import AubgError
from aubg.harness.aubg_harness.prompt import MAX_FRAMES
from aubg.media import read_wav
from aubg.wire.models import AudioLayout

# -------------------------------------------------------------------- health

#: The least fall of the health bar, as a share of it, that stops an act.
HIT_DROP = 0.05
#: A larger rise than this is believed only when the next reading agrees with it: smoke or
#: a bright background behind the bar can light its empty part for one screen.
HEAL_JUMP = 0.10
#: Where the bar is, as shares of the screen's width and height.
BAR_X = (402 / 1024, 622 / 1024)
BAR_Y = (551 / 576, 559 / 576)
#: The bar's colour at about half health (cream) and when little is left (salmon).
FILL_COLOURS = ((248, 228, 168), (228, 88, 76))
#: How far, in any channel, the start of the bar may be from one of ``FILL_COLOURS`` to be
#: that colour, and a later column from the start to belong to it.
START_TOL, FILL_TOL = 16, 30
#: A white bar starts at least this light in every channel.
WHITE_MIN = 200


def picture(data: bytes) -> Image.Image:
    """A frame's file as a picture."""
    return Image.open(io.BytesIO(data))


def health(img: Image.Image) -> float | None:
    """The share of the health bar still filled, or None when the screen shows no bar.

    The filled part is white or grey at most health, cream at about half and salmon when
    little is left; what was just lost is red. What follows the filled part can look like
    it (a bright ground behind the bar, or the health that a first aid kit is about to
    give), so a coloured bar is read only as far as its own colour goes."""
    w, h = img.size
    x0, x1 = round(BAR_X[0] * w), round(BAR_X[1] * w)
    y0, y1 = round(BAR_Y[0] * h), round(BAR_Y[1] * h)
    if x1 - x0 < 8 or y1 <= y0:
        return None  # a picture too small to hold the bar
    px = np.asarray(img.convert("RGB"), dtype=np.int16)[y0:y1, x0:x1].mean(axis=0)
    r, g, b = px[:, 0], px[:, 1], px[:, 2]
    light = np.minimum(np.minimum(r, g), b) > 120
    cream = (r > 190) & (g > 160) & (b > 90)
    salmon = (r > 180) & (g > 70) & (g < 150) & (b > 50) & (b < 140)
    fill = light | cream | salmon
    if not fill[:4].all():
        red = (r > 110) & (g < 75) & (r - g > 60)
        return 0.0 if red.mean() > 0.2 else None  # all of it just lost, or no bar
    start = np.median(px[2:6], axis=0)  # past the bar's darker left edge
    coloured = any(np.abs(start - c).max() <= START_TOL for c in FILL_COLOURS)
    if coloured or (start.min() >= WHITE_MIN and not fill.all()):
        same = np.abs(px - start).max(axis=1) <= FILL_TOL
        same[:2] = True
        fill &= same
    run = len(fill) if fill.all() else int(np.argmin(fill))
    return run / len(fill)


@dataclass
class Health:
    """The health that the next reading is compared with."""

    value: float | None = None
    jump: float | None = None  # a rise not yet seen twice

    def read(self, img: Image.Image) -> tuple[float, float] | None:
        """Take a new screen. (before, now) when the bar fell by ``HIT_DROP`` or more."""
        return self.take(health(img))

    def take(self, now: float | None) -> tuple[float, float] | None:
        before, jump = self.value, self.jump
        if now is None:
            return None
        if jump is not None and before is not None:
            # A fall from the rise that does not go back to the reading before it: the
            # rise was a real heal, and then came a hit.
            if now <= jump - HIT_DROP and abs(now - before) >= HIT_DROP:
                self.value, self.jump = now, None
                return jump, now
        if before is not None and now <= before - HIT_DROP:
            self.value, self.jump = now, None
            return before, now
        if before is not None and now > before + HEAL_JUMP:
            if jump is None or abs(now - jump) >= HIT_DROP:
                self.jump = now
                return None
        self.value, self.jump = now, None
        return None


# ---------------------------------------------------------------- loud sounds

#: A sound is sudden and loud when a step is at least ``LOUD_DB`` loud (dB of full scale,
#: the louder ear) and ``LOUD_RISE`` dB above the quietest of the ``RISE_STEPS`` before it.
LOUD_DB, LOUD_RISE, RISE_STEPS = -20.0, 12.0, 3
#: One ear must be louder by this much (dB) to say from which side a sound came.
SIDE_DB = 2.0


def loud_step(
    levels: list[tuple[float, float]], before: list[float]
) -> tuple[int, str] | None:
    """The first step of ``levels`` (each step's left and right dB) with a sudden loud
    sound, and its side: "left", "right" or "both". ``before`` holds the louder ear's dB of
    the steps just before these."""
    tail = list(before[-RISE_STEPS:])
    for i, (left, right) in enumerate(levels):
        db = max(left, right)
        if db >= LOUD_DB and (not tail or db - min(tail) >= LOUD_RISE):
            if abs(left - right) < SIDE_DB:
                return i, "both"
            return i, "left" if left > right else "right"
        tail = (tail + [db])[-RISE_STEPS:]
    return None


@dataclass
class Loud:
    """Listens for a sudden loud sound, piece after piece."""

    tail: list[float] = field(default_factory=list)

    def fired(self) -> None:
        """The player fired in this piece: it is not checked, and the steps after it are
        compared with its loudness, so that one's own shots do not count."""
        self.tail = [0.0] * RISE_STEPS

    def hear(self, wav: bytes, layout: AudioLayout) -> str | None:
        """The side of a sudden loud sound in the piece just played, or None."""
        levels = [(_db(x[:, 0]), _db(x[:, -1])) for _, x in _step_sound(wav, layout)[0]]
        found = loud_step(levels, self.tail)
        self.tail = (self.tail + [max(lv) for lv in levels])[-RISE_STEPS:]
        return found[1] if found else None


def _step_sound(
    data: bytes, layout: AudioLayout
) -> tuple[list[tuple[int, np.ndarray]], int]:
    """Each step's samples as (step, floats in -1..1 by channel), and the sample rate."""
    wav = read_wav(data)
    if wav.sample_width != 2:
        raise ValueError(f"a sound of {8 * wav.sample_width} bits, not 16")
    raw = np.frombuffer(wav.pcm, dtype="<i2").reshape(-1, wav.channels)
    samples = raw.astype(np.float32) / 32768.0
    out = []
    for s in layout.steps:
        x = samples[s.first_sample : s.first_sample + s.samples]
        if not s.invalid and len(x):
            out.append((s.step, x))
    return out, wav.sample_rate


def _db(x: np.ndarray) -> float:
    """The loudness of one ear's samples (dB of full scale)."""
    return float(20 * np.log10(np.sqrt(np.mean(x**2)) + 1e-9))


# -------------------------------------------------------------- the look-back


@dataclass
class Piece:
    """What the server keeps of one piece of an act: names of files, by server step."""

    step: int  # the step of the screen the piece ended on
    image: str
    steps: tuple[int, int] | None = None  # the first and the last step it played
    frames: dict[int, str] = field(default_factory=dict)
    sheet: str | None = None
    audio: str | None = None
    audio_layout: str | None = None


@dataclass
class Act:
    """An act of the model: how many steps it played, and its pieces."""

    steps: int
    pieces: list[Piece]

    def first(self) -> int:
        """The server's number of the act's first step."""
        steps = self.pieces[0].steps
        return steps[0] if steps else self.pieces[-1].step - self.steps + 1


#: Reads one of the server's files by its name.
Read = Callable[[str], bytes]
#: What a tool gives: its text, and its pictures as JPEG or PNG files.
Shown = tuple[str, list[bytes]]

#: The most of the server's own sheets shown for one act, one for each piece.
MAX_SHEETS = 3
SHEET_TILES, SHEET_COLUMNS, TILE = 16, 4, (256, 144)
GONE = (
    "The single frames of {which} are no longer kept (the server keeps them for some "
    "minutes), so here is its sheet. "
)
NO_FRAMES = "This match gives no single frames, so here is the sheet. "


def pick(acts: Sequence[Act], back: object) -> tuple[Act | None, str]:
    """The act ``back`` acts before the last one and what to call it, or None and why."""
    back = back or 0
    if not isinstance(back, int) or isinstance(back, bool) or back < 0:
        why = "back is a whole number: 0 for the last act, 1 for the act before it"
        return None, why
    if not acts:
        return None, "no act has played yet"
    if back >= len(acts):
        return None, f"{len(acts)} acts have played: back is at most {len(acts) - 1}"
    which = f"the act {back} before the last one" if back else "the last act"
    return acts[-1 - back], which


def _single_frames(act: Act) -> dict[int, str]:
    """The server's step -> its frame. The last step of a piece has no frame of its own:
    it is the screen that the piece ended on."""
    out = {s: ref for p in act.pieces for s, ref in p.frames.items()}
    if out or act.steps == 1:
        for p in act.pieces:
            out.setdefault(p.step, p.image)
    return out


def frames(acts: Sequence[Act], back: object, steps: object, read: Read) -> Shown:
    """The ``frames`` tool: single frames of an act, or a sheet of the whole act."""
    act, which = pick(acts, back)
    if act is None:
        return which, []
    first, played = act.first(), act.steps
    have = _single_frames(act)
    if steps and have:
        if not (isinstance(steps, list) and all(type(k) is int for k in steps)):
            return "steps is a list of step numbers of the act", []
        if len(steps) > MAX_FRAMES:
            return f"at most {MAX_FRAMES} steps in one call", []
        if wrong := [k for k in steps if not 1 <= k <= played]:
            return f"{which} played steps 1 to {played}; not {wrong}", []
    asked = [k for k in steps if type(k) is int] if isinstance(steps, list) else []
    note = NO_FRAMES if steps else ""
    if have:
        try:
            if asked:
                return _by_step(have, asked, first, played, read, which, last=not back)
            return _sheet(have, first, played, read, which)
        except AubgError as err:
            if err.status != 404:
                raise
            note = GONE.format(which=which)
    text, images = _server_sheets(act, [first + k - 1 for k in asked], read, which)
    return (note + text if images else text), images


def _by_step(
    have: dict[int, str],
    asked: list[int],
    first: int,
    played: int,
    read: Read,
    which: str,
    *,
    last: bool,
) -> Shown:
    images, said = [], []
    for k in asked:
        ref = have.get(first + k - 1)
        if k == played and last:  # the model has this one already
            said.append(f"step {k}: the screen the act ended on, given with its result")
        elif ref is None:
            said.append(f"step {k}: no frame")
        else:
            images.append(read(ref))
            said.append(f"step {k}")
    return f"Frames of {which}, in this order: {', '.join(said)}.", images


def _sheet(
    have: dict[int, str], first: int, played: int, read: Read, which: str
) -> Shown:
    """Up to ``SHEET_TILES`` frames spread over the act, each labelled with its step."""
    steps = _spread(sorted(have), SHEET_TILES)
    rows = (len(steps) + SHEET_COLUMNS - 1) // SHEET_COLUMNS
    sheet = Image.new("RGB", (SHEET_COLUMNS * TILE[0], rows * TILE[1]))
    draw = ImageDraw.Draw(sheet)
    for i, s in enumerate(steps):
        tile = Image.open(io.BytesIO(read(have[s]))).convert("RGB").resize(TILE)
        x, y = (i % SHEET_COLUMNS) * TILE[0], (i // SHEET_COLUMNS) * TILE[1]
        sheet.paste(tile, (x, y))
        draw.rectangle((x, y, x + 74, y + 16), fill=(0, 0, 0))
        label = f"step {min(played, s - first + 1)}"
        draw.text((x + 3, y + 2), label, fill=(255, 255, 0))
    text = (
        f"{len(steps)} frames of {which} ({played} steps), left to right and top to "
        "bottom; each tile says its step."
    )
    return text, [_png(sheet)]


def _spread(items: list[int], most: int) -> list[int]:
    """At most ``most`` of ``items``, the first and the last among them."""
    n = min(most, len(items))
    return sorted(
        {items[round(i * (len(items) - 1) / max(1, n - 1))] for i in range(n)}
    )


def _server_sheets(act: Act, asked: list[int], read: Read, which: str) -> Shown:
    """The server's own sheets of an act, for one without single frames."""
    sheets = [p for p in act.pieces if p.sheet]
    if not sheets:
        return f"{which} played no frames", []

    def holds(p: Piece, step: int) -> bool:
        return p.step == step or bool(p.steps and p.steps[0] <= step <= p.steps[1])

    n, first = len(sheets), act.first()
    picks = [i for i, p in enumerate(sheets) if any(holds(p, s) for s in asked)]
    how = "the pieces with the steps asked"
    if len(picks) > MAX_SHEETS:
        picks = picks[:MAX_SHEETS]
        shown = sorted({s for s in asked if any(holds(sheets[i], s) for i in picks)})
        how = "the pieces with steps " + ", ".join(str(s - first + 1) for s in shown)
    if not picks:
        picks, how = _spread(list(range(n)), MAX_SHEETS), "first, middle, last"
    if n == 1:
        what = "A sheet"
    elif len(picks) == n:
        what = f"The {n} sheets"
    else:
        what = f"{len(picks)} of the {n} sheets ({how})"
    text = (
        f"{what} of the frames of {which} ({act.steps} steps). Each tile is labelled with "
        "the server's own step number (the same length as yours); the act began at its "
        f"step {first}."
    )
    return text, [read(sheets[i].sheet or "") for i in picks]


# ----------------------------------------------------------- the sound picture

#: The pitch bands of the picture (Hz) and its scale: the loudness for each pitch (dB of
#: full scale) that is shown black, and brightest.
LOW_HZ, HIGH_HZ, BANDS = 60.0, 16000.0, 48
FLOOR_DB, TOP_DB = -100.0, -40.0
#: A step quieter than this (dB of full scale) gets no mark of its louder side.
QUIET_DB = -55.0
#: Below this, an act counts as silent.
SILENT_DB = -90.0
SOUND_WIDTH = 960


@dataclass
class _Column:
    """One step of the picture: each ear's pitch bands and loudness, in dB."""

    bands: np.ndarray  # (2, BANDS)
    left: float
    right: float


def sound(acts: Sequence[Act], back: object, read: Read) -> Shown:
    """The ``sound`` tool: the sound of an act as a picture."""
    act, which = pick(acts, back)
    if act is None:
        return which, []
    columns: dict[int, _Column] = {}
    for p in act.pieces:
        if not (p.audio and p.audio_layout):
            continue
        layout = AudioLayout.model_validate_json(read(p.audio_layout))
        steps, rate = _step_sound(read(p.audio), layout)
        for step, x in steps:
            left, right = x[:, 0], x[:, -1]
            bands = np.stack([_bands(left, rate), _bands(right, rate)])
            columns[step - act.first()] = _Column(bands, _db(left), _db(right))
    columns = {i: c for i, c in columns.items() if i >= 0}
    if not columns:
        return f"{which} had no sound to show", []
    if max(max(c.left, c.right) for c in columns.values()) < SILENT_DB:
        return f"{which} ({act.steps} steps) was silent", []
    text = (
        f"The sound of {which} ({act.steps} steps): left ear above, right ear below, and "
        "between them the louder side (blue left, red right)."
    )
    return text, [_png(_picture(columns, act.steps))]


def _bands(x: np.ndarray, rate: int) -> np.ndarray:
    """The loudness (dB of full scale) of one ear's samples in ``BANDS`` pitch bands."""
    if len(x) < 64:
        return np.full(BANDS, FLOOR_DB)
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2 * 4 / len(x) ** 2
    hz = np.fft.rfftfreq(len(x), 1 / rate)
    edges = np.geomspace(LOW_HZ, min(HIGH_HZ, rate / 2), BANDS + 1)
    power = np.zeros(BANDS)
    for i in range(BANDS):
        inside = (hz >= edges[i]) & (hz < edges[i + 1])
        if inside.any():
            power[i] = spec[inside].mean()
    return np.maximum(FLOOR_DB, 10 * np.log10(power + 1e-15))


def _colours(level: np.ndarray) -> np.ndarray:
    """Dark (quiet) through purple and orange to pale yellow (loud)."""
    stops = np.array(
        [[0, 0, 0], [80, 20, 120], [220, 70, 50], [255, 220, 90], [255, 255, 230]]
    )
    t = np.clip(level, 0, 1) * (len(stops) - 1)
    i = np.minimum(t.astype(int), len(stops) - 2)
    f = (t - i)[..., None]
    out: np.ndarray = (stops[i] * (1 - f) + stops[i + 1] * f).astype(np.uint8)
    return out


def _side(c: _Column) -> tuple[int, int, int]:
    """The colour that marks a step's louder ear."""
    apart = abs(c.left - c.right)
    if max(c.left, c.right) < QUIET_DB or apart < SIDE_DB:
        return (40, 40, 40)
    k = int(120 + 135 * min(1.0, (apart - SIDE_DB) / 10 + 0.3))
    return (40, 90, k) if c.left > c.right else (k, 60, 40)


def _picture(columns: dict[int, _Column], played: int) -> Image.Image:
    n = max(columns) + 1
    width = max(1, SOUND_WIDTH // n)
    level = np.full((2, BANDS, n), FLOOR_DB)
    for i, c in columns.items():
        level[:, :, i] = c.bands
    level = (level - FLOOR_DB) / (TOP_DB - FLOOR_DB)
    rows, pad, gap, top = 2, 60, 16, 6  # rows: pixels for each band
    panel = BANDS * rows
    size = (pad + n * width + 10, top + 2 * panel + gap + 22)
    img = Image.new("RGB", size, (24, 24, 24))
    draw = ImageDraw.Draw(img)
    for ear, name in enumerate(("LEFT", "RIGHT")):
        y0 = top + ear * (panel + gap)
        rgb = _colours(level[ear][::-1])  # high pitch on top
        rgb = np.repeat(np.repeat(rgb, rows, axis=0), width, axis=1)
        img.paste(Image.fromarray(rgb), (pad, y0))
        draw.text((4, y0 + panel // 2 - 6), name, fill=(230, 230, 230))
        draw.text((pad - 30, y0), "high", fill=(150, 150, 150))
        draw.text((pad - 30, y0 + panel - 12), "low", fill=(150, 150, 150))
    y0 = top + panel + 3
    draw.text((4, y0), "SIDE", fill=(230, 230, 230))
    for i, c in columns.items():
        x = pad + i * width
        draw.rectangle((x, y0, x + width - 1, y0 + gap - 7), fill=_side(c))
    y, marks = top + 2 * panel + gap + 4, 6
    for j in range(marks + 1):
        i = round(j * (n - 1) / marks)
        x = pad + i * width
        draw.line((x, y - 4, x, y - 1), fill=(200, 200, 200))
        draw.text((x - 6, y), str(min(played, i + 1)), fill=(200, 200, 200))
    return img


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()
