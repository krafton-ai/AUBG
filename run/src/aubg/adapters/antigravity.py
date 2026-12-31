"""Play the zero-shot harness through the Antigravity CLI (``aubg play --adapter antigravity``).

The adapter runs one ``agy acp`` process per game and talks to it over the
Agent Client Protocol (ACP: JSON-RPC 2.0, one JSON message per line on stdin
and stdout), with the participant's own Antigravity login (a personal Google
sign-in; no API key is used or passed on). Antigravity stays the agent it is:

* Antigravity keeps its own system prompt. The harness's system prompt goes in
  unchanged as the session's first message (``session/prompt``); the model
  answers it once, and the first decision frame follows as the next message.
  (A skill would reach the model only as a file path to open: Antigravity's
  ``/name`` command names the skill's file and leaves reading it to the model.)
* The harness's tools (``act``, and ``frames`` when the game offers every
  frame) reach Antigravity as the MCP server ``aubg`` given in ``session/new``
  (the model sees ``mcp_aubg_act`` and ``mcp_aubg_frames``). Antigravity starts
  :mod:`aubg.adapters.mcp_relay` for it, which relays the protocol over a Unix
  socket in the game's folder to this process, so a tool call waits for the
  harness's answer. Antigravity ends a tool call after 180 s by itself; it takes
  another limit only from ``config/mcp_config.json`` of its home, not from
  ``session/new``, so the server stands there too, with a limit no act reaches.
  The images of an answer go back as MCP image content. Antigravity (seen with
  1.5.26 and 1.6.3) gives the model an image under 16 KB with the result. It saves
  a larger one, as a decision frame is, in the game's folder, and the result only
  names the file: the model would see the frame only once it opens that file
  (``read_file``), one more answer of the model for every act. So a result with an
  image that large goes back as text alone, the turn is cancelled, and the result's
  own text and images follow as the next message (``session/prompt``), whose images
  the model sees at once.
* Antigravity's basic tools stay on: commands (run in the work folder), reading
  and viewing files, writing and editing files in the work folder. Web search is
  off (not allowed in ranked games; ``web_search`` turns it on). Every tool call Antigravity asks permission for
  (``session/request_permission``) is allowed only when it is one of these,
  and a write only inside the work folder; anything else is refused, which
  ends Antigravity's turn. Its other tools ask no permission (sub-agents,
  workflows, the swarm, scheduled prompts, messages to other agents and
  questions to the user): the adapter cancels the turn (``session/cancel``) as
  soon as the model calls one.
* On Linux with ``bwrap`` installed, Antigravity runs in a sandbox of its own:
  ``/`` read-only, a private ``/tmp``, the usual credential folders (this
  tool's key, SSH, cloud, git and other agents' logins, ``~/.gemini`` with the
  machine's Antigravity and Gemini settings and hooks) hidden, and only the
  game's Antigravity home and work folder writable. Antigravity needs the
  network to reach its model, so the sandbox keeps it.

Each game gets an Antigravity home of its own (``HOME`` and ``--gemini-dir``)
holding only the login: the file ``antigravity-cli/antigravity-oauth-token`` of
``$AGY_GEMINI_DIR`` (or ``~/.gemini``) is copied in, so the machine's own
settings, hooks, rules, skills, plugins, MCP servers, conversations and memory
never reach the game. Only a personal Google sign-in (``auth_method``
``consumer``) is accepted: an API key, a Gemini Enterprise or pay-as-you-go
cloud login is refused. When Antigravity refreshes the login during the game,
the refreshed one is copied back on :meth:`AntigravityAdapter.close` (the
older file is kept beside it as ``antigravity-oauth-token.bak-aubg``). Model
and cloud keys are never passed on.

The model and its effort are chosen in the session: ``--model gemini-4-neon
--effort high`` picks the model the session lists as ``gemini-4-neon-high`` or
``Gemini 4 Neon (High)`` (``session/set_model``); a session that lists the
model once and the effort as a ``thought_level`` option gets both
(``session/set_config_option``).

When agy exits during a game, the error names its exit code or signal
(``agy exited (exit code N)``, ``agy exited (signal SIGKILL)``). The next turn
starts agy again, at most :data:`MAX_RESTARTS` times per game, with the same
command, environment and game home (no new login and no copied file), and
gives it the harness's prompt and then only the newest message; each restart
is reported as ``agy exited (...); restart n/N``. When no restart is left the
turn raises :class:`~aubg.adapters.base.AdapterFatal` and the real-time
harness ends the game as failed.

Antigravity's folder for the game is deleted when the game ends (it holds the
login), so the adapter keeps a trace of the game from Antigravity's messages, on
by default: ``~/.cache/aubg/traces/<session_id>.jsonl``
(:mod:`aubg.adapters.agent_trace`).

The harness's prompt goes out while the game starts (:meth:`AntigravityAdapter.prepare`),
so the answer to it takes no time of the first decision.

Antigravity keeps the conversation itself, so the harness's image trimming does
not apply to what it holds. ACP reports token usage only when a turn
(``session/prompt``) ends: each act carries the turns that ended since the
previous act, and the turn still open when the game ends is reported with the
end (:meth:`AntigravityAdapter.unreported_usage`).
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import IO, Any

from aubg.adapters import agent_cli, isolation
from aubg.adapters.agent_cli import (
    MCP_SERVER,
    SANDBOX_TRY,
    SHOWN_VERSION,
    McpBridge,
    McpConn,
    StartGate,
    TraceLog,
    bwrap,
    check_command,
    existing,
    finish_left_games,
    games_folder,
    inside,
    install_root,
    new_game,
    no_sandbox_words,
    note_login,
    passed_names,
    popen,
    private_dirs,
    private_root,
    read_at,
    read_private,
    remove_game,
    require_program,
    sandbox_default,
    scrubbed_env,
    secret_files,
    stop_program,
    try_isolated,
    try_sandbox,
    write_private,
)
from aubg.adapters.agent_trace import (
    AgentTrace,
    AntigravityReader,
    TracedAdapter,
    agy_harness_tool,
)
from aubg.adapters.base import (
    ENDS_GAME,
    AdapterError,
    AdapterFatal,
    AssistantTurn,
    ConverseInput,
    Decision,
    DecisionInput,
    ModelTurn,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    ToolSpec,
    UserTurn,
    answered_late,
    usage_limit,
)
from aubg.adapters.tool_socket import check_tool_socket
from aubg.network import env_setting
from aubg.progress import report
from aubg.wire.models import ReasoningKind, Usage

#: The name this adapter adds to the harness version (``harness-N-...-agymsg``):
#: Antigravity's own system prompt comes first and the harness's prompt is the
#: session's first message.
WRAPPER = "agymsg"
#: How many times one game starts agy again after it exits. A restarted agy
#: has none of the game's earlier conversation, so a game with a restart is
#: not a clean play; a second exit ends the game as failed (it would most
#: likely meet the same cause again).
MAX_RESTARTS = 1
#: How long the rules' answer may take when they go out before the first frame
#: (:meth:`AntigravityAdapter.prepare`); after that they are sent once more, with a turn.
EARLY_RULES_S = 180.0
#: The ACP version this adapter speaks.
ACP_VERSION = 1
#: The reasoning efforts ``--effort`` takes (each model lists the ones it has).
EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: The prefix of the harness's tools as the model sees them (``mcp_aubg_act``).
TOOL_PREFIX = f"mcp_{MCP_SERVER}_"
#: How long Antigravity lets one tool call run, in seconds; its own limit is 180.
TOOL_TIMEOUT_S = 6 * 3600
#: Antigravity's tools that stay on, and ``search_web`` when ``web_search`` is on. Any
#: other tool the model calls ends its turn.
TOOLS = (
    "run_command",
    "read_file",
    "write_file",
    "edit_file",
    "manage_task",
    "update_steps",
    "list_resources",
    "read_resource",
)
#: The tools that write a file: allowed only inside the work folder.
WRITE_TOOLS = ("write_file", "edit_file")
#: The folder of the CLI's files in a ``--gemini-dir``, and the login in it.
APP_DIR = "antigravity-cli"
#: The log Antigravity itself writes under the game's home, kept with
#: ``--keep-harness-log`` beside the adapter's message log: each conversation's
#: transcript and the app's log (not its conversation database, which holds
#: every frame again). Antigravity writes these whether or not they are kept.
SESSION_LOG = (
    f".gemini/{APP_DIR}/brain/*/.system_generated/logs/*.jsonl",
    f".gemini/{APP_DIR}/log/*.log",
)
LOGIN_FILE = "antigravity-oauth-token"
#: The ``auth_method`` of a personal Google sign-in, the only login accepted.
SUBSCRIPTION_LOGIN = "consumer"
#: Not secret, copied in when present: whether the account finished its
#: first-run steps.
ONBOARDING = Path("cache") / "onboarding.json"
#: Folders and files the sandboxed process never sees (an empty folder over each
#: folder, an empty file over each file). Every ``~/.claude*`` entry is added.
HIDDEN = (
    "~/.config/aubg",
    "~/.ssh",
    "~/.aws",
    "~/.codex",
    "~/.codex-eval",
    "~/.gemini",
    "~/.config/gcloud",
    "~/.config/antigravity",
    "~/.config/gh",
    "~/.config/glab-cli",
    "~/.netrc",
    "~/.git-credentials",
)
#: Environment variables Antigravity never gets: a model or cloud key, or a
#: switch to another login (``AGY_*``: a gateway, Application Default
#: Credentials), would bill something other than the login; this tool's own
#: settings are not its. Any other key goes too (``agent_cli.SECRET_ENDS``):
#: Antigravity signs in with its login file.
ENV_DROP = (
    "AUBG_",
    "AGY_",
    "ANTHROPIC_",
    "OPENAI_",
    "GEMINI_",
    "GOOGLE_",
    "CLOUDSDK_",
    "AWS_",
    "CLAUDE",
)
#: Dropped too: the desktop keyring (the login stays in its file) and the
#: machine's own config folders.
ENV_DROP_EXACT = (
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
)
#: Where each game's folders go: the Antigravity home, the work folder and the
#: tool socket.
GAMES_DIR = Path("~/.cache/aubg/antigravity").expanduser()

_INTERRUPTED = "The decision moved on; a new message follows."
#: Antigravity shows the model an image of a tool's result only under this size.
SHOWN_IN_RESULT = 16 * 1024
#: The answer to a call whose result follows as the next message.
RESULT_FOLLOWS = "Done. The result and its images follow in the next message."
#: How long Antigravity may take to note such an answer before its turn is cancelled.
NOTED_WAIT_S = 1.0
_NO_FRAME_YET = (
    "No decision frame has been shown yet; the first one comes in the next message."
)
_EXPIRY = re.compile(r"^(.*T\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$")
#: How much new text of each of Antigravity's own logs (``log/*.log`` in the
#: game's Antigravity folder) one turn's end reads; the newest part is kept.
APP_LOG_SCAN = 1 << 20
#: A turn refused because the sign-in's subscription quota is used up: the
#: model request fails with HTTP 429 ``RESOURCE_EXHAUSTED`` ("Individual quota
#: reached. ... Resets in 69h29m34s."), Antigravity logs it and ends the turn
#: with no tool call and no error, so every later turn fails the same way.
QUOTA_LINE = re.compile(
    rb"RESOURCE_EXHAUSTED.*(?:quota reached|Resets in)"
    rb"|(?:quota reached|Resets in).*RESOURCE_EXHAUSTED",
    re.IGNORECASE,
)
QUOTA_RESET = re.compile(
    rb"Resets in ((?:\d{1,4}h)?(?:\d{1,2}m)?(?:\d{1,2}(?:\.\d+)?s)?)", re.IGNORECASE
)
_USAGE_KEYS = (
    "inputTokens",
    "cachedReadTokens",
    "cachedWriteTokens",
    "outputTokens",
    "thoughtTokens",
)


def slug(text: str) -> str:
    """``Gemini 4 Neon (High)`` and ``gemini-4-neon-high`` alike, for matching
    the names a session lists."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _login(path: Path, root: Path | None = None) -> dict[str, Any] | None:
    """The login in ``path``, or None. With ``root`` (the game's home, which
    the agent can write) the file is read without following links."""
    try:
        text = path.read_text("utf-8") if root is None else read_private(path, root)
    except (OSError, ValueError):
        return None
    return _parse_login(text)


