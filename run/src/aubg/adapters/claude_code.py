"""Play the zero-shot harness through Claude Code (``aubg play --adapter claude-code``).

The adapter runs one ``claude -p`` process per game and talks to it in
stream-json on stdin and stdout, with the participant's own Claude Code login
(a Claude subscription sign-in; no API key is passed). Claude Code stays the
agent it is:

* Claude Code keeps its own system prompt. The harness's system prompt goes in
  as a Claude Code skill, ``aubg-match`` (its ``SKILL.md`` holds the prompt
  unchanged), that the first user message invokes, the way a user types
  ``/aubg-match``. Claude Code puts the skill's text into the conversation and
  the model answers it; the first decision frame follows as the next message.
* The harness's tools (``act``, and ``frames`` when the game offers every
  frame) reach Claude Code as the MCP server ``aubg`` (the model sees
  ``mcp__aubg__act`` and ``mcp__aubg__frames``). Claude Code starts
  :mod:`aubg.adapters.mcp_relay` for it, which relays the protocol over a Unix
  socket in the game's folder to this process, so a tool call waits for the
  harness's answer. The images of an answer go back as MCP image content, which
  Claude Code gives the model as images.
* Claude Code's basic tools stay on: Bash, Read (which also views images),
  Write and Edit in the game's work folder, and web search. Sub-agents, web
  fetch, other MCP servers, plugins' tools and hooks are off, and the
  permission mode never prompts (anything not allowed is refused). The
  zero-shot harness puts each act's sound in the work folder as a WAV file
  (``sound/<first>-<last>.wav``) and names it in the act result.
* On Linux with ``bwrap`` installed, Claude Code runs in a sandbox of its own:
  ``/`` read-only, a private ``/tmp``, the usual credential folders (this
  tool's key, SSH, cloud, git and other agents' logins, every ``~/.claude*``
  folder) hidden, and only the game's Claude Code folder and work folder
  writable. Claude Code needs the network to reach its model, so the sandbox
  keeps it; commands the model runs have the network too.

Each game gets a Claude Code folder of its own (``CLAUDE_CONFIG_DIR``) holding
only the login: the Claude sign-in of ``.credentials.json`` in
``$CLAUDE_CONFIG_DIR`` (or ``~/.claude``) is copied in, so the machine's own
``CLAUDE.md``, settings, skills, plugins, hooks, memory and MCP servers never
reach the game. The copy is kept in step with the login folder before Claude
Code starts (at the first frame, maybe long after the client started) and at
each decision: a newer sign-in there (refreshed by you or another game, which
spends the copy's refresh token) is copied in, and a sign-in Claude Code
refreshed during the game is copied back by the next decision and on
:meth:`ClaudeCodeAdapter.close` (the older file is kept beside it as
``.credentials.json.bak-aubg``). Model and cloud keys are never passed on, so
only the subscription can be billed.

Claude Code's folder for the game is deleted when the game ends (it holds the
login), so the adapter keeps a trace of the game from Claude Code's messages, on
by default: ``~/.cache/aubg/traces/<session_id>.jsonl``
(:mod:`aubg.adapters.agent_trace`).

Claude Code keeps the conversation itself (and compacts it when it grows), so
the harness's image trimming does not apply to what it holds. Token usage is
what Claude Code reports for each model sampling; a sampling counts once, with
the act that follows it.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import IO, Any

from aubg.adapters import agent_cli, isolation
from aubg.adapters.agent_cli import (
    MCP_SERVER,
    SANDBOX_TRY,
    McpBridge,
    McpConn,
    StartGate,
    TraceLog,
    bwrap,
    check_command,
    existing,
    finish_left_games,
    games_folder,
    install_root,
    new_game,
    no_sandbox_words,
    note_login,
    passed_names,
    popen,
    private_dirs,
    private_root,
    read_private,
    remove_game,
    require_program,
    rule_path,
    sandbox_default,
    scrubbed_env,
    secret_files,
    stop_program,
    try_isolated,
    try_sandbox,
    write_private,
)
from aubg.adapters.agent_cli import redact_images as redact_images
from aubg.adapters.agent_trace import (
    AgentTrace,
    ClaudeCodeReader,
    TracedAdapter,
)
from aubg.adapters.base import (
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
    UserTurn,
    answered_late,
    call_missed,
    first_call_refused,
    refused_at_first,
    safeguard_stop,
    usage_limit,
)
from aubg.network import env_setting
from aubg.progress import report
from aubg.wire.models import ReasoningKind, Usage

#: The name this adapter adds to the harness version (``harness-N-...-ccskill``):
#: Claude Code's own system prompt comes first and the harness's prompt is a skill.
WRAPPER = "ccskill"
SKILL_NAME = "aubg-match"
SKILL_DESCRIPTION = (
    "Play one AUBG battle-royale match: how the match runs, the act and frames "
    "tools, and the controls."
)
#: The reasoning efforts ``claude --effort`` takes.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: Claude Code's built-in tools that stay on (``--tools``); web search is added
#: unless turned off. Every other built-in tool is off: sub-agents, web fetch,
#: skills the model would load itself, and the rest.
TOOLS = ("Bash", "Read", "Edit", "Write")
#: Refused even if a later Claude Code turns them on by default.
TOOLS_DENIED = ("Agent", "Task", "WebFetch", "Skill")
#: Folders and files the sandboxed process never sees (an empty folder over each
#: folder, an empty file over each file). Every ``~/.claude*`` entry is added.
HIDDEN = (
    "~/.config/aubg",
    "~/.ssh",
    "~/.aws",
    "~/.codex",
    "~/.codex-eval",
    "~/.gemini",
    "~/.config/gh",
    "~/.config/glab-cli",
    "~/.netrc",
    "~/.git-credentials",
)
#: Environment variables Claude Code never gets: a model or cloud key, or a
#: provider switch, would bill something other than the login, a Claude Code
#: setting of the machine's would change the game, and this tool's own
#: settings are not its. Any other key goes too (``agent_cli.SECRET_ENDS``): Claude
#: Code signs in with its login file.
ENV_DROP = (
    "AUBG_",
    "ANTHROPIC_",
    "OPENAI_",
    "GEMINI_",
    "GOOGLE_",
    "AWS_",
    "CLAUDE_",
    "CLAUDECODE",
)
#: How long Claude Code waits for one harness tool call (milliseconds): an act
#: waits for the game, so this is long, and the harness's own timeouts decide.
TOOL_TIMEOUT_MS = 6 * 3600 * 1000
#: Seconds to wait, after a tool call, for the rest of the sampling that made it
#: (its reasoning and its final token count) before handing the call over.
CALL_GRACE_S = 2.0
#: How Claude Code says that the account's allowance is used up: "You've hit your weekly
#: limit · resets Dec 25, 5pm (<time zone>)". A short 429 or an overloaded server reads
#: otherwise ("API Error: ..."), and so does the fast mode's own limit; those pass.
USAGE_LIMIT = re.compile(
    r"You.ve hit your (?!fast )[\w' -]{0,40}limit\b(?: · resets ([^()\n]{1,40}))?"
)
#: The login file in a Claude Code folder, and the key of the Claude sign-in in
#: it (other keys, such as MCP servers' logins, are never copied).
LOGIN_FILE = ".credentials.json"
LOGIN_KEY = "claudeAiOauth"
#: Claude Code's words for a refused sign-in, when it gives no HTTP status.
SIGN_IN_REFUSED = re.compile(
    r"API Error: 401|authentication_error|failed to authenticate|run /login"
    r"|OAuth token",
    re.IGNORECASE,
)
#: How long a refused model call waits for the newer sign-in before it is made again.
#: The game that renewed it passes it on within ``LOGIN_LOOK_S``; a program that copies
#: it between login folders may take some seconds more.
SIGN_IN_WAIT_S = 20.0
#: How often a game that waits for Claude Code looks whether it renewed the sign-in.
LOGIN_LOOK_S = 0.5
#: The scope of a sign-in that may call the model on the subscription (an
#: Anthropic Console sign-in has none: it makes an API key instead).
SUBSCRIPTION_SCOPE = "user:inference"
#: Where each game's folders go: the Claude Code folder, the work folder, the
#: tool socket and the settings.
GAMES_DIR = Path("~/.cache/aubg/claude-code").expanduser()

_INTERRUPTED = "The decision moved on; a new message follows."
_NO_FRAME_YET = (
    "No decision frame has been shown yet; the first one comes in the next message."
)


NO_SOCAT = (
    f"with {isolation.SWITCH}=required Claude Code runs its commands in a sandbox of its "
    "own, which needs socat, and socat is not in /usr/bin or /bin. On Ubuntu and Debian: "
    "sudo apt install socat"
)

#: Without it Claude Code gives the model a PowerShell tool in place of Bash.
NO_GIT_BASH = (
    "Claude Code on Windows needs Git for Windows for its Bash tool, or the game would "
    "be played with other tools: install it from https://git-scm.com/downloads/win, or "
    "set CLAUDE_CODE_GIT_BASH_PATH to its bash.exe"
)


def git_bash() -> str | None:
    """The ``bash.exe`` of Git for Windows, or None."""
    named = env_setting("CLAUDE_CODE_GIT_BASH_PATH")
    if named:
        return named if os.path.isfile(named) else None
    places: list[Path] = []
    git = shutil.which("git")
    if git:  # <Git>/cmd/git.exe, or in <Git>/bin or <Git>/mingw64/bin
        places += list(Path(git).resolve().parents)[1:3]
    for name, below in (
        ("ProgramFiles", "Git"),
        ("ProgramFiles(x86)", "Git"),
        ("LOCALAPPDATA", "Programs/Git"),
    ):
        if os.environ.get(name):
            places.append(Path(os.environ[name]) / below)
    # Never another bash.exe: the one in System32 is WSL's, a different machine.
    return next(
        (str(p / "bin" / "bash.exe") for p in places if (p / "bin/bash.exe").is_file()),
        None,
    )


def skill_text(system: str, description: str = SKILL_DESCRIPTION) -> str:
    """The ``SKILL.md`` of the harness's prompt: Claude Code's skill header, then
    the prompt unchanged."""
    return f"---\nname: {SKILL_NAME}\ndescription: {description}\n---\n\n{system.rstrip()}\n"


def _sign_in(path: Path, root: Path | None = None) -> dict[str, Any] | None:
    """The Claude sign-in of a login file, or None. With ``root`` (the game's
    home, which the agent can write) the file is read without following links."""
    try:
        text = path.read_text("utf-8") if root is None else read_private(path, root)
        data = json.loads(text)
    except (OSError, ValueError):
        return None
    oauth = data.get(LOGIN_KEY) if isinstance(data, dict) else None
    return oauth if isinstance(oauth, dict) else None


def _expires_at(sign_in: Any) -> int:
    """When a sign-in expires (milliseconds since the epoch), or 0."""
    if not isinstance(sign_in, dict):
        return 0
    try:
        return int(sign_in.get("expiresAt") or 0)
    except (TypeError, ValueError):
        return 0


def _expires(path: Path, root: Path | None = None) -> int:
    return _expires_at(_sign_in(path, root))


def _is_subscription(sign_in: dict[str, Any]) -> bool:
    scopes = sign_in.get("scopes")
    return not isinstance(scopes, list) or SUBSCRIPTION_SCOPE in scopes


def _sign_in_command(login_home: Path) -> str:
    """How to sign in to ``login_home``, with its backquotes: the plain command in the
    usual folder, since it runs in every shell; another folder is named, quoted."""
    if login_home == Path.home() / ".claude":
        return "`claude auth login`"
    if login_home == Path(os.environ.get("CLAUDE_CONFIG_DIR") or "-").expanduser():
        # The shell has it too, or it was set for this one command only.
        return "`claude auth login`, with CLAUDE_CONFIG_DIR set as for this command"
    if sys.platform == "win32":  # PowerShell
        folder = str(login_home).replace("'", "''")
        return f"`$env:CLAUDE_CONFIG_DIR = '{folder}'; claude auth login`"
    return f"`CLAUDE_CONFIG_DIR={shlex.quote(str(login_home))} claude auth login`"


def _sign_in_refused(status: Any, said: str) -> bool:
    """Whether a turn ended because Claude Code's sign-in was refused."""
    return status == 401 or (
        status is None and SIGN_IN_REFUSED.search(said) is not None
    )


