"""Round-trip time to each game region, for ``aubg regions``.

This only measures. A key plays in its own region, so nothing here chooses where a game
runs, and no command that starts a game uses it. Each address is timed with plain HTTPS
requests. Where the addresses come from, first match wins:

1. ``--ping-url REGION=URL`` options of ``aubg regions``;
2. ``AUBG_PING_URLS``, e.g. ``seoul=https://a.example/ping,oregon=https://b.example/ping``;
3. ``AUBG_REGIONS_FILE``, a JSON object ``{"seoul": "https://...", ...}``.

With none configured nothing is measured.
"""

from __future__ import annotations

import json
import statistics
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import httpx

from aubg import __version__
from aubg.api import new_http
from aubg.network import env_setting
from aubg.wire.models import Region

ENV_URLS = "AUBG_PING_URLS"
ENV_FILE = "AUBG_REGIONS_FILE"


class RegionConfigError(ValueError):
    pass


def _parse_pairs(items: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items:
        item = item.strip()
        if not item:
            continue
        name, sep, url = item.partition("=")
        if not sep or not name.strip() or not url.strip():
            raise RegionConfigError(f"expected REGION=URL, got {item!r}")
        out[name.strip().lower()] = url.strip()
    return out


def ping_urls(
    cli: Iterable[str] | None = None, env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Region name -> ping URL from the options, the environment or a file."""
    if cli:
        found = _parse_pairs(cli)
        if found:
            return found
    if urls := env_setting(ENV_URLS, env):
        return _parse_pairs(urls.split(","))
    if file := env_setting(ENV_FILE, env):
        try:
            data = json.loads(Path(file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RegionConfigError(f"cannot read {ENV_FILE}: {exc}") from exc
        if not isinstance(data, dict) or not all(
            isinstance(v, str) for v in data.values()
        ):
            raise RegionConfigError(f"{ENV_FILE} must hold an object of URLs")
        return {str(k).lower(): v for k, v in data.items()}
    return {}


def measure(
    urls: Mapping[str, str],
    *,
    samples: int = 5,
    http: httpx.Client | None = None,
    clock: Callable[[], float] = time.perf_counter,
    timeout_s: float = 5.0,
) -> dict[str, dict[str, Any]]:
    """Time ``samples`` requests per region after one warm-up request.

    The warm-up opens the connection (DNS, TCP, TLS), so the timed requests
    reuse it and measure about one network round trip each.
    """
    own = http is None
    client = http or new_http(headers={"User-Agent": f"aubg/{__version__}"})
    out: dict[str, dict[str, Any]] = {}
    try:
        for name, url in urls.items():
            out[name] = _measure_one(client, name, url, samples, clock, timeout_s)
    finally:
        if own:
            client.close()
    return out


def _measure_one(
    client: httpx.Client,
    name: str,
    url: str,
    samples: int,
    clock: Callable[[], float],
    timeout_s: float,
) -> dict[str, Any]:
    entry: dict[str, Any] = {"url": url, "known_region": name in set(Region)}
    times: list[float] = []
    errors: list[str] = []
    for i in range(max(1, samples) + 1):
        t0 = clock()
        try:
            status = client.get(url, timeout=timeout_s).status_code
        except httpx.HTTPError as exc:
            errors.append(type(exc).__name__)
            continue
        elapsed_ms = (clock() - t0) * 1000.0
        if status >= 500:  # nothing works there, so it is not a region to call near
            errors.append(f"HTTP {status}")
            continue
        if i > 0:  # the first request is the warm-up
            times.append(elapsed_ms)
    entry["samples"] = len(times)
    entry["rtt_ms_p50"] = round(statistics.median(times), 1) if times else None
    entry["rtt_ms_min"] = round(min(times), 1) if times else None
    if errors:
        entry["errors"] = errors
    return entry


def rtt_hints(results: Mapping[str, Mapping[str, Any]]) -> dict[Region, float]:
    """The ``rtt_hint_ms`` field for :class:`aubg.wire.models.SessionCreate`."""
    hints: dict[Region, float] = {}
    for name, r in results.items():
        p50 = r.get("rtt_ms_p50")
        if name in set(Region) and isinstance(p50, int | float):
            hints[Region(name)] = float(p50)
    return hints


def nearest(results: Mapping[str, Mapping[str, Any]]) -> str | None:
    hints = rtt_hints(results)
    return min(hints, key=lambda r: hints[r]).value if hints else None