def _parse_login(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("token"), dict):
        return None
    return data


def _expiry(path: Path) -> float:
    """When the login's token expires (seconds since the epoch), or 0."""
    return _login_expiry(_login(path))


def _login_expiry(login: dict[str, Any] | None) -> float:
    token = (login or {}).get("token") or {}
    m = _EXPIRY.match(str(token.get("expiry") or ""))
    if not m:
        return 0.0
    base, frac, zone = m.groups()
    text = base + (frac or "")[:7] + ("+00:00" if zone in (None, "Z") else zone)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def _login_back(
    home: Path,
    app: Path,
    login_home: Path,
    at_start: float,
    *,
    unchanged: bool = False,
) -> bool:
    """A login Antigravity refreshed during the game (in ``app``, its folder in
    the game's ``home``) replaces the one in the login folder; the older file is
    kept beside it as ``antigravity-oauth-token.bak-aubg``. ``at_start``: when the
    login copied into the game expires. ``unchanged``: only while the login folder
    still has that login. True when it was replaced."""
    main_login = login_home / APP_DIR / LOGIN_FILE
    # One read, never through a link: the agent can write its game home,
    # and the text checked here is the text published.
    try:
        text = read_private(app / LOGIN_FILE, home)
    except (OSError, ValueError):
        return False
    refreshed = _parse_login(text)
    now = _expiry(main_login)
    if unchanged and not 0 < now == at_start:
        return False
    if refreshed is None or _login_expiry(refreshed) <= max(at_start, now):
        return False
    if main_login.exists():
        backup = main_login.with_name(LOGIN_FILE + ".bak-aubg")
        shutil.copyfile(main_login, backup)
        backup.chmod(0o600)
    write_private(main_login, text)
    return True


class _Said:
    """What the model said in a turn: thought and message chunks, joined."""

    def __init__(self) -> None:
        self.thoughts: list[str] = []
        self.texts: list[str] = []
        self._last: str | None = None

    def add(self, kind: str, text: str) -> None:
        out = self.thoughts if kind == "thought" else self.texts
        if self._last == kind and out:
            out[-1] += text
        else:
            out.append(text)
        self._last = kind

    def reasoning(self) -> str | None:
        return "\n\n".join(t.strip() for t in self.thoughts if t.strip()) or None

    def text(self) -> str:
        return "\n".join(t.strip() for t in self.texts if t.strip())


