"""What ``aubg watch`` shows, assembled from the run folder and two API calls.

Shown: the latest frame, the last acts with their reasoning, the progress in
words, the key's games left and expiry, and (realtime) the latency stats. Not
shown: game-state numbers (steps, ticks, health, position), which the rules
keep from participants until the game ends.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from aubg.api import RETRY_STATUSES, AubgClient, AubgError
from aubg.harness.prompt import summarize_chunk
from aubg.network import login_pause, login_refused
from aubg.progress import queued_words
from aubg.store import RunStore
from aubg.wire.models import (
    TERMINAL_STATES,
    EndReason,
    LatencyStats,
    Me,
    SessionState,
    SessionView,
    Setting,
)

POLL_S = 3.0
MAX_ACTS = 20
#: One try of a poll. The next poll asks again, so an open page soon shows an outage.
POLL_TIMEOUT_S = 10.0

REASON_WORDS: dict[str, str] = {
    EndReason.won: "you won",
    EndReason.died: "you died",
    EndReason.game_time_cap: "the game-time cap was reached",
    EndReason.agent_timeout: "too many missed decisions in a row",
    EndReason.wall_cap: "the wall-clock cap was reached",
    EndReason.participant_end: "you or your client stopped it",
    EndReason.operator_stop: "the operators stopped it",
    EndReason.infra_failure: "given back, not scored",
}


def reason_words(reason: str | None) -> str:
    if reason is None:
        return "no reason given"
    return REASON_WORDS.get(reason, str(reason))


def progress(view: SessionView | None, error: str | None = None) -> dict[str, Any]:
    """The session's progress as words; never a game-state number."""
    if view is None:
        words = "Unknown: the server did not answer"
        if error and error != "connection_error":  # it answered, with a refusal
            words = "Unknown: the server answered with an error"
        if error:
            words += f" ({error})"
        return {"state": "unknown", "words": words, "ended": False}
    state = view.state
    if state == SessionState.queued:
        words = queued_words(view)
    elif state == SessionState.starting:
        words = "Starting: the game is being prepared"
    elif state == SessionState.playing:
        words = "Playing"
        if view.setting == Setting.realtime:
            words += " (Asynchronous: the game does not wait)"
    elif state == SessionState.done:
        words = f"Ended: {reason_words(view.reason)}"
    else:
        # Every game given back reads ``infra_failure``, also one whose client never
        # connected: only the note says whose failure it was.
        given_back = view.reason == EndReason.infra_failure
        words = f"{'Ended' if given_back else 'Failed'}: {reason_words(view.reason)}"
    if state in TERMINAL_STATES and view.end_note:
        words = f"{words}. {view.end_note}"
    return {
        "state": state.value,
        "words": words,
        "ended": state in TERMINAL_STATES,
        "setting": view.setting.value,
        "region": view.region.value if view.region else None,
        "wall_s": view.wall_s,
        "wall_cap_s": view.wall_cap_s,
    }


def key_info(me: Me | None) -> dict[str, Any] | None:
    if me is None:
        return None
    return {
        "name": me.name,
        "games_left": me.quota.games_left,
        "expires_at": me.quota.expires_at,
    }


def latency_info(view: SessionView | None, store: RunStore) -> dict[str, Any] | None:
    """The server's latency stats: from the session view, else the stream's
    latest ``stats`` saved in the run folder. None for paused sessions."""
    if view is not None and view.setting != Setting.realtime:
        return None
    lat: LatencyStats | None = view.latency if view is not None else None
    if lat is None:
        saved = store.dir / "latency.json"
        if saved.exists():
            try:
                lat = LatencyStats.model_validate_json(saved.read_text("utf-8"))
            except ValueError:
                lat = None
    if lat is None:
        return None if view is None else {"measured": False}
    return {"measured": True, **lat.model_dump(mode="json")}


def recent_acts(store: RunStore, limit: int = MAX_ACTS) -> list[dict[str, Any]]:
    """The newest acts first, each with its ack or refusal (realtime)."""
    acts: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for rec in store.read_jsonl("acts.jsonl"):
        kind = rec.get("type")
        if kind in ("ack", "refused"):
            target = by_id.get(str(rec.get("act_id")))
            if target is not None:
                if kind == "ack":
                    target["delay_ms"] = rec.get("delay_ms")
                    target["status"] = "played"
                else:
                    target["status"] = "refused"
                    target["detail"] = f"{rec.get('code')}: {rec.get('detail')}"
            continue
        if kind not in (None, "act"):
            # Other stream rows describe calls, missed decisions or media.
            continue
        if "error" in rec:
            acts.append(
                {
                    "reasoning": "",
                    "action": "",
                    "status": "refused",
                    "detail": f"{rec.get('error')}: {rec.get('detail')}",
                }
            )
            continue
        chunk = rec.get("chunk") if isinstance(rec.get("chunk"), list) else []
        item = {
            "reasoning": str(rec.get("reasoning") or ""),
            "action": summarize_chunk(chunk)[:300],
            "status": "sent" if kind == "act" else "played",
            "detail": None,
            "delay_ms": None,
        }
        acts.append(item)
        if kind == "act" and rec.get("act_id"):
            by_id[str(rec["act_id"])] = item
    return list(reversed(acts[-limit:]))


