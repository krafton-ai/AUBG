"""Your own games so far: ``aubg result --all`` and ``aubg result <id> <id> ...``.

Reads each game's result with your own key and averages the games that count, so you
can follow a model before its 10 games are in. It is not a ranking: the leaderboard
shows the entry after 10 counted games and AUBG's review, and decides which games count.

The model is the one the start declared, else the one the run folder's usage records
name. The declared harness and reasoning effort are not looked at (not every run folder
has them), so games of one model under two harnesses or efforts (two entries on the
leaderboard) are averaged together here; the note says so.
"""

from __future__ import annotations

import contextlib
import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from aubg.api import AubgClient, AubgError
from aubg.store import PLAY_LOGS, RunStore, declared_model, entry_name, runs_root
from aubg.wire.models import EndReason, Result, SessionState, SessionView, Setting

#: Counted games an entry needs on the leaderboard.
ENTRY_GAMES = 10
NOTE = (
    "Not a ranking; the leaderboard shows the entry after 10 counted games and our "
    "review."
)
ENTRY_NOTE = (
    "Harness and reasoning effort are not told apart: games of one model under two of "
    "them are averaged together here, but are separate entries on the leaderboard."
)
UNKNOWN_MODEL_NOTE = (
    "Games whose model is not recorded are averaged together and may be of different "
    "models."
)
UNKNOWN_VERSION_NOTE = (
    "The result of an Asynchronous game does not name its env version: games of two "
    "versions are averaged together here, but the leaderboard needs 10 games of one "
    "version."
)
NO_NUMBERS = "no final place and kill count yet"
NO_ACT = "ended before your agent's first act"
#: (last place of the band, its points), as the Suites page lists them.
PLACE_POINTS = (
    (2, 10), (4, 9), (5, 8), (7, 7), (14, 6), (20, 5), (27, 4), (33, 3), (47, 2),
    (53, 1), (100, 0),
)  # fmt: skip
_COUNTED = frozenset(
    {
        EndReason.won,
        EndReason.died,
        EndReason.game_time_cap,
        EndReason.agent_timeout,
        EndReason.wall_cap,
        EndReason.participant_end,
    }
)
_WHY = {
    EndReason.infra_failure: "given back, not scored",
    EndReason.operator_stop: "stopped by an operator",
    EndReason.security_violation: "ended for a rules violation",
}


def game_points(place: int, kills: int) -> int:
    """One game's Score: its placement points plus 1 per kill."""
    return next(points for last, points in PLACE_POINTS if place <= last) + kills


def _is_session_id(name: str) -> bool:
    try:
        RunStore(name)
    except ValueError:
        return False
    return True


def local_sessions(root: str | Path | None = None) -> list[str]:
    """The run folders' session ids, by name."""
    top = runs_root(root)
    if not top.is_dir():
        return []
    return sorted(
        p.name
        for p in top.iterdir()
        if p.is_dir() and p.name != PLAY_LOGS and _is_session_id(p.name)
    )


def pick(
    named: Sequence[str], every: bool, root: str | Path | None = None
) -> list[str]:
    """The ids to read: the named ones, and with ``--all`` every local run folder's."""
    for sid in named:
        if not _is_session_id(sid):
            raise SystemExit(f"aubg: not a session id: {sid!r}")
    ids = list(named)
    if every:
        ids += local_sessions(root)
        if not ids:
            print(
                f"aubg: no game folders in {runs_root(root)}; run this where you "
                "played, or set --runs-dir",
                file=sys.stderr,
            )
    return ids


def game_model(store: RunStore) -> str | None:
    """The model the game's start declared, else the one most of its local usage
    records name."""
    if (declared := declared_model(store)) is not None:
        return declared
    named = Counter(
        m
        for rec in store.read_jsonl("usage.jsonl")
        if isinstance(m := rec.get("model"), str) and m
    )
    return named.most_common(1)[0][0] if named else None