class AntigravityAdapter(TracedAdapter):
    name = "antigravity"
    #: Only a used-up quota: a short 429 is not told apart from another failed turn.
    limits_seen = ("ended",)
    provider = "google"
    accepts_audio = False
    harness_wrapper = WRAPPER
    #: ``decide`` is not implemented: the json style refuses this adapter
    #: before a game starts (``plays_decide``), and the realtime setting plays
    #: it with the real-time tool loop (:mod:`aubg.harness.realtime_tools`).
    plays_decide = False

    def __init__(
        self,
        model: str,
        *,
        effort: str | None = "medium",
        agy_bin: str | None = None,
        login_home: Path | None = None,
        games_dir: Path | None = None,
        sandbox: bool | None = None,
        web_search: bool = False,
        log_path: Path | None = None,
        timeout_scale: float = 1.0,
        trace: bool | None = None,
        keep_harness_log: bool | None = None,
        pass_env: tuple[str, ...] = (),
    ) -> None:
        if effort is not None and effort not in EFFORTS:
            raise AdapterError(
                f"Antigravity takes the effort {', '.join(EFFORTS)}, not {effort!r}"
            )
        #: Variables the player passes on purpose (``--pass-env``).
        self._pass_env = passed_names(pass_env, ENV_DROP, ENV_DROP_EXACT)
        self.model = model
        if isolation.required():
            self.harness_wrapper += isolation.WRAPPER_SUFFIX
        self._effort = effort
        #: What :meth:`_try_session` makes its own adapter with.
        self._made_with: dict[str, Any] = {
            "effort": effort,
            "agy_bin": agy_bin,
            "login_home": login_home,
            "games_dir": games_dir,
            "sandbox": sandbox,
            "web_search": web_search,
            "timeout_scale": timeout_scale,
            "pass_env": pass_env,
        }
        #: ``aubg doctor`` without ``--model``: any model of the login will do.
        self._any_model = False
        #: ``aubg doctor`` without ``--effort``: any effort of the model will do.
        self.any_effort = False
        self._agy = (
            agy_bin
            or env_setting("AGY_BIN")
            or shutil.which("agy")
            or str(Path.home() / ".local" / "bin" / "agy")
        )
        self._login_home = Path(
            login_home or env_setting("AGY_GEMINI_DIR") or Path.home() / ".gemini"
        ).expanduser()
        login_file = self._login_home / APP_DIR / LOGIN_FILE
        login = _login(login_file)
        if login is None and not isolation.required():  # signing in needs it
            require_program(self._agy, "Antigravity", "AGY_BIN")
        if login is None and sys.platform == "darwin":
            raise AdapterError(
                f"no Antigravity login in {login_file}: on a Mac `agy` keeps the "
                "sign-in in the Keychain, and this adapter reads only that file, so "
                'signing in again does not help by itself. The part "On a Mac" of '
                "run/examples/antigravity.md names the setting with which `agy` "
                "should keep it in the file; we have not tried it on a Mac"
            )
        if login is None:
            raise AdapterError(
                f"no Antigravity login in {login_file}: run `agy` once and sign in "
                "with Google"
                + (
                    ". On Windows `agy` keeps the sign-in in the Credential Manager, "
                    "which a game cannot use: run/examples/antigravity.md says "
                    "how to keep it in this file"
                    if sys.platform == "win32"
                    else ". If you have signed in, `agy` may keep the login in the "
                    "system keyring, which a game cannot use: "
                    "run/examples/antigravity.md says what to do"
                )
            )
        method = login.get("auth_method")
        if method != SUBSCRIPTION_LOGIN:
            raise AdapterError(
                f"the login in {login_file} is not a personal Google sign-in "
                f"(auth_method {method!r}); this adapter plays on an Antigravity "
                "subscription only: sign in with Google in `agy`. To play with a Gemini "
                "API key, use --adapter gemini"
            )
        root = isolation.games_root(
            Path(games_dir).expanduser() if games_dir else games_folder(GAMES_DIR)
        )
        private_root(root, tighten=games_dir is None)
        self._games_dir = root
        self._alive: Any = None  # the game folder's GAME_ALIVE lock
        # After the checks above: a folder left by a killed game never signs
        # in a user who signed out.
        finish_left_games(
            root,
            self.name,
            f"home/.gemini/{APP_DIR}/{LOGIN_FILE}",
            lambda game, login_home, at_start: _login_back(
                game / "home",
                game / "home" / ".gemini" / APP_DIR,
                login_home,
                at_start,
                unchanged=True,
            ),
        )
        self._dir, self._alive = new_game(root, self.name)
        #: The game's home (``HOME``) and Antigravity folder (``--gemini-dir``).
        self._home = self._dir / "home"
        self._gemini = self._home / ".gemini"
        self._app = self._gemini / APP_DIR
        #: The tool socket (read-only to the sandboxed process).
        self._ctl = self._dir / "ctl"
        self._socket_path = self._ctl / "mcp.sock"
        #: The folder the agent works in: writes are allowed only here, and the
        #: zero-shot harness puts each act's sound here.
        self.workdir = self._dir / "work"
        private_dirs(self._home, self._app, self._ctl, self.workdir)
        write_private(self._app / LOGIN_FILE, login_file.read_text("utf-8"))
        self._login_at_start = _login_expiry(_login(self._app / LOGIN_FILE, self._home))
        note_login(self._dir, self._login_home, self._login_at_start)
        onboarding = self._login_home / APP_DIR / ONBOARDING
        if onboarding.is_file():
            (self._app / ONBOARDING).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(onboarding, self._app / ONBOARDING)
        # No settings of the machine's: the session's model is chosen over ACP.
        (self._app / "settings.json").write_text("{}\n", "utf-8")
        self._sandbox = sandbox_default() if sandbox is None else sandbox
        self._web_search = web_search and not isolation.required()
        self._timeout_scale = timeout_scale
        #: The game's trace (``trace``: None follows ``AUBG_TRACE``).
        self.agent_trace = AgentTrace(
            adapter=self.name,
            model=model,
            effort=effort,
            reader=AntigravityReader(TOOL_PREFIX, lambda: self._tool_names()),
            on=trace,
            login_files=[
                self._app / LOGIN_FILE,
                self._login_home / APP_DIR / LOGIN_FILE,
                *secret_files(self._socket_path),
            ],
            keep_log=keep_harness_log,
        )
        #: Antigravity's stderr goes to the trace log only when one was asked
        #: for; a kept game's message log (``--keep-harness-log``) has none.
        self._stderr_to_log = log_path is not None
        # Isolation hides it too: the agent box mounts only paths inside the
        # game's private folder (isolation.AgentBox.argv refuses any other).
        self._trace_log = TraceLog(
            log_path
            or self.agent_trace.message_log_path(
                hidden=self._sandbox or isolation.required()
            )
        )
        self._reader_thread: threading.Thread | None = None
        self._gate = StartGate()
        self._proc: subprocess.Popen[bytes] | None = None
        self._stderr: IO[bytes] | None = None
        self._inbox: queue.Queue[tuple[str, Any] | None] = queue.Queue()
        self._held: deque[tuple[str, Any] | None] = deque()
        self._bridge = McpBridge(self._socket_path, self._inbox, self._trace_log)
        self._next_id = 0
        self._session: str | None = None
        self._model_id: str | None = None
        self._accepted_effort: str | None = None
        self._selection_refused = False
        #: (model id, effort) acknowledged by each agy session, oldest first.
        self._selections: list[tuple[str, str | None]] = []
        self._seen = 0  # harness turns already given to Antigravity
        self._prompt_sent = False
        #: Starts agy and sends the rules while the game starts (:meth:`prepare`).
        self._early: threading.Thread | None = None
        self._early_error: Exception | None = None
        #: The harness's prompt in this game (:func:`aubg.usage.write_rules_early`):
        #: whether it went out while the game started, the seconds from its first
        #: sending to the model's answer (None: no answer), and whether it had to be
        #: sent a second time because the first had none.
        self.rules_early: dict[str, Any] = {
            "sent_early": False,
            "seconds": None,
            "sent_again": False,
        }
        self._rules_sent_at: float | None = None
        self._fatal: AdapterError | None = None
        self._restarts = 0  # agy started again after an exit, this game
        #: Which start of agy the reader thread belongs to: a reader of an
        #: earlier agy that outlives its stop puts nothing in the inbox.
        self._gen = 0
        #: Held while a reader checks its generation and puts in the inbox,
        #: and while a restart moves the generation on.
        self._gen_lock = threading.Lock()
        #: The open ``session/prompt`` request, while a turn runs.
        self._turn: int | None = None
        #: The tool call the harness holds: (connection, request id, call id).
        self._pending: tuple[McpConn, Any, str] | None = None
        #: ACP tool call ids of the harness's tools, by tool, oldest first.
        self._call_ids: dict[str, deque[str]] = {}
        #: Antigravity said that a tool call is done (``tool_call_update``).
        self._noted = False
        self._cancelled = False  # this turn was cancelled by the adapter
        #: Turn usage no act has carried yet, and how many turns it sums.
        self._usage: dict[str, int] = dict.fromkeys(_USAGE_KEYS, 0)
        self._turns_unreported = 0
        #: How far each of Antigravity's log files was read for a quota refusal.
        self._log_read: dict[str, int] = {}

    @property
    def model_id(self) -> str | None:
        """Model id acknowledged by session/set_model."""
        return self._model_id

    @property
    def accepted_effort(self) -> str | None:
        """Acknowledged thought level or effort suffix on the accepted id."""
        return self._accepted_effort

    @property
    def selection_refused(self) -> bool:
        """Whether the session failed to acknowledge the requested selection."""
        return self._selection_refused

    @property
    def selections(self) -> tuple[tuple[str, str | None], ...]:
        """The (model id, effort) each agy session acknowledged, oldest first.
        A restart whose session never acknowledged one adds nothing."""
        return tuple(self._selections)

    @property
    def sessions_started(self) -> int:
        """How many times agy was started in this game (1 + restarts)."""
        return 1 + self._restarts

    @property
    def effort(self) -> str | None:
        """The reasoning effort the model is chosen at (None: the model as
        named); the harness declares it as the game's reasoning budget."""
        return self._effort

    # ------------------------------------------------------------ transport

    def command(self) -> list[str]:
        """The ``agy`` command line, without the sandbox."""
        return [
            self._agy,
            "acp",
            "--gemini-dir",
            str(self._gemini),
            "--disable-telemetry",
            *(["--sandbox"] if isolation.required() else []),
        ]

    def _hidden(self) -> list[Path]:
        paths = [Path(os.path.expanduser(p)) for p in HIDDEN]
        paths += sorted(Path.home().glob(".claude*"))
        return existing(
            [
                *paths,
                self._login_home,
                *agent_cli.games_folders(GAMES_DIR, self._games_dir),
                self.agent_trace.root,
            ]
        )

    def argv(self) -> list[str]:
        """The process's command line, inside the sandbox when it is on."""
        cmd = self.command()
        if isolation.required():
            if not hasattr(self, "_agent_box"):
                self._agent_box = isolation.AgentBox(
                    "antigravity", self._dir, self._home
                )
            return self._agent_box.argv(
                cmd,
                writable=(self._home, self.workdir),
                read_only=(self._ctl,),
                cwd=self.workdir,
            )
        return self._boxed(cmd) if self._sandbox else cmd

    def _boxed(self, cmd: list[str]) -> list[str]:
        """``cmd`` in the game's sandbox."""
        hidden = self._hidden()
        return bwrap(
            cmd,
            hidden=hidden,
            show=install_root(self._agy, hidden),
            writable=(self._home, self.workdir),
            read_only=(self._ctl,),
            chdir=self.workdir,
        )

    @property
    def no_sandbox(self) -> str | None:
        """What to tell the player when no sandbox is around the agent program."""
        if self._sandbox or isolation.required():
            return None
        return no_sandbox_words(writes=True)

    def env(self) -> dict[str, str]:
        """Antigravity's environment: no key of the player's, the game's
        own home, the login kept in its file."""
        env = scrubbed_env(ENV_DROP, ENV_DROP_EXACT, self._pass_env)
        env["HOME"] = str(self._home)
        if sys.platform == "win32":  # what a program there reads for ``~``
            env["USERPROFILE"] = str(self._home)
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "1"
        return env

    def mcp_servers(self) -> list[dict[str, Any]]:
        """The one MCP server Antigravity gets: the relay to this process."""
        command, args = self._bridge.command()
        return [{"name": MCP_SERVER, "command": command, "args": args, "env": []}]

    def _start(self, inp: ConverseInput) -> None:
        with self._gate.starting():
            self._bridge.set_tools(inp.tools)
            self._bridge.listen()
            self._log_baseline()
        self._launch()

    def _log_baseline(self) -> None:
        """Mark what Antigravity's logs already hold before this game's agy
        starts: the quota scan reads only lines written after it."""
        for path in (self._app / "log").glob("*.log"):
            try:
                st = path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                self._log_read.setdefault(path.name, st.st_size)

    def _write_tool_limit(self) -> None:
        """Put the tool server's time limit where agy reads it."""
        servers = {
            s["name"]: {
                "command": s["command"],
                "args": s["args"],
                "timeoutSeconds": TOOL_TIMEOUT_S,
            }
            for s in self.mcp_servers()
        }
        config = self._gemini / "config" / "mcp_config.json"
        config.parent.mkdir(mode=0o700, exist_ok=True)
        write_private(config, json.dumps({"mcpServers": servers}))

    def _start_program(self) -> None:
        # Antigravity's own messages go to the trace log, or to a file whose end
        # an exit error quotes.
        self._stderr = (self._dir / "stderr.txt").open("wb")
        try:
            self._proc = popen(
                self.argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=(self._trace_log.file if self._stderr_to_log else None)
                or self._stderr,
                env=self.env(),
                cwd=self.workdir,
                start_new_session=True,
            )
        except OSError as exc:
            raise AdapterError(f"cannot start agy ({self._agy}): {exc}") from exc
        self._reader_thread = threading.Thread(
            target=self._read, args=(self._gen, self._proc.stdout), daemon=True
        )
        self._reader_thread.start()

    def _launch(self) -> None:
        """Start agy and open its session (the tool server already listens)."""
        with self._gate.starting():
            self._write_tool_limit()
            self._start_program()
        init = self._request(
            "initialize",
            {
                "protocolVersion": ACP_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "aubg", "version": SHOWN_VERSION},
            },
            timeout=60,
        )
        caps = (init or {}).get("agentCapabilities") or {}
        if not (caps.get("promptCapabilities") or {}).get("image"):
            raise self._fail("agy does not take images in a prompt")
        try:
            new = self._request(
                "session/new",
                {"cwd": str(self.workdir), "mcpServers": self.mcp_servers()},
                timeout=180,
            )
        except AdapterError as err:
            raise self._fail(
                f"{err}: the login copied from {self._login_home} was not accepted; "
                "run `agy` and sign in with Google again"
                if "auth" in str(err).lower()
                else str(err)
            ) from err
        self._session = str((new or {}).get("sessionId") or "")
        if not self._session:
            raise self._fail("agy session/new returned no session id")
        self._choose_model(new or {})

    def _fail(self, text: str) -> AdapterFatal:
        """A failure no later turn can recover from: every later call raises it,
        and both tracks end the game as failed on it (harness 10)."""
        self._fatal = AdapterFatal(text)
        return self._fatal

    def _choose_model(self, new: dict[str, Any]) -> None:
        """Pick the session's model (and effort) from the ones it lists."""
        self._model_id = self._accepted_effort = None
        self._selection_refused = True
        listed: list[tuple[str, str]] = []
        for m in (new.get("models") or {}).get("availableModels") or []:
            listed.append((str(m.get("modelId") or ""), str(m.get("name") or "")))
        options = new.get("configOptions") or []
        by_kind = {o.get("category"): o for o in options if isinstance(o, dict)}
        for o in (by_kind.get("model") or {}).get("options") or []:
            listed.append((str(o.get("value") or ""), str(o.get("name") or "")))
        if not listed:
            raise self._fail(
                "agy lists no models for this login: run `agy` and check that it "
                "signs in and offers a model"
            )
        if self._any_model:
            return
        base = slug(self.model)
        full = base
        if self._effort and not base.endswith(f"-{self._effort}"):
            full = f"{base}-{self._effort}"

        def find(want: str) -> str | None:
            for mid, name in listed:
                if want in (slug(mid), slug(name)):
                    return mid
            return None

        pick = find(full)
        level: tuple[str, str] | None = None
        thought = by_kind.get("thought_level")
        if pick is None and self._effort and thought is not None:
            # The model is listed once; its effort is an option of its own.
            effort = slug(self._effort)
            for o in thought.get("options") or []:
                if effort in (slug(str(o.get("value"))), slug(str(o.get("name")))):
                    level = (str(thought.get("id")), str(o.get("value")))
            pick = find(base) if level is not None else None
        if pick is None and self.any_effort:
            if any(slug(text).startswith(base) for pair in listed for text in pair):
                return
        if pick is None:
            names = ", ".join(sorted({n or m for m, n in listed}))
            raise self._fail(
                f"agy offers no model {self.model!r} at effort {self._effort}: "
                f"it offers {names}"
            )
        assert self._session is not None
        self._request(
            "session/set_model",
            {"sessionId": self._session, "modelId": pick},
            timeout=60,
            need_result=True,
        )
        self._model_id = pick
        if level is not None:
            self._request(
                "session/set_config_option",
                {"sessionId": self._session, "configId": level[0], "value": level[1]},
                timeout=60,
                need_result=True,
            )
            self._accepted_effort = level[1]
        else:
            suffix = pick.rpartition("-")[2]
            if "-" in pick and suffix in EFFORTS:
                self._accepted_effort = suffix
        self._selection_refused = False
        self._selections.append((pick, self._accepted_effort))

    def _read(self, gen: int, stdout: IO[bytes] | None) -> None:
        try:
            self._read_messages(gen, stdout)
        finally:  # a turn never waits for a reader that is gone
            with self._gen_lock:
                if gen == self._gen:
                    self._inbox.put(None)

    def _read_messages(self, gen: int, stdout: IO[bytes] | None) -> None:
        assert stdout is not None
        for line in stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            with self._gen_lock:
                if gen != self._gen:  # an earlier agy's output, after a restart
                    return
                self._trace_log.write("<", msg)  # in the trace before it is used
                self._inbox.put(("out", msg))
            self.agent_trace.observe(msg)

    def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        msg = {"jsonrpc": "2.0", **msg}
        self._trace_log.write(">", msg)
        try:
            self._proc.stdin.write((json.dumps(msg) + "\n").encode())
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as exc:
            raise self._exited() from exc

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float,
        need_result: bool = False,
    ) -> Any:
        """Send a request and wait for its answer; anything else that arrives
        meanwhile is kept, in order, for the turn reader."""
        rid = self._new_id()
        self._send({"id": rid, "method": method, "params": params})
        deadline = time.monotonic() + timeout * self._timeout_scale
        later: list[tuple[str, Any] | None] = []
        try:
            while True:
                kind, item = self._get(deadline)
                if kind == "out" and item.get("id") == rid and "method" not in item:
                    if "error" in item:
                        err = item["error"] or {}
                        raise AdapterError(f"agy {method}: {err.get('message') or err}")
                    if need_result and "result" not in item:
                        # A bare id is not an acknowledgement.
                        raise AdapterError(f"agy {method}: answer without a result")
                    return item.get("result")
                later.append((kind, item))
        except TimeoutError as exc:
            raise AdapterError(f"agy {method}: no answer in {timeout:g} s") from exc
        finally:
            self._held.extendleft(reversed(later))

    def _get(self, deadline: float) -> tuple[str, Any]:
        if self._held:
            item = self._held.popleft()
        else:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                item = agent_cli.next_message(self._inbox, left)
            except queue.Empty as exc:
                raise TimeoutError from exc
        if item is None:
            self._held.appendleft(None)  # every later read fails the same way
            raise self._exited()
        return item

    def _exit_how(self) -> str:
        """``exit code N`` or ``signal NAME``: how agy ended."""
        code: int | None = None
        if self._proc is not None:
            try:
                code = self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                code = None
        if code is None:
            return "output closed, still running"
        if code < 0:
            try:
                return f"signal {signal.Signals(-code).name}"
            except ValueError:
                return f"signal {-code}"
        return f"exit code {code}"

    def _exited(self) -> AdapterError:
        """The error for agy's exit: ``agy exited (exit code N)`` and the end of
        its stderr, or, with no restart left, the fatal error that ends the
        game (it names only how agy ended)."""
        how = self._exit_how()
        if self._restarts < MAX_RESTARTS:
            return AdapterError(f"agy exited ({how}){self._stderr_tail()}")
        self._fatal = AdapterFatal(
            f"agy exited ({how}); no restart left "
            f"({self._restarts}/{MAX_RESTARTS} used); ending the game as failed"
        )
        return self._fatal

    def _gone(self) -> bool:
        """agy's output closed or the process ended."""
        if self._proc is None:
            return False
        return (
            bool(self._held and self._held[0] is None) or self._proc.poll() is not None
        )

    def _restart(self, inp: ConverseInput) -> None:
        """Start agy again after it exited, or end the game when no restart is
        left. The new agy gets the same command, environment and game home;
        the harness's prompt and then only the newest message go to it."""
        if self._restarts >= MAX_RESTARTS:
            raise self._exited()
        how = self._exit_how()
        self._restarts += 1
        self._trace_log.write(
            "!", {"agy_exited": how, "restart": self._restarts, "of": MAX_RESTARTS}
        )
        # Only how agy ended: no stderr, argv or environment in this line.
        report(
            "agy exited (%s); restart %d/%d; the restarted agy starts without "
            "the game's earlier conversation.",
            how,
            self._restarts,
            MAX_RESTARTS,
        )
        self._stop()
        # Before the drain: a reader of the old agy that outlived the stop
        # puts nothing in the inbox from here on.
        with self._gen_lock:
            self._gen += 1
        self._held.clear()
        while True:  # what the old agy and its tool connection left
            try:
                self._inbox.get_nowait()
            except queue.Empty:
                break
        self._session = None
        # The new session has acknowledged nothing yet; the earlier one's
        # selection stays in ``selections``.
        self._model_id = self._accepted_effort = None
        self._selection_refused = False
        self._prompt_sent = False
        self._turn = None
        self._pending = None
        self._call_ids = {}
        self._cancelled = False
        self._bridge.listed.clear()
        users = [i for i, t in enumerate(inp.turns) if isinstance(t, UserTurn)]
        self._seen = users[-1] if users else len(inp.turns)
        try:
            self._launch()
        except AdapterError as err:
            self._fatal = AdapterFatal(f"agy did not start again: {err}")
            raise self._fatal from err

    @property
    def restarts(self) -> int:
        """How many times agy was started again in this game (0: a clean play)."""
        return self._restarts

    def _stop(self) -> None:
        """Stop agy's process group (agy and the tool relay it started)."""
        if self._proc is not None and sys.platform == "win32":
            stop_program(self._proc)
            self._proc = None
        if self._proc is not None:
            try:
                if self._proc.stdin is not None:
                    self._proc.stdin.close()
            except OSError:
                pass
            boxed = agent_cli.end_sandbox(self._proc, group=True)
            for sig in () if boxed else (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self._proc.pid, sig)
                except OSError:
                    pass
                try:
                    self._proc.wait(timeout=10)
                    break
                except subprocess.TimeoutExpired:
                    continue
            self._proc = None
        if self._reader_thread is not None:  # the agent's last messages
            self._reader_thread.join(timeout=5)
            self._reader_thread = None
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None

    def _stderr_tail(self) -> str:
        try:
            said = (self._dir / "stderr.txt").read_bytes()
        except OSError:
            return ""
        text = said.decode("utf-8", "replace").strip()
        if len(text) > 400:  # a help text ends it; the reason stands first
            text = f"{text.splitlines()[0][:200]} ... {text[-200:]}"
        return f": {text}" if text else ""

    # ------------------------------------------------------------ events

    def tools_on(self) -> list[str]:
        return [*TOOLS, *(["search_web"] if self._web_search else [])]

    def _tool_names(self) -> set[str]:
        return {str(t["name"]) for t in self._bridge.tools}

    def harness_tool(self, call: dict[str, Any]) -> str | None:
        """The harness tool an ACP tool call is, or None: ``mcp_aubg_<tool>``,
        or (agy 1.5.26) ``call_mcp_tool`` titled ``MCP Tool <tool>``; only for
        a tool of this game's own list (:func:`agy_harness_tool`)."""
        return agy_harness_tool(call, TOOL_PREFIX, self._tool_names())

    def tool_allowed(self, name: str, raw_input: Any = None) -> bool:
        """Whether a tool call may run: the harness's tools, and Antigravity's
        basic tools (a write only inside the work folder)."""
        if (
            isolation.required()
            and isinstance(raw_input, dict)
            and raw_input.get("BypassSandbox")
        ):
            return False
        if name.startswith(TOOL_PREFIX):
            return True
        if name not in self.tools_on():
            return False
        if name in WRITE_TOOLS:
            path = raw_input.get("Path") if isinstance(raw_input, dict) else None
            if not isinstance(path, str):
                return False
            return inside(self.workdir, path)
        return True

    def _permission(self, rid: Any, params: dict[str, Any]) -> None:
        """Answer ``session/request_permission``: allow once what is allowed,
        refuse the rest."""
        call = params.get("toolCall") or {}
        ok = self.harness_tool(call) is not None or self.tool_allowed(
            str(call.get("name") or ""), call.get("rawInput")
        )
        kinds = (
            ("allow_once", "allow_always") if ok else ("reject_once", "reject_always")
        )
        pick = None
        for want in kinds:
            pick = next(
                (
                    o.get("optionId")
                    for o in params.get("options") or []
                    if o.get("kind") == want
                ),
                None,
            )
            if pick is not None:
                break
        outcome: dict[str, Any] = (
            {"outcome": "selected", "optionId": pick}
            if pick is not None
            else {"outcome": "cancelled"}
        )
        self._send({"id": rid, "result": {"outcome": outcome}})

    def _cancel(self) -> None:
        if self._session and not self._cancelled:
            self._cancelled = True
            self._send(
                {"method": "session/cancel", "params": {"sessionId": self._session}}
            )

    def _event(self, msg: dict[str, Any], said: _Said) -> bool:
        """Take one message from Antigravity; True when it ends the turn."""
        method = msg.get("method")
        if method is not None and "id" in msg:  # a request to this client
            if method == "session/request_permission":
                if self._cancelled:
                    self._send(
                        {
                            "id": msg["id"],
                            "result": {"outcome": {"outcome": "cancelled"}},
                        }
                    )
                else:
                    self._permission(msg["id"], msg.get("params") or {})
            else:
                self._send(
                    {
                        "id": msg["id"],
                        "error": {"code": -32601, "message": "not supported"},
                    }
                )
            return False
        if method == "session/update":
            update = (msg.get("params") or {}).get("update") or {}
            kind = update.get("sessionUpdate")
            content = update.get("content") or {}
            if kind == "agent_thought_chunk" and isinstance(content, dict):
                said.add("thought", str(content.get("text") or ""))
            elif kind == "agent_message_chunk" and isinstance(content, dict):
                said.add("text", str(content.get("text") or ""))
            elif kind == "tool_call":
                name = str(update.get("name") or "")
                tool = self.harness_tool(update)
                if tool is not None:
                    if update.get("toolCallId"):
                        self._call_ids.setdefault(tool, deque()).append(
                            str(update["toolCallId"])
                        )
                elif not self.tool_allowed(name, update.get("rawInput")):
                    # A tool that asks no permission (or a write outside the
                    # work folder): the turn stops here.
                    self._trace_log.write("!", {"refused_tool": name})
                    self._cancel()
            elif kind == "tool_call_update" and update.get("status") == "completed":
                self._noted = True
            return False
        if self._turn is not None and msg.get("id") == self._turn and method is None:
            self._end_turn(msg)
            return True
        return False

    def _end_turn(self, msg: dict[str, Any]) -> None:
        self._turn = None
        self._cancelled = False
        result = msg.get("result")
        usage = result.get("usage") if isinstance(result, dict) else None
        if isinstance(usage, dict):
            for key in _USAGE_KEYS:
                value = usage.get(key)
                if isinstance(value, int) and value > 0:
                    self._usage[key] += value
            self._turns_unreported += 1
        quota = self._quota_refused()
        if quota is not None:
            self._fatal = quota
            raise quota
        if "error" in msg:
            err = msg["error"] or {}
            raise AdapterError(
                f"agy turn failed: {str(err.get('message') or err)[:400]}"
            )

    def _quota_refused(self) -> AdapterFatal | None:
        """The usage-limit error when Antigravity's own log says, since the last
        turn's end (or since this game's agy started), that the model request
        was refused for quota.

        Antigravity ends such a turn with no tool call and no error, and only
        its log names the HTTP 429 ``RESOURCE_EXHAUSTED``; every later turn
        fails the same way, so the game ends here instead of missing frames
        until its act timeout. The error is fixed words and the reset time,
        never the log line, so no account or token can reach it."""
        found: bytes | None = None
        for path in sorted((self._app / "log").glob("*.log")):
            # agy (sandboxed) owns this folder: no link is followed, and a
            # FIFO or device is never read (nor blocks the open).
            try:
                if sys.platform == "win32":
                    from aubg.adapters import windows  # noqa: PLC0415

                    if windows.is_link(path):
                        continue
                    flags = os.O_BINARY
                else:
                    flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
                fd = os.open(path, os.O_RDONLY | flags)
            except OSError:
                continue
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    continue
                size = st.st_size
                start = self._log_read.get(path.name, 0)
                if size < start:
                    start = 0  # a new file of the same name
                start = max(start, size - APP_LOG_SCAN)
                text = read_at(fd, size - start, start)
            except OSError:
                continue
            finally:
                os.close(fd)
            # Only whole lines: a line still being written is read next time.
            end = text.rfind(b"\n") + 1
            self._log_read[path.name] = start + end
            for line in text[:end].splitlines():
                if QUOTA_LINE.search(line):
                    found = line
        if found is None:
            return None
        reset = QUOTA_RESET.search(found)
        when = (
            f"in {reset.group(1).decode().lower()}" if reset and reset.group(1) else ""
        )
        return usage_limit("agy", "HTTP 429 RESOURCE_EXHAUSTED", when)

    # ----------------------------------------------------------- tool bridge

    def _answer(self, results: ToolResultsTurn) -> UserTurn | None:
        """Answer the open tool call with its result: the text, then each image
        after its label, as MCP content. With an image that Antigravity would only
        save as a file, the answer says that the result follows, and the result is
        returned as the message to send next."""
        assert self._pending is not None
        conn, rid, call_id = self._pending
        found = [r for r in results.results if r.call_id == call_id] or results.results
        result = found[0]
        large = any(len(img.data) >= SHOWN_IN_RESULT for img in result.images)
        if not large or result.is_error:
            self._bridge.answer(conn, rid, result)
            self._pending = None
            return None
        self._noted = False
        self._bridge.answer(conn, rid, ToolResult(call_id, result.name, RESULT_FOLLOWS))
        self._pending = None
        self._wait_noted()
        return UserTurn(result.text, result.images)

    def _wait_noted(self) -> None:
        """Wait until Antigravity has noted the answer to its call, so that the
        cancelled turn keeps it: it says so with a ``tool_call_update``."""
        until = time.monotonic() + NOTED_WAIT_S
        said = _Said()
        while self._turn is not None and not self._noted:
            try:
                kind, item = self._get(until)
            except TimeoutError:
                return
            if kind == "call":
                conn, rid, _params = item
                self._bridge.refuse(conn, rid, _INTERRUPTED)
            elif kind == "out":
                self._event(item, said)

    # ------------------------------------------------------------- turns

    def _prompt(self, blocks: list[dict[str, Any]]) -> None:
        assert self._session is not None
        rid = self._new_id()
        self._send(
            {
                "id": rid,
                "method": "session/prompt",
                "params": {"sessionId": self._session, "prompt": blocks},
            }
        )
        self._turn = rid
        self._cancelled = False

    def _send_rules(self, system: str, deadline: float, early: bool = False) -> None:
        """The first message: the harness's prompt; wait for the model's answer.
        ``early``: it goes out before the first frame."""
        now = time.monotonic()
        self._prompt([{"type": "text", "text": system}])
        if self._rules_sent_at is None:
            self._rules_sent_at = now
            self.rules_early["sent_early"] = early
        elif self.rules_early["seconds"] is None:
            self.rules_early["sent_again"] = True
        said = _Said()
        while self._turn is not None:
            try:
                kind, item = self._get(deadline)
            except TimeoutError as exc:
                self._interrupt()
                raise answered_late() from exc
            if kind == "call":
                conn, rid, _params = item
                self._bridge.refuse(conn, rid, _NO_FRAME_YET)
            elif kind == "out":
                self._event(item, said)
        if self.rules_early["seconds"] is None:  # not for an agy started again later
            took = time.monotonic() - self._rules_sent_at
            self.rules_early["seconds"] = round(took, 3)
        if not self._bridge.listed.is_set():
            raise self._fail(f"agy did not connect the {MCP_SERVER} tool server")
        self._prompt_sent = True

    def _interrupt(self) -> None:
        """Cancel the open turn (``session/cancel``) and wait for its end."""
        if self._turn is None:
            return
        self._cancel()
        if self._pending is not None:
            conn, rid, _ = self._pending
            self._bridge.refuse(conn, rid, _INTERRUPTED)
            self._pending = None
        deadline = time.monotonic() + 30 * self._timeout_scale
        ignored = _Said()
        try:
            while self._turn is not None:
                kind, item = self._get(deadline)
                if kind == "call":
                    conn, rid, _params = item
                    self._bridge.refuse(conn, rid, _INTERRUPTED)
                elif kind == "out":
                    self._event(item, ignored)
        except (AdapterError, TimeoutError):
            pass
        self._turn = None
        self._cancelled = False

    def decide(self, inp: DecisionInput) -> Decision:
        raise AdapterError("the antigravity adapter plays the zero-shot harness only")

    def _user_blocks(self, turns: list[UserTurn]) -> list[dict[str, Any]]:
        """One text block, then the images. Antigravity joins a prompt's text
        blocks and puts its images after them, so each image's label is a line
        of the text, in the images' order."""
        lines: list[str] = []
        images: list[dict[str, Any]] = []
        for t in turns:
            lines.append(t.text)
            for img in t.images:
                lines.append(img.label)
                images.append(
                    {
                        "type": "image",
                        "data": base64.b64encode(img.data).decode(),
                        "mimeType": img.mime,
                    }
                )
        return [{"type": "text", "text": "\n".join(lines)}, *images]

    def preflight(self) -> None:
        """Before a game is asked for: the program is installed (the login was
        checked when the adapter was made), the sandbox starts, and ``agy`` opens a
        session with the model at its effort."""
        if not isolation.required():
            require_program(self._agy, "Antigravity", "AGY_BIN")
            check_command(self._agy, self.command()[1:], "Antigravity", "AGY_BIN")
            if self._sandbox:
                try_sandbox(self._boxed(SANDBOX_TRY))
            self._try_session()
            return
        try_isolated(
            "antigravity", self._agy, "Antigravity", "AGY_BIN", self._dir.parent
        )

    def _try_session(self) -> None:
        """Open a session as a game does and end it, without a prompt: which models and
        efforts a login has, and whether this ``agy`` takes our command line, only
        ``agy`` can say, and in the game it would say so after the start. It is an
        adapter of its own, so nothing of the try is left in the game's folders."""
        from aubg.harness.stop import quick_presses_wait  # noqa: PLC0415 - a circle

        tried = type(self)(
            self.model, **self._made_with, trace=False, keep_harness_log=False
        )
        tried._any_model = self.model == self.name
        tried.any_effort = self.any_effort
        try:
            check_tool_socket(tried)  # its own words for a home path that is too long
            tried._start(ConverseInput("", [], [], timeout_s=0))
        finally:
            # A second quick Ctrl-C would leave the try's copy of the sign-in behind.
            with quick_presses_wait():
                tried.close()

    def prepare(self, system: str, tools: list[ToolSpec]) -> None:
        """While the game starts: open the session and send the harness's prompt, in a
        thread of its own. The model answers that message first, which some take most
        of a decision for; without this the first decision pays for it. The messages
        and their order are the same either way."""
        if self._early is not None or self._proc is not None:
            return

        def work() -> None:
            inp = ConverseInput(system, tools, [])
            try:
                self._open(inp)
                deadline = time.monotonic() + EARLY_RULES_S * self._timeout_scale
                self._send_rules(system, deadline, early=True)
            except AdapterFatal as err:
                self._fatal = err
            except AdapterError:
                pass  # agy exited or was slow: the first turn starts it or asks again
            except Exception as err:  # handed to the first turn
                self._early_error = err

        self._early = threading.Thread(
            target=work, name="aubg-agent-rules", daemon=True
        )
        self._early.start()

    def _early_done(self, deadline: float) -> bool:
        """Wait for :meth:`prepare`'s thread until *deadline*; whether it has ended.
        Until then nothing else may read agy's messages."""
        while self._early is not None and self._early.is_alive():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self._early.join(min(left, 0.5))  # Ctrl-C is heard between the waits
        return True

    def _open(self, inp: ConverseInput) -> None:
        try:
            self._start(inp)
        except AdapterFatal as err:
            self._fatal = err
            raise
        except AdapterError as err:  # no session: no later turn can play
            raise self._fail(f"{err}{ENDS_GAME}") from err

    def read_rules(self, inp: ConverseInput) -> dict[str, Any]:
        """Before an Asynchronous game's first frame: start agy and give it the rules
        (their own turn), so that the first decision needs only the frame. Unlike
        :meth:`prepare` it waits for the answer; one game uses one of the two.
        Returns how it went (``rules_early``)."""
        deadline = time.monotonic() + inp.timeout_s * self._timeout_scale
        self._ready(inp)
        if not self._prompt_sent:
            try:
                self._send_rules(inp.system, deadline, early=True)
            finally:
                self._call_ids.clear()  # an act tried before any frame was refused
        return dict(self.rules_early)

    def _ready(self, inp: ConverseInput) -> None:
        """agy runs, started or started again when it is not; raises when the
        game cannot be played on."""
        if self._fatal is not None:
            raise self._fatal
        if self._gone():
            self._restart(inp)
        if self._proc is None:
            self._open(inp)

    def converse(self, inp: ConverseInput) -> ModelTurn:
        t0 = time.monotonic()
        deadline = t0 + inp.timeout_s * self._timeout_scale
        if not self._early_done(deadline):
            # The answer to the rules is still coming: this turn is late, and the
            # next one brings the newest frame.
            self._seen = len(inp.turns)
            raise answered_late()
        if self._early_error is not None:
            error, self._early_error = self._early_error, None
            raise error
        self._ready(inp)
        new = inp.turns[self._seen :]
        self._seen = len(inp.turns)
        results = [t for t in new if isinstance(t, ToolResultsTurn)]
        users = [t for t in new if isinstance(t, UserTurn)]
        if self._pending is not None and results:
            follows = self._answer(results[-1])
            if follows is not None:
                users.insert(0, follows)
        if not self._prompt_sent:
            self._send_rules(inp.system, deadline)
        if users:
            if self._turn is not None:
                self._interrupt()  # the harness moved on (a missed decision)
            self._prompt(self._user_blocks(users))
        if self._turn is None:
            raise AdapterError("no open turn and no new message")
        return self._until_call_or_end(t0, deadline)

    def _until_call_or_end(self, t0: float, deadline: float) -> ModelTurn:
        said = _Said()
        try:
            while True:
                kind, item = self._get(deadline)
                if kind == "call":
                    return self._call(item, t0, said)
                if kind == "cancelled":
                    conn, rid = item
                    if self._pending is not None and self._pending[:2] == (conn, rid):
                        self._pending = None
                    continue
                if self._event(item, said):
                    return self._model_turn([], said, t0)
        except TimeoutError as exc:
            self._interrupt()
            raise answered_late() from exc

    def _call(self, item: Any, t0: float, said: _Said) -> ModelTurn:
        """A tool call: take what Antigravity said before it, then hand it over."""
        conn, rid, params = item
        name = str(params.get("name") or "")
        # Antigravity writes what led to the call (its thinking, the tool call
        # and the permission it asked) before it makes the call, so whatever is
        # still queued is taken now, without waiting.
        later: list[tuple[str, Any] | None] = []
        while True:
            if self._held:
                queued = self._held.popleft()
            else:
                try:
                    queued = self._inbox.get_nowait()
                except queue.Empty:
                    break
            if queued is None:
                later.append(None)
                break
            kind, nxt = queued
            if kind == "out" and not (
                self._turn is not None and nxt.get("id") == self._turn
            ):
                self._event(nxt, said)
            else:
                later.append(queued)  # a later call, or the turn's end
        self._held.extendleft(reversed(later))
        ids = self._call_ids.get(name)
        call_id = ids.popleft() if ids else f"mcp-{rid}"
        args = params.get("arguments")
        call = ToolCall(call_id, name, {})
        if isinstance(args, dict):
            call.arguments = args
        elif args is not None:
            call.error = "arguments must be an object"
        self._pending = (conn, rid, call_id)
        return self._model_turn([call], said, t0)

    def _take_usage(self, wall_s: float | None) -> Usage:
        """The turns that ended since the last report, once each."""
        u, self._usage = self._usage, dict.fromkeys(_USAGE_KEYS, 0)
        turns, self._turns_unreported = self._turns_unreported, 0
        read, written = u["cachedReadTokens"], u["cachedWriteTokens"]
        return Usage(
            provider=self.provider,
            model=self.model,
            calls=turns,
            input_tokens=u["inputTokens"] + read + written,
            cached_input_tokens=read,
            cache_write_input_tokens=written,
            output_tokens=u["outputTokens"],
            reasoning_tokens=u["thoughtTokens"],
            model_wall_s=wall_s,
            billing="subscription",
        )

    def _model_turn(self, calls: list[ToolCall], said: _Said, t0: float) -> ModelTurn:
        return ModelTurn(
            assistant=AssistantTurn(said.text(), calls, raw=None),
            # Antigravity streams the model's thinking as summaries.
            reasoning=said.reasoning(),
            reasoning_kind=ReasoningKind.summary,
            usage=self._take_usage(round(time.monotonic() - t0, 3)),
        )

    def unreported_usage(self) -> Usage | None:
        """For the game's end: the usage no act carried. A turn still open is
        cancelled first, since Antigravity reports a turn's usage when it ends."""
        if not self._early_done(time.monotonic()):  # the rules' answer
            if self._turn is None:
                return None  # agy is only starting
            try:
                self._cancel()
            except AdapterError:
                pass
            if not self._early_done(time.monotonic() + 30 * self._timeout_scale):
                return None
        if self._proc is not None and self._turn is not None:
            try:
                self._interrupt()
            except AdapterError:
                pass
        if self._turns_unreported == 0:
            return None
        return self._take_usage(None)

    def close(self) -> None:
        """Stop Antigravity, copy a refreshed login back, close the trace and
        remove the game's folders (the work folder's sound files are in the run
        folder)."""
        self._gate.shut()
        self._stop()
        self._early_done(time.monotonic() + 10)  # agy is gone, so it ends at once
        self._bridge.close()
        self._copy_login_back()
        self._trace_log.close()
        self.agent_trace.close()
        if hasattr(self, "_agent_box"):
            self._agent_box.close()
        self.agent_trace.keep_harness_log(self._home, SESSION_LOG)
        remove_game(self._dir, self._alive)
        self._alive = None

    def _copy_login_back(self) -> None:
        """See :func:`_login_back`."""
        _login_back(self._home, self._app, self._login_home, self._login_at_start)