def _login_back(
    home: Path, login_home: Path, at_start: float, *, unchanged: bool = False
) -> bool:
    """A sign-in Claude Code refreshed during the game (``home``) replaces the
    one in the login folder; the rest of that file is kept, and the older file is
    kept beside it as ``.credentials.json.bak-aubg``. ``at_start``: when the
    sign-in copied into the game expires. ``unchanged``: only while the login
    folder still has that sign-in. True when it was replaced."""
    main_login = login_home / LOGIN_FILE
    # One read of each file: Claude Code may refresh its sign-in while this
    # runs, and the sign-in copied back must be the one compared.
    refreshed = _sign_in(home / LOGIN_FILE, home)
    try:
        data = json.loads(main_login.read_text("utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    now = _expires_at(data.get(LOGIN_KEY))
    if unchanged and not 0 < now == at_start:
        return False
    if refreshed is None or _expires_at(refreshed) <= max(at_start, now):
        return False
    if main_login.exists():
        shutil.copyfile(main_login, main_login.with_name(LOGIN_FILE + ".bak-aubg"))
        main_login.with_name(LOGIN_FILE + ".bak-aubg").chmod(0o600)
    data[LOGIN_KEY] = refreshed
    write_private(main_login, json.dumps(data))
    return True


class ClaudeCodeAdapter(TracedAdapter):
    name = "claude-code"
    limits_seen = ("ended", "lost", "delayed")
    provider = "anthropic"
    accepts_audio = False
    counts_every_call = True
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
        claude_bin: str | None = None,
        login_home: Path | None = None,
        games_dir: Path | None = None,
        sandbox: bool | None = None,
        web_search: bool = True,
        log_path: Path | None = None,
        timeout_scale: float = 1.0,
        trace: bool | None = None,
        keep_harness_log: bool | None = None,
        pass_env: tuple[str, ...] = (),
    ) -> None:
        if effort is not None and effort not in EFFORTS:
            raise AdapterError(
                f"Claude Code takes the effort {', '.join(EFFORTS)}, not {effort!r}"
            )
        #: Variables the player passes on purpose (``--pass-env``).
        self._pass_env = passed_names(pass_env, ENV_DROP)
        self.model = model
        if isolation.required():
            self.harness_wrapper += isolation.WRAPPER_SUFFIX
        self._effort = effort
        self._claude = claude_bin or env_setting("CLAUDE_BIN") or "claude"
        self._login_home = Path(
            login_home or env_setting("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
        ).expanduser()
        sign_in = _sign_in(self._login_home / LOGIN_FILE)
        if sign_in is None and sys.platform == "darwin":
            raise AdapterError(
                f"no Claude Code login in {self._login_home}: on a Mac Claude Code "
                "keeps the sign-in in the Keychain, and this adapter reads only the "
                f"file {LOGIN_FILE}, so signing in again does not help. "
                "client/run/examples/claude_code.md names two other ways: Claude Code "
                "with `aubg mcp`, or this client in a Linux container on the Mac"
            )
        if sign_in is None:
            raise AdapterError(
                f"no Claude Code login in {self._login_home}: sign in with "
                f"{_sign_in_command(self._login_home)} "
                "(a Claude subscription)"
            )
        if not _is_subscription(sign_in):
            raise AdapterError(
                f"the login in {self._login_home} is not a Claude subscription "
                f"sign-in (no {SUBSCRIPTION_SCOPE} scope): sign in with "
                f"{_sign_in_command(self._login_home)}"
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
            f"home/{LOGIN_FILE}",
            lambda game, login_home, at_start: _login_back(
                game / "home", login_home, at_start, unchanged=True
            ),
        )
        sign_in = _sign_in(self._login_home / LOGIN_FILE) or sign_in
        self._dir, self._alive = new_game(root, self.name)
        #: The game's Claude Code folder (``CLAUDE_CONFIG_DIR``).
        self._home = self._dir / "home"
        self._skill_root = self._home / "skills"
        self._skill_file = self._skill_root / SKILL_NAME / "SKILL.md"
        self._user_settings = self._home / "settings.json"
        #: The tool socket, the MCP config and the settings (read-only to the
        #: sandboxed process).
        self._ctl = self._dir / "ctl"
        self._socket_path = self._ctl / "mcp.sock"
        self._mcp_config = self._ctl / "mcp.json"
        self._settings = self._ctl / "settings.json"
        #: The folder the agent works in: Write and Edit work only here, and the
        #: zero-shot harness puts each act's sound here.
        self.workdir = self._dir / "work"
        private_dirs(self._home, self._ctl, self.workdir)
        write_private(self._home / LOGIN_FILE, json.dumps({LOGIN_KEY: sign_in}))
        self._login_at_start = _expires(self._home / LOGIN_FILE, self._home)
        self._note_login(self._login_at_start)
        self._sandbox = sandbox_default() if sandbox is None else sandbox
        self._web_search = web_search and not isolation.required()
        self._timeout_scale = timeout_scale
        #: The game's trace (``trace``: None follows ``AUBG_TRACE``).
        self.agent_trace = AgentTrace(
            adapter=self.name,
            model=model,
            effort=effort,
            reader=ClaudeCodeReader(f"mcp__{MCP_SERVER}__"),
            on=trace,
            login_files=[
                self._home / LOGIN_FILE,
                self._login_home / LOGIN_FILE,
                *secret_files(self._socket_path),
            ],
            keep_log=keep_harness_log,
        )
        #: Claude Code's stderr goes to the trace log only when one was asked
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
        self._bridge = McpBridge(self._socket_path, self._inbox, self._trace_log)
        self._held: deque[tuple[str, Any] | None] = deque()
        self._next_id = 0
        self._seen = 0  # harness turns already given to Claude Code
        self._login_seen = 0  # when the game's sign-in was last seen written
        self._skill_sent = False
        self._init_checked = False
        self._reported_model: str | None = None
        #: A failure no later turn can recover from (raised on every call).
        self._fatal: AdapterError | None = None
        #: Requests a limit refused and Claude Code tried again by itself.
        self.limit_refusals = 0
        #: Decisions saved that a fault outside the model would have cost.
        self.recovered = {"sign_in_renewed": 0}
        self._asked: dict[str, Any] = {}  # the open turn's input, as a user message
        self._asked_with = 0.0  # when the sign-in it was asked with expires
        self._asked_again = False  # this decision's one repeat is used
        self._limit_rejected = False  # Claude Code's last word on the account's limit
        self._compacting = False  # it is summing up the conversation right now
        self._retrying = False  # its newest call failed, and it sends it again
        self._turn_open = False
        #: The tool call the harness holds: (connection, request id, call id).
        self._pending: tuple[McpConn, Any, str] | None = None
        #: Each model sampling's token counts by message id (the most seen), and
        #: the samplings already reported.
        self._samplings: dict[str, dict[str, int]] = {}
        self._reported: set[str] = set()
        self._streaming: str | None = None  # the sampling being streamed
        self._stopped: set[str] = set()  # samplings that ended
        self._tool_message: dict[str, str] = {}  # tool_use id -> message id

    @property
    def init_seen(self) -> bool:
        """Whether the first system/init message has arrived."""
        return self._init_checked

    @property
    def reported_model(self) -> str | None:
        """Model named by the first system/init message, when present."""
        return self._reported_model

    @property
    def effort(self) -> str | None:
        """The reasoning effort Claude Code runs at (None: its own default); the
        harness declares it as the game's reasoning budget."""
        return self._effort

    # ------------------------------------------------------------ transport

    def tools_on(self) -> list[str]:
        return [*TOOLS, *(["WebSearch"] if self._web_search else [])]

    def settings(self) -> dict[str, Any]:
        """The game's settings: no hooks, no auto memory, the model's thinking
        returned as summaries, and the permission rules (what is not allowed is
        refused, never asked). Without ``showThinkingSummaries`` Claude Code
        streams each thinking block empty (checked with Claude Code 2.1.341), so
        an act kept no reasoning unless the model also wrote the act's own
        ``reasoning`` argument."""
        work = rule_path(self.workdir)
        allow = [
            "Bash",
            "Read",
            f"Edit(/{work}/**)",
            f"Write(/{work}/**)",
            f"mcp__{MCP_SERVER}__act",
            f"mcp__{MCP_SERVER}__frames",
        ]
        if self._web_search:
            allow.append("WebSearch")
        deny = [*TOOLS_DENIED, *([] if self._web_search else ["WebSearch"])]
        return {
            "disableAllHooks": True,
            "autoMemoryEnabled": False,
            "showThinkingSummaries": True,
            "permissions": {"allow": allow, "deny": deny},
            **(
                {
                    "disableClaudeAiConnectors": True,
                    "sandbox": {
                        "enabled": True,
                        "failIfUnavailable": True,
                        "allowUnsandboxedCommands": False,
                        "autoAllowBashIfSandboxed": True,
                        "network": {"allowedDomains": []},
                    },
                }
                if isolation.required()
                else {}
            ),
        }

    def mcp_config(self) -> dict[str, Any]:
        """The one MCP server Claude Code gets: the relay to this process."""
        command, args = self._bridge.command()
        return {
            "mcpServers": {
                MCP_SERVER: {"type": "stdio", "command": command, "args": args}
            }
        }

    def command(self) -> list[str]:
        """The ``claude`` command line, without the sandbox."""
        cmd = [
            self._claude,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--model",
            self.model,
        ]
        if self._effort:
            cmd += ["--effort", self._effort]
        cmd += [
            # Settings files come only from the game's own Claude Code folder
            # (its skill); the flag settings below hold everything else.
            "--setting-sources",
            "user",
            "--settings",
            str(self._settings),
            "--strict-mcp-config",
            "--mcp-config",
            str(self._mcp_config),
            "--tools",
            ",".join(self.tools_on()),
            "--permission-mode",
            "dontAsk",
            "--no-session-persistence",
        ]
        return cmd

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
                    "claude-code", self._dir, self._home
                )
            return self._agent_box.argv(
                cmd,
                writable=(self._home, self.workdir),
                read_only=(self._skill_root, self._user_settings, self._ctl),
                cwd=self.workdir,
            )
        if not self._sandbox:
            return cmd
        # The skill, the empty user settings and the tool socket, settings
        # and MCP config stay as written.
        return self._boxed(cmd, (self._skill_root, self._user_settings, self._ctl))

    def _boxed(self, cmd: list[str], read_only: tuple[Path, ...]) -> list[str]:
        """``cmd`` in the game's sandbox."""
        hidden = self._hidden()
        return bwrap(
            cmd,
            hidden=hidden,
            show=install_root(self._claude, hidden),
            writable=(self._home, self.workdir),
            read_only=read_only,
            chdir=self.workdir,
        )

    @property
    def no_sandbox(self) -> str | None:
        """What to tell the player when no sandbox is around the agent program."""
        if self._sandbox or isolation.required():
            return None
        return no_sandbox_words(writes=True)

    def env(self) -> dict[str, str]:
        """Claude Code's environment: no key of the player's, the game's
        own Claude Code folder."""
        env = scrubbed_env(ENV_DROP, keep=self._pass_env)
        env["CLAUDE_CONFIG_DIR"] = str(self._home)
        env["MCP_TOOL_TIMEOUT"] = str(TOOL_TIMEOUT_MS)
        if sys.platform == "win32":  # the same Bash tool as on Linux and macOS
            env["CLAUDE_CODE_USE_POWERSHELL_TOOL"] = "0"
            env["CLAUDE_CODE_GIT_BASH_PATH"] = git_bash() or ""
        return env

    def _start(self, inp: ConverseInput) -> None:
        with self._gate.starting():
            self._start_program(inp)

    def _start_program(self, inp: ConverseInput) -> None:
        self._skill_file.parent.mkdir(parents=True, exist_ok=True)
        # The model reads these bytes: the same line ends on every system.
        self._skill_file.write_text(
            skill_text(inp.system), encoding="utf-8", newline="\n"
        )
        self._settings.write_text(json.dumps(self.settings(), indent=1), "utf-8")
        # The user settings file of the game's Claude Code folder: empty, and
        # read-only in the sandbox, so the agent cannot add settings of its own.
        self._user_settings.write_text("{}\n", "utf-8")
        self._mcp_config.write_text(json.dumps(self.mcp_config(), indent=1), "utf-8")
        self._bridge.set_tools(inp.tools)
        self._bridge.listen()
        # Claude Code's own messages (a bad model name, a lost login) go to the
        # trace log, or to a file whose end an exit error quotes.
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
            )
        except OSError as exc:
            raise AdapterError(f"cannot start claude ({self._claude}): {exc}") from exc
        self._reader_thread = threading.Thread(target=self._read, daemon=True)
        self._reader_thread.start()

    def _read(self) -> None:
        try:
            self._read_messages()
        finally:  # a turn never waits for a reader that is gone
            self._inbox.put(None)

    def _read_messages(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            self._trace("<", msg)
            self._inbox.put(("out", msg))
            self.agent_trace.observe(msg)

    def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._trace(">", msg)
        try:
            self._proc.stdin.write((json.dumps(msg) + "\n").encode())
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as exc:
            if self._proc.poll() is None:
                self._proc.wait(timeout=5)
            raise self._exited() from exc

    def _get(self, deadline: float) -> tuple[str, Any]:
        if self._held:
            item = self._held.popleft()
        else:
            item = self._wait(deadline)
        if item is None:
            self._held.appendleft(None)  # every later read fails the same way
            raise self._exited()
        return item

    def _wait(self, deadline: float) -> tuple[str, Any] | None:
        """The next message, looking for a renewed sign-in meanwhile."""
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            self._pass_login_on()
            with contextlib.suppress(queue.Empty):
                return self._inbox.get(timeout=min(left, LOGIN_LOOK_S))

    def _exited(self) -> AdapterFatal:
        """claude's exit ends the game: this adapter never starts claude again
        in a game, so every later turn could only fail (harness 10: both tracks
        end the game as failed on :class:`AdapterFatal`)."""
        if not isinstance(self._fatal, AdapterFatal):
            self._fatal = AdapterFatal(
                f"claude exited{self._stderr_tail()}; it is not started again "
                "in a game; ending the game as failed"
            )
        return self._fatal

    def _stderr_tail(self) -> str:
        try:
            tail = (self._dir / "stderr.txt").read_bytes()[-400:]
        except OSError:
            return ""
        text = tail.decode("utf-8", "replace").strip()
        return f": {text}" if text else ""

    # ---------------------------------------------------------- tool bridge

    def _trace(self, way: str, msg: dict[str, Any]) -> None:
        self._trace_log.write(way, msg)

    def _refuse_call(self, item: Any, text: str) -> None:
        conn, rid, _params = item
        self._bridge.refuse(conn, rid, text)

    def _answer(self, results: ToolResultsTurn) -> None:
        """Answer the open tool call with its result: the text, then each image
        after its label, as MCP content."""
        assert self._pending is not None
        conn, rid, call_id = self._pending
        found = [r for r in results.results if r.call_id == call_id] or results.results
        r: ToolResult = found[0]
        self._bridge.answer(conn, rid, r)
        self._pending = None
        said = UserTurn(f"The {r.name} result: {r.text}", r.images)
        self._asked = self._user_message([said])

    # ------------------------------------------------------------ events

    def _check_init(self, msg: dict[str, Any]) -> None:
        """The first ``init`` must list the skill and the connected tool server,
        and show that no API key is in use (only the subscription is billed)."""
        if self._init_checked:
            return
        self._init_checked = True
        model = msg.get("model")
        self._reported_model = model if isinstance(model, str) else None
        key_source = msg.get("apiKeySource")
        if key_source not in (None, "none"):
            self._fatal = AdapterFatal(
                f"claude would use an API key ({key_source}); this adapter plays "
                "on a Claude subscription only"
            )
        skills = msg.get("skills")
        if isinstance(skills, list) and SKILL_NAME not in skills:
            self._fatal = AdapterFatal(f"claude does not list the {SKILL_NAME} skill")
        servers = msg.get("mcp_servers")
        if isinstance(servers, list):
            status = next(
                (s.get("status") for s in servers if s.get("name") == MCP_SERVER),
                "missing",
            )
            if status != "connected":
                self._fatal = AdapterFatal(f"the {MCP_SERVER} tool server is {status}")
        if sys.platform == "win32" and self._fatal is None:
            # The tools are part of what is measured: never play without Bash or with
            # one that is not the game's. A version may name fewer at its start.
            tools = msg.get("tools")
            has = {str(t) for t in tools} if isinstance(tools, list) else set()
            has = {t for t in has if not t.startswith("mcp__")}
            game = set(self.tools_on())
            if "Bash" not in has or has - game:
                self._fatal = AdapterFatal(
                    f"claude offers the tools {', '.join(sorted(has)) or '(none)'} here, "
                    f"not this game's {', '.join(sorted(game))}. " + NO_GIT_BASH
                )
            elif has != game:
                report("claude does not name these tools: %s", ", ".join(game - has))
        if self._fatal is not None:
            # The game cannot be played this way: stop Claude Code before the
            # model is asked anything. It is not started again in a game, so
            # this ends the game as failed on both tracks (harness 10).
            if self._proc is not None:
                self._proc.kill()
            raise self._fatal

    def _count(self, mid: str | None, usage: Any) -> None:
        """Keep the most each field of one sampling's usage has said."""
        if not mid or not isinstance(usage, dict):
            return
        seen = self._samplings.setdefault(mid, {})
        for key in (
            "input_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
            "output_tokens",
        ):
            value = usage.get(key)
            if isinstance(value, int):
                seen[key] = max(seen.get(key, 0), value)

    def _event(
        self, msg: dict[str, Any], thoughts: list[str], texts: list[str]
    ) -> None:
        """Take one stdout message's usage, reasoning and text."""
        kind = msg.get("type")
        if kind == "system" and msg.get("subtype") == "init":
            self._check_init(msg)
        elif kind == "system" and msg.get("subtype") in ("status", "compact_boundary"):
            self._compacting = msg.get("status") == "compacting"
            # The summary is a call of its own, not seen here.
            if self._compacting or msg["subtype"] == "compact_boundary":
                self.counts_every_call = False
        elif kind == "system" and msg.get("subtype") == "api_retry":
            self.limit_refusals += msg.get("error_status") == 429
            self._retrying = True
            if msg.get("error_status") is None:  # it may have run before it failed
                self.counts_every_call = False
        elif kind == "rate_limit_event":
            info = msg.get("rate_limit_info") or {}
            self._limit_rejected = info.get("status") == "rejected"
        elif kind == "stream_event":
            ev = msg.get("event") or {}
            if ev.get("type") == "message_start":
                self._retrying = False
                message = ev.get("message") or {}
                self._streaming = message.get("id")
                self._count(self._streaming, message.get("usage"))
            elif ev.get("type") == "message_delta":
                self._count(self._streaming, ev.get("usage"))
            elif ev.get("type") == "message_stop" and self._streaming:
                self._stopped.add(self._streaming)
        elif kind == "assistant":
            message = msg.get("message") or {}
            mid = message.get("id")
            self._count(mid, message.get("usage"))
            for block in message.get("content") or []:
                btype = block.get("type")
                if btype == "thinking" and (block.get("thinking") or "").strip():
                    thoughts.append(block["thinking"].strip())
                elif btype == "text" and (block.get("text") or "").strip():
                    texts.append(block["text"].strip())
                elif btype == "tool_use" and mid and block.get("id"):
                    self._tool_message[block["id"]] = mid

    def _result_error(self, msg: dict[str, Any]) -> AdapterError | None:
        if not msg.get("is_error"):
            return None
        why = msg.get("result") or msg.get("subtype") or "error"
        said = USAGE_LIMIT.search(str(why))
        status = msg.get("api_error_status")
        if said or (status == 429 and self._limit_rejected):
            resets = said.group(1) if said else None
            self._fatal = usage_limit("claude", "HTTP 429", (resets or "").strip())
            return self._fatal
        if msg.get("stop_reason") == "refusal":
            return safeguard_stop(str(why))
        # No sampling has ended: the login or the model never worked in this game.
        if not self._stopped and (
            first_call_refused(status, str(why)) or _sign_in_refused(status, str(why))
        ):
            self._fatal = refused_at_first("claude", self.model, str(why)[:400])
            return self._fatal
        return call_missed(
            f"claude turn failed: {str(why)[:400]}", limited=status == 429
        )

    def _ask_again(self, msg: dict[str, Any], deadline: float) -> bool:
        """After a turn that ended on a refused sign-in, wait shortly for a newer one
        and give the same input once more; False when the turn ended otherwise or
        this decision was already repeated. Games and other sessions share one
        sign-in: when one of them renews it, a request with the old one is refused."""
        why = str(msg.get("result") or "")
        status = msg.get("api_error_status")
        refused = msg.get("is_error") and _sign_in_refused(status, why)
        if not refused or self._asked_again:
            return False
        self._asked_again = True
        until = min(deadline, time.monotonic() + SIGN_IN_WAIT_S)
        while True:
            self._sync_login()
            if _expires(self._home / LOGIN_FILE, self._home) > self._asked_with:
                break
            if time.monotonic() >= until:
                break
            time.sleep(0.25)
        self._send(self._asked)
        self._turn_open = True
        return True

    def _invoke_skill(self, deadline: float) -> None:
        """The first message: ``/aubg-match``, which puts the harness's prompt
        into the conversation; wait for the model's answer to it."""
        self._asked = {
            "type": "user",
            "message": {"role": "user", "content": f"/{SKILL_NAME}"},
        }
        self._send(self._asked)
        self._turn_open = True
        thoughts: list[str] = []
        texts: list[str] = []
        while True:
            try:
                kind, item = self._get(deadline)
            except TimeoutError as exc:
                self._interrupt()
                raise answered_late() from exc
            if kind == "call":
                self._refuse_call(item, _NO_FRAME_YET)
            elif kind == "out":
                self._event(item, thoughts, texts)
                if item.get("type") == "result":
                    self._turn_open = False
                    if self._ask_again(item, deadline):
                        thoughts, texts = [], []  # the refusal's own words
                        continue
                    err = self._result_error(item)
                    if err is not None:
                        raise err
                    self._skill_sent = True
                    return

    def _interrupt(self) -> None:
        """Stop the open turn (a stream-json interrupt) and wait for its end."""
        if not self._turn_open:
            return
        if self._pending is not None:
            conn, rid, _ = self._pending
            self._refuse_call((conn, rid, None), _INTERRUPTED)
            self._pending = None
        self._next_id += 1
        self._send(
            {
                "type": "control_request",
                "request_id": f"aubg-{self._next_id}",
                "request": {"subtype": "interrupt"},
            }
        )
        deadline = time.monotonic() + 30 * self._timeout_scale
        self._compacting = self._retrying = False
        ignored: list[str] = []
        try:
            while True:
                kind, item = self._get(deadline)
                if kind == "call":
                    self._refuse_call(item, _INTERRUPTED)
                elif kind == "out":
                    self._event(item, ignored, ignored)
                    if item.get("type") == "result":
                        break
        except (AdapterError, TimeoutError):
            pass
        self._turn_open = False

    # ----------------------------------------------------------- harness API

    def decide(self, inp: DecisionInput) -> Decision:
        raise AdapterError("the claude-code adapter plays the zero-shot harness only")

    def _user_message(self, turns: list[UserTurn]) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for t in turns:
            content.append({"type": "text", "text": t.text})
            for img in t.images:
                content.append({"type": "text", "text": img.label})
                content.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": img.mime,
                            "data": base64.b64encode(img.data).decode(),
                        },
                    }
                )
        return {"type": "user", "message": {"role": "user", "content": content}}

    def preflight(self) -> None:
        """Before a game is asked for: the program is installed (the login was
        checked when the adapter was made) and the sandbox starts."""
        if not isolation.required():
            require_program(self._claude, "Claude Code", "CLAUDE_BIN")
            check_command(self._claude, self.command()[1:], "Claude Code", "CLAUDE_BIN")
            if sys.platform == "win32" and git_bash() is None:
                raise AdapterError(NO_GIT_BASH)
            if self._sandbox:
                try_sandbox(self._boxed(SANDBOX_TRY, (self._ctl,)))
            return
        # Isolated, Claude Code runs its commands in a sandbox of its own (`settings`),
        # which does not start without socat; `--version` does not show it.
        if not shutil.which("socat", path=isolation.clean_env({}, self._home)["PATH"]):
            raise AdapterError(NO_SOCAT)
        try_isolated(
            "claude-code", self._claude, "Claude Code", "CLAUDE_BIN", self._dir.parent
        )

    def converse(self, inp: ConverseInput) -> ModelTurn:
        t0 = time.monotonic()
        deadline = t0 + inp.timeout_s * self._timeout_scale
        if self._fatal is not None:
            raise self._fatal
        self._sync_login()
        self._asked_with = _expires(self._home / LOGIN_FILE, self._home)
        self._asked_again = False
        if self._proc is None:
            self._start(inp)
        new = inp.turns[self._seen :]
        self._seen = len(inp.turns)
        results = [t for t in new if isinstance(t, ToolResultsTurn)]
        users = [t for t in new if isinstance(t, UserTurn)]
        if self._pending is not None and results:
            self._answer(results[-1])
        if not self._skill_sent:
            self._invoke_skill(deadline)
        if users:
            if self._turn_open:
                self._interrupt()  # the harness moved on (a missed decision)
            self._asked = self._user_message(users)
            self._send(self._asked)
            self._turn_open = True
        if not self._turn_open:
            raise AdapterError("no open turn and no new message")
        out = self._until_call_or_end(t0, deadline)
        self.recovered["sign_in_renewed"] += self._asked_again
        return out

    def _until_call_or_end(self, t0: float, deadline: float) -> ModelTurn:
        thoughts: list[str] = []
        texts: list[str] = []
        try:
            while True:
                kind, item = self._get(deadline)
                if kind == "call":
                    return self._call(item, t0, deadline, thoughts, texts)
                if kind == "cancelled":
                    conn, rid = item
                    if self._pending is not None and self._pending[:2] == (conn, rid):
                        self._pending = None
                    continue
                self._event(item, thoughts, texts)
                if item.get("type") == "result":
                    self._turn_open = False
                    if self._ask_again(item, deadline):
                        thoughts, texts = [], []  # the refusal's own words
                        continue
                    err = self._result_error(item)
                    if err is not None:
                        raise err
                    return self._turn([], texts, thoughts, t0)
        except TimeoutError as exc:
            late = call_missed(
                "the model did not answer in time", timed_out=not self._retrying
            )
            if self._compacting:  # the next turn starts the summary again
                late = call_missed(
                    "the time ran out while Claude Code was summarizing the conversation"
                )
            self._interrupt()
            raise late from exc

    def _call(
        self,
        item: Any,
        t0: float,
        deadline: float,
        thoughts: list[str],
        texts: list[str],
    ) -> ModelTurn:
        """A tool call: wait briefly for the rest of the sampling that made it
        (its reasoning and its final token count), then hand it over."""
        conn, rid, params = item
        meta = params.get("_meta") or {}
        use_id = meta.get("claudecode/toolUseId") if isinstance(meta, dict) else None
        call_id = str(use_id or f"mcp-{rid}")
        grace = min(deadline, time.monotonic() + CALL_GRACE_S * self._timeout_scale)
        later: list[tuple[str, Any]] = []
        while True:
            mid = self._tool_message.get(use_id) if use_id else self._streaming
            if mid is not None and mid in self._stopped:
                break
            try:
                kind, nxt = self._get(grace)
            except TimeoutError:
                break
            if kind == "out":
                self._event(nxt, thoughts, texts)
                if nxt.get("type") == "result":  # never before the answer
                    later.append((kind, nxt))
                    break
            else:
                later.append((kind, nxt))
        self._held.extendleft(reversed(later))
        args = params.get("arguments")
        call = ToolCall(call_id, str(params.get("name") or ""), {})
        if isinstance(args, dict):
            call.arguments = args
        elif args is not None:
            call.error = "arguments must be an object"
        self._pending = (conn, rid, call_id)
        return self._turn([call], texts, thoughts, t0)

    def _turn(
        self,
        calls: list[ToolCall],
        texts: list[str],
        thoughts: list[str],
        t0: float,
    ) -> ModelTurn:
        # A sampling that still writes after its act was handed over (a second
        # call in the same answer) has not said its output yet.
        writing = self._streaming if self._turn_open else None
        usage = self._take_usage({writing} - self._stopped, time.monotonic() - t0)
        return ModelTurn(
            assistant=AssistantTurn("\n".join(texts), calls, raw=None),
            # Claude Code asks for the model's thinking as summarized updates,
            # never the raw text.
            reasoning="\n\n".join(thoughts) or None,
            reasoning_kind=ReasoningKind.summary,
            usage=usage,
        )

    def _take_usage(self, not_yet: set[str | None], wall_s: float) -> Usage:
        """The samplings since the previous act, each reported once and whole: a
        call and its tokens are never on two acts. One of ``not_yet`` waits for a
        later act or the end; an act that carries none says ``calls: 0``."""
        total: Counter[str] = Counter()
        calls = 0
        for mid, seen in self._samplings.items():
            if mid not in self._reported and mid not in not_yet:
                self._reported.add(mid)
                total.update(seen)
                calls += 1
        read = total["cache_read_input_tokens"]
        written = total["cache_creation_input_tokens"]
        return Usage(
            provider=self.provider,
            model=self.model,
            calls=calls,
            input_tokens=total["input_tokens"] + read + written,
            cached_input_tokens=read,
            cache_write_input_tokens=written,
            output_tokens=total["output_tokens"],
            model_wall_s=round(wall_s, 3),
            billing="subscription",
        )

    def unreported_usage(self) -> Usage | None:
        """For the game's end: the samplings no act carried, with what Claude Code
        has said of them by now. Nothing more is asked of it."""
        try:
            while True:
                item = self._inbox.get_nowait()
                if item is None:
                    self._held.append(None)  # it exited: every later read says so
                    break
                if item[0] == "out":
                    self._event(item[1], [], [])
        except (queue.Empty, AdapterError):
            pass
        usage = self._take_usage(set(), 0.0)
        return usage if usage.calls else None

    def close(self) -> None:
        """Stop Claude Code, copy a refreshed login back, close the trace and
        remove the game's folders (the work folder's sound files are in the run
        folder)."""
        self._gate.shut()
        if self._proc is not None and sys.platform == "win32":
            stop_program(self._proc)
            self._proc = None
        if self._proc is not None:
            try:
                if self._proc.stdin is not None:
                    self._proc.stdin.close()
            except OSError:
                pass
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=10)
            self._proc = None
        if self._stderr is not None:
            self._stderr.close()
            self._stderr = None
        self._bridge.close()
        self._copy_login_back()
        self._trace_log.close()
        if self._reader_thread is not None:  # the agent's last messages
            self._reader_thread.join(timeout=5)
        self.agent_trace.close()
        if hasattr(self, "_agent_box"):
            self._agent_box.close()
        self.agent_trace.keep_harness_log(self._home)
        remove_game(self._dir, self._alive)
        self._alive = None

    def _sync_login(self) -> None:
        """Before Claude Code starts and at each decision: a newer subscription
        sign-in in the login folder (refreshed by the participant or another
        game, which spends the copy's refresh token) replaces the game's, and
        one Claude Code refreshed since the last decision is copied back, so a
        game started later does not copy a spent one. A login folder that cannot
        be read or written now is tried again at the next decision."""
        game_login = self._home / LOGIN_FILE
        main_login = self._login_home / LOGIN_FILE
        try:
            # One read of each file: the sign-in copied is the one compared.
            newer = _sign_in(main_login)
            if (
                newer is not None
                and _is_subscription(newer)
                and _expires_at(newer) > _expires(game_login, self._home)
            ):
                self._note_login(_expires_at(newer))
                write_private(game_login, json.dumps({LOGIN_KEY: newer}))
            elif self._copy_login_back():
                self._note_login(_expires(game_login, self._home))
        except OSError:
            pass

    def _pass_login_on(self) -> None:
        """While Claude Code works: a sign-in it has just renewed goes to the login
        folder now, not at the next decision. The renewal may have ended the one that
        other games and sessions still use, and they wait for this one."""
        try:
            written = (self._home / LOGIN_FILE).lstat().st_mtime_ns
            if (
                written == self._login_seen
                or _sign_in(self._home / LOGIN_FILE, self._home) is None
            ):
                return
            if self._copy_login_back():
                self._note_login(_expires(self._home / LOGIN_FILE, self._home))
            self._login_seen = written  # a copy that failed is tried again
        except OSError:
            pass

    def _note_login(self, expires: float) -> None:
        """Record the sign-in the login folder and the game now share: if this
        game is killed, the next one copies a later refresh back over it."""
        note_login(self._dir, self._login_home, expires)

    def _copy_login_back(self) -> bool:
        """See :func:`_login_back`."""
        return _login_back(self._home, self._login_home, self._login_at_start)