def frame_info(store: RunStore) -> dict[str, Any] | None:
    img = store.latest_image()
    if img is None:
        return None
    try:
        version = img.stat().st_mtime_ns
    except OSError:
        return None
    return {"name": img.name, "version": version}


def _unanswered(err: httpx.HTTPError) -> AubgError:
    fault = AubgError(0, "connection_error", type(err).__name__)
    fault.proxy_login = login_refused(err)
    return fault


class StateSource:
    """Builds the page state; asks the API at most once per ``poll_s``."""

    def __init__(
        self,
        client: AubgClient,
        session_id: str,
        store: RunStore,
        *,
        poll_s: float = POLL_S,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        not_found_hint: Callable[[], str | None] = lambda: None,
    ) -> None:
        self.client = client
        self.session_id = session_id
        self.store = store
        self.poll_s = poll_s
        self._clock = clock
        self._wall = wall
        self._answered_at = wall()
        self._silence: str | None = None
        self._not_found_hint = not_found_hint
        self._hint: str | None = None
        self._hint_asked = False
        self._lock = threading.Lock()
        self._fetched_at: float | None = None
        self._login_refusals = 0  # of the proxy's user and password, in a row
        self._view: SessionView | None = None
        self._me: Me | None = None
        self._error: str | None = None
        self.api_calls = 0
        self.stop_requested = False

    def _session(self) -> SessionView:
        """The game as the server shows it. An open page asks in one short try: the
        retries of :meth:`AubgClient.session` can last two minutes, and the page would
        show the old state all that time."""
        if self._view is None:
            return self.client.session(self.session_id)
        try:
            return self.client.peek(self.session_id, timeout_s=POLL_TIMEOUT_S)
        except httpx.HTTPError as err:
            raise _unanswered(err) from err

    def _key(self) -> Me:
        """The key's data, always in one short try: the page asks again soon."""
        try:
            return self.client.peek_me(timeout_s=POLL_TIMEOUT_S)
        except httpx.HTTPError as err:
            raise _unanswered(err) from err

    def _refresh(self) -> None:
        now = self._clock()
        pause = self.poll_s
        if self._login_refusals:  # many tries can lock the user's account
            pause = max(pause, login_pause(self._login_refusals))
        if self._fetched_at is not None and now - self._fetched_at < pause:
            return
        self._fetched_at = now
        self._error = None
        asked = self._wall()
        try:
            self._view = self._session()
            self._answered_at, self._silence = self._wall(), None
            self.api_calls += 1
            self._me = self._key()
            self.api_calls += 1
            self._login_refusals = 0
        except AubgError as err:
            self._login_refusals = self._login_refusals + 1 if err.proxy_login else 0
            self._error = err.code
            if self._answered_at < asked:  # not when only the key's data is missing
                since = time.strftime("%H:%M", time.localtime(self._answered_at))
                self._silence = f"no answer since {since}"
                if not err.foreign and err.status and err.status not in RETRY_STATUSES:
                    self._silence = f"since {since} the server answers {err.code}"
            if err.code == "not_found" and not self._hint_asked:
                self._hint_asked = True
                self._hint = self._not_found_hint()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._refresh()
            view, me, error = self._view, self._me, self._error
            hint, silence = self._hint, self._silence
        prog = progress(view, error)
        if view is not None and silence and not prog["ended"]:
            prog["words"] += f" ({silence})"
        if view is None and error == "not_found" and hint:
            prog["words"] += f". {hint}"
        if self.stop_requested and not prog["ended"]:
            prog["words"] += " (stop requested; ending)"
        return {
            "session_id": self.session_id,
            "progress": prog,
            "key": key_info(me),
            "latency": latency_info(view, self.store),
            "acts": recent_acts(self.store),
            "frame": frame_info(self.store),
            "stop_requested": self.stop_requested,
        }

    def stop(self, *, only_if_queued: bool = False) -> dict[str, Any]:
        """End the match (``POST /sessions/{id}/end``); with *only_if_queued* only
        while it is still queued, else the answer's code is ``not_queued``."""
        try:
            reply = self.client.end(self.session_id, only_if_queued=only_if_queued)
        except AubgError as err:
            with self._lock:
                self._fetched_at = None  # it may have left the queue
            return {"ok": False, "code": err.code, "detail": err.detail}
        with self._lock:
            self.stop_requested = True
            self._fetched_at = None  # show the new state on the next poll
        return {"ok": True, "state": reply.state.value, "ending": reply.ending}
