"""Shared game clock interpretation; missing modern timing stays unavailable."""

SUPPORTED_TICK_HZ = (20, 30)


def game_step_seconds(
    *,
    setting: str,
    paused_step_s: float | None,
    realtime_version: int | None,
    tick_hz: int | None,
    tick_hz_present: bool = False,
) -> float | None:
    """Return seconds per step without inferring a real-time clock from video."""
    if setting == "standard":
        return paused_step_s
    if setting != "realtime":
        return None
    if type(realtime_version) is not int or realtime_version < 1:
        return None
    if type(tick_hz) is int and tick_hz in SUPPORTED_TICK_HZ:
        return 1 / tick_hz
    if not tick_hz_present and tick_hz is None and 1 <= realtime_version <= 3:
        return 0.05
    return None


def live_tick_hz(realtime: object) -> int:
    """Validate live admission independently of permissive response parsing."""
    hz = getattr(realtime, "tick_hz", None)
    fields_set = getattr(realtime, "model_fields_set", None)
    present = (
        "tick_hz" in fields_set
        if fields_set is not None
        else hasattr(realtime, "tick_hz")
    )
    step = game_step_seconds(
        setting="realtime",
        paused_step_s=None,
        realtime_version=getattr(realtime, "version", None),
        tick_hz=hz,
        tick_hz_present=present,
    )
    if step is None:
        raise ValueError("invalid real-time tick_hz")
    rate = round(1 / step)
    if getattr(realtime, "tick_ms", None) != round(1000 / rate):
        raise ValueError("real-time tick_ms conflicts with tick_hz")
    fps = getattr(realtime, "stream_fps", None)
    if type(fps) is not int or fps <= 0 or fps > rate:
        raise ValueError("invalid real-time stream_fps")
    return rate
