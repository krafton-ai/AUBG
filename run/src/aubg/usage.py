"""Per-act model usage: accumulate, total and price self-reported costs.

Every adapter reports the provider's own token counts with each act. The
leaderboard prices those counts at the provider's list prices when an act carries
no dollar estimate, so no price file is needed for a cost to appear. To report
your own dollar estimate instead (another price tier, a negotiated rate), pass a
price table as JSON::

    {"source": "my-prices-2026-11",
     "models": {"<model-id>": {"input": 1.25, "cached_input": 0.125,
                               "cache_write": 1.5, "output": 10.0}}}

Values are USD per million tokens. ``output`` covers reasoning tokens where the
provider counts them as output.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aubg.wire.models import Usage

_INT_FIELDS = (
    "calls",
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "image_inputs",
)
_FLOAT_FIELDS = ("audio_seconds_in", "usd_estimate", "model_wall_s", "gpu_seconds")


#: Said in ``price_source`` when some calls of a sum have no token counts; the board then
#: shows the game's cost as partial (docs/costs.md).
_COVERED = re.compile(r"(\d+) of (\d+) model calls reported usage")


def _calls(usage: Usage) -> int:
    """A record without a call count stands for one call; 0 (a scripted act) stays 0."""
    return 1 if usage.calls is None else usage.calls


def _measured(usage: Usage) -> int:
    """How many of its calls have both their input and their output tokens in it."""
    if said := _COVERED.fullmatch(usage.price_source or ""):
        return int(said[1])
    if usage.input_tokens is None or usage.output_tokens is None:
        return 0
    return _calls(usage)


def merge_usage(a: Usage | None, b: Usage | None) -> Usage | None:
    """Sum calls without representing missing token counts or dollars as zero. The counted
    calls keep their sum: when others have none, ``price_source`` says how many it covers."""
    if a is None:
        return b
    if b is None:
        return a
    calls = _calls(a) + _calls(b)
    measured = _measured(a) + _measured(b)
    short = 0 < measured < calls
    out: dict[str, Any] = {}
    for name in _INT_FIELDS + _FLOAT_FIELDS:
        x, y = getattr(a, name), getattr(b, name)
        strict = name == "usd_estimate" or (
            name in ("input_tokens", "output_tokens") and not measured
        )
        missing = x is None or y is None
        out[name] = (
            None
            if (missing and strict) or (x is None and y is None)
            else (x or 0) + (y or 0)
        )
    out["calls"] = calls
    # The tokens are the counted calls': a call without counts does not name their model.
    counted = [u for u in (a, b) if _measured(u)] if short else [a, b]
    for name in ("provider", "model", "price_source", "billing"):
        x, y = getattr(counted[0], name), getattr(counted[-1], name)
        out[name] = x if x == y else (x if y is None else (y if x is None else "mixed"))
    if out["billing"] == "mixed":
        out["billing"] = None
    if short:
        out["usd_estimate"] = None
        out["price_source"] = f"{measured} of {calls} model calls reported usage"
    return Usage(**out)


@dataclass(frozen=True)
class ModelPrice:
    input: float
    output: float
    cached_input: float | None = None
    cache_write: float | None = None
    max_input_tokens: int | None = None


@dataclass
class PriceTable:
    source: str
    models: dict[str, ModelPrice] = field(default_factory=dict)
    _warned: set[tuple[str | None, str]] = field(default_factory=set, repr=False)

    @classmethod
    def load(cls, path: Path) -> PriceTable:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        models = {
            name: ModelPrice(**{k: float(v) for k, v in p.items()})
            for name, p in data.get("models", {}).items()
        }
        for p in models.values():
            for value in (
                p.input,
                p.output,
                p.cached_input,
                p.cache_write,
                p.max_input_tokens,
            ):
                if value is not None and (not math.isfinite(value) or value < 0):
                    raise ValueError(
                        "model prices and limits must be finite and nonnegative"
                    )
        return cls(source=str(data.get("source", path.name)), models=models)

    def estimate(self, usage: Usage) -> float | None:
        """USD for one usage record, or None when the model or counts are unknown."""
        if usage.model is None or usage.model not in self.models:
            return None
        if usage.input_tokens is None or usage.output_tokens is None:
            return None
        # A multi-call total must be priced before merging: context tiers apply
        # per request, and a missing call must not be priced from partial counts.
        if usage.calls is not None and usage.calls > 1:
            return None
        p = self.models[usage.model]
        if p.max_input_tokens is not None and usage.input_tokens > p.max_input_tokens:
            return None
        cached = usage.cached_input_tokens or 0
        written = usage.cache_write_input_tokens or 0
        if (
            min(usage.input_tokens, usage.output_tokens, cached, written) < 0
            or cached + written > usage.input_tokens
        ):
            return None
        uncached = usage.input_tokens - cached - written
        usd = uncached * p.input
        usd += cached * (p.cached_input if p.cached_input is not None else p.input)
        usd += written * (p.cache_write if p.cache_write is not None else p.input)
        usd += (usage.output_tokens or 0) * p.output
        return usd / 1_000_000

    def price(self, usage: Usage) -> Usage:
        """Fill ``usd_estimate`` and ``price_source`` when not already set."""
        if usage.usd_estimate is not None:
            return usage
        usd = self.estimate(usage)
        if usd is None:
            reason = (
                "provider input/output token counts are missing"
                if usage.input_tokens is None or usage.output_tokens is None
                else "the model has no matching list price"
                if usage.model not in self.models
                else "usage is incomplete or outside the price table's supported limits"
            )
            key = (usage.model, reason)
            if key not in self._warned:
                logging.getLogger(__name__).warning(
                    "No cost estimate from --prices for %s: %s; the act keeps "
                    "the provider's token counts",
                    usage.model,
                    reason,
                )
                self._warned.add(key)
            return usage
        return usage.model_copy(
            update={"usd_estimate": round(usd, 6), "price_source": self.source}
        )


@dataclass
class UsageLedger:
    """Usage per act for one session."""

    entries: list[tuple[str, Usage]] = field(default_factory=list)

    def add(self, obs_id: str, usage: Usage | None) -> None:
        if usage is not None:
            self.entries.append((obs_id, usage))

    def total(self) -> Usage | None:
        out: Usage | None = None
        for _, u in self.entries:
            out = merge_usage(out, u)
        return out


def write_rate_limits(store: Any, adapter: Any) -> None:
    """Write the adapter's rate-limit windows (``rate_limits``, when it keeps
    them) to the run folder as ``rate_limits.json``. Local only: nothing of it
    goes to the server."""
    limits = getattr(adapter, "rate_limits", None)
    if isinstance(limits, dict) and limits:
        store.write_json("rate_limits.json", limits)


def write_compactions(
    store: Any, adapter: Any, resumed: bool = False
) -> dict[str, int] | None:
    """Write how many summaries of a long conversation the agent program made and how
    many failed, and the decisions that ran out meanwhile
    (``compactions``, when the adapter counts them), to the run folder as
    ``compactions.json``, with those of an earlier ``aubg play`` of the same game.
    ``null`` is "not known": what the earlier one had is lost. Called once, when the
    play ends. Local only: nothing of it goes to the server."""
    counted = getattr(adapter, "compactions", None)
    if not isinstance(counted, dict):
        return None
    said: dict[str, int] | None = dict(counted)
    if resumed:
        try:
            before = json.loads(store.path("compactions.json").read_text("utf-8"))
            said = {key: value + int(before[key]) for key, value in counted.items()}
        except (OSError, ValueError, TypeError, KeyError):
            said = None
    store.write_json("compactions.json", said)
    return said


def write_rules_early(
    store: Any, adapter: Any, resumed: bool = False
) -> dict[str, Any] | None:
    """Write how the harness's prompt went (``rules_early``, when the adapter keeps
    it: ``sent_early``, ``seconds`` to the model's answer, ``sent_again``) to the run
    folder as ``rules_early.json``. What the file says already stays: a game that goes
    on with another ``aubg play`` keeps the start's. ``null`` is "not known": the start's
    is lost. Called once, when the play ends. Local only: nothing of it goes to the
    server."""
    kept = getattr(adapter, "rules_early", None)
    if not isinstance(kept, dict):
        return None
    try:
        before = json.loads(store.path("rules_early.json").read_text("utf-8"))
    except FileNotFoundError:
        before = None if resumed else {}
    except (OSError, ValueError):
        before = None
    said = {**kept, **before} if isinstance(before, dict) else None
    store.write_json("rules_early.json", said)
    return said


def write_model_rerouted(
    store: Any, adapter: Any, resumed: bool = False
) -> list[dict[str, Any]] | None:
    """Write each change of the model that the agent reported (``model_rerouted``,
    when the adapter keeps them) to the run folder as ``model_rerouted.json``, an
    empty list for a game without one, after what an earlier ``aubg play`` of the
    same game kept (the adapter's list then holds those too). ``null`` is "not
    known": this part had none, and what the earlier one had is lost, or the agent did
    not name every model by its end (``models_told`` is False). Called once,
    when the play ends, so the agent does not find its own. Local only: nothing of
    it goes to the server."""
    changes = getattr(adapter, "model_rerouted", None)
    if not isinstance(changes, list):
        return None
    try:
        before = json.loads(store.path("model_rerouted.json").read_text("utf-8"))
    except FileNotFoundError:
        before = None if resumed else []
    except (OSError, ValueError):
        before = None
    if isinstance(before, list):
        changes[:0] = [c for c in before if isinstance(c, dict)]
    known = isinstance(before, list) and getattr(adapter, "models_told", True)
    said = changes if changes or known else None
    store.write_json("model_rerouted.json", said)
    return said
