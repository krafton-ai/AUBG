"""The ``aubg`` command.

Environment: ``AUBG_BASE_URL`` (API base URL), ``AUBG_API_KEY`` (your
participant key; never passed on the command line), ``AUBG_RUNS_DIR`` (local run
directory, default ``./aubg-runs``), ``AUBG_PING_URLS`` / ``AUBG_REGIONS_FILE``
(region ping URLs, see ``aubg.regions``), ``AUBG_BOARD_URL`` (the board host, for
``aubg model-view``, see ``aubg.model_view``), ``AUBG_TRACE`` (``off`` turns off
the sample harness trace, see ``aubg.trace``),
and ``AUBG_KEEP_HARNESS_LOG`` (``on`` keeps each game's whole agent session next
to it). Output is JSON on stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aubg.adapters.isolation import LeanRoute

from aubg import __version__, still
from aubg.act import ActValidationError, prepare_act
from aubg.adapters.base import ADAPTER_NAMES, PUBLIC_ADAPTER_NAMES
from aubg.api import AubgClient, AubgError, is_waking
from aubg.progress import PlayProgress, report
from aubg.realtime import RealtimeUnavailable
from aubg.store import RunStore, check_writable, current_session, runs_root
from aubg.stream_record import stream_words
from aubg.tool_start import start_from_tool, waking_reply
from aubg.wire.models import (
    PUBLIC_NAME_NOTICE,
    ActRequest,
    AgentInfo,
    Observation,
    ObservationEnded,
    ReasoningBudget,
    ReasoningKind,
    Region,
    SessionState,
    Setting,
    StepInput,
    Track,
)
from aubg.wire.version import WIRE_VERSION, at_least

ClientFactory = Callable[[argparse.Namespace], AubgClient]

#: ``aubg start``'s exit status while the game machine is still starting: run the
#: same command again (EX_TEMPFAIL).
EXIT_WAKING = 75
OPTIONAL_MODULES = {
    "pillow (extra media)": "PIL",
    "mcp (extra mcp)": "mcp",
    "openai (extra openai)": "openai",
    "anthropic (extra anthropic)": "anthropic",
    "google-genai (extra gemini)": "google.genai",
    "websockets (extra realtime)": "websockets",
}


def _print(obj: Any) -> None:
    text = json.dumps(obj, indent=2, ensure_ascii=False, default=str)
    try:
        text.encode(sys.stdout.encoding or "utf-8")
    except UnicodeEncodeError:
        # A pipe on Windows takes the system's code page (cp1252, cp949) only.
        text = json.dumps(obj, indent=2, default=str)
    print(text)


def _default_client(args: argparse.Namespace) -> AubgClient:
    base = args.base_url or os.environ.get("AUBG_BASE_URL", "")
    key = os.environ.get("AUBG_API_KEY", "")
    if not base:
        raise SystemExit("aubg: set AUBG_BASE_URL or pass --base-url")
    if not key:
        raise SystemExit("aubg: set AUBG_API_KEY")
    try:
        return AubgClient(base, key)
    except ValueError as err:  # a base URL the client refuses
        raise SystemExit(f"aubg: {err}") from None


def _session(args: argparse.Namespace) -> str:
    sid = getattr(args, "session", None) or current_session(args.runs_dir)
    if not sid:
        raise SystemExit("aubg: no session given and no current session; run start")
    return sid


def _read_chunk(text: str) -> list[dict[str, Any]]:
    if text.startswith("@"):
        text = Path(text[1:]).read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, list):
        raise SystemExit("aubg: --chunk must be a JSON array")
    return data


# --------------------------------------------------------------------- commands


def cmd_me(client: AubgClient, args: argparse.Namespace) -> int:
    _print(client.me().model_dump(mode="json"))
    return 0


def _rtt_hints(args: argparse.Namespace) -> dict[Region, float] | None:
    """Measured RTT per region for ``auto`` placement of a realtime game."""
    if args.setting != Setting.realtime.value or args.region != "auto":
        return None
    from aubg.regions import RegionConfigError, measure, ping_urls, rtt_hints

    try:
        urls = ping_urls(args.ping_url)
    except RegionConfigError as err:
        raise SystemExit(f"aubg: {err}") from err
    return rtt_hints(measure(urls)) if urls else None


def _harness_version(text: str) -> str:
    value = text.strip()
    if not 1 <= len(value) <= 120:
        raise argparse.ArgumentTypeError("1 to 120 characters")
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


def _check_runs_dir(args: argparse.Namespace) -> None:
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

            said += f"\naubg: {resume_words(session, None, Setting(args.setting))}"
        raise SystemExit(said) from err


def cmd_start(client: AubgClient, args: argparse.Namespace) -> int:
    agent = None
    if not (args.model and args.harness) and (
        args.harness_version or args.reasoning_budget
    ):
        print(
            "aubg: --harness-version and --reasoning-budget are sent only with "
            "both --model and --harness; ignored",
            file=sys.stderr,
        )
    if args.model and args.harness:
        agent = AgentInfo(
            model=args.model,
            provider=args.provider,
            harness=args.harness,
            harness_version=args.harness_version,
            reasoning_budget=args.reasoning_budget,
        )
    _check_runs_dir(args)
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
            rtt_hint_ms=_rtt_hints(args),
        )
    except AubgError as err:
        if not is_waking(err):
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
    rules = client.session(sid).rules
    req = ActRequest(
        obs_id=args.obs_id,
        reasoning=args.reasoning,
        chunk=[StepInput(**e) for e in _read_chunk(args.chunk)],
        reasoning_kind=ReasoningKind(args.reasoning_kind)
        if args.reasoning_kind
        else None,
    )
    try:
        req = prepare_act(req, rules)
    except ActValidationError as err:
        _print({"accepted": False, "code": err.code, "detail": err.detail})
        return 1
    reply = client.act(sid, req, wait_s=args.wait)
    store = RunStore(sid, args.runs_dir)
    store.save_last_reply(reply)
    store.log_act({"obs_id": req.obs_id, "chunk": req.model_dump(mode="json")["chunk"]})
    data = reply.model_dump(mode="json")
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
    RunStore(sid, args.runs_dir).write_json("result.json", r.model_dump(mode="json"))
    _print(r.model_dump(mode="json"))
    if r.end_note:
        print(f"aubg: {r.end_note}", file=sys.stderr)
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
        still.watching(args.runs_dir),
    ):
        return _play(client, args, lean_route=lean_route)


#: Set for the process ``aubg play --detach`` starts, so it plays the game itself.
DETACHED_ENV = "AUBG_PLAY_DETACHED"
#: How long ``--detach`` watches its process for an early exit (a failed check).
DETACH_WATCH_S = 5.0


#: The command line of the first process this one can see (Linux).
FIRST_PROCESS = Path("/proc/1/cmdline")


def _in_codex_sandbox() -> bool:
    """Inside Codex's Linux sandbox, whose first process is Codex's own: every program
    started there ends when the command returns, one in a session of its own too."""
    try:
        words = FIRST_PROCESS.read_bytes().split(b"\0")
    except OSError:  # not Linux
        return False
    return words[0].endswith(b"codex-linux-sandbox")


def _play_detached(args: argparse.Namespace, argv: Sequence[str]) -> int:
    """Start the same ``aubg play`` in a session of its own, writing to a log file:
    it outlives the shell, or the coding agent's tool call, that started it."""
    try:
        if _in_codex_sandbox():
            raise AubgError(
                0,
                "codex_sandbox",
                "No game was asked for. Codex's sandbox ends every program when the "
                "command that started it returns, so the game would be lost. Run this "
                "command in a terminal of your own, or let Codex run it without its "
                "sandbox.",
            )
        if not args.session:
            still.refuse_start(args.runs_dir)
        _check_runs_dir(args)
    except AubgError as err:
        _print(err.public())
        return 1
    logs = runs_root(args.runs_dir).resolve() / "play-logs"
    logs.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=time.strftime("play-%Y%m%d-%H%M%S-"), suffix=".log", dir=logs
    )
    kwargs: dict[str, Any] = {"start_new_session": True}
    if sys.platform == "win32":
        kwargs = {
            "creationflags": subprocess.DETACHED_PROCESS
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
                "Read the log for its session id and progress.",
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


def adapter_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    """The adapter's options from ``aubg play``'s arguments (a bad combination
    exits with one line)."""
    if args.adapter in ("codex", "codex-lean") and not args.model:
        raise SystemExit(f"--adapter {args.adapter} needs --model (the Codex model id)")
    if args.adapter == "claude-code" and not args.model:
        raise SystemExit("--adapter claude-code needs --model (the Claude model id)")
    if args.adapter == "antigravity" and not args.model:
        raise SystemExit(
            "--adapter antigravity needs --model (the Antigravity model, for "
            "example gemini-4-neon)"
        )
    api = ("openai", "anthropic", "gemini", "openai-compat")
    if args.adapter in api and not (args.model or "").strip():
        raise SystemExit(
            f"--adapter {args.adapter} needs --model (the provider's model id)"
        )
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
    if args.read_deny or args.deny_path or args.web_search is False:
        if args.adapter not in ("codex", "codex-lean"):
            raise SystemExit(
                "--read-deny, --deny-path and --no-web-search are codex options"
            )
        if args.deny_path and not args.read_deny:
            raise SystemExit("--deny-path needs --read-deny")
        kwargs.update(read_deny=args.read_deny, deny_paths=tuple(args.deny_path))
        if args.web_search is False:
            kwargs["web_search"] = False
    if args.adapter == "openai-compat" and args.compat_billing == "api":
        # A paid router or provider: its usage is priced as an API call.
        kwargs.update(self_hosted=False, provider="openai-compat")
    return kwargs


def _resume_line(client: AubgClient, sid: str, setting: Setting) -> str | None:
    """What a player whose ``aubg play`` stops early needs to know: the game goes
    on without it. None when the game is over or ending."""
    from aubg.harness.loop import resume_words

    try:
        view = client.peek(sid)
    except Exception:  # no answer: say what is known, never hide why play stopped
        return resume_words(sid, None, setting)
    if view.ending or view.state in (SessionState.done, SessionState.failed):
        return None
    return resume_words(sid, view.state, view.setting, view.rules)


def _say_resume(client: AubgClient, sid: str, setting: Setting) -> None:
    if (line := _resume_line(client, sid, setting)) is None:
        return
    try:
        print(f"aubg: {line}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # the terminal is gone (a hang-up): keep the exit as it is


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


def _play(
    client: AubgClient, args: argparse.Namespace, *, lean_route: LeanRoute | None = None
) -> int:
    from aubg.adapters import AdapterError, agent_trace, get_adapter
    from aubg.harness import HarnessConfig, HarnessCrashed, run_session
    from aubg.harness.loop import refused_where, resume_limit
    from aubg.usage import PriceTable

    agent_trace.prune()

    kwargs = adapter_kwargs(args)
    if lean_route is not None:
        kwargs["lean_route"] = lean_route
    try:
        adapter = get_adapter(args.adapter, **kwargs)
    except AdapterError as err:  # a missing login or a bad option: one line
        raise SystemExit(f"aubg: --adapter {args.adapter}: {err}") from err
    # Every exit once the adapter exists (a refused setting, a bad option,
    # the game itself) closes it, which removes its per-game folders.
    try:
        _note_effort(adapter, args)
        where = refused_where(adapter, Setting(args.setting), args.harness_style)
        if where is not None:
            # Before the region probe and before any game is requested.
            raise AdapterError(f"the {adapter.name} adapter cannot play {where}")
        preflight = getattr(adapter, "preflight", None)
        if callable(preflight):  # also before any game is requested
            preflight()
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
        cfg = HarnessConfig(
            label=args.label or f"{adapter.model} + aubg sample harness",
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
            prices=PriceTable.load(Path(args.prices)) if args.prices else None,
            setting=Setting(args.setting),
            region=args.region,
            rtt_hint_ms=_rtt_hints(args),
        )
        if args.model_timeout is not None:
            cfg.realtime_model_timeout_s = args.model_timeout
            cfg.realtime_turn_timeout_s = args.model_timeout
        opened: list[str] = []

        def on_session(sid: str) -> None:
            opened.append(sid)
            # Said at the start too: nothing can be said when the process is killed.
            report(
                "Your game is %s. If this command stops, the game goes on without "
                "you. Continue with: aubg play --session %s and the same options. %s",
                sid,
                sid,
                resume_limit(cfg.setting),
            )

        cfg.on_session = on_session
        if not args.session:
            still.refuse_start(args.runs_dir)
        _check_runs_dir(args)
        try:
            summary = run_session(client, adapter, cfg)
        except KeyboardInterrupt as stop:
            # A note comes after the traceback, so it is the last line shown.
            if (
                opened
                and (line := _resume_line(client, opened[0], cfg.setting)) is not None
            ):
                stop.add_note(line)
            raise
        except SystemExit:  # SIGTERM or SIGHUP
            if opened:
                _say_resume(client, opened[0], cfg.setting)
            raise
        except HarnessCrashed as crashed:  # the game was ended with a crash report
            summary = crashed.summary
            # The report that left this machine is masked; the full error stays here.
            if crashed.__cause__ is not None:
                traceback.print_exception(crashed.__cause__, file=sys.stderr)
        except Exception:
            if opened:
                _say_resume(client, opened[0], cfg.setting)
            raise
        else:
            # A closed stream leaves the loop without a result.
            if summary.result is None:
                _say_resume(client, summary.session_id, cfg.setting)
    finally:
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
        out["latency"] = (
            summary.latency.model_dump(mode="json") if summary.latency else None
        )
        out["stream"] = summary.stream
    out["agent_failed"] = summary.agent_failed
    out["model_limits"] = summary.model_limits
    if summary.agent_restarts is not None:
        out["agent_restarts"] = summary.agent_restarts
    recovered = getattr(adapter, "recovered", None)
    if isinstance(recovered, dict):
        out["agent_recovered"] = recovered
    rerouted = getattr(adapter, "model_rerouted", None)
    if isinstance(rerouted, list):
        out["model_rerouted"] = rerouted or summary.model_rerouted
    if summary.crash is not None:
        out["crash"] = summary.crash
    if summary.lost is not None:
        out["lost"] = summary.lost
    if summary.gave_up is not None:
        out["gave_up"] = summary.gave_up
    _print(out)
    if (away := stream_words(summary.stream)) is not None:
        print(f"aubg: {away}", file=sys.stderr)
    if summary.crash is not None:
        # The harness crashed and ended the game with a crash report.
        print(f"aubg: {summary.crash}", file=sys.stderr)
        return 1
    # Nothing was played and something went wrong (for example a session that came
    # back in the wrong setting), or the agent could not play on and the game was
    # ended: a script must not read that as a played game.
    if summary.agent_failed:
        return 1
    if summary.lost is not None:
        print(
            f"aubg: {summary.lost}. {still.next_words(args.runs_dir)}", file=sys.stderr
        )
        return 1
    if summary.gave_up is not None:
        print(
            f"aubg: This command stopped before the game was over ({summary.gave_up}).",
            file=sys.stderr,
        )
        return 1
    return 1 if summary.errors and not summary.acts else 0


def cmd_watch(client: AubgClient, args: argparse.Namespace) -> int:
    from aubg.watch import StateSource, WatchServer

    sid = _session(args)
    source = StateSource(client, sid, RunStore(sid, args.runs_dir))
    try:
        server = WatchServer(source, port=args.port)
    except OSError as err:
        raise SystemExit(f"aubg: cannot listen on port {args.port}: {err}") from err
    _print({"session_id": sid, "url": server.url})
    sys.stdout.flush()
    if args.open:
        import webbrowser

        webbrowser.open(server.url)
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

    return mcp_main([])


def _module_present(name: str) -> bool:
    try:
        import_module(name)
    except ImportError:
        return False
    return True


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
    report: dict[str, Any] = {
        "aubg": __version__,
        "wire_version": WIRE_VERSION,
        "python": platform.python_version(),
        "extras": {k: _module_present(v) for k, v in OPTIONAL_MODULES.items()},
        "base_url_set": bool(args.base_url or os.environ.get("AUBG_BASE_URL")),
        "api_key_set": bool(os.environ.get("AUBG_API_KEY")),
    }
    ok = report["base_url_set"] and report["api_key_set"]
    if not ok:
        report["next"] = [step for is_set, step in DOCTOR_STEPS if not report[is_set]]
    if ok:
        client = factory(args)
        t0 = time.monotonic()
        try:
            me = client.me()
        except AubgError as err:
            report["me"] = {k: v for k, v in err.public().items() if k != "status"}
            ok = False
        else:
            report["round_trip_s"] = round(time.monotonic() - t0, 3)
            report["me"] = {
                "ok": True,
                "name": me.name,
                "key_id": me.key_id,
                "games_left": me.quota.games_left,
                "expires_at": me.quota.expires_at,
                "open_session": me.session.session_id if me.session else None,
                "server_wire_version": me.wire_version,
                "wire_compatible": at_least(me.wire_version, WIRE_VERSION),
            }
            if me.server_time:
                try:
                    st = datetime.fromisoformat(me.server_time.replace("Z", "+00:00"))
                    skew = (datetime.now(UTC) - st).total_seconds()
                    report["me"]["clock_skew_s"] = round(skew, 1)
                except ValueError:
                    pass
        finally:
            client.close()
    report["play"] = _check_play()
    ok = ok and report["play"]["ok"]
    if args.adapter:
        report["adapter"] = _check_adapter(args)
        ok = ok and report["adapter"]["ok"]
    if (why := still.read_mark(args.runs_dir)) is not None:
        report["last_play"] = why
        if ok:  # the person saw it: the next game may be asked for
            still.clear_mark(args.runs_dir)
    _print(report)
    return 0 if ok else 1


#: What ``aubg play`` loads whatever the adapter, the parts it loads late included.
PLAY_MODULES = (
    "aubg.adapters.agent_trace",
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


def _check_adapter(args: argparse.Namespace) -> dict[str, Any]:
    """What ``aubg play`` checks of an adapter before it asks for a game. No
    model is called, so a model the account may not use still passes."""
    from aubg.adapters import AdapterError, get_adapter

    kwargs: dict[str, Any] = {"model": args.model or args.adapter}
    if args.compat_base_url:
        kwargs["base_url"] = args.compat_base_url
    try:
        adapter = get_adapter(args.adapter, **kwargs)
        try:
            preflight = getattr(adapter, "preflight", None)
            if callable(preflight):
                preflight()
        finally:
            close = getattr(adapter, "close", None)
            if callable(close):
                close()
    except AdapterError as err:
        return {"ok": False, "name": args.adapter, "detail": str(err)}
    except Exception as err:  # it does not load here: play would stop on it too
        said = f"{type(err).__name__}: {err}"
        return {"ok": False, "name": args.adapter, "detail": said}
    return {"ok": True, "name": args.adapter}


def cmd_model_view(args: argparse.Namespace) -> int:
    """``aubg model-view upload|delete``: the board host, not the API."""
    from aubg.model_view import BoardClient, ModelViewError

    board = args.board_url or os.environ.get("AUBG_BOARD_URL", "")
    key = os.environ.get("AUBG_API_KEY", "")
    if not board:
        raise SystemExit("aubg: set AUBG_BOARD_URL or pass --board-url")
    if not key:
        raise SystemExit("aubg: set AUBG_API_KEY")
    sid = _session(args)
    client = BoardClient(board, key)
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

    sub.add_parser("me", help="your key's name, quota and open session")

    s = sub.add_parser(
        "start",
        help="start a match (or rejoin the open one); while your game machine "
        f"starts, it exits {EXIT_WAKING} within about 45 s: run it again",
    )
    s.add_argument(
        "--label",
        required=True,
        help=f'"model + harness", never a person\'s name. {PUBLIC_NAME_NOTICE}',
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
        help=f"the model, as its provider names it. {PUBLIC_NAME_NOTICE}",
    )
    s.add_argument("--provider", default=None)
    s.add_argument(
        "--harness", default=None, help=f"your harness's name. {PUBLIC_NAME_NOTICE}"
    )
    s.add_argument(
        "--harness-version",
        default=None,
        type=_harness_version,
        help="your harness build; a new value starts a new leaderboard row. "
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
        c.add_argument("session", nargs="?")

    r = sub.add_parser(
        "result", help="the result of an ended match, or your own games so far"
    )
    r.add_argument(
        "sessions",
        nargs="*",
        metavar="session",
        help="default: the current session; two or more print your means over them",
    )
    r.add_argument(
        "--all",
        action="store_true",
        help="every game in the local run folders: the means of your own counted "
        "games so far (not a ranking)",
    )

    o = sub.add_parser("observe", help="wait for the frame needing a decision")
    o.add_argument("session", nargs="?")
    o.add_argument("--wait", type=float, default=60.0)
    o.add_argument("--jpeg", action="store_true", help="also save a JPEG copy")

    a = sub.add_parser("act", help="send an action chunk")
    a.add_argument("session", nargs="?")
    a.add_argument("--obs-id", required=True)
    a.add_argument("--reasoning", default="", help="optional; may be empty")
    a.add_argument("--chunk", required=True, help="JSON array, or @file.json")
    a.add_argument("--reasoning-kind", choices=[k.value for k in ReasoningKind])
    a.add_argument("--wait", type=float, default=None)

    f = sub.add_parser("frames", help="download frames of the last played chunk")
    f.add_argument("session", nargs="?")
    f.add_argument(
        "--which", default="both", choices=["sheet", "last", "both", "steps"]
    )
    f.add_argument("--steps", type=int, nargs="*")

    pl = sub.add_parser("play", help="play a match with the sample harness")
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
        help=f"the provider's model id. {PUBLIC_NAME_NOTICE}",
    )
    pl.add_argument("--effort", default=None, help="reasoning effort, if supported")
    pl.add_argument(
        "--label",
        default=None,
        help='"model + harness" (default "<model> + aubg sample harness"), never '
        f"a person's name. {PUBLIC_NAME_NOTICE}",
    )
    pl.add_argument(
        "--track",
        default="t1",
        choices=[t.value for t in Track],
        help="keep the default. t1 is the Synchronous and the Asynchronous track, chosen "
        "with --setting; t2 is the Ladder (not open to participants yet)",
    )
    pl.add_argument("--session", default=None, help="resume this session")
    pl.add_argument(
        "--detach",
        action="store_true",
        help="play in the background with a log file and return at once: use it when "
        "a coding agent's shell, which may stop a long command, starts the game",
    )
    pl.add_argument(
        "--max-acts",
        type=_max_acts,
        default=None,
        help="end the match after this many acts (1 or more; by default the "
        "match runs to its own end)",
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
        "takes sound; json and Asynchronous: off by default)",
    )
    pl.add_argument(
        "--harness-style",
        default="zero-shot",
        choices=["zero-shot", "json"],
        help="Synchronous: zero-shot (tools, one conversation; default) or json "
        "(one JSON answer per decision with a notes file)",
    )
    pl.add_argument(
        "--lessons",
        default=None,
        metavar="FILE",
        help="zero-shot: put this file's text (your notes from earlier matches, "
        "at most 8 KB) after the rules; the version name says lessons",
    )
    pl.add_argument("--prices", default=None, help="price table JSON (see aubg.usage)")
    pl.add_argument("--compat-base-url", default=None)
    pl.add_argument(
        "--compat-billing",
        choices=["self_hosted", "api"],
        default="self_hosted",
        help="openai-compat: self_hosted (your own server, no API price; default) "
        "or api (a paid router or provider, priced at its list price)",
    )
    pl.add_argument(
        "--model-timeout",
        type=float,
        default=None,
        help="Asynchronous: seconds per model call (default 30), or per decision of "
        "an agent CLI adapter, across all of its calls (default 110)",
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
        "--web-search",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="codex, codex-lean: Codex's web search tool (on by default)",
    )
    _add_setting_args(pl)

    w = sub.add_parser("watch", help="a local page showing your match live")
    w.add_argument("session", nargs="?")
    w.add_argument("--port", type=int, default=8765, help="local port (127.0.0.1)")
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
        c.add_argument("--session", default=None, help="session id (default: current)")
        c.add_argument(
            "--board-url",
            default=None,
            help="the board host's address (or AUBG_BOARD_URL)",
        )
    sub.add_parser("mcp", help="run the local stdio MCP server")
    doc = sub.add_parser("doctor", help="check the setup, key and connection")
    doc.add_argument(
        "--adapter",
        type=_adapter_name,
        default=None,
        metavar="{" + ",".join(PUBLIC_ADAPTER_NAMES) + "}",
        help="also check that this adapter is ready: its program and its login",
    )
    doc.add_argument("--model", default=None)
    doc.add_argument("--compat-base-url", default=None)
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
        help="where the game runs; auto lets the server place it",
    )
    c.add_argument(
        "--ping-url",
        action="append",
        default=[],
        metavar="REGION=URL",
        help="Asynchronous + auto: measure RTT to this region (repeatable)",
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


def main(
    argv: Sequence[str] | None = None,
    *,
    client_factory: ClientFactory | None = None,
    lean_route: LeanRoute | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    if lean_route is not None and (
        args.command != "play" or args.adapter != "codex-lean"
    ):
        raise SystemExit("a private model route requires play with codex-lean")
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
        _print(err.public())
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