def _not_counted(r: Result) -> str | None:
    """Why an ended game is not averaged; None for one that is. A game given back reads
    ``infra_failure`` whatever the cause, also when its client never connected or
    crashed: the server's own words say it, and without them no cause is named."""
    if r.reason is EndReason.infra_failure and r.end_note:
        return r.end_note
    if r.reason in _WHY:
        return _WHY[r.reason]
    if r.state is not SessionState.done or r.reason not in _COUNTED:
        return "did not finish as a counted game"
    o = r.outcome
    if (
        o is None
        or not o.available
        or o.placement is None
        or not 1 <= o.placement <= 100
        or o.kills is None
    ):
        return NO_NUMBERS
    return None


def _record(client: AubgClient, sid: str) -> SessionView | None:
    try:
        return client.session(sid)
    except AubgError as err:
        if err.status == 404:
            return None
        raise


def _without_an_act(view: SessionView | None) -> bool:
    """The session's record says exactly 0 acts, the leaderboard's own test. A record
    that gives no count has not said 0."""
    if view is None:
        return False
    return "acts_used" in view.model_fields_set and view.acts_used == 0


def _report_notes(
    client: AubgClient, entries: Iterable[dict[str, Any]], created: dict[str, str]
) -> list[str]:
    """Where the report of an entry with its 10 games is. The client cannot see whether
    the review is done, so the words are true before it and after it."""
    said = []
    for e in entries:
        if e["model"] is None or e["games"] < ENTRY_GAMES:
            continue
        if e["setting"] == Setting.realtime.value and e["env_version"] is None:
            continue  # its games may be of two versions, with fewer than 10 of each
        text = (
            f"{e['model']} ({e['setting']}) has {e['games']} counted games. The "
            "leaderboard lists a participant's entry after our review."
        )
        # The first 10 games count, so the tenth is the newest one surely in the report.
        ids = sorted((g["session_id"] for g in e["sessions"]), key=created.__getitem__)
        if (page := client.game_page(ids[ENTRY_GAMES - 1])) is not None:
            text += (
                " If one harness played them all, you can read its report before that: "
                f"open {page} and choose Entry report."
            )
        said.append(text)
    return said


