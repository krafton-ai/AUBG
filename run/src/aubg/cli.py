"""The ``aubg`` command.

Environment: ``AUBG_BASE_URL`` (API base URL), ``AUBG_API_KEY`` (your
participant key; never passed on the command line), ``AUBG_RUNS_DIR`` (local run
directory, default ``./aubg-runs``), ``AUBG_PING_URLS`` / ``AUBG_REGIONS_FILE``
(addresses that ``aubg regions`` times), ``AUBG_BOARD_URL`` (the board host, for
``aubg model-view``, see ``aubg.model_view``), ``AUBG_TRACE`` (``off`` turns off
the sample harness trace, see ``aubg.trace``),
and ``AUBG_KEEP_HARNESS_LOG`` (``on`` keeps each game's whole agent session next
to it). Output is JSON on stdout.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from urllib.request import getproxies, getproxies_environment, proxy_bypass

from pydantic import ValidationError

if TYPE_CHECKING:
    from aubg.adapters.isolation import LeanRoute
    from aubg.usage import PriceTable

from aubg import __version__, network, still
from aubg.act import ActValidationError, prepare_act
from aubg.adapters.base import ADAPTER_NAMES, PUBLIC_ADAPTER_NAMES
from aubg.api import (
    GAME_REGIONS,
    MAINTENANCE,
    AubgClient,
    AubgError,
    is_waking,
    may_have_started,
)
from aubg.network import PROXY_LOGIN_HINT, env_setting
from aubg.own_games import env_moved, game_model
from aubg.progress import PlayProgress, report, wait_written
from aubg.public_names import (
    NO_PROVIDER_REASONING,
    cut_note,
    play_notice,
    public_model,
)
from aubg.realtime import RealtimeUnavailable
from aubg.release import HOW_TO_UPDATE, newer_client
from aubg.store import (
    PLAY_LOGS,
    RESULT,
    RunStore,
    check_writable,
    current_session,
    declared,
    folder_option,
    has_numbers,
    note_declared,
    play_lock,
    runs_root,
    stop_command,
    style_option,
)
from aubg.stream_record import stream_words
from aubg.tool_start import start_from_tool, waking_reply
from aubg.wire.models import (
    LABEL_NOTICE,
    PUBLIC_NAME_NOTICE,
    ActRequest,
    AgentInfo,
    EndReason,
    ErrorCode,
    Me,
    Observation,
    ObservationEnded,
    ReasoningBudget,
    ReasoningKind,
    Region,
    Result,
    SessionState,
    Setting,
    StepInput,
    Track,
)
from aubg.wire.version import WIRE_VERSION, at_least, parse_wire_version

ClientFactory = Callable[[argparse.Namespace], AubgClient]

#: The longest label, model or harness name a start takes.
NAME_MAX = 120
#: ``aubg start``'s exit status while the game machine is still starting: run the
#: same command again (EX_TEMPFAIL).
EXIT_WAKING = 75
#: ``aubg play``'s exit status for a game that AUBG stopped and gave back: nothing is
#: wrong with the player, and a script may start again. No other command uses it.
EXIT_GIVEN_BACK = 79
WEBSOCKETS = "websockets (extra realtime)"
OPTIONAL_MODULES = {
    "pillow (extra media)": "PIL",
    "mcp (extra mcp)": "mcp",
    "openai (extra openai)": "openai",
    "anthropic (extra anthropic)": "anthropic",
    "google-genai (extra gemini)": "google.genai",
    WEBSOCKETS: "websockets",
    "PyAV (extra realtime)": "av",
}


def _print(obj: Any) -> None:
    text = json.dumps(obj, indent=2, ensure_ascii=False, default=str)
    try:
        text.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        # A pipe on Windows takes the system's code page (cp1252, cp949) only.
        text = json.dumps(obj, indent=2, default=str)
    try:
        print(text, flush=True)
    except BrokenPipeError:
        # Whoever read this has left (``| head``): the exit status still says how the
        # command went, and Python writes nothing more there when it ends.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _step(name: str) -> str:
    """What to do about a missing setting, in the words of ``aubg doctor``."""
    words = dict(DOCTOR_STEPS)[name]
    return f"aubg: {words[0].lower()}{words[1:]}"


def _default_client(args: argparse.Namespace) -> AubgClient:
    base = args.base_url or env_setting("AUBG_BASE_URL")
    key = env_setting("AUBG_API_KEY")
    if not base:
        raise SystemExit(f"{_step('base_url_set')} Or pass --base-url.")
    if not key:
        raise SystemExit(_step("api_key_set"))
    try:
        return AubgClient(base, key)
    except ValueError as err:  # a base URL the client refuses
        raise SystemExit(f"aubg: {err}") from None


def _session(args: argparse.Namespace) -> str:
    sid = getattr(args, "session", None) or current_session(args.runs_dir)
    if not sid:
        raise SystemExit("aubg: no session given and no current session; run start")
    return sid


def _why_unreadable(err: Exception) -> str:
    """Why a file named on the command line cannot be used."""
    if isinstance(err, OSError):
        return err.strerror or type(err).__name__
    if isinstance(err, UnicodeDecodeError):
        return "it is not UTF-8 text"
    return f"it is not valid ({err})"


def _first_error(err: ValidationError) -> str:
    first = err.errors(include_url=False, include_input=False)[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else str(first["msg"])


def _read_chunk(text: str) -> list[StepInput]:
    """The steps of ``--chunk``: a JSON array, or ``@file``. One that is not a chunk
    is refused as the server would refuse it, before any request."""

    def bad(why: str) -> ActValidationError:
        return ActValidationError(ErrorCode.bad_chunk, f"--chunk {why}")

    if text.startswith("@"):
        try:
            text = Path(text[1:]).read_text(encoding="utf-8-sig")
        except (OSError, ValueError) as err:
            raise bad(f"{text}: {_why_unreadable(err)}") from None
    try:
        data = json.loads(text)
    except ValueError as err:
        raise bad(f"is not JSON: {err}") from None
    if not isinstance(data, list) or not data:
        raise bad("must be a JSON array of one entry or more")
    steps = []
    for i, entry in enumerate(data):
        try:
            steps.append(StepInput.model_validate(entry))
        except ValidationError as err:
            raise bad(f"entry {i}: {_first_error(err)}") from None
    return steps


def _read_prices(path: str | None) -> PriceTable | None:
    from aubg.usage import PriceTable

    if path is None:
        return None
    try:
        return PriceTable.load(Path(path))
    except (OSError, ValueError, TypeError, AttributeError) as err:
        raise SystemExit(f"aubg: --prices {path}: {_why_unreadable(err)}") from None


def _check_lessons(args: argparse.Namespace) -> None:
    """Refuse a ``--lessons`` this game cannot use, before any game is requested."""
    if args.lessons is None:
        return
    if args.setting == Setting.realtime.value or args.harness_style != "zero-shot":
        raise SystemExit(
            "aubg: --lessons works only in a standard game with "
            "--harness-style zero-shot"
        )
    try:
        text = Path(args.lessons).read_text("utf-8")
    except (OSError, ValueError) as err:
        raise SystemExit(
            f"aubg: --lessons {args.lessons}: {_why_unreadable(err)}"
        ) from None
    from aubg.harness.zero_shot import LESSONS_MAX_BYTES

    if len(text.strip().encode()) > LESSONS_MAX_BYTES:
        print(
            f"aubg: --lessons {args.lessons}: only its first "
            f"{LESSONS_MAX_BYTES // 1024} KB is used; the rest is left out",
            file=sys.stderr,
        )


def _plays(style: str) -> str:
    """The harness of this style by the name and version number a game declares."""
    if style == "aubg":
        from aubg.harness.aubg_harness import HARNESS_NAME, VERSION

        return f"{HARNESS_NAME} version {VERSION}"
    from aubg.harness.loop import HARNESS_NAME as SAMPLE
    from aubg.harness.version import HARNESS_VERSION

    return f"{SAMPLE} version {HARNESS_VERSION}"


def _style(args: argparse.Namespace, sid: str) -> str | None:
    """The ``--harness-style`` that goes on with game *sid*: the one of its start, where
    the run folder says it, else the one of this command."""
    try:
        started = declared(RunStore(sid, args.runs_dir), "style")
    except ValueError:  # --session names no game
        started = None
    return started or args.harness_style


def _keep_the_harness(args: argparse.Namespace) -> None:
    """A resumed game keeps the harness its start declared, style and version number, on
    the board too: refuse to go on with another one. Where the run folder does not say how
    the game was started, say so and what to look out for."""
    style = args.harness_style
    run, now = RunStore(args.session, args.runs_dir), _plays(style)
    started, was = declared(run, "style"), declared(run, "plays")
    keeps = "keeps the harness its start declared"
    if started is not None and started != style:
        if option := style_option(started):
            how = f"with {option}", "with that option"
        else:
            how = f"without {style_option(style)}", "without it"
        raise SystemExit(
            f"aubg: game {args.session} was started {how[0]}, and it {keeps}: run the "
            f"same command {how[1]}"
        )
    if was is None:
        which = "version of the harness" if started else "harness"
        option = style_option(style)
        print(
            f"aubg: this run folder does not say with which {which} game {args.session} "
            f"was started. The game {keeps}, style and version: go on only if {now} "
            f"started it, {f'with {option}' if option else 'without --harness-style'}",
            file=sys.stderr,
        )
    elif was != now:
        raise SystemExit(
            f"aubg: game {args.session} was started with {was}, this client plays {now}, "
            f"and the game {keeps}: run the same command with client "
            f"{declared(run, 'client')}"
        )


def _settle_style(args: argparse.Namespace) -> None:
    """``--harness-style aubg`` plays one way only: refuse an option that would change
    it, before any game is requested."""
    if args.harness_style != "aubg":
        return
    changed = [
        (args.setting == Setting.realtime.value, "--setting realtime"),
        (args.lessons is not None, "--lessons"),
        (args.send_sheet is not None, "--send-sheet or --no-send-sheet"),
        (args.send_audio is not None, "--send-audio or --no-send-audio"),
        (args.step_frames != "all", "--step-frames"),
        (args.model_timeout is not None, "--model-timeout"),
    ]
    if options := [name for on, name in changed if on]:
        raise SystemExit(
            f"aubg: --harness-style aubg does not go with {', '.join(options)}: AUBG "
            "Harness plays Synchronous games, always in the same way"
        )
    args.provider_reasoning = False  # it sends only the reason the model writes


def _address(client: AubgClient) -> str:
    """The API address in use, never with the user name or password it may hold."""
    url = urlsplit(client.base_url)
    host = url.hostname or ""
    shown = f"[{host}]" if ":" in host else host  # an IPv6 address
    port = f":{url.port}" if url.port else ""
    return f"{url.scheme}://{shown}{port}{url.path}"


def _said(err: AubgError, client: AubgClient) -> dict[str, Any]:
    """The error as printed. When nothing answered, or something that is not the
    API did, a hint names the address in use and the network's proxy setting. Not
    for ``aubg act`` and ``aubg observe``: an agent's model may read their answers."""
    out = err.public()
    if out.get("hint"):
        return out
    if err.proxy_login:
        out["hint"] = PROXY_LOGIN_HINT
        return out
    if err.status == 0 and err.code == "connection_error":
        why = "Check the address and your network."
    elif err.code == "bad_response" and err.detail.startswith("body is not"):
        why = (
            "The AUBG API did not send this answer: the address may be wrong, or a "
            "login page or a proxy answered."
        )
    else:
        return out
    url = urlsplit(client.base_url)
    host = url.hostname or ""
    out["hint"] = (
        f"{why} The address in use is {_address(client)} (AUBG_BASE_URL or --base-url)."
    )
    proxies = getproxies()
    name = next((n for n in (url.scheme, "all") if n in proxies), None)
    if name and not proxy_bypass(host):
        # The setting's name only: a proxy address may hold a password.
        where = (
            f"({name.upper()}_PROXY)"
            if name in getproxies_environment()
            else "in your system's network settings"
        )
        out["hint"] += f" A proxy is set {where}: calls go through it."
    return out


