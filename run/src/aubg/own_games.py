"""Your own games so far: ``aubg result --all`` and ``aubg result <id> <id> ...``.

Reads each game's result with your own key and averages the games that count, so you
can follow a model before its 10 games are in. It is not a ranking: the leaderboard
shows the entry after its 10 games, and decides which games count.

The model comes from the run folder's usage records. No local file records the
declared harness and reasoning effort, so games of one model under two harnesses or
efforts (two entries on the leaderboard) are averaged together here; the note says so.
"""

from __future__ import annotations

import sys
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from aubg.api import AubgClient, AubgError
from aubg.store import RunStore, runs_root
from aubg.wire.models import EndReason, Result, SessionState

#: Counted games an entry needs on the leaderboard.
ENTRY_GAMES = 10
NOTE = "Not a ranking; the leaderboard shows the entry after 10 games."
ENTRY_NOTE = (
    "Harness and reasoning effort are not in the run folders: games of one model "
    "under two of them are averaged together here, but are separate entries on the "
    "leaderboard."
)
#: (last place of the band, its points), as the leaderboard's Scoring tab lists them.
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
    EndReason.infra_failure: "failed on our side",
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
        p.name for p in top.iterdir() if p.is_dir() and _is_session_id(p.name)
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


def _model(store: RunStore) -> str | None:
    """The model most of the game's local usage records name."""
    named = Counter(
        m
        for rec in store.read_jsonl("usage.jsonl")
        if isinstance(m := rec.get("model"), str) and m
    )
    return named.most_common(1)[0][0] if named else None


def _not_counted(r: Result) -> str | None:
    """Why an ended game is not averaged; None for one that is."""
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
        return "no final place and kill count yet"
    return None


def _entries(games: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for g in games:
        key = (g.pop("model"), g.pop("setting"), g.pop("env_version"))
        groups.setdefault(key, []).append(g)

    def mean(rows: list[dict[str, Any]], field: str) -> float:
        return round(sum(row[field] for row in rows) / len(rows), 2)

    return [
        {
            "model": model,
            "setting": setting,
            "env_version": env,
            "games": len(rows),
            "games_needed": ENTRY_GAMES,
            "mean_place": mean(rows, "place"),
            "mean_kills": mean(rows, "kills"),
            "mean_points": mean(rows, "points"),
            "sessions": rows,
        }
        for (model, setting, env), rows in groups.items()
    ]


def own_games(
    client: AubgClient, session_ids: Sequence[str], root: str | Path | None = None
) -> dict[str, Any]:
    """The summary ``aubg result --all`` prints. A game that cannot be read is
    listed with the reason and never stops the others. Writes nothing."""
    left = client.me().quota.games_left
    counted: list[dict[str, Any]] = []
    apart: list[dict[str, Any]] = []
    used_here = 0
    for sid in dict.fromkeys(session_ids):
        store = RunStore(sid, root)
        try:
            r = client.result(sid)
        except AubgError as err:
            if err.status == 401:
                raise  # the key itself: every other game would answer the same
            if err.status == 404:
                why = "not a game of this key"
            elif err.code == "not_done":
                why = "not ended yet"
                used_here += 1
            else:
                why = f"could not be read ({err.code}); try again"
            apart.append({"session_id": sid, "why": why})
            continue
        why_not = _not_counted(r)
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
                "model": _model(store),
                "setting": r.setting.value,
                "env_version": r.env_version,
                "session_id": sid,
                "place": place,
                "kills": kills,
                "points": game_points(place, kills),
            }
        )
    return {
        "note": NOTE,
        "entry_note": ENTRY_NOTE,
        "entries": _entries(counted),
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
        lines += [summary["note"], summary["entry_note"]]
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