def _entries(games: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The games by model, setting and environment version. Two spellings of a model that
    the leaderboard joins are one here too, under the first one."""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    shown: dict[tuple[Any, ...], str | None] = {}
    for g in games:
        model = g.pop("model")
        name = None if model is None else entry_name(model)
        key = (name, g.pop("setting"), g.pop("env_version"))
        shown.setdefault(key, model)
        groups.setdefault(key, []).append(g)

    def mean(rows: list[dict[str, Any]], field: str) -> float:
        return round(sum(row[field] for row in rows) / len(rows), 2)

    return [
        {
            "model": shown[key],
            "setting": key[1],
            "env_version": key[2],
            "games": len(rows),
            "games_needed": ENTRY_GAMES,
            "mean_place": mean(rows, "place"),
            "mean_kills": mean(rows, "kills"),
            "mean_points": mean(rows, "points"),
            "sessions": rows,
        }
        for key, rows in groups.items()
    ]


def env_moved(result: Result | None, root: str | Path | None = None) -> str | None:
    """What to say when the newest earlier game in the same runs folder and setting was
    played on another environment version, or None. Reads only what the folder holds."""
    if result is None or result.env_version is None:
        return None
    earlier: list[tuple[float, Result]] = []
    for path in runs_root(root).glob("*/result.json"):
        name = path.parent.name
        if name == result.session_id or not _is_session_id(name):
            continue  # this game, or a folder that is no game's
        kept = RunStore(name, root).saved_result()
        if kept is None or kept.env_version is None or kept.setting != result.setting:
            continue
        # By its oldest file: ``aubg result`` writes an old game's result again.
        with contextlib.suppress(OSError):
            began = min(file.stat().st_mtime for file in path.parent.iterdir())
            earlier.append((began, kept))
    if not earlier:
        return None
    before = max(earlier, key=lambda game: game[0])[1]
    if before.env_version == result.env_version:
        return None
    return (
        f"The game environment changed: this game was played on version "
        f"{result.env_version}, your game before it ({before.session_id}) on version "
        f"{before.env_version}. The leaderboard does not mix versions. Your first game "
        "with a model on the new one fixes the harness and effort that rank for it there."
    )


def own_games(
    client: AubgClient, session_ids: Sequence[str], root: str | Path | None = None
) -> dict[str, Any]:
    """The summary ``aubg result --all`` prints. A game that cannot be read is
    listed with the reason and never stops the others. Writes nothing."""
    left = client.me().quota.games_left
    counted: list[dict[str, Any]] = []
    apart: list[dict[str, Any]] = []
    created: dict[str, str] = {}
    used_here = 0
    for sid in dict.fromkeys(session_ids):
        store, saved = RunStore(sid, root), False
        try:
            r = client.result(sid)
            why_not = _not_counted(r)
            if why_not == NO_NUMBERS and (kept := store.saved_result()) is not None:
                r, saved = r.model_copy(update={"outcome": kept.outcome}), True
                why_not = _not_counted(r)
            if why_not is None:
                view = _record(client, sid)
                created[sid] = view.created if view is not None else ""
                if _without_an_act(view):
                    why_not = NO_ACT
        except AubgError as err:
            if err.status == 401:
                raise  # the key itself: every other game would answer the same
            if err.status == 404:
                why = "not a game of this key (each track has its own key)"
            elif err.code == "not_done":
                why = "not ended yet"
                used_here += 1
            else:
                why = f"could not be read ({err.code}); try again"
            apart.append({"session_id": sid, "why": why})
            continue
        if not (r.rerun_eligible or r.reason is EndReason.infra_failure):
            used_here += 1
        if why_not is not None:
            apart.append({"session_id": sid, "why": why_not})
            continue
        assert r.outcome is not None
        place, kills = r.outcome.placement, r.outcome.kills
        assert place is not None and kills is not None
        counted.append(
            {
                "model": game_model(store),
                "setting": r.setting.value,
                "env_version": r.env_version,
                "session_id": sid,
                "place": place,
                "kills": kills,
                "points": game_points(place, kills),
                # The server no longer has the numbers; the run folder does.
                **({"from_saved_result": True} if saved else {}),
            }
        )
    notes = [ENTRY_NOTE]
    if sum(g["model"] is None for g in counted) > 1:
        notes.append(UNKNOWN_MODEL_NOTE)
    asynchronous = [g for g in counted if g["setting"] == Setting.realtime.value]
    if sum(g["env_version"] is None for g in asynchronous) > 1:
        notes.append(UNKNOWN_VERSION_NOTE)
    entries = _entries(counted)
    return {
        "note": NOTE,
        "entry_note": " ".join(notes),
        "report_notes": _report_notes(client, entries, created),
        "entries": entries,
        "not_counted": apart,
        "key_games": {"left": left, "used_listed_here": used_here},
    }


def table(summary: dict[str, Any]) -> str:
    """The summary in words, for a terminal."""
    lines: list[str] = []
    rows = [("model", "setting", "env", "games", "place", "kills", "points")]
    for e in summary["entries"]:
        rows.append(
            (
                e["model"] or "(model not recorded)",
                e["setting"],
                "-" if e["env_version"] is None else str(e["env_version"]),
                f"{e['games']} of {e['games_needed']}"
                if e["games"] <= e["games_needed"]
                else str(e["games"]),
                f"{e['mean_place']:.2f}",
                f"{e['mean_kills']:.2f}",
                f"{e['mean_points']:.2f}",
            )
        )
    if len(rows) > 1:
        widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
        lines.append("Your games so far (place, kills and points are means per game):")
        lines += [
            "  "
            + "  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip()
            for r in rows
        ]
        lines += [summary["note"], summary["entry_note"], *summary["report_notes"]]
    else:
        lines.append("No counted games in this list.")
    if summary["not_counted"]:
        lines.append("Not in the means:")
        lines += [f"  {g['session_id']}: {g['why']}" for g in summary["not_counted"]]
    lines.append(_key_line(summary["key_games"]))
    return "\n".join(lines)


def _key_line(k: dict[str, Any]) -> str:
    # No reply says how many games a key was given, so the list cannot know what it
    # misses: it says where the others would be instead.
    left, here = k["left"], k["used_listed_here"]
    text = f"This list has {here} of the games your key has used"
    text += "." if left is None else f"; {left} left."
    return text + (
        " Games kept in another folder are not in it: set --runs-dir to that folder"
        " or pass their ids, aubg result <id> <id>."
    )