def _other_region(client: AubgClient, args: argparse.Namespace) -> str | None:
    """What to do when the game asked for is not known here and its id names another
    region than the key's. None when the key's region is the game's or not known."""
    sid = str(getattr(args, "session", None) or current_session(args.runs_dir) or "")
    region, name = GAME_REGIONS.get(sid[:5], (None, None))
    if region is None:
        return None
    try:
        mine = client.me().region
    except AubgError:
        return None
    if mine is None or mine.value == region:
        return None
    here = next(n for r, n in GAME_REGIONS.values() if r == mine.value)
    return (
        f"This game runs in {name}, and the address and key in use are for {here}. "
        f"Set AUBG_BASE_URL and AUBG_API_KEY to the ones for {name}, the ones the "
        "game was started with, and give the same command again. (--region does not "
        "change where a started game is.)"
    )


def _other_kind(args: argparse.Namespace) -> str | None:
    """What a game that this key does not have may be: one of the other kind, since
    each track has a key and the run folder keeps one last game for both."""
    if args.command not in ("status", "result"):
        return None
    said = (
        "Each track has its own key: a game of the other kind needs the key that "
        "started it in AUBG_API_KEY."
    )
    if getattr(args, "session", None) or getattr(args, "sessions", None):
        return said
    last = current_session(args.runs_dir)
    return (
        f"No game was named, so this asked for {last}, the last game started from "
        f"this run folder. {said} To ask for another game, add its id."
    )


# --------------------------------------------------------------------- commands


def cmd_me(client: AubgClient, args: argparse.Namespace) -> int:
    _print(client.me().model_dump(mode="json"))
    return 0


def _session_id(text: str) -> str:
    """A session id as typed. An empty one, such as ``"$SID"`` with the variable
    unset, names no game: it must not fall back to the current one or a new one."""
    value = text.strip()
    if not value:
        raise argparse.ArgumentTypeError("the session id is empty")
    try:
        RunStore(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a session id: {value!r}") from None
    return value


def _port(text: str) -> int:
    if not (text.isascii() and text.isdigit() and int(text) <= 65535):
        raise argparse.ArgumentTypeError("a port is a whole number from 0 to 65535")
    return int(text)


def _harness_version(text: str) -> str:
    value = text.strip()
    if not 1 <= len(value) <= 120:
        raise argparse.ArgumentTypeError("1 to 120 characters")
    return value


#: Words a script puts where a name is missing. As a name they make an entry of their own.
NO_NAMES = frozenset({"unspecified", "unknown", "undeclared"})


def _public_name(text: str) -> str:
    """A name the start declares, as long as the server takes one."""
    value = text.strip()
    if len(value) > NAME_MAX:
        raise argparse.ArgumentTypeError(f"at most {NAME_MAX} characters")
    return value


def _seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        value = 0.0
    if not (math.isfinite(value) and value > 0):
        raise argparse.ArgumentTypeError("a number of seconds, more than 0")
    return value


def _tokens(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = -1
    if value < 0:
        raise argparse.ArgumentTypeError("a whole number of tokens, 0 or more")
    return value


def _max_acts(text: str) -> int:
    """A play's act limit: a whole number, 1 or more. Zero or less would end the
    match after its first act; the match itself sets no act limit."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("a whole number, 1 or more") from None
    if value < 1:
        raise argparse.ArgumentTypeError("a whole number, 1 or more")
    return value


def _check_runs_dir(args: argparse.Namespace, client: AubgClient | None = None) -> None:
    session = getattr(args, "session", None)
    try:
        check_writable(
            args.runs_dir,
            f"game {session} was not touched" if session else "no game was asked for",
        )
    except OSError as err:
        said = f"aubg: {err}"
        if session:  # the game goes on without this command
            from aubg.harness.loop import resume_words

            # A detached start has not asked the server about the game yet.
            said += "\naubg: " + (
                resume_words(session, None, style=_style(args, session))
                if client is None
                else _resume_line(client, args, session, Setting(args.setting))
            )
        raise SystemExit(said) from err


def _check_names(model: str | None, harness: str | None) -> None:
    """Refuse a start that names only one of the two, or fills one in: the names of
    the first game take the model's ranked place. None at all is the server's to judge."""
    names = {"model": model or "", "harness": harness or ""}
    if not any(names.values()):
        return
    for what, name in names.items():
        if name.casefold() in NO_NAMES:
            why = f"{name!r} is not a name for --{what}"
        elif not name:
            why = f"no {what} name"
        else:
            continue
        raise SystemExit(
            f"aubg: {why}. Give both --model and --harness: they are shown publicly "
            "and make your leaderboard entry. No game was asked for."
        )


def cmd_start(client: AubgClient, args: argparse.Namespace) -> int:
    agent = None
    _check_names(args.model, args.harness)
    if not (args.model and args.harness) and (
        args.harness_version or args.reasoning_budget
    ):
        print(
            "aubg: --harness-version and --reasoning-budget are sent only with "
            "both --model and --harness; ignored",
            file=sys.stderr,
        )
    if args.model and args.harness:
        if note := cut_note(args.model, declared_only=True):
            print(f"aubg: {note}", file=sys.stderr)
        agent = AgentInfo(
            model=args.model,
            provider=args.provider,
            harness=args.harness,
            harness_version=args.harness_version,
            reasoning_budget=args.reasoning_budget,
        )
    _check_runs_dir(args)
    if args.setting == Setting.realtime.value:
        print(
            "aubg: this starts an Asynchronous game, which aubg observe and aubg act "
            "cannot play. Play it over its stream with a program of your own, or with "
            "aubg play --session <session_id>",
            file=sys.stderr,
        )
    try:
        created = start_from_tool(
            client,
            args.label,
            client_token=args.token,
            runs_root=args.runs_dir,
            track=Track(args.track),
            agent=agent,
            setting=Setting(args.setting),
            region=args.region,
        )
    except AubgError as err:
        if not is_waking(err):
            if may_have_started(err):
                _say_last(START_MAY_BE_OPEN)
            _say_unused(err)
            raise
        _print(waking_reply(err, args.label, args.runs_dir))
        return EXIT_WAKING
    _print(created.model_dump(mode="json"))  # first: the game has started
    RunStore(created.session_id, args.runs_dir).mark_current()
    return 0


def cmd_status(client: AubgClient, args: argparse.Namespace) -> int:
    _print(client.session(_session(args)).model_dump(mode="json"))
    return 0


def cmd_observe(client: AubgClient, args: argparse.Namespace) -> int:
    sid = _session(args)
    o = client.observe(sid, wait_s=args.wait)
    data = o.model_dump(mode="json")
    if isinstance(o, Observation):
        store = RunStore(sid, args.runs_dir)
        files = {"image": str(store.save_bytes("obs", o.image, client.file(o.image)))}
        for key, ref in (("audio", o.audio), ("audio_layout", o.audio_layout)):
            if ref:
                files[key] = str(store.save_bytes("obs", ref, client.file(ref)))
        if args.jpeg:
            from aubg.media import to_jpeg

            jpg = Path(files["image"]).with_suffix(".jpg")
            jpg.write_bytes(to_jpeg(Path(files["image"]).read_bytes()))
            files["image_jpeg"] = str(jpg)
        data["files"] = files
    _print(data)
    return 0 if not isinstance(o, ObservationEnded) else 3


def cmd_act(client: AubgClient, args: argparse.Namespace) -> int:
    sid = _session(args)
    try:
        chunk = _read_chunk(args.chunk)
        try:
            req = ActRequest(
                obs_id=args.obs_id,
                reasoning=args.reasoning,
                chunk=chunk,
                reasoning_kind=ReasoningKind(args.reasoning_kind)
                if args.reasoning_kind
                else None,
            )
        except ValidationError as err:
            code = ErrorCode.invalid_act
            raise ActValidationError(code, _first_error(err)) from None
        req = prepare_act(req, client.session(sid).rules)
    except ActValidationError as err:
        _print({"accepted": False, "code": err.code, "detail": err.detail})
        return 1
    reply = client.act(sid, req, wait_s=args.wait)
    store = RunStore(sid, args.runs_dir)
    store.save_last_reply(reply)
    logged = {"obs_id", "reasoning", "reasoning_kind", "chunk"}
    record = req.model_dump(mode="json", include=logged)
    store.log_act({**record, **client.reasoning_note(sid)})
    data = reply.model_dump(mode="json")
    if data.get("act_frames"):
        # One entry per step, over a thousand lines; last_reply.json has them.
        del data["act_frames"]["frames"]
    if reply.image:
        data["files"] = {
            "image": str(store.save_bytes("obs", reply.image, client.file(reply.image)))
        }
    _print(data)
    return 0


def cmd_frames(client: AubgClient, args: argparse.Namespace) -> int:
    sid = _session(args)
    store = RunStore(sid, args.runs_dir)
    reply = store.load_last_reply()
    af = reply.act_frames if reply is not None else None
    if af is None:
        _print({"frames": [], "detail": "no act reply saved for this session"})
        return 1
    refs: list[str] = []
    if args.which in ("sheet", "both") and af.sheet:
        refs.append(af.sheet)
    if args.which in ("last", "both") and af.last:
        refs.append(af.last)
    if args.which == "steps":
        wanted = set(args.steps or [])
        refs += [f.url for f in af.frames if not wanted or f.step in wanted]
    paths = [str(store.save_bytes("frames", r, client.file(r))) for r in refs]
    _print({"frames": paths, "steps": af.steps, "sheet_steps": af.sheet_steps})
    return 0


def cmd_end(client: AubgClient, args: argparse.Namespace) -> int:
    _print(client.end(_session(args)).model_dump(mode="json"))
    return 0


#: The game was ended with this key, but this command did not ask for it.
ENDED_ELSEWHERE = (
    "This game was ended with your key, but not by this command: by aubg end, the "
    "watch page or another client. If that was not you, somebody else uses this key."
)
TIME_LIMIT = (
    "This game reached the longest time that a game may last (wall_cap), so the server "
    "ended it. It counts."
)
#: The two endings that are AUBG's own. The server gives the game back to the key for both.
GIVEN_BACK = (
    "AUBG stopped this game, for example for maintenance or a fault on our side. It does "
    "not count and used none of your key's games."
)
#: What a new start gets in the queue, by how AUBG ended the last game.
NEXT_PLACE = {
    EndReason.operator_stop: "the new game takes a new place in the queue.",
    EndReason.infra_failure: "the new game keeps your old place in the queue if your "
    "agent had not acted yet and you start the same setting within an hour. Otherwise it "
    "takes a new one.",
}


def _say_settled(result: Result, *, just_now: bool) -> None:
    """How the game was settled, when that is not plain from its result: in the server's
    own words where it sends some. *just_now*: what a new start gets, too."""
    ours = GIVEN_BACK if result.reason in NEXT_PLACE else ""
    if ours and just_now:
        ours += f" To play, start again: {NEXT_PLACE[result.reason]}"
    if note := result.end_note or ours:
        print(f"aubg: {note}", file=sys.stderr)


def _say_page(client: AubgClient, result: Result | None) -> None:
    """Where people can watch the game: said, never stored or put in the JSON."""
    if result is None or not has_numbers(result):
        return
    if (page := client.game_page(result.session_id)) is not None:
        _say_last(
            f"The game's page: {page} (it opens some minutes after the game, and only "
            "if the game is shown to the public)"
        )


def cmd_result(client: AubgClient, args: argparse.Namespace) -> int:
    if args.all or len(args.sessions) > 1:
        from aubg.own_games import own_games, pick, table

        ids = pick(args.sessions, args.all, args.runs_dir)
        summary = own_games(client, ids, args.runs_dir)
        _print(summary)
        sys.stdout.flush()
        print(table(summary), file=sys.stderr)
        return 0
    args.session = args.sessions[0] if args.sessions else None
    sid = _session(args)
    r = client.result(sid)
    store = RunStore(sid, args.runs_dir)
    if (kept := store.save_result(r)) is not None:
        print(
            "aubg: The server no longer holds this game's place and kills; they are "
            f"from the result saved in {store.dir / RESULT}, which is kept. The rest is "
            "the server's answer now.",
            file=sys.stderr,
        )
        r = kept
    _print(r.model_dump(mode="json"))
    sys.stdout.flush()
    _say_settled(r, just_now=False)
    _say_page(client, r)
    return 0


def _confirm_scripted_game(client: AubgClient, assume_yes: bool) -> bool:
    try:
        left = client.me().quota.games_left
    except AubgError:
        left = None
    allowance = (
        f"your {left} games left (aubg me)" if left is not None else "your key's games"
    )
    print(
        f"This starts a real game and uses 1 of {allowance}. "
        "To check your setup without a game, run aubg doctor.",
        file=sys.stderr,
    )
    if assume_yes:
        return True
    if not sys.stdin.isatty():
        print("Pass --yes to start the game without a terminal.", file=sys.stderr)
        return False
    print("Start the game? [y/N] ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() == "y"


def _player(args: argparse.Namespace) -> still.Player:
    """Whose next game waits after a game of this command was lost."""
    key = env_setting("AUBG_API_KEY")
    return still.Player(args.runs_dir, key, args.model or args.adapter)


def cmd_play(
    client: AubgClient, args: argparse.Namespace, *, lean_route: LeanRoute | None = None
) -> int:
    if (
        args.adapter == "scripted"
        and not args.session
        and not client.is_local
        and not _confirm_scripted_game(client, args.yes)
    ):
        return 1
    with (
        _signals_stop(),
        PlayProgress(),
        still.keep_awake(),
        still.watching(_player(args)),
    ):
        waiting = [args.session] if args.session else []
        try:
            return _play(client, args, waiting, lean_route=lean_route)
        except KeyboardInterrupt as stop:
            if waiting:
                line = _resume_line(client, args, waiting[0], None, opened=False)
                stop.add_note(line)
            raise
        except SystemExit as stop:
            if waiting:
                line = _resume_line(client, args, waiting[0], None, opened=False)
                if isinstance(stop.code, str):  # the error's own words come first
                    raise SystemExit(f"{stop.code}\naubg: {line}") from stop
                _say_last(line)  # SIGTERM or SIGHUP
            raise
        except Exception:
            if waiting:
                _say_last(_resume_line(client, args, waiting[0], None, opened=False))
            raise


#: Set for the process ``aubg play --detach`` starts, so it plays the game itself.
DETACHED_ENV = "AUBG_PLAY_DETACHED"
#: How long ``--detach`` watches its process for an early exit (a failed check).
DETACH_WATCH_S = 5.0


#: The command line of the first process this one can see (Linux).
FIRST_PROCESS = Path("/proc/1/cmdline")


def _refuse_in_sandbox(may_end: bool) -> None:
    """Refuse ``--detach`` where a sandbox ends every program with the command that
    started it, one in a session of its own too. Process 1 shows the sandbox. With
    bwrap only ``--die-with-parent`` in its command is certain: without it another
    sandbox around it, or options read from a file (``--args``), can end the game
    too, so then *may_end*, the person's own word, decides."""
    try:
        words = FIRST_PROCESS.read_bytes().split(b"\0")
    except OSError:  # not Linux
        return
    if words[0].endswith(b"codex-linux-sandbox"):
        raise AubgError(
            0,
            "codex_sandbox",
            "No game was asked for. Codex's sandbox ends every program when the "
            "command that started it returns, so the game would be lost. Run this "
            "command in a terminal of your own, or let Codex run it without its "
            "sandbox.",
        )
    if words[0].rpartition(b"/")[2] != b"bwrap":
        return
    if b"--die-with-parent" in words:
        raise AubgError(
            0,
            "sandbox",
            "No game was asked for. This shell runs in a sandbox (bwrap) that ends "
            "every program when the command that started it returns, so the game "
            "would be lost. Run this command in a terminal of your own, or let your "
            "coding agent run it without its sandbox.",
        )
    if not may_end:
        raise AubgError(
            0,
            "sandbox",
            "No game was asked for. This shell runs in a sandbox (bwrap) that may end "
            "every program when the command that started it returns; the game would "
            "then be lost. Run this command in a terminal of your own, or let your "
            "coding agent run it without its sandbox. Only if you know that programs "
            "go on in this sandbox after their command, add --detach-in-sandbox.",
        )


def _play_detached(args: argparse.Namespace, argv: Sequence[str]) -> int:
    """Start the same ``aubg play`` in a session of its own, writing to a log file:
    it outlives the shell, or the coding agent's tool call, that started it."""
    from aubg.harness.loop import resume_words

    try:
        _refuse_in_sandbox(args.detach_in_sandbox)
        try:
            _read_prices(args.prices)
        except SystemExit as stop:
            if not args.session:
                raise
            # No client here to ask with.
            words = resume_words(args.session, None, style=_style(args, args.session))
            raise SystemExit(f"{stop.code}\naubg: {words}") from None
        if not args.session:  # a resumed game's setting is read by the new process
            _check_lessons(args)
            still.refuse_start(_player(args))
        _check_runs_dir(args)
        if args.session:
            if (run := RunStore(args.session, args.runs_dir)).dir.is_dir():
                with play_lock(run):
                    pass  # refused here when another aubg play has the game
            _keep_the_harness(args)  # also here: the caller does not see the log
    except AubgError as err:
        if args.session and err.code != "already_playing":
            style = _style(args, args.session)
            _say_last(resume_words(args.session, None, style=style))
        _print(err.public())
        return 1
    # Also here: the caller sees this terminal, not the log.
    for line in _public_lines(args, args.model):
        print(f"aubg: {line}", file=sys.stderr, flush=True)
    logs = runs_root(args.runs_dir).resolve() / PLAY_LOGS
    logs.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=time.strftime("play-%Y%m%d-%H%M%S-"), suffix=".log", dir=logs
    )
    kwargs: dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":
        # Not DETACHED_PROCESS: a virtual environment's python.exe starts the real one,
        # which then opens a console window, and closing that window ends the game.
        kwargs = {
            "creationflags": subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
        }
    with os.fdopen(fd, "wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "aubg.cli", *argv],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, DETACHED_ENV: "1", "PYTHONIOENCODING": "utf-8"},
            **kwargs,
        )
    # Said before the watch: the caller may be ended within it, and the game goes on.
    print(
        f"aubg: started in the background (pid {proc.pid}); log: {name}",
        file=sys.stderr,
        flush=True,
    )
    try:
        code = proc.wait(timeout=DETACH_WATCH_S)
    except subprocess.TimeoutExpired:
        _print(
            {
                "ok": True,
                "detached": True,
                "pid": proc.pid,
                "log": name,
                "detail": "aubg play runs in the background until the game ends. "
                "Read the log for its session id and progress. To stop it: "
                f"{stop_command(proc.pid)}. The game goes on without it; "
                "aubg end <session id> ends the game.",
            }
        )
        return 0
    # stdout stays the one JSON object of any ``aubg play``: its last, unindented
    # ``{`` to the end; everything the process said before goes to stderr.
    said = Path(name).read_text("utf-8", errors="replace")
    start = said.rfind("\n{\n") + 1 or (0 if said.startswith("{\n") else len(said))
    try:
        answer = json.loads(said[start:])
    except ValueError:
        print(said, end="", file=sys.stderr)
    else:
        print(said[:start], end="", file=sys.stderr)
        _print(answer)
    return code


#: The adapters that keep a per-game agent trace (``--trace`` / ``--no-trace``).
TRACED_ADAPTERS = ("codex", "codex-lean", "claude-code", "antigravity")

#: The budgets an effort is declared as, by name (``custom`` needs a token budget).
_BUDGETS = tuple(b.value for b in ReasoningBudget if b is not ReasoningBudget.custom)


def _public_lines(args: argparse.Namespace, model: str | None) -> list[str]:
    """What ``aubg play`` says before a game is asked for: what of this run is
    shown publicly. Nothing waits for an answer, so an unattended run goes on."""
    note = cut_note(model)
    notice = play_notice(
        args.adapter,
        model,
        provider_reasoning=args.provider_reasoning,
        resumed=bool(args.session),
    )
    return [note, notice] if note and not args.session else [notice]


def _isolated(adapter: Any) -> bool:
    """Whether the adapter's agent runs under ``AUBG_AGENT_ISOLATION=required``."""
    from aubg.adapters.isolation import WRAPPER_SUFFIX

    wrapper = getattr(adapter, "harness_wrapper", None)
    return isinstance(wrapper, str) and wrapper.endswith(WRAPPER_SUFFIX)


def _default_label(model: str, style: str = "zero-shot") -> str:
    words = " + AUBG Harness" if style == "aubg" else " + aubg sample harness"
    return f"{model[: NAME_MAX - len(words)]}{words}"


def _note_model(args: argparse.Namespace) -> None:
    """Say when a resume plays with another model than the game's records name."""
    before = game_model(RunStore(args.session, args.runs_dir))
    # The records name a path by its last folder, as it was sent.
    if args.model and before and public_model(before) != public_model(args.model):
        print(
            f"aubg: resuming {args.session}: its records name the model {before}, and "
            f"this run uses {args.model}; the game stays declared as it was started",
            file=sys.stderr,
        )


def _note_effort(adapter: Any, args: argparse.Namespace) -> None:
    """Say on stderr when this run's effort is not what the game declares: the
    adapter sends no effort or the wire names none for it (low,
    medium, high, xhigh, max), although ``--effort`` was given; or the run
    resumes a game (``--session``), which keeps what its start declared."""
    from aubg.harness.loop import declared_budget

    effort = getattr(adapter, "effort", None)
    if args.session and effort is not None:
        print(
            f"aubg: resuming {args.session}: the game keeps the reasoning budget its"
            f" start declared; this run sends effort {effort}",
            file=sys.stderr,
        )
        return
    if not args.effort or declared_budget(adapter) is not None:
        return
    if effort is None:
        why = f"the {args.adapter} adapter does not send an effort"
    else:
        why = f"{args.effort!r} is not a wire reasoning budget ({', '.join(_BUDGETS)})"
    print(
        f"aubg: --effort {args.effort}: {why}; no reasoning budget declared",
        file=sys.stderr,
    )


#: Said before a game of ``openai-compat`` with ``--send-audio``.
SOUND_TO_A_SERVER = (
    "Sound goes to your model server with the pictures. Some servers and proxies then "
    "drop the picture without an error, and the game counts: aubg doctor --adapter "
    "openai-compat --send-audio with your --model and --compat-base-url checks it."
)
#: What ``--model`` names, for each adapter that plays with a model.
MODEL_WORDS = {
    "codex": "the Codex model id",
    "codex-lean": "the Codex model id",
    "claude-code": "the Claude model id",
    "antigravity": "the Antigravity model, for example gemini-4-neon",
    "openai-compat": "the model id your server serves",
}
#: The reasoning efforts a provider may know; a model takes some of them.
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: The adapters that send ``--effort`` as it is typed. ``claude-code`` and
#: ``antigravity`` refuse one of their own; the others send none.
EFFORT_AS_TYPED = ("openai", "anthropic", "codex", "codex-lean")
#: The adapters that use ``--compat-base-url``.
BASE_URL_ADAPTERS = ("openai-compat", "codex-lean")


def _model_missing(args: argparse.Namespace) -> bool:
    """No model name, or a stand-in for one, with an adapter that calls a model."""
    model = (args.model or "").strip().casefold()
    return args.adapter != "scripted" and (not model or model in NO_NAMES)


def _wrong_effort(args: argparse.Namespace) -> str | None:
    """Why ``--effort`` cannot be given with this adapter, or None."""
    if args.adapter in EFFORT_AS_TYPED and args.effort and args.effort not in EFFORTS:
        return f"--effort {args.effort!r} is not one of {', '.join(EFFORTS)}"
    return None


def _base_url_unused(args: argparse.Namespace) -> str | None:
    """Why ``--compat-base-url`` cannot be given with this adapter, or None."""
    if not args.compat_base_url or args.adapter in BASE_URL_ADAPTERS:
        return None
    return (
        f"--compat-base-url has no effect with --adapter {args.adapter}; it is "
        "the server address of openai-compat"
    )


def adapter_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """The adapter's options from ``aubg play``'s arguments (a bad combination
    exits with one line)."""
    if _model_missing(args):
        what = MODEL_WORDS.get(args.adapter, "the provider's model id")
        raise SystemExit(f"--adapter {args.adapter} needs --model ({what})")
    if wrong := _wrong_effort(args):
        raise SystemExit(wrong)
    if unused := _base_url_unused(args):
        raise SystemExit(unused)
    kwargs: dict[str, Any] = {"model": args.model or args.adapter}
    if args.effort:
        kwargs["effort"] = args.effort
    if args.compat_base_url:
        kwargs["base_url"] = args.compat_base_url
    if args.adapter in TRACED_ADAPTERS:
        kwargs["trace"] = args.trace
        kwargs["keep_harness_log"] = args.keep_harness_log
    elif args.keep_harness_log:
        raise SystemExit(
            "--keep-harness-log is a codex, codex-lean, claude-code and antigravity option"
        )
    if args.pass_env:
        if args.adapter not in TRACED_ADAPTERS:
            raise SystemExit(
                "--pass-env is a codex, codex-lean, claude-code and antigravity option"
            )
        kwargs["pass_env"] = tuple(args.pass_env)
    if args.web_search:
        raise SystemExit(
            "--web-search: web search is not allowed in ranked games, so aubg play "
            "keeps it off"
        )
    if args.read_deny or args.deny_path:
        if args.adapter not in ("codex", "codex-lean"):
            raise SystemExit("--read-deny and --deny-path are codex options")
        if args.deny_path and not args.read_deny:
            raise SystemExit("--deny-path needs --read-deny")
        for path in args.deny_path:
            if not os.path.exists(os.path.expanduser(path)):
                print(  # a script may name one that only some of its computers have
                    f"aubg: --deny-path {path!r} was not found, so it hides nothing",
                    file=sys.stderr,
                )
        kwargs.update(read_deny=args.read_deny, deny_paths=tuple(args.deny_path))
    if args.model_hears is not None:
        if args.adapter not in ("codex", "codex-lean"):
            raise SystemExit("--model-hears is a codex and codex-lean option")
        kwargs["model_hears"] = args.model_hears
    if args.web_search is False and args.adapter in ("codex", "codex-lean"):
        kwargs["web_search"] = False  # its default too; a caller may read it here
    if args.adapter == "openai-compat" and args.compat_billing == "api":
        # A paid router or provider: its usage is priced as an API call.
        kwargs.update(self_hosted=False, provider="openai-compat")
    if args.compat_max_tokens is not None:
        if args.adapter != "openai-compat":
            raise SystemExit("--compat-max-tokens is an openai-compat option")
        if args.compat_max_tokens < 1:
            raise SystemExit("--compat-max-tokens must be 1 or more")
        kwargs["max_tokens"] = args.compat_max_tokens
    return kwargs


def _folder(args: argparse.Namespace, sid: str) -> str | None:
    """The option that names the game's run folder, when this command began the game
    or found its records; None for a resume from another folder."""
    if args.session and not RunStore(sid, args.runs_dir).played_here():
        return None
    return folder_option(args.runs_dir)


def _resume_line(
    client: AubgClient,
    args: argparse.Namespace,
    sid: str,
    setting: Setting | None,
    folder: str | None = None,
    *,
    over: bool = False,
    opened: bool = True,
) -> str:
    """What a player whose ``aubg play`` stops early needs to know: the game goes
    on without it, it is over and where its result is, or the key was refused.
    *over*: the harness saw the end already, whatever the server answers now. Not
    *opened*: the id is only what ``--session`` says, so it may name no game."""
    from aubg.harness.loop import resume_words

    style = _style(args, sid)
    try:
        view = client.peek(sid)
    except AubgError as err:
        if err.status == 401:  # a resume with this key gets the same answer
            return (
                f"The server refused your key ({err.code}: {err.detail.rstrip('.')}). "
                f"This key cannot resume your game {sid}."
            )
        if err.status == 404 and not err.foreign and not opened:
            return f"Your key has no game {sid}. aubg me shows an open one as session."
        # The server's own 404: neither the game's end nor its cause is known.
        if err.status == 404 and not err.foreign and not over:
            return (
                f"The state of your game {sid} could not be read ({err.code}). Ask "
                f"again with: aubg result {sid}. If that finds no game either, write to "
                'us (the README\'s "Contact" part says where) and name this game.'
            )
        view = None
    except Exception:  # no answer: say what is known, never hide why play stopped
        view = None
    game_over = f"Your game is over. See its result with: aubg result {sid}"
    if view is None:
        if over:
            return game_over
        return resume_words(
            sid, None, setting, away_s=client.away_s, folder=folder, style=style
        )
    if view.state in (SessionState.done, SessionState.failed):
        return game_over
    if view.ending:
        return f"Your game is ending. Then see its result with: aubg result {sid}"
    return resume_words(
        sid,
        view.state,
        view.setting,
        view.rules,
        client.away_s,
        folder=folder,
        style=style,
    )


def _say_resume(
    client: AubgClient,
    args: argparse.Namespace,
    sid: str,
    setting: Setting | None,
    folder: str | None,
    *,
    over: bool = False,
) -> None:
    _say_last(_resume_line(client, args, sid, setting, folder, over=over))


def _say_last(line: str) -> None:
    try:
        print(f"aubg: {line}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # the terminal is gone (a hang-up): keep the exit as it is


def _resume_in_its_setting(client: AubgClient, args: argparse.Namespace) -> None:
    """Take the setting of the game ``--session`` names from the server, never from
    ``--setting``: a loop of the other setting cannot play the game. A session that
    cannot be read stops the command here, with the game and the current session
    untouched."""
    try:
        setting = client.session(args.session).setting
    except AubgError as err:
        if err.status != 404:  # 404: this key has no such game to resume
            _say_resume(client, args, args.session, None, _folder(args, args.session))
        raise
    if setting.value != args.setting:
        print(
            f"aubg: {args.session} is a {setting.value} game: resuming it as one",
            file=sys.stderr,
        )
        args.setting = setting.value


#: What a stop before the server's answer to the start leaves open.
START_UNKNOWN = (
    "This command stopped before it had a game id, so a game of yours may be open. "
    "aubg me shows it as session. Continue it in this folder with: aubg play --session "
    "<id> and the same options, or end it with: aubg end <id>. A game that is still "
    "waiting in the queue uses none of your games when you end it."
)
#: An ``aubg start`` that ended without the server's answer.
START_MAY_BE_OPEN = (
    "No answer came to this start, so a game of yours may be open. aubg me shows it as "
    "session, and the same aubg start gives its id while it is open."
)
#: ``aubg play`` declares this command's own harness, so a full entry is full for it.
ENTRY_FULL_HINT = (
    "aubg play always declares the harness aubg-sample-harness (with --harness-style "
    "aubg: aubg-harness), and it has no option for another name. This entry has all its "
    "games. Another --model, or another --effort that the adapter declares, is another "
    "entry. To play under a harness "
    "name of your own, play with your own harness: aubg start --model ... --harness ..."
)


def _say_unused(err: AubgError) -> None:
    """A start refused in maintenance: the server's sentence also says what it cost. Only
    here: the SDK and the MCP tools, whose answer a model reads, keep the server's words.
    Not after an earlier try that may have opened a game, nor a second time when the
    sentence says it already, as the load balancer's own may."""
    said = "was used" in err.detail
    if err.code == MAINTENANCE and not may_have_started(err) and not said:
        err.detail = f"{err.detail.rstrip('. ')}; no game was used"


#: How long before a window an Asynchronous start says it: longer than one such game.
REALTIME_NEAR = timedelta(hours=1)
#: A Synchronous game ends this long before the window.
STANDARD_ENDS_BEFORE = timedelta(minutes=5)


def _when(text: str | None) -> datetime | None:
    try:
        when = datetime.fromisoformat(text) if text else None
    except (TypeError, ValueError):
        return None
    return when if when is not None and when.tzinfo is not None else None


def maintenance_words(me: Me, settings: Sequence[str]) -> str | None:
    """What the maintenance means for a game of one of *settings* asked for now: that
    it is on, or that it starts before such a game may be over. None otherwise, and
    when the server cannot say."""
    m = me.maintenance
    if m is None:
        return None
    utc = "%Y-%m-%d %H:%M UTC"
    if m.active:
        until = _when(m.ends_at)
        return "Maintenance is on, and no new game starts. " + (
            f"New games open again at {until.astimezone(UTC):{utc}}."
            if until
            else "Its end is not known yet."
        )
    start, now = _when(m.next_start), _when(me.server_time) or datetime.now(UTC)
    if start is None or start <= now:
        return None
    left = start - now
    ends = []
    if (
        Setting.standard.value in settings
        and left <= timedelta(seconds=me.quota.wall_cap_s) + STANDARD_ENDS_BEFORE
    ):
        ends.append(
            "A Synchronous game that is still playing five minutes before it may be "
            "ended there, and counts as played."
        )
    if Setting.realtime.value in settings and left <= REALTIME_NEAR:
        ends.append(
            "An Asynchronous game that it cuts off does not count and can be rerun."
        )
    if not ends:
        return None
    minutes = max(1, round(left.total_seconds() / 60))
    about = f"{minutes} minute{'s' if minutes > 1 else ''}"
    if minutes >= 120:
        about = f"{minutes // 60} hours"
    said = [f"Maintenance starts at {start.astimezone(UTC):{utc}}, in about {about}."]
    if (again := _when(m.next_end)) is not None:
        said.append(f"New games open again at {again.astimezone(UTC):{utc}}.")
    return " ".join(said + ends)


@contextmanager
def _signals_stop() -> Iterator[None]:
    """A SIGTERM or SIGHUP during ``aubg play`` leaves as an exit (status 143 or 129),
    so the adapter is closed and the resume line printed. A second SIGTERM ends the
    process at once; a second hang-up (a closing terminal often sends two) does not.
    A signal the caller ignores, as ``nohup`` does, stays ignored."""
    if threading.current_thread() is not threading.main_thread():
        yield  # only the main thread may set a handler
        return
    before = {}

    def stop(number: int, frame: object) -> None:
        for sig in before:
            signal.signal(
                sig, signal.SIG_DFL if sig == signal.SIGTERM else signal.SIG_IGN
            )
        raise SystemExit(128 + number)

    for name in ("SIGTERM", "SIGHUP"):  # Windows has no SIGHUP
        sig = getattr(signal, name, None)
        if sig is not None and signal.getsignal(sig) != signal.SIG_IGN:
            before[sig] = signal.signal(sig, stop)
    try:
        yield
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler or signal.SIG_DFL)


@contextmanager
def _clean_up() -> Iterator[None]:
    """No stop cuts this short: not the second of two quick presses of Ctrl-C, and not a
    terminate signal or a hang-up after one. The exit such a signal asks for comes at the
    end; when an error leaves the command already, that error goes on instead."""
    from aubg.harness.stop import exits_wait, quick_presses_wait

    leaving: list[SystemExit] = []
    with quick_presses_wait(), exits_wait(leaving.append):
        yield
    if leaving and sys.exception() is None:
        raise leaving[0]


def _check_before_a_game(adapter: Any) -> None:
    """What ``aubg play`` and ``aubg doctor --adapter`` both check of an adapter."""
    from aubg.adapters.tool_socket import check_tool_socket

    preflight = getattr(adapter, "preflight", None)
    if callable(preflight):
        preflight()
    check_tool_socket(adapter)


def _no_such_model(adapter: Any, model: str | None) -> str | None:
    """What to tell the player when the provider answers that it has no such model."""
    missing = getattr(adapter, "model_missing", None)
    if not ((model or "").strip() and callable(missing) and missing()):
        return None
    return (
        f"The provider answers that it has no model {model!r}, or none that your account "
        "may use. Check the name: with a wrong one, a game ends at its first model call. "
        "If you use a gateway, it may give this answer for a model that works."
    )


def _play(
    client: AubgClient,
    args: argparse.Namespace,
    waiting: list[str] | None = None,
    *,
    lean_route: LeanRoute | None = None,
) -> int:
    """``waiting`` holds the game ``--session`` names while this command has neither
    taken it nor said what becomes of it: an error meanwhile (a missing key, program
    or sign-in) leaves it running, so :func:`cmd_play` says that."""
    waiting = [] if waiting is None else waiting
    from aubg.adapters import AdapterError, agent_trace, get_adapter
    from aubg.harness import HarnessConfig, HarnessCrashed, run_session
    from aubg.harness.loop import (
        NO_SOUND,
        refused_where,
        resume_limit,
        sound_refused,
    )
    from aubg.harness.result import result_unread

    agent_trace.prune()

    kwargs = adapter_kwargs(args)
    if lean_route is not None:
        kwargs["lean_route"] = lean_route
    try:
        adapter = get_adapter(args.adapter, **kwargs)
    except AdapterError as err:  # a missing login or a bad option: one line
        raise SystemExit(f"aubg: --adapter {args.adapter}: {err}") from err
    held = ExitStack()  # the lock of the game this command plays
    # Every exit once the adapter exists (a refused setting, a bad option,
    # the game itself) closes it, which removes its per-game folders.
    try:
        if args.session:
            waiting.clear()  # these three say it themselves, or another play has it
            _resume_in_its_setting(client, args)
            held.enter_context(play_lock(RunStore(args.session, args.runs_dir)))
            _check_runs_dir(args, client)
            waiting.append(args.session)
            _keep_the_harness(args)
            _note_model(args)
        _check_lessons(args)
        prices = _read_prices(args.prices)
        if args.harness_style == "aubg":
            from aubg.harness.aubg_harness.loop import prepare

            prepare(adapter)
        _note_effort(adapter, args)
        where = refused_where(adapter, Setting(args.setting), args.harness_style)
        if where is not None:
            # Before the region probe and before any game is requested.
            raise AdapterError(f"the {adapter.name} adapter cannot play {where}")
        if sound_refused(adapter, Setting(args.setting), args.send_audio):
            raise AdapterError(NO_SOUND.format(adapter.name))
        _check_before_a_game(adapter)  # also before any game is requested
        if _isolated(adapter):
            report("The agent runs isolated.")
        elif no_sandbox := getattr(adapter, "no_sandbox", None):
            report(no_sandbox)
        if args.send_audio and args.adapter == "openai-compat":
            report(SOUND_TO_A_SERVER)
        if args.adapter in TRACED_ADAPTERS:  # so nobody takes it for a fault
            report("The agent's web search is off: it is not allowed in ranked games.")
        if notice := getattr(adapter, "notice", None):
            report("%s", notice)
        # Not for a resumed game: it saves nothing there, and the question takes time.
        if not args.session and (no_model := _no_such_model(adapter, args.model)):
            report("%s", no_model)
        if args.harness_style == "aubg" and not args.session:
            from aubg.harness.aubg_harness.loop import trial

            trial(adapter)
        report(
            "The first frame takes minutes, and longer while every game machine is "
            "busy: your place in the queue is shown here. Keep this process running until "
            "the game ends, and keep the computer awake: plugged in, with its lid open."
        )
        if not os.environ.get(DETACHED_ENV):
            report(
                "Keep this window open. If a coding agent started this, or the window "
                "may close, use aubg play --detach."
            )
        for line in _public_lines(args, adapter.model):
            report("%s", line)
        cfg = HarnessConfig(
            label=args.label
            or _default_label(public_model(adapter.model), args.harness_style),
            provider_reasoning=args.provider_reasoning,
            trace=args.trace,
            track=Track(args.track),
            session_id=args.session,
            max_acts=args.max_acts,
            send_audio=args.send_audio,
            style=args.harness_style,
            send_sheet=args.send_sheet,
            step_frames=args.step_frames,
            lessons_path=args.lessons,
            runs_root=args.runs_dir,
            prices=prices,
            setting=Setting(args.setting),
            region=args.region,
            skip_stream_check=args.skip_stream_check,
        )
        if args.model_timeout is not None:
            cfg.realtime_turn_timeout_s = args.model_timeout
        if args.fresh_at_tokens is not None:
            cfg.fresh_at_tokens = args.fresh_at_tokens
        opened: list[str] = []
        left_open: str | None = None

        def on_session(sid: str) -> None:
            opened.append(sid)
            waiting.clear()
            limit = resume_limit(cfg.setting)
            if not args.session:
                style = args.harness_style
                note_declared(
                    sid, args.model, args.runs_dir, style=style, plays=_plays(style)
                )
                held.enter_context(play_lock(RunStore(sid, args.runs_dir)))
                limit = f"While it waits it has no time limit. Once it plays: {limit}"
            again = [w for w in (sid, style_option(args.harness_style)) if w]
            if (folder := _folder(args, sid)) is not None:
                again.append(folder)
            # Said at the start too: nothing can be said when the process is killed.
            report(
                "Your game is %s. If this command stops, the game goes on without "
                "you. Continue with: aubg play --session %s and the same options. %s",
                sid,
                " ".join(again),
                limit,
            )
            report("To watch it: aubg watch %s %s", sid, folder_option(args.runs_dir))

        cfg.on_session = on_session
        if not args.session:
            still.refuse_start(_player(args))
            _check_runs_dir(args)
            try:
                me = client.me()
                if (newer := newer_client(me.client_latest)) is not None:
                    report("%s", newer)
                if args.setting == Setting.standard.value:
                    cfg.usual_wall_cap_s = me.quota.wall_cap_s
                if (near := maintenance_words(me, [args.setting])) is not None:
                    report("%s", near)
            except AubgError as err:
                if err.proxy_login:  # the start would ask the proxy again
                    raise
                # Else the start itself says what is wrong.
        try:
            summary = run_session(client, adapter, cfg)
        except KeyboardInterrupt as stop:
            # A note comes after the traceback, so it is the last line shown.
            if opened:
                sid = opened[0]
                over = result_unread(stop)
                with _clean_up():
                    folder = _folder(args, sid)
                    line = _resume_line(
                        client, args, sid, cfg.setting, folder, over=over
                    )
                stop.add_note(line)
            elif not args.session:
                stop.add_note(START_UNKNOWN)
            raise
        except SystemExit as stop:  # SIGTERM or SIGHUP
            if opened:
                sid = opened[0]
                over = result_unread(stop)
                _say_resume(
                    client, args, sid, cfg.setting, _folder(args, sid), over=over
                )
            elif not args.session:
                _say_last(START_UNKNOWN)
            raise
        except HarnessCrashed as crashed:
            summary = crashed.summary
            if summary.crash is None:  # a lost network: the game was left open
                sid = summary.session_id
                folder = _folder(args, sid)
                left_open = _resume_line(client, args, sid, cfg.setting, folder)
            # The report that left this machine is masked; the full error stays here.
            elif crashed.__cause__ is not None:
                traceback.print_exception(crashed.__cause__, file=sys.stderr)
        except Exception as err:
            if opened:
                sid = opened[0]
                over = result_unread(err)
                _say_resume(
                    client, args, sid, cfg.setting, _folder(args, sid), over=over
                )
            elif isinstance(err, AubgError) and err.code == "entry_full":
                err.hint = ENTRY_FULL_HINT
            elif not args.session and isinstance(err, AubgError):
                if may_have_started(err):
                    _say_last(START_UNKNOWN)
                _say_unused(err)
            raise
        else:
            # A closed stream leaves the loop without a result.
            if summary.result is None:
                sid = summary.session_id
                _say_resume(client, args, sid, cfg.setting, _folder(args, sid))
    finally:
        with _clean_up():
            held.close()
            # An adapter that runs a process of its own (codex, claude-code,
            # antigravity) stops it here.
            close = getattr(adapter, "close", None)
            if callable(close):
                close()
    restarts = getattr(adapter, "restarts", None)
    if summary.agent_restarts is None and isinstance(restarts, int):
        summary.agent_restarts = restarts  # a game the harness did not finish
    out: dict[str, Any] = {
        "session_id": summary.session_id,
        "setting": summary.setting.value,
        "acts": summary.acts,
        "fallbacks": summary.fallbacks,
        "refusals": summary.refusals,
        "missed": summary.missed,
        "errors": summary.errors,
        "result": summary.result.model_dump(mode="json") if summary.result else None,
    }
    if summary.setting == Setting.realtime:
        # An act sent over a slow line can arrive after the game: the server's count says
        # how many it took, in the whole game. Without that count both are the sent ones.
        out["acts_sent"] = summary.acts
        if summary.latency is not None:
            out["acts"] = summary.latency.acts
        out["latency"] = (
            summary.latency.model_dump(mode="json") if summary.latency else None
        )
        out["stream"] = summary.stream
    out["agent_failed"] = summary.agent_failed
    out["model_limits"] = summary.model_limits
    if summary.usage is not None:
        out["usage"] = summary.usage
    if summary.agent_restarts is not None:
        out["agent_restarts"] = summary.agent_restarts
    recovered = getattr(adapter, "recovered", None)
    if isinstance(recovered, dict):
        out["agent_recovered"] = recovered
    rerouted = getattr(adapter, "model_rerouted", None)
    if isinstance(rerouted, list):
        out["model_rerouted"] = rerouted or summary.model_rerouted
    if isinstance(getattr(adapter, "compactions", None), dict):
        out["compactions"] = summary.compactions
    if isinstance(getattr(adapter, "rules_early", None), dict):
        out["rules_early"] = summary.rules_early
    if summary.crash is not None:
        out["crash"] = summary.crash
    if summary.lost is not None:
        out["lost"] = summary.lost
    if summary.gave_up is not None:
        out["gave_up"] = summary.gave_up
    why_no_act = ""
    if summary.last_call_failed is not None:
        out["last_call_failed"] = summary.last_call_failed
        why_no_act = f" The last model call failed: {summary.last_call_failed}."
    slow = still.slow_words(summary.never_in_time_s)
    ended_elsewhere = (
        summary.result is not None
        and summary.result.reason == EndReason.participant_end
        and summary.session_id not in client.ends_sent
    )
    if ended_elsewhere:
        out["ended_elsewhere"] = ENDED_ELSEWHERE
    wait_written()
    _print(out)
    _say_page(client, summary.result)
    given_back = summary.result is not None and summary.result.reason in NEXT_PLACE
    if given_back and summary.result is not None:
        _say_settled(summary.result, just_now=True)
    if (away := stream_words(summary.stream)) is not None:
        print(f"aubg: {away}", file=sys.stderr)
    if (moved := env_moved(summary.result, args.runs_dir)) is not None:
        print(f"aubg: {moved}", file=sys.stderr)
    if summary.crash is not None:
        # The harness crashed and ended the game with a crash report.
        print(f"aubg: {summary.crash}", file=sys.stderr)
        if summary.lost is not None:
            print(f"aubg: {still.next_words(_player(args))}", file=sys.stderr)
        return 1
    if left_open is not None:
        print(
            f"aubg: The network was lost for too long ({summary.gave_up}).",
            file=sys.stderr,
        )
        print(f"aubg: {left_open}", file=sys.stderr)  # the last line: what to do now
        return 1
    # Nothing was played and something went wrong (for example a session that came
    # back in the wrong setting), or the agent could not play on and the game was
    # ended: a script must not read that as a played game.
    if summary.agent_failed and summary.lost is None:
        if summary.last_call_failed is not None:  # said before the JSON, too
            print(
                f"aubg: Your agent could not play on.{why_no_act}",
                file=sys.stderr,
            )
        return 1
    if summary.lost is not None:
        print(
            f"aubg: {summary.lost}.{why_no_act} {still.next_words(_player(args))}",
            file=sys.stderr,
        )
        return 1
    if summary.gave_up is not None:
        print(
            f"aubg: This command stopped before the game was over ({summary.gave_up}).",
            file=sys.stderr,
        )
        return 1
    if given_back:
        return EXIT_GIVEN_BACK
    if summary.result is not None and still.agent_stopped(summary.result.reason):
        print(
            "aubg: Your agent stopped answering before the game was over: too many "
            "missed decisions in a row ended it (agent_timeout). The game counts."
            + why_no_act
            + (f" {slow}" if slow else ""),
            file=sys.stderr,
        )
        return 1
    if slow:  # the game ended in another way before too many misses did
        print(f"aubg: {slow}", file=sys.stderr)
    if ended_elsewhere:
        print(f"aubg: {ENDED_ELSEWHERE}", file=sys.stderr)
        return 1
    if summary.result is not None and summary.result.reason == EndReason.wall_cap:
        print(f"aubg: {TIME_LIMIT}", file=sys.stderr)
    return 1 if summary.errors and not summary.acts else 0


def _open_page(url: str) -> None:
    import webbrowser

    if not webbrowser.open(url):
        print(f"aubg: no browser opened here. Open {url} yourself.", file=sys.stderr)


def cmd_watch(client: AubgClient, args: argparse.Namespace) -> int:
    from aubg.watch import StateSource, WatchServer

    sid = _session(args)
    source = StateSource(
        client,
        sid,
        RunStore(sid, args.runs_dir),
        not_found_hint=lambda: _other_region(client, args),
    )
    try:
        server = WatchServer(source, port=args.port)
    except OSError as err:
        raise SystemExit(f"aubg: cannot listen on port {args.port}: {err}") from err
    _print({"session_id": sid, "url": server.url})
    sys.stdout.flush()
    if args.open:
        # Beside the server, not before it: a text browser (w3m) stays until it is
        # closed, and waits for the page that only ``serve_forever`` sends.
        threading.Thread(target=_open_page, args=(server.url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_regions(args: argparse.Namespace, http: Any = None) -> int:
    from aubg.regions import RegionConfigError, measure, nearest, ping_urls

    try:
        urls = ping_urls(args.ping_url)
    except RegionConfigError as err:
        _print({"ok": False, "detail": str(err)})
        return 1
    if not urls:
        _print(
            {
                "regions": {},
                "detail": "no region ping URLs configured, and you need none: a key "
                "plays in its own region, at the address it came with. `aubg doctor` "
                "shows your round trip to it (round_trip_s). To time other addresses, "
                "pass --ping-url REGION=URL.",
            }
        )
        return 0
    try:
        results = measure(urls, samples=args.samples, http=http)
    except ValueError as err:  # a proxy setting the client cannot use
        raise SystemExit(f"aubg: {err}") from None
    _print({"regions": results, "nearest": nearest(results)})
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from aubg.mcp.server import main as mcp_main

    return mcp_main([], base_url=args.base_url, runs_root=args.runs_dir)


def _module_present(name: str) -> bool:
    try:
        import_module(name)
    except ImportError:
        return False
    return True


def _websockets_refused() -> str | None:
    """Why an Asynchronous start refuses the installed websockets, or None."""
    from aubg.realtime import _require_websockets

    try:
        _require_websockets()
    except RealtimeUnavailable as err:
        return str(err)
    return None


#: What to do about each setting ``aubg doctor`` finds missing.
DOCTOR_STEPS = (
    (
        "base_url_set",
        "Set AUBG_BASE_URL to the API address that came with your key, path included "
        "(it ends in /v0).",
    ),
    (
        "api_key_set",
        'Set AUBG_API_KEY to your key. No key yet? The README\'s "Taking part" '
        "section says how to get one.",
    ),
)


def cmd_doctor(args: argparse.Namespace, factory: ClientFactory) -> int:
    extras = {k: _module_present(v) for k, v in OPTIONAL_MODULES.items()}
    too_old = _websockets_refused() if extras[WEBSOCKETS] else None
    if too_old is not None:
        extras[WEBSOCKETS] = False
    report: dict[str, Any] = {
        "aubg": __version__,
        "wire_version": WIRE_VERSION,
        "python": platform.python_version(),
        "extras": extras,
        "base_url_set": bool(args.base_url or env_setting("AUBG_BASE_URL")),
        "api_key_set": bool(env_setting("AUBG_API_KEY")),
    }
    if too_old is not None:
        report["realtime"] = too_old
    ok = report["base_url_set"] and report["api_key_set"]
    if not ok:
        report["next"] = [step for is_set, step in DOCTOR_STEPS if not report[is_set]]
    if ok:
        client = factory(args)
        report["address"] = _address(client)
        t0 = time.monotonic()
        try:
            me = client.me()
        except AubgError as err:
            report["me"] = {
                k: v for k, v in _said(err, client).items() if k != "status"
            }
            ok = False
        else:
            report["round_trip_s"] = round(time.monotonic() - t0, 3)
            report["me"] = {
                "ok": True,
                "region": me.region.value if me.region else None,
                "name": me.name,
                "key_id": me.key_id,
                "games_left": me.quota.games_left,
                "settings": me.quota.settings,
                "expires_at": me.quota.expires_at,
                "open_session": me.session.session_id if me.session else None,
                "server_wire_version": me.wire_version,
                # Any other number is a breaking change; a newer one is not "at least".
                "wire_compatible": parse_wire_version(me.wire_version)
                == parse_wire_version(WIRE_VERSION),
            }
            if at_least(me.wire_version) and not report["me"]["wire_compatible"]:
                ok = report["me"]["ok"] = False
                report["me"]["detail"] = (
                    "The server speaks a newer version of the API than this client. "
                    'Update the client before you play (README, "Updating").'
                )
            if me.server_time:
                try:
                    st = datetime.fromisoformat(me.server_time.replace("Z", "+00:00"))
                    skew = (datetime.now(UTC) - st).total_seconds()
                    report["me"]["clock_skew_s"] = round(skew, 1)
                    if (remark := network.clock_remark(skew)) is not None:
                        report["me"]["clock"] = remark
                except ValueError:
                    pass
            if (newer := newer_client(me.client_latest)) is not None:
                report["update"] = f"{newer} {HOW_TO_UPDATE}"
            every = [s.value for s in Setting]
            if (near := maintenance_words(me, every)) is not None:
                report["maintenance"] = near
        finally:
            client.close()
    report["runs_dir"] = _check_folder(args.runs_dir)
    ok = ok and report["runs_dir"]["ok"]
    report["play"] = _check_play()
    ok = ok and report["play"]["ok"]
    settings = report.get("me", {}).get("settings") or ()
    if Setting.realtime.value in settings:
        # Said here, not by the first ``aubg play --setting realtime``. A key that
        # may also play Synchronous games is fine without these packages.
        report["asynchronous"] = _check_asynchronous()
        ok = ok and (report["asynchronous"]["ok"] or len(settings) > 1)
    if args.adapter:
        report["adapter"] = _check_adapter(args)
        if _model_missing(args):
            report["adapter"]["model"] = (
                "Not given, so it is not checked; aubg play needs --model with this "
                "adapter."
            )
        ok = ok and report["adapter"]["ok"]
    elif args.send_audio:
        report["sound"] = {
            "ok": False,
            "detail": "This check calls your model: add --adapter and --model.",
        }
        ok = False
    if report.get("me", {}).get("ok") and _module_present("websockets"):
        # After the adapter's checks, as in a game. It does not change the status:
        # a Synchronous game, the default, needs no stream.
        report["stream"] = network.stream_report(client)
    # Without --model, the doctor speaks for every model of the key.
    key = env_setting("AUBG_API_KEY")
    player = still.Player(args.runs_dir, key, args.model or None)
    if (why := still.read_mark(player)) is not None:
        report["last_play"] = why
        if still.fault_stays(player) and not args.next_game:
            report["next_game"] = still.next_words(player)
            ok = False
        if ok:  # the person saw it: the next game may be asked for
            still.clear_mark(player, forget=args.next_game)
    _print(report)
    return 0 if ok else 1


def _check_folder(root: str | None) -> dict[str, Any]:
    """The runs folder: where it is, whether it can be written, and the free space. A
    folder this check had to make is taken away again."""
    base = runs_root(root).resolve()
    made: list[Path] = []
    out: dict[str, Any] = {"ok": True, "path": str(base)}
    try:
        made = [p for p in (base, *base.parents) if not p.exists()]
        check_writable(root)
        with suppress(OSError):
            out["free_gb"] = round(shutil.disk_usage(base).free / 1e9, 1)
    except OSError as err:
        out.update(ok=False, detail=str(err))
    finally:
        for folder in made:
            with suppress(OSError):
                folder.rmdir()
    return out


#: What ``aubg play`` loads whatever the adapter, the parts it loads late included.
PLAY_MODULES = (
    "aubg.adapters.agent_trace",
    "aubg.adapters.tool_socket",
    "aubg.adapters.windows",
    "aubg.harness.aubg_harness.loop",
    "aubg.harness.crash",
    "aubg.harness.realtime",
    "aubg.harness.realtime_tools",
    "aubg.harness.tool_loop",
    "aubg.realtime_audio",
    "aubg.regions",
    "aubg.trace",
    "aubg.usage",
)


def _check_play() -> dict[str, Any]:
    """Load what a game loads: a part that cannot load on this machine is said here,
    not by the first ``aubg play``."""
    for name in PLAY_MODULES:
        try:
            import_module(name)
        except Exception as err:
            return {"ok": False, "detail": f"{name}: {type(err).__name__}: {err}"}
    return {"ok": True}


def _check_asynchronous() -> dict[str, Any]:
    """The packages an Asynchronous game needs, as ``aubg play`` checks them."""
    from aubg.realtime import RealtimeUnavailable, _require_websockets
    from aubg.video import VideoDecoder, VideoUnavailable

    try:
        _require_websockets()
        VideoDecoder()
    except (RealtimeUnavailable, VideoUnavailable) as err:
        return {"ok": False, "detail": str(err)}
    return {"ok": True}


#: Nothing is asked of such a server: not every one has a model list.
NOT_ASKED = (
    "The model's server was not asked anything. Check yourself that it runs at this "
    "address, that the model takes pictures, and that the server returns tool calls "
    "(--harness-style json needs none)."
)


def _check_adapter(args: argparse.Namespace) -> dict[str, Any]:
    """What ``aubg play`` checks of an adapter before it asks for a game, and whether
    the provider knows the model's name. Only ``--send-audio`` calls the model."""
    from aubg.adapters import AdapterError, get_adapter
    from aubg.adapters.system_certs import missing as missing_certs

    if unused := _base_url_unused(args):
        return {"ok": False, "name": args.adapter, "detail": unused}
    if wrong := _wrong_effort(args):
        return {"ok": False, "name": args.adapter, "detail": wrong}
    kwargs: dict[str, Any] = {"model": args.model or args.adapter}
    if args.effort:
        kwargs["effort"] = args.effort
    if args.compat_base_url:
        kwargs["base_url"] = args.compat_base_url
    out: dict[str, Any] = {"ok": True, "name": args.adapter}
    try:
        network.check_proxies()  # a provider's own package may repeat a bad one's password
        adapter = get_adapter(args.adapter, **kwargs)
        try:
            if not args.effort and hasattr(adapter, "any_effort"):
                adapter.any_effort = True  # aubg play may be given another one
            _check_before_a_game(adapter)
            if _isolated(adapter):
                out["isolated"] = True
            elif no_sandbox := getattr(adapter, "no_sandbox", None):
                out["no_sandbox"] = no_sandbox
            if args.send_audio:
                out["sound"] = _check_sound(adapter, args)
                out["ok"] = out["sound"]["ok"]
            if login := getattr(adapter, "login", None):
                out["login"] = login
            notes = (
                getattr(adapter, "notice", None),
                NOT_ASKED
                if args.adapter == "openai-compat" and not args.send_audio
                else None,
                missing_certs(args.adapter),
            )
            if note := " ".join(n for n in notes if n):
                out["note"] = note
            if no_model := _no_such_model(adapter, args.model):
                out["model"] = no_model
        finally:
            close = getattr(adapter, "close", None)
            if callable(close):
                close()
    except AdapterError as err:
        return {"ok": False, "name": args.adapter, "detail": str(err)}
    except Exception as err:  # it does not load here: play would stop on it too
        said = f"{type(err).__name__}: {err}"
        return {"ok": False, "name": args.adapter, "detail": said}
    return out


def _check_sound(adapter: Any, args: argparse.Namespace) -> dict[str, Any]:
    """``aubg doctor --send-audio``: the one check that calls the model."""
    from aubg.adapters.sound_try import try_sound
    from aubg.harness.loop import NO_SOUND, sound_refused

    if sound_refused(adapter, Setting.standard, True):
        return {"ok": False, "detail": NO_SOUND.format(args.adapter)}
    if not getattr(adapter, "accepts_audio", False):
        return {"ok": True, "detail": "Not tried: this agent gets sound as files."}
    if "sound_refused" in getattr(adapter, "recovered", {}):
        said = (
            "Not tried: if the model refuses the sound, this agent goes on with files."
        )
        return {"ok": True, "detail": said}
    if not (args.model or "").strip():
        return {"ok": False, "detail": "This check calls your model: add --model."}
    return try_sound(adapter)


def cmd_model_view(args: argparse.Namespace) -> int:
    """``aubg model-view upload|delete``: the board host, not the API."""
    from aubg.model_view import BoardClient, ModelViewError

    board = args.board_url or env_setting("AUBG_BOARD_URL")
    key = env_setting("AUBG_API_KEY")
    if not board:
        raise SystemExit("aubg: set AUBG_BOARD_URL or pass --board-url")
    if not key:
        raise SystemExit(_step("api_key_set"))
    sid = _session(args)
    try:
        client = BoardClient(board, key)
    except ValueError as err:  # a proxy setting the client cannot use
        raise SystemExit(f"aubg: {err}") from None
    try:
        if args.model_view_command == "upload":
            got = client.upload(sid, Path(args.bundle), wait_s=args.wait_s)
        else:
            got = client.delete(sid)
    except ModelViewError as err:
        _print(err.public())
        return 1
    finally:
        client.close()
    _print({"ok": True, **got})
    return 0


# ----------------------------------------------------------------------- parser


def _adapter_name(value: str) -> str:
    if value not in ADAPTER_NAMES:
        choices = ", ".join(PUBLIC_ADAPTER_NAMES)
        raise argparse.ArgumentTypeError(
            f"unknown adapter {value!r}; choose from {choices}"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="aubg", description=__doc__.splitlines()[0])
    p.add_argument("--version", action="version", version=f"aubg {__version__}")
    p.add_argument("--base-url", default=None, help="API base URL (or AUBG_BASE_URL)")
    p.add_argument("--runs-dir", default=None, help="run directory (or AUBG_RUNS_DIR)")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "me", help="your key's name, quota and open games (not the ended ones)"
    )

    s = sub.add_parser(
        "start",
        help="start a match (or rejoin the open one); while your game machine "
        f"starts, it exits {EXIT_WAKING} within about 45 s: run it again",
    )
    s.add_argument(
        "--label",
        required=True,
        help=f'"model + harness", never a person\'s name. {LABEL_NOTICE}',
    )
    s.add_argument("--token", default=None, help="client token; reuse to rejoin")
    s.add_argument(
        "--track",
        default="t1",
        choices=[t.value for t in Track],
        help="keep the default. t1 is the Synchronous and the Asynchronous track, chosen "
        "with --setting; t2 is the Ladder (not open to participants yet)",
    )
    s.add_argument(
        "--model",
        default=None,
        type=_public_name,
        help="the model, as its provider names it; give --harness too. "
        f"{PUBLIC_NAME_NOTICE}",
    )
    s.add_argument("--provider", default=None)
    s.add_argument(
        "--harness",
        default=None,
        type=_public_name,
        help=f"your harness's name; give --model too. {PUBLIC_NAME_NOTICE}",
    )
    s.add_argument(
        "--harness-version",
        default=None,
        type=_harness_version,
        help="your harness build (a hash or version). Every version counts toward the "
        "same leaderboard entry; a rank needs a version in every game. "
        f"{PUBLIC_NAME_NOTICE}",
    )
    s.add_argument(
        "--reasoning-budget",
        default=None,
        choices=[b.value for b in ReasoningBudget if b is not ReasoningBudget.custom],
    )
    _add_setting_args(s)

    for name, helptext in (
        ("status", "a session's state and rules"),
        ("end", "end the match now"),
    ):
        c = sub.add_parser(name, help=helptext)
        c.add_argument("session", nargs="?", type=_session_id)

    r = sub.add_parser(
        "result", help="the result of an ended match, or your own games so far"
    )
    r.add_argument(
        "sessions",
        nargs="*",
        type=_session_id,
        metavar="session",
        help="default: the current session; two or more print your means over them",
    )
    r.add_argument(
        "--all",
        action="store_true",
        help="every game in the run folders of this computer: the means of your own "
        "counted games so far (not a ranking). There is no list of the games you "
        "played elsewhere, and results need a key that has not expired",
    )

    o = sub.add_parser("observe", help="wait for the frame needing a decision")
    o.add_argument("session", nargs="?", type=_session_id)
    o.add_argument("--wait", type=float, default=60.0)
    o.add_argument("--jpeg", action="store_true", help="also save a JPEG copy")

    a = sub.add_parser("act", help="send an action chunk")
    a.add_argument("session", nargs="?", type=_session_id)
    a.add_argument("--obs-id", required=True)
    a.add_argument("--reasoning", default="", help="optional; may be empty")
    a.add_argument("--chunk", required=True, help="JSON array, or @file.json")
    a.add_argument("--reasoning-kind", choices=[k.value for k in ReasoningKind])
    a.add_argument("--wait", type=float, default=None)

    f = sub.add_parser("frames", help="download frames of the last played chunk")
    f.add_argument("session", nargs="?", type=_session_id)
    f.add_argument(
        "--which", default="both", choices=["sheet", "last", "both", "steps"]
    )
    f.add_argument("--steps", type=int, nargs="*")

    pl = sub.add_parser("play", help="play a match with one of the client's harnesses")
    pl.add_argument(
        "--adapter",
        required=True,
        type=_adapter_name,
        metavar="{" + ",".join(PUBLIC_ADAPTER_NAMES) + "}",
    )
    pl.add_argument(
        "--yes",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    pl.add_argument(
        "--model",
        default=None,
        type=_public_name,
        help=f"the provider's model id. {PUBLIC_NAME_NOTICE}",
    )
    pl.add_argument(
        "--effort",
        default=None,
        help="reasoning effort, if the adapter sends one (default medium): "
        + ", ".join(EFFORTS),
    )
    pl.add_argument(
        "--label",
        default=None,
        type=_public_name,
        help='"model + harness" (default "<model> + aubg sample harness", or "<model> + '
        'AUBG Harness"), never '
        f"a person's name. {LABEL_NOTICE}",
    )
    pl.add_argument(
        "--track",
        default="t1",
        choices=[t.value for t in Track],
        help="keep the default. t1 is the Synchronous and the Asynchronous track, chosen "
        "with --setting; t2 is the Ladder (not open to participants yet)",
    )
    pl.add_argument(
        "--session",
        default=None,
        type=_session_id,
        help="resume this session, in its own setting (--setting is not needed)",
    )
    pl.add_argument(
        "--detach",
        action="store_true",
        help="play in the background with a log file and return at once: use it when "
        "a coding agent's shell, which may stop a long command, starts the game",
    )
    pl.add_argument(
        "--detach-in-sandbox",
        action="store_true",
        help="with --detach: start the game also in a bwrap sandbox that may end it "
        "with the command. Use it only if you know that programs go on there",
    )
    pl.add_argument(
        "--max-acts",
        type=_max_acts,
        default=None,
        help="end the match after this many acts (1 or more; by default the "
        "match runs to its own end); the game then counts as played",
    )
    pl.add_argument(
        "--step-frames",
        default="all",
        choices=["sheet_last", "all"],
        help="all (default) enables the zero-shot frames tool for the last act. "
        "sheet_last omits intermediate frames",
    )
    pl.add_argument(
        "--send-sheet",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="the last chunk's contact sheet to the model (json: on by default; "
        "zero-shot: off by default)",
    )
    pl.add_argument(
        "--send-audio",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="sound to the model (zero-shot: on by default where the provider "
        "takes sound; openai-compat, json and Asynchronous: off by default; "
        "refused with openai and anthropic, which send none)",
    )
    pl.add_argument(
        "--model-hears",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="codex, codex-lean: your model understands sound itself, so it gets each "
        "act's sound beside the picture in place of a file (on by default for the "
        "models in aubg/adapters/model_needs.py; an Asynchronous game needs "
        "--send-audio too)",
    )
    pl.add_argument(
        "--harness-style",
        default="zero-shot",
        choices=["zero-shot", "json", "aubg"],
        help="Synchronous: zero-shot (tools, one conversation; default), json "
        "(one JSON answer per decision with a notes file) or aubg (AUBG Harness: with "
        "advice on how to play and lessons from earlier matches; openai, anthropic and "
        "gemini)",
    )
    pl.add_argument(
        "--lessons",
        default=None,
        metavar="FILE",
        help="zero-shot: put this file's text (your notes from earlier matches, "
        "at most 8 KB) after the rules; the version name says lessons",
    )
    pl.add_argument(
        "--skip-stream-check",
        action="store_true",
        help="Asynchronous: ask for the game without trying first whether your network "
        "lets its stream through (a game whose stream never opens still counts)",
    )
    pl.add_argument("--prices", default=None, help="price table JSON (see aubg.usage)")
    pl.add_argument(
        "--compat-base-url",
        default=None,
        help="openai-compat: your server's address, up to /v1",
    )
    pl.add_argument(
        "--compat-billing",
        choices=["self_hosted", "api"],
        default="self_hosted",
        help="openai-compat: self_hosted (your own server, no API price; default) "
        "or api (a paid router or provider, priced at its list price)",
    )
    pl.add_argument(
        "--compat-max-tokens",
        type=int,
        default=None,
        help="openai-compat: the most tokens in one answer, thinking included "
        "(default 4096)",
    )
    pl.add_argument(
        "--model-timeout",
        type=_seconds,
        default=None,
        help="Asynchronous: seconds one decision may take across all of its model "
        "calls and their retries (default 110)",
    )
    pl.add_argument(
        "--fresh-at-tokens",
        type=_tokens,
        default=None,
        metavar="N",
        help="Asynchronous, with codex, codex-lean or claude-code: once an answer has "
        "read N input tokens, the agent goes on in a fresh conversation that was "
        "prepared meanwhile (default 40000; 0: it keeps one conversation for the whole "
        "match)",
    )
    pl.add_argument(
        NO_PROVIDER_REASONING,
        dest="provider_reasoning",
        action="store_false",
        help="do not send the reasoning text the model's provider returns; it is shown "
        "publicly. The category judging then sees only the model's own reasoning "
        "argument, so its scores can come out differently",
    )
    pl.add_argument(
        "--trace",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="keep a local trace of model inputs, calls, acts and replies in "
        "~/.cache/aubg/traces/<session_id>.jsonl (on by default; AUBG_TRACE=off "
        "turns it off; kept 30 days; never uploaded)",
    )
    pl.add_argument(
        "--keep-harness-log",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="codex, codex-lean, claude-code, antigravity: also keep the whole "
        "session: every message exchanged with the agent CLI (images as size and "
        "hash), plus Antigravity's own transcript, in "
        "~/.cache/aubg/traces/<session_id>/harness/ (off by default; "
        "AUBG_KEEP_HARNESS_LOG=on turns it on; nothing the agent sees changes; "
        "the message log only where the sandbox hides the trace folder; "
        "gzip-compressed, never cut; this game's login values redacted; not "
        "pruned; never uploaded)",
    )
    pl.add_argument(
        "--read-deny",
        action="store_true",
        help="codex, codex-lean: hide your credential folders (~/.ssh, ~/.aws, "
        "~/.codex, git and cloud logins), the Codex login folder and other games' "
        "folders from the agent's commands on every platform (off by default; on "
        "Linux with bwrap they are hidden anyway)",
    )
    pl.add_argument(
        "--deny-path",
        action="append",
        default=[],
        metavar="PATH",
        help="codex, codex-lean with --read-deny: hide this folder or file too "
        "(repeatable)",
    )
    pl.add_argument(
        "--pass-env",
        action="append",
        default=[],
        metavar="NAME",
        help="codex, codex-lean, claude-code, antigravity: give the agent program this "
        "environment variable although its name ends in _KEY, APIKEY, TOKEN, SECRET, "
        "PASSWORD, PASSWD, _PWD, PASSPHRASE, _PAT or _CREDENTIALS (repeatable). "
        "Without it such a variable is not given to the program, unless the program "
        "signs in with it",
    )
    pl.add_argument(
        "--web-search",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="web search is not allowed in ranked games and is always off; "
        "--no-web-search is still taken, --web-search is refused",
    )
    _add_setting_args(pl)

    w = sub.add_parser("watch", help="a local page showing your match live")
    w.add_argument("session", nargs="?", type=_session_id)
    w.add_argument("--port", type=_port, default=8765, help="local port (127.0.0.1)")
    w.add_argument("--open", action="store_true", help="open it in your browser")

    r = sub.add_parser("regions", help="measure the round trip to each region")
    r.add_argument("--ping-url", action="append", default=[], metavar="REGION=URL")
    r.add_argument("--samples", type=int, default=5)

    mv = sub.add_parser(
        "model-view", help="closed on the public site: uploads and deletes answer 404"
    )
    mv_sub = mv.add_subparsers(dest="model_view_command", required=True)
    up = mv_sub.add_parser(
        "upload",
        help="upload a folder (trajectory.json + img/) or a .tar/.tar.gz file",
    )
    up.add_argument("bundle", help="the folder or tar file")
    up.add_argument(
        "--wait-s",
        type=float,
        default=600.0,
        help="how long to keep trying while the game's record is not there yet",
    )
    rm = mv_sub.add_parser("delete", help="remove your upload for a game")
    for c in (up, rm):
        c.add_argument(
            "--session",
            default=None,
            type=_session_id,
            help="session id (default: current)",
        )
        c.add_argument(
            "--board-url",
            default=None,
            help="the board host's address (or AUBG_BOARD_URL)",
        )
    sub.add_parser("mcp", help="run the local stdio MCP server")
    doc = sub.add_parser("doctor", help="check the setup, key, connection and stream")
    doc.add_argument(
        "--adapter",
        type=_adapter_name,
        default=None,
        metavar="{" + ",".join(PUBLIC_ADAPTER_NAMES) + "}",
        help="also check that this adapter is ready: its program and its login",
    )
    doc.add_argument("--model", default=None)
    doc.add_argument(
        "--effort",
        default=None,
        help="the --effort you play with; without it the model's efforts are not checked",
    )
    doc.add_argument("--compat-base-url", default=None)
    doc.add_argument(
        "--send-audio",
        action="store_true",
        help="with --adapter and --model: also ask the model, with one or two short "
        "calls on your account, whether it sees a picture that comes with sound",
    )
    doc.add_argument(
        "--next-game",
        action="store_true",
        help="allow the next game after several games in a row without one act: say "
        "it once your model has answered outside a game",
    )
    for command in sub.choices.values():
        # Also after the command, where people write it. Left out there, the one
        # before the command stays.
        command.add_argument(
            "--runs-dir",
            default=argparse.SUPPRESS,
            help="run directory (or AUBG_RUNS_DIR)",
        )
    return p


def _add_setting_args(c: argparse.ArgumentParser) -> None:
    c.add_argument(
        "--setting",
        default=Setting.standard.value,
        choices=[s.value for s in Setting],
        help="standard = the Synchronous track (default); realtime = the Asynchronous "
        "track",
    )
    c.add_argument(
        "--region",
        default="auto",
        choices=["auto", *(r.value for r in Region)],
        help="keep auto: a key plays only in its own region",
    )
    c.add_argument(
        "--ping-url",
        action="append",
        default=[],
        metavar="REGION=URL",
        help="has no effect and is accepted only so that older commands still work: a "
        "key plays only in its own region (`aubg regions` times addresses)",
    )


COMMANDS: dict[str, Callable[[AubgClient, argparse.Namespace], int]] = {
    "me": cmd_me,
    "start": cmd_start,
    "status": cmd_status,
    "observe": cmd_observe,
    "act": cmd_act,
    "frames": cmd_frames,
    "end": cmd_end,
    "result": cmd_result,
    "play": cmd_play,
    "watch": cmd_watch,
}


def _open_std() -> None:
    """Python has no stream for one that was closed before the start (``>&-``): what
    the command prints there goes nowhere, and no file of the game takes its number."""
    for name, mode in (("stdin", "r"), ("stdout", "w"), ("stderr", "w")):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, mode, encoding="utf-8"))  # noqa: SIM115


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
    lean_route: LeanRoute | None = None,
) -> int:
    _open_std()
    args = build_parser().parse_args(argv)
    if lean_route is not None and (
        args.command != "play" or args.adapter != "codex-lean"
    ):
        raise SystemExit("a private model route requires play with codex-lean")
    if args.command == "play":
        _settle_style(args)
    factory = client_factory or _default_client
    if args.command == "mcp":
        return cmd_mcp(args)
    if args.command == "doctor":
        return cmd_doctor(args, factory)
    if args.command == "regions":
        return cmd_regions(args)
    if args.command == "model-view":
        return cmd_model_view(args)
    if args.command == "play" and args.detach and not os.environ.get(DETACHED_ENV):
        if lean_route is not None:
            raise SystemExit("a private model route does not play with --detach")
        return _play_detached(args, sys.argv[1:] if argv is None else argv)
    from aubg.adapters.base import AdapterError

    client = factory(args)
    try:
        if lean_route is not None:
            return cmd_play(client, args, lean_route=lean_route)
        return COMMANDS[args.command](client, args)
    except AubgError as err:
        by_an_agent = args.command in ("act", "observe")
        if err.code == "not_found" and not err.hint and not by_an_agent:
            err.hint = _other_region(client, args) or _other_kind(args)
        _print(err.public() if by_an_agent else _said(err, client))
        return 1
    except RealtimeUnavailable as err:
        # A missing optional package: one line, not a traceback.
        _print({"ok": False, "code": "realtime_unavailable", "detail": str(err)})
        return 1
    except AdapterError as err:
        # An adapter that cannot play the chosen setting or style, refused
        # before a game is requested: one line, not a traceback.
        _print({"ok": False, "code": "adapter_error", "detail": str(err)})
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
