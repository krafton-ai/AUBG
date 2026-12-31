"""Play the zero-shot harness through Codex (``aubg play --adapter codex``).

The adapter drives ``codex app-server`` over its stdio JSON-RPC protocol, with
the participant's own Codex login (a ChatGPT sign-in or whatever the login
holds; no API key is passed). Codex stays the agent it is:

* Codex keeps its own instructions. The harness's system prompt goes in as a
  Codex skill, ``aubg-match`` (its ``SKILL.md`` holds the prompt unchanged),
  that the first turn invokes, the way a user types ``$aubg-match``. Codex lists
  it beside its other skills and puts its text into the conversation.
* The harness's tools (``act``, and ``frames`` when the game offers every
  frame) are Codex dynamic tools: when the model calls one, the turn waits for
  the harness's answer. The images of an answer are added to the running turn
  as user input, since an image inside a tool output reaches the model as text.
* Codex's basic tools stay on: shell commands in the work folder (no network:
  the ``workspace-write`` sandbox, or the permission profile under
  ``read_deny``) and viewing images. Web search (not allowed in ranked games;
  ``web_search`` turns it on), tools that reach the machine's screen or browser, apps,
  plugins and MCP servers are turned off, and so are the tools that start a second
  agent (``NO_AGENTS``).
  The zero-shot harness puts each act's sound in the work folder as a WAV file
  (``sound/<first>-<last>.wav``) and names it in the act result. A model that
  understands sound (:mod:`aubg.adapters.model_needs`) gets it beside the act's picture
  instead, as one recording for each ear. When its provider refuses a call because of the
  sound, the same call goes out again without it, and the rest of the game has the files.
* On Linux with ``bwrap`` installed, the app server runs in a sandbox of its own
  that hides the usual credential folders (this tool's key, SSH, cloud and git
  logins, the Codex home it was copied from) and gives it a private ``/tmp``.
  Elsewhere (macOS) nothing is hidden unless ``read_deny`` is on (``aubg play
  --read-deny``). With ``read_deny`` on, on Linux as on macOS, Codex's own
  command sandbox runs with a permission profile (one layer, without the bwrap
  box) that denies the agent's commands the same folders, the login home, the
  games folder and any ``--deny-path``. A game whose Codex does not report that
  profile active ends at its first model call, before a command runs, and counts
  as played. On Linux the profile also denies every
  entry of the game's Codex home but its ``tmp`` folder (Codex runs its sandbox
  helper from there), other users' home folders, the user's runtime folder and
  the docker sockets (``/run/user/<uid>``, ``$XDG_RUNTIME_DIR``, ``DOCKER_HOST``)
  and a few more credential folders. On Linux one Codex game runs at a time per
  user (a lock taken before the game's folder is made), with or without
  ``read_deny``; to run games side by side, run them under separate user
  accounts. ``read_deny`` does not run as root.

Each game gets a Codex home of its own: the login is copied in from
``$CODEX_HOME`` (or ``~/.codex``), so the machine's own ``AGENTS.md``, memories,
skills and settings never reach the game. When Codex refreshes the login during
the game, the refreshed one is copied back on :meth:`CodexAdapter.close`, but
only when the login folder's own file has not changed since the game started.
Both are decided from file metadata only (modified time, size, inode): the
login is never read or hashed for it. A game that was killed before ``close``
is cleaned up by the next game of the same user on Linux, under the user's
lock, before that game copies the login in (``login_writeback`` off: nothing
is copied back then either).

The game's Codex home is deleted when the game ends (it holds the login), so
the adapter keeps a trace of the game from the app server's messages, on by
default: ``~/.cache/aubg/traces/<session_id>.jsonl`` (:mod:`aubg.adapters.agent_trace`).

Codex keeps the conversation itself, so the harness's image trimming does not
apply to what Codex holds. Token usage is what Codex reports, one act late: it
reports a model sampling right after the tool call that ends it, when the act is on its
way already. The report of the last one is still unread when the game is over
(:meth:`CodexAdapter.unreported_usage`).

The subscription's rate-limit windows (how much of each window is used, and when
it resets) are kept as Codex reports them: one ``account/rateLimits/read`` when
the app server starts, then each ``account/rateLimits/updated``. They are
:attr:`CodexAdapter.rate_limits`, which the harness writes to the run folder as
``rate_limits.json`` beside ``usage_total.json``; nothing of it is sent to the
server.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections import Counter
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlsplit

from aubg.adapters import agent_cli, hearing, isolation, model_needs
from aubg.adapters.agent_cli import (
    PRIVATE_READ_LIMIT,
    new_game,
    no_locks,
    open_private,
    own_tmp,
    popen,
    private_dirs,
    private_root,
    remove_game,
    require_program,
    stop_program,
    stopped_games,
)
from aubg.adapters.agent_trace import (
    AgentTrace,
    CodexReader,
    TracedAdapter,
)
from aubg.adapters.aside import MOST_REFUSED, NOT_PLAYING, Asides
from aubg.adapters.base import (
    AdapterError,
    AdapterFatal,
    AssistantTurn,
    ConverseInput,
    Decision,
    DecisionInput,
    ImageInput,
    ModelTurn,
    ToolCall,
    ToolResult,
    ToolResultsTurn,
    UserTurn,
    call_missed,
    call_not_counted,
    first_call_refused,
    refused_at_first,
    rerouted,
    usage_limit,
)
from aubg.adapters.isolation_proxy import BRIDGE_AUTHORITY
from aubg.network import env_setting
from aubg.wire.models import ReasoningKind, Usage

#: The name this adapter adds to the harness version (``harness-N-...-codexskill``):
#: Codex's own instructions come first and the harness's prompt is a skill.
WRAPPER = "codexskill"
#: The rules' own turn, when they come before the first frame (:meth:`read_rules`),
#: and the answer to a tool called in it.
RULES_ONLY = (
    "The match has not begun. The first decision frame comes in the next message."
)
NO_FRAME_YET = (
    "No decision frame has been shown yet; the first one comes in the next message."
)
SKILL_NAME = "aubg-match"
#: Codex's words for a ``turn/steer`` into a turn it has ended.
NO_TURN = "no active turn to steer"
#: How long the end of such a turn may still take to arrive.
TURN_END_S = 5.0
#: How long the end of a conversation that the game has left may take.
LAST_WORD_S = 5.0
#: How long the message of a refusal waits for Codex to take it: an Asynchronous
#: match runs on meanwhile. Codex 0.177.3 took such a text in about 1 ms, and each of
#: 177 messages with pictures in four kept logs in under 2 s.
REFUSAL_S = 2.0
SKILL_DESCRIPTION = (
    "Play one AUBG battle-royale match: how the match runs, the act and frames "
    "tools, and the controls."
)
#: Codex features turned off: outside tools and accounts, plus concurrent
#: summaries, which lose reasoning text after tool calls on Codex 0.177.3.
FEATURES_OFF = (
    "browser_use",
    "browser_use_external",
    "computer_use",
    "image_generation",
    "apps",
    "plugins",
    "multi_agent",
    "goals",
    "hooks",
    "skill_search",
    "tool_suggest",
    "sleep_tool",
    "in_app_browser",
    "realtime_conversation",
    "concurrent_reasoning_summaries",
)
#: Turned off by its config key: a Codex that does not know the name then says so
#: and starts, while ``--disable`` ends it. With ``instant_interrupt`` on (Codex
#: 0.177.3), the pictures of an act (``turn/steer``) end the wait of the script
#: that a GPT model calls the act in, and the model reads "Script running with cell
#: ID N" in place of the act's answer.
FEATURES_OFF_BY_KEY = ("instant_interrupt",)
#: Codex's setting that takes its sub-agent tools away. The feature ``multi_agent`` alone
#: does not: for most models the entry in Codex's model catalog (``multi_agent_version``)
#: decides, and Codex 0.177.3 then offers the tools. A Codex older than 0.145.0
#: stops at this setting, but such a one already stops at a name in ``FEATURES_OFF``.
NO_AGENTS = "agents.enabled=false"
#: Folders the sandboxed app server never sees (an empty folder over each).
HIDDEN = (
    "~/.config/aubg",
    "~/.ssh",
    "~/.aws",
    "~/.codex",
    "~/.config/gh",
    "~/.config/glab-cli",
    "~/.netrc",
    "~/.git-credentials",
)
#: More folders the Linux permission profile denies: other agents' and cloud
#: tools' logins and the usual mount points. Other users' home folders under
#: ``HOMES_ROOT`` are denied too (their names stay visible, not their contents).
LINUX_HIDDEN = (
    "~/.claude",
    "~/Documents",
    "~/.config/gcloud",
    "~/.docker",
    "~/.kube",
    "~/.azure",
    "/mnt",
    "/media",
    "/root",  # never the runner's own home: read_deny refuses to run as root
)
HOMES_ROOT = Path("/home")
#: The lock every Codex game on Linux holds for its user, outside every games
#: folder: ``<home>/.cache/aubg/codex.lock``, with the home from the password
#: database (never ``$HOME`` or ``XDG_RUNTIME_DIR``), so one user has exactly
#: one lock in every environment. A game folder made after a game starts, from
#: any games folder, is not in that game's deny list, so one user runs one
#: Codex game at a time. Run games side by side under separate user accounts.
ACCOUNT_LOCK = "codex.lock"
#: The login file's name in a Codex home (the main one and each game's copy).
LOGIN_FILE = "auth.json"
#: Beside each game's Codex home, only with login write-back on: the metadata
#: (modified time in ns, size, inode) of the main login and of the game's copy
#: when the copy was made; numbers only, so a game killed before ``close`` can
#: be finished later.
LOGIN_START = "login-start.json"
#: The Codex permission profile ``read_deny`` starts the app server with (bwrap
#: is never used with it, on macOS or Linux): the agent's commands read
#: everything except the denied folders, write only in the game's work and temp
#: folders, and have no network (the model's own traffic is the app server's,
#: outside the profile).
DENY_PROFILE = "aubg"
#: Environment variables the app server never gets: a model or cloud key would
#: bill something other than the login, and this tool's own settings are not its.
ENV_DROP = ("AUBG_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "AWS_")
#: Codex's own key variables, never passed on, not even with ``--pass-env``: a
#: command of the model could read them. The app server (0.180.0) does not send the
#: first; the second it takes in place of the stored login, also one it cannot use.
LOGIN_ENV = ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
#: Where each game's folders go: the Codex home, the work folder and the skill.
GAMES_DIR = Path("~/.cache/aubg/codex").expanduser()
#: The first request to Codex's program, and the one for its own model list.
INITIALIZE: tuple[str, dict[str, Any]] = (
    "initialize",
    {
        "clientInfo": {"name": "aubg", "version": "1"},
        "capabilities": {"experimentalApi": True},
    },
)
MODEL_LIST: tuple[str, dict[str, Any]] = ("model/list", {"includeHidden": True})
MODEL_LIST_S = 60.0  # it can ask OpenAI for the list
#: What the player reads when a model that hears gets files. No list comes from a slow or
#: broken start, and from a Codex too old to know the request.
DEAF_CODEX = (
    "This Codex passes no sound on to {0}, so the game's sound goes to the agent as "
    "files. A newer Codex may pass it on."
)
NO_MODEL_LIST = (
    "Codex did not say whether it passes sound on to {0}, so the game's sound goes to "
    "the agent as files. Starting the command again, or a newer Codex, may help."
)
RATE_LIMITS_READ = "account/rateLimits/read"
RATE_LIMITS_UPDATED = "account/rateLimits/updated"
#: Codex's notice that the provider answers with another model than the one asked for.
MODEL_REROUTED = "model/rerouted"
_IMAGE_DATA = re.compile(r"data:((?:image|audio)/[a-z+]+);base64,([A-Za-z0-9+/=]+)")


def _data_url(img: ImageInput) -> str:
    return f"data:{img.mime};base64,{base64.b64encode(img.data).decode()}"


def _no_sound(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``items`` without their recordings and the words before each."""
    kept: list[dict[str, Any]] = []
    for item in items:
        if item["type"] == "audio":
            kept.pop()
        else:
            kept.append(item)
    return kept


def _image_ref(m: re.Match[str]) -> str:
    raw = base64.b64decode(m.group(2))
    return f"data:{m.group(1)};omitted,bytes={len(raw)},sha256={hashlib.sha256(raw).hexdigest()}"


#: The lean variant's description: it names the frames tool only when the game
#: offers it.
SKILL_DESCRIPTION_LEAN = (
    "Play one AUBG battle-royale match: how the match runs, {tools}, and the controls."
)


def skill_text(system: str, description: str = SKILL_DESCRIPTION) -> str:
    """The ``SKILL.md`` of the harness's prompt: Codex's skill header, then the
    prompt unchanged."""
    return f"---\nname: {SKILL_NAME}\ndescription: {description}\n---\n\n{system.rstrip()}\n"


StatKey = tuple[int, int, int]


def _stat_key(path: Path) -> StatKey | None:
    """(modified time in ns, size, inode) of a regular file, never following a
    link; None when it is absent or not a regular file. Metadata only: the file
    is not opened."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _login_kind(file: Path) -> str | None:
    """``"chatgpt"`` or ``"api_key"`` for the login stored in ``file``, or None when it
    does not say. Only the kind is read: no key or token leaves this function."""
    try:
        login = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(login, dict):
        return None
    mode = login.get("auth_mode")
    if mode is None:  # an older Codex names no kind
        if login.get("tokens"):
            return "chatgpt"
        return "api_key" if login.get("OPENAI_API_KEY") else None
    return {"chatgpt": "chatgpt", "apikey": "api_key"}.get(str(mode).lower())


def _write_login_start(
    game_dir: Path, main: StatKey | None, game: StatKey | None
) -> None:
    (game_dir / LOGIN_START).write_text(
        json.dumps({"main": main, "game": game}), encoding="utf-8"
    )


def _read_login_start(game_dir: Path) -> tuple[StatKey, StatKey] | None:
    """The start metadata a game wrote at copy-in; None when it is missing or
    malformed (then nothing is copied back)."""

    def key(value: Any) -> StatKey:
        mtime, size, ino = (int(n) for n in value)
        return (mtime, size, ino)

    try:
        raw = json.loads((game_dir / LOGIN_START).read_text("utf-8"))
        return key(raw["main"]), key(raw["game"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _refreshed(
    start: tuple[StatKey | None, StatKey | None], game_login: Path, main_login: Path
) -> bool:
    """Codex changed the game's copy and the main login is the one the game
    started from: only then is the copy written back. A main login changed by
    anything else since the start (another tool, a new sign-in) is never
    overwritten."""
    main_start, game_start = start
    if main_start is None or game_start is None:
        return False
    game_now = _stat_key(game_login)
    return (
        game_now is not None
        and game_now != game_start
        and _stat_key(main_login) == main_start
    )


def _recover_left_games(root: Path, login_home: Path, writeback: bool) -> None:
    """Finish the games of this user that were killed before ``close``, before
    the new game copies the login in. Other games may be running (on Linux the
    user's lock allows none; on macOS it does not exist). Only real folders named
    ``game-*`` owned by this user, by their exact path from the listing, are
    touched; links are never followed. A folder is finished only when its own game has stopped (its
    ``GAME_ALIVE`` lock is free); one whose game still runs, that another computer
    made, or that has no such lock file, is left alone. The newest stopped one (by its start record)
    that refreshed its login writes it back, under the same rule as ``close``;
    every stopped one is removed. The start record exists only when that game had
    write-back on, so a game that opted out is never written back."""
    stopped = stopped_games(root, "Codex")
    locks = dict(stopped)
    left: list[tuple[int, Path]] = []
    try:
        for path in locks:
            mark = _stat_key(path / LOGIN_START)
            left.append((mark[0] if mark else -1, path))
        if not left:
            return
        left.sort(key=lambda item: item[0], reverse=True)
        main_login = login_home / LOGIN_FILE
        starts = [(path, _read_login_start(path)) for _key, path in left]
        if not any(start for _path, start in starts):
            why = "no start record (write-back was off or it is unreadable)"
        elif not writeback:
            why = "login write-back is off; nothing copied back"
        else:
            why = "no login to copy back"
        for path, start in starts if writeback else []:
            game_login = path / "home" / LOGIN_FILE
            if start is None or not _refreshed(start, game_login, main_login):
                continue
            try:
                _copy_private(
                    game_login,
                    main_login,
                    unchanged=start[0],
                    src_root=game_login.parent,
                )
                why = "its refreshed login was copied back"
                break
            except OSError as e:  # e.g. a link the agent left: never followed
                why = f"its login was not copied back ({e.strerror or e})"
        gone = [remove_game(p, os.fdopen(locks.pop(p), "rb")) for _key, p in left]
        print(
            f"aubg: removed {sum(gone)} Codex game folder(s) left by a stopped "
            f"game in {root} ({why})",
            file=sys.stderr,
        )
    finally:
        for held in locks.values():
            os.close(held)


def _copy_private(
    src: Path,
    dst: Path,
    unchanged: StatKey | None = None,
    src_root: Path | None = None,
) -> None:
    """Copy ``src`` over ``dst`` through a new 0600 file beside it, made with
    O_EXCL and never through a link. The copy keeps ``src``'s modified time,
    so a copy is never newer than the login it came from: a tool that keeps
    the newest of several copies by modified time then picks the one Codex
    last refreshed, never a later copy of an older login. With ``unchanged``, ``dst`` is replaced only if its metadata still
    equals it right before the replace. With ``src_root`` (a game's home, which
    the agent can write) ``src`` is opened without following links."""
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.unlink(missing_ok=True)  # a leftover (or a link) is removed, not followed
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(tmp, flags, 0o600), "wb") as out:
            inp = (
                os.fdopen(open_private(src, src_root), "rb")
                if src_root is not None
                else open(src, "rb")
            )
            with inp:
                if src_root is None:
                    shutil.copyfileobj(inp, out)
                else:  # the agent wrote it: a login file's size, never more
                    data = inp.read(PRIVATE_READ_LIMIT + 1)
                    if len(data) > PRIVATE_READ_LIMIT:
                        raise OSError(
                            errno.EFBIG, "too large for a login file", str(src)
                        )
                    out.write(data)
                src_st = os.fstat(inp.fileno())
        # By path after the close (a new O_EXCL file of this process): not every
        # platform sets times through a file descriptor.
        os.utime(tmp, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
        if unchanged is not None and _stat_key(dst) != unchanged:
            return  # changed by something else meanwhile: left as it is
        os.replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def _toml(text: str) -> str:
    """``text`` as a TOML string. JSON's own form differs in two points: it writes an
    emoji as two escapes, which TOML refuses, and leaves DEL as it is."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


#: The message with which Codex reports the tokens of a finished model sampling.
RAW_ITEM = "rawResponseItem/completed"
TOKEN_REPORT = "thread/tokenUsage/updated"


def _model_list(proc: subprocess.Popen[str]) -> list[Any] | None:
    """The models a fresh ``codex app-server`` names; None when it gives no list."""
    assert proc.stdin is not None and proc.stdout is not None
    answer: dict[str, Any] = {}
    try:
        for n, (method, params) in enumerate((INITIALIZE, MODEL_LIST)):
            proc.stdin.write(
                json.dumps({"id": n, "method": method, "params": params}) + "\n"
            )
            proc.stdin.flush()
            answer = {}
            while answer.get("id") != n or "method" in answer:
                if not (line := proc.stdout.readline()):
                    return None
                with contextlib.suppress(json.JSONDecodeError):
                    answer = json.loads(line)
    except (OSError, ValueError):  # it was stopped meanwhile
        return None
    return (answer.get("result") or {}).get("data")


class CodexAdapter(TracedAdapter, Asides):
    name = "codex"
    limits_seen = ("ended", "lost", "delayed")
    loses_calls = True  # one that is cut off is in none of its reports
    _lean_route: isolation.LeanRoute | None = None
    provider = "openai"
    accepts_audio = False
    harness_wrapper = WRAPPER
    #: ``decide`` is not implemented: the json style refuses this adapter
    #: before a game starts (``plays_decide``), and the realtime setting plays
    #: it with the real-time tool loop (:mod:`aubg.harness.realtime_tools`).
    plays_decide = False
    CONVERSATION = (
        *("_inbox", "_next_id", "_thread_id", "_turn_id", "_pending", "_seen"),
        *("_skill_sent", "_turn_error", "_usage_total", "_usage_prev"),
        *("_samplings", "_context", "_newest", "_sound_s", "_tail"),
        "_counts_anew",
    )
    #: Codex features this adapter turns off.
    features_off: tuple[str, ...] = FEATURES_OFF
    #: Keys the app server gets in spite of their names.
    keep_env: tuple[str, ...] = ()

    def skill_description(self, inp: ConverseInput) -> str:
        return SKILL_DESCRIPTION

    def __init__(
        self,
        model: str,
        *,
        effort: str | None = "medium",
        summary: str = "auto",
        codex_bin: str | None = None,
        login_home: Path | None = None,
        games_dir: Path | None = None,
        sandbox: bool | None = None,
        web_search: bool = False,
        read_deny: bool = False,
        deny_paths: tuple[str | Path, ...] = (),
        login_writeback: bool = True,
        log_path: Path | None = None,
        timeout_scale: float = 1.0,
        trace: bool | None = None,
        keep_harness_log: bool | None = None,
        pass_env: tuple[str, ...] = (),
        model_hears: bool | None = None,
    ) -> None:
        #: The model gets the sound itself; off for the rest of a game whose provider
        #: refused it (:meth:`_without_sound`).
        self.accepts_audio = (
            model_needs.needs(self.name, model).sound
            if model_hears is None
            else model_hears
        )
        self._why_files = ""  # why a model that hears gets files in this game
        if deny_paths and not read_deny:
            raise AdapterError("deny_paths needs read_deny")
        if read_deny and sandbox:
            # Codex's permission profile cannot start inside the bwrap box, and
            # the box alone leaves the game's own login copy readable.
            raise AdapterError(
                "read_deny runs Codex's own sandbox with a permission profile and "
                "cannot run inside the bwrap sandbox; leave sandbox off"
            )
        if read_deny and _on_linux() and os.getuid() == 0:
            # Root's commands read past any deny list, and /root is denied.
            raise AdapterError("read_deny does not run as root; use a plain user")
        #: Variables the player passes on purpose (``--pass-env``).
        self._pass_env = agent_cli.passed_names(pass_env, ENV_DROP, LOGIN_ENV)
        #: Taken before the game's folder and its login copy exist, so a refused
        #: game leaves nothing a running game's commands could read.
        self._lock: Any = (
            _take_account_lock() if _on_linux() and not isolation.required() else None
        )
        self._alive: Any = None  # the game folder's GAME_ALIVE lock
        try:
            self.model = model
            if isolation.required():
                self.harness_wrapper += isolation.WRAPPER_SUFFIX
            self._effort = effort
            self._summary = summary
            self._codex = codex_bin or env_setting("CODEX_BIN") or "codex"
            self._login_home = Path(
                login_home or env_setting("CODEX_HOME") or Path.home() / ".codex"
            ).expanduser()
            root = isolation.games_root(
                Path(games_dir).expanduser()
                if games_dir
                else agent_cli.games_folder(GAMES_DIR)
            )
            private_root(root, tighten=games_dir is None)
            self._games_dir = root
            # Each game holds its folder's own lock while it runs, so a
            # folder whose lock is free was left by a game that was killed.
            _recover_left_games(root, self._login_home, login_writeback)
            self._dir, self._alive = new_game(root, "Codex")
            self._home = self._dir / "home"
            self._skill_root = self._dir / "skills"
            self._skill_file = self._skill_root / SKILL_NAME / "SKILL.md"
            #: The folder the agent works in: commands may write only here, and the
            #: zero-shot harness puts each act's sound here.
            self.workdir = self._dir / "work"
            private_dirs(self._home, self.workdir)
            login = self._login_home / LOGIN_FILE
            if self._lean_route is None and login.exists():
                _copy_private(login, self._home / LOGIN_FILE)
            #: What the game is billed to: ``"chatgpt"``, ``"api_key"`` or None.
            self.login = _login_kind(self._home / LOGIN_FILE)
            #: Off: a login Codex refreshed during the game is not copied back to
            #: the login folder. Either way the login is never read for it: the
            #: decision uses file metadata only (``_refreshed``).
            self._login_writeback = login_writeback
            self._login_start = (
                _stat_key(self._login_home / LOGIN_FILE)
                if self._lean_route is None
                else None,
                _stat_key(self._home / LOGIN_FILE),
            )
            if login_writeback:  # no record: a later game never writes it back
                _write_login_start(self._dir, *self._login_start)
            if sandbox is None:
                sandbox = (
                    not read_deny and _on_linux() and shutil.which("bwrap") is not None
                )
            self._sandbox = sandbox
            #: Opt-in (off by default): hide the credential folders, the login home,
            #: the games folder and ``deny_paths`` from the agent's commands, with
            #: bwrap where it is used and with a Codex permission profile elsewhere.
            self._read_deny = read_deny
            self._deny_paths = tuple(
                Path(os.path.expanduser(str(p))) for p in deny_paths
            )
            #: The game's own temp folder (TMPDIR) under the permission profile,
            #: which does not let commands write the system temp folders.
            self._tmp = self._dir / "tmp"
            if self._uses_profile:
                self._tmp.mkdir(mode=0o700, exist_ok=True)
            self._web_search = web_search and not isolation.required()
            self._timeout_scale = timeout_scale
            #: The game's trace (``trace``: None follows ``AUBG_TRACE``).
            self.agent_trace = AgentTrace(
                adapter=self.name,
                model=model,
                effort=effort,
                reader=CodexReader(),
                on=trace,
                login_files=[self._home / "auth.json", self._login_home / "auth.json"]
                if self._lean_route is None
                else [],
                redact=[self._lean_route.key, json.dumps(self._lean_route.key)[1:-1]]
                if self._lean_route
                else [],
                keep_log=keep_harness_log,
            )
            #: The app server's stderr goes to the log only when one was asked
            #: for; a kept game's message log (``--keep-harness-log``) has none.
            self._stderr_to_log = log_path is not None and self._lean_route is None
            # Isolation hides it too: the agent box mounts only paths inside the
            # game's private folder (isolation.AgentBox.argv refuses any other).
            log_path = log_path or self.agent_trace.message_log_path(
                hidden=self._sandbox or self._read_deny or isolation.required()
            )
            self._log = log_path.open("a", encoding="utf-8") if log_path else None
            self._log_lock = threading.Lock()  # the game writes to it, and the reader
            self._reader_thread: threading.Thread | None = None
            self._gate = agent_cli.StartGate()
            self._proc: subprocess.Popen[str] | None = None
            self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
            self._next_id = 0
            self._thread_id: str | None = None
            self._thread_default_model: str | None = None
            self._thread_default_effort: str | None = None
            self._accepted_efforts: Counter[str] = Counter()
            self._turns_acknowledged = 0
            self._turn_start_refused = False
            self._turn_id: str | None = None
            self._pending: dict[str, Any] | None = None  # the open item/tool/call
            self._seen = 0  # harness turns already given to Codex
            self._skill_sent = False
            #: The open turn's last ``error`` notice, for the timeout's text.
            self._turn_error: str | None = None
            #: Requests a limit refused, those Codex tried again by itself included.
            self.limit_refusals = 0
            #: Decisions saved that a fault outside the model would have cost.
            self.recovered = {"turn_reopened": 0}
            if self.accepts_audio:
                self.recovered |= {"sound_refused": 0, "sound_shed": 0}
            #: What the model was told since its last act, without the sound, to send it
            #: again: the act's result with the frame, then refusals and other results.
            self._newest: list[dict[str, Any]] = []
            #: Seconds of sound that the conversation holds, also if it was refused.
            self._sound_s = 0.0
            self._tail = hearing.Tail()
            self._shed = True  # until Codex refuses it (_shed_sound)
            self._counts_anew = False
            #: Every change of the model that Codex reported in this game.
            self.model_rerouted: list[dict[str, Any]] = []
            self._usage_total: dict[str, int] = {}
            self._usage_prev: dict[str, int] = {}
            self._answered = False  # a model call of this game was answered
            self._samplings = 0  # token reports since the previous act
            self._context = 0  # the input tokens of the newest one
            self._asides = []
            self._opened = 0
            #: Which queue takes a message, once there is a second conversation: by its
            #: thread, and by the range of its request ids (``ID_RANGE``).
            self._queues: dict[str | int, queue.Queue[dict[str, Any] | None]] = {}
            self._send_lock = threading.Lock()  # two conversations write
            self._limits_lock = threading.Lock()
            self._limits_read_id: int | None = None
            # Per limit id (a subscription can meter several limits): its first
            # reading, the latest value of each window, and how many updates came.
            self._limits: dict[str, dict[str, Any]] = {}
        except BaseException:
            # Nothing of a game that never started stays: its folder (with the
            # login copy) goes, and the lock is released.
            if getattr(self, "_dir", None) is not None:
                if hasattr(self, "_agent_box"):
                    self._agent_box.close()
                remove_game(self._dir, self._alive)
            if self._lock is not None:
                self._lock.close()
            raise

    @property
    def thread_started(self) -> bool:
        """Whether thread/start established a thread for this game."""
        return self._thread_id is not None

    @property
    def thread_default_model(self) -> str | None:
        """Model returned by thread/start, with no claim about individual turns."""
        return self._thread_default_model

    @property
    def thread_default_effort(self) -> str | None:
        """The thread default, before any turn-specific effort is sent."""
        return self._thread_default_effort

    @property
    def accepted_efforts(self) -> dict[str, int]:
        """Explicit efforts by acknowledged turn/start request."""
        return dict(self._accepted_efforts)

    @property
    def turns_acknowledged(self) -> int:
        """How many turn/start requests returned a turn, with or without an effort."""
        return self._turns_acknowledged

    @property
    def turn_start_refused(self) -> bool:
        """Whether any turn/start failed to return an acknowledgement."""
        return self._turn_start_refused

    @property
    def effort(self) -> str | None:
        """The reasoning effort sent with every turn (None: none is sent); the
        harness declares it as the game's reasoning budget."""
        return self._effort

    #: A game that uses no login at all (``CodexLeanAdapter`` with a served
    #: model and no login file in the login folder): its Codex home may be
    #: empty when the profile is built. Every other game keeps the refusal.
    _loginless = False

    @property
    def notice(self) -> str | None:
        """What to tell the player before a game that is paid by the token, or whose
        sound Codex would leave out."""
        said = []
        if self.login == "api_key":
            said.append(
                f"The Codex login in {self._login_home} is an API key: OpenAI bills your "
                "account for every token of the game. To play on a ChatGPT plan, run "
                "`codex login` first."
            )
        if self._why_files:
            said.append(self._why_files.format(self.model))
        return " ".join(said) or None

    @property
    def no_sandbox(self) -> str | None:
        """What to tell the player when nothing hides the player's files from the
        agent's commands. Codex's own sandbox lets them write only in the game's work
        folder, and read everything."""
        if self._sandbox or self._uses_profile or isolation.required():
            return None
        return agent_cli.no_sandbox_words(writes=False)

    @property
    def _uses_profile(self) -> bool:
        """``read_deny``: the permission profile (bwrap is never used with it)."""
        return self._read_deny and not self._sandbox

    def _linux_denied(self) -> list[Path]:
        """What the Linux profile adds. Codex runs its sandbox helper from the
        game's Codex home (``tmp/``) and does not apply a readable entry inside
        a ``"none"`` one there, so the games folder and the game's Codex home
        are denied entry by entry, never as whole folders: every other entry of
        the games folder and every entry of the game's Codex home but ``tmp``,
        as they are when the app server starts."""
        home_entries = [e for e in self._home.iterdir() if e.name != "tmp"]
        if not home_entries and not self._loginless:
            # Nothing to deny means the login copy is not there yet: the deny
            # list would miss it once Codex writes it.
            raise AdapterError(
                "the game's Codex home is empty when the permission profile is "
                "built (no login in it); the game does not start"
            )
        own = Path.home().resolve()
        others = (
            [h for h in HOMES_ROOT.iterdir() if h.resolve() != own]
            if HOMES_ROOT.is_dir()
            else []
        )
        games = [e for e in self._games_dir.iterdir() if e != self._dir]
        return [
            *map(Path, LINUX_HIDDEN),
            *_container_sockets(self._games_dir),
            *others,
            *games,
            *home_entries,
        ]

    def _profile_table(self) -> str:
        """The profile's filesystem table as an inline TOML table: read
        everything, write the game's work and temp folders, and nothing at all
        (``"none"``) in the denied paths that exist. On macOS the more specific
        entry wins, so the work, temp and skill folders stay open inside the
        denied games folder; on Linux a readable entry inside a ``"none"`` one
        is not applied, so ``_linux_denied`` lists entries instead."""
        rules: dict[str, str] = {":root": "read"}
        games = agent_cli.games_folders(GAMES_DIR, self._games_dir)
        denied: list[str | Path] = [
            *HIDDEN,
            self.agent_trace.root,
            self._login_home,
            *self._deny_paths,
            # On Linux ``_linux_denied`` lists what is in this game's own one.
            *(p for p in games if p != self._games_dir or not _on_linux()),
        ]
        denied += self._linux_denied() if _on_linux() else []
        for p in denied:
            path = Path(os.path.expanduser(str(p)))
            if path.exists():
                rules[str(path.resolve())] = "none"
        # The skill folder stays readable, as bwrap binds it read-only.
        rules[str(self._skill_root.resolve())] = "read"
        for d in (self.workdir, self._tmp):
            rules[str(d.resolve())] = "write"
        return "{" + ",".join(f"{_toml(k)}={_toml(v)}" for k, v in rules.items()) + "}"

    # ------------------------------------------------------------ transport

    def preflight(self) -> None:
        """Before a game is asked for: Codex is installed and signed in, and the
        sandbox starts. Without this, a missing one showed only at the first turn
        of a counted game."""
        require_program(self._codex, "Codex CLI", "CODEX_BIN")
        isolated = isolation.required()
        # A key in ``LOGIN_ENV`` is no login: it is not passed on.
        if not (self._loginless or (self._home / LOGIN_FILE).is_file()):
            raise AdapterError(
                f"no Codex login in {self._login_home}: run `codex login`, or pipe your "
                "API key into `codex login --with-api-key` or your access token into "
                "`codex login --with-access-token`. CODEX_API_KEY or CODEX_ACCESS_TOKEN "
                "alone is not enough: neither is passed on. A login kept in the system "
                'keyring is not read: set cli_auth_credentials_store = "file" in '
                "Codex's config.toml and sign in again"
            )
        if isolated:
            agent_cli.try_isolated(
                "codex",
                self._codex,
                "Codex CLI",
                "CODEX_BIN",
                self._dir.parent,
                responses_port=self._lean_route.port if self._lean_route else None,
            )
        elif self._sandbox:
            self._skill_root.mkdir(parents=True, exist_ok=True)
            agent_cli.try_sandbox(self._boxed(agent_cli.SANDBOX_TRY))
        elif self._uses_profile and _on_linux():
            self._skill_root.mkdir(parents=True, exist_ok=True)
            agent_cli.try_own_sandbox(
                [
                    self._codex,
                    "sandbox",
                    *self._profile_options(),
                    "--",
                    *agent_cli.SANDBOX_TRY,
                ],
                self._program_env(),
                self.workdir,
            )
        if self.accepts_audio and not (passes := self._passes_sound()):
            self.accepts_audio = False
            self._why_files = DEAF_CODEX if passes is False else NO_MODEL_LIST
            self.recovered = {"turn_reopened": 0}

    def _passes_sound(self) -> bool | None:
        """Whether this Codex says that the model takes sound; None when it gave no list.
        When its list does not name sound, it leaves the sound out of the call without a
        word. The list belongs to the version: with one login, 0.177.3 names sound for a
        model and 0.172.0 does not."""
        with self._gate.starting():
            proc = self._spawn()
        # In a thread of its own: npm's ``codex`` starts the program as its child, which
        # can outlive it and hold the pipe open.
        answers: queue.Queue[list[Any] | None] = queue.Queue()
        threading.Thread(
            target=lambda: answers.put(_model_list(proc)), daemon=True
        ).start()
        try:
            models = answers.get(timeout=MODEL_LIST_S)
        except queue.Empty:
            models = None
        finally:
            stop_program(proc)
        if models is None:
            return None
        return any(
            m.get("model") == self.model and "audio" in m.get("inputModalities", ())
            for m in models
        )

    def _profile_options(self) -> list[str]:
        """The options that put Codex's commands under the permission profile."""
        return [
            "-c",
            f"default_permissions={json.dumps(DENY_PROFILE)}",
            "-c",
            f"permissions.{DENY_PROFILE}.filesystem={self._profile_table()}",
            "-c",
            f"permissions.{DENY_PROFILE}.network={{enabled=false}}",
        ]

    def _program_env(self) -> dict[str, str]:
        """The variables Codex's program gets."""
        keep = (*self.keep_env, *self._pass_env)
        env = agent_cli.scrubbed_env(ENV_DROP, LOGIN_ENV, keep)
        env["CODEX_HOME"] = str(self._home)
        if self._uses_profile:
            env["TMPDIR"] = str(self._tmp)
        return self._child_env(env)

    def argv(self) -> list[str]:
        """The app server's command line, inside the sandbox when it is on."""
        cmd = [self._codex, "app-server"]
        for feat in FEATURES_OFF_BY_KEY:
            cmd += ["-c", f"features.{feat}=false"]
        for feat in self.features_off:
            cmd += ["--disable", feat]
        cmd += [
            "-c",
            NO_AGENTS,
            "-c",
            f'web_search="{"live" if self._web_search else "disabled"}"',
            "-c",
            "mcp_servers={}",
            "-c",
            "sandbox_workspace_write.network_access=false",
            "-c",
            f"model={_toml(self.model)}",
        ]
        if self._uses_profile:
            cmd += self._profile_options()
        if self._lean_route and not isolation.required():
            raise AdapterError("the private model route requires agent isolation")
        if isolation.required():
            if not hasattr(self, "_agent_box"):
                self._agent_box = isolation.AgentBox(
                    "codex",
                    self._dir,
                    self._home,
                    responses_port=self._lean_route.port if self._lean_route else None,
                )
            return self._agent_box.argv(
                cmd,
                writable=(self._home, self.workdir),
                read_only=(self._skill_root,),
                cwd=self.workdir,
            )
        return self._boxed(cmd) if self._sandbox else cmd

    def _boxed(self, cmd: list[str]) -> list[str]:
        """``cmd`` in the game's sandbox."""
        box = [
            "bwrap",
            "--die-with-parent",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            *own_tmp(),
        ]
        games = agent_cli.games_folders(GAMES_DIR, self._games_dir)
        for p in (*HIDDEN, *games, self.agent_trace.root):
            path = Path(os.path.expanduser(str(p)))
            if path.exists():
                box += (
                    ["--tmpfs", str(path)]
                    if path.is_dir()
                    else ["--ro-bind", "/dev/null", str(path)]
                )
        # Codex's own installer puts the program into ~/.codex, which is empty here.
        # Without it another Codex of the computer plays, or none starts.
        hidden = [Path(os.path.expanduser(p)) for p in HIDDEN]
        show = agent_cli.install_root(self._codex, hidden)
        if show is not None:
            box += ["--ro-bind", str(show), str(show)]
        for d in (self._home, self.workdir):
            box += ["--bind", str(d), str(d)]
        box += ["--ro-bind", str(self._skill_root), str(self._skill_root)]
        box += ["--chdir", str(self.workdir)]
        return box + cmd

    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        return env

    def _start(self) -> None:
        with self._gate.starting():
            self._start_program()
        self._call(*INITIALIZE, timeout=60)
        self._send({"method": "initialized"})
        # Not waited for: the reader thread takes the answer when it comes, and
        # a server that does not answer (an API-key login) changes nothing.
        self._next_id += 1
        self._limits_read_id = self._next_id
        self._send({"id": self._limits_read_id, "method": RATE_LIMITS_READ})

    def _start_program(self) -> None:
        self._proc = self._spawn()
        self._reader_thread = threading.Thread(target=self._read, daemon=True)
        self._reader_thread.start()

    def _spawn(self) -> subprocess.Popen[str]:
        self._skill_root.mkdir(parents=True, exist_ok=True)
        env = self._program_env()
        try:
            return popen(
                self.argv(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._log
                if self._log is not None and self._stderr_to_log
                else subprocess.DEVNULL,
                text=True,
                env=env,
                lean_route=self._lean_route,
                cwd=self.workdir,
                bufsize=1,
            )
        except OSError as exc:
            raise AdapterError(
                f"cannot start codex app-server ({self._codex}): {exc}"
            ) from exc

    def _read(self) -> None:
        try:
            self._read_messages()
        finally:  # a turn never waits for a reader that is gone
            queues = [self._inbox, *list(self._queues.values())]
            for inbox in {id(q): q for q in queues}.values():
                inbox.put(None)

    def _read_messages(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            line = line.strip()
            if not line:
                continue
            if self._lean_route:
                # The provider may echo a rejected credential. Remove it
                # before emitting a trace, an error message or a game record.
                line = line.replace(
                    json.dumps(self._lean_route.key)[1:-1], "<redacted>"
                )
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if (
                self._limits_read_id is not None
                and msg.get("id") == self._limits_read_id
                and "method" not in msg
            ):
                snaps = _limit_snapshots(msg.get("result"))
                self._trace("<", _limits_trace(msg, "result", snaps))
                self._note_limits(snaps, start=True)
                continue
            if msg.get("method") == RATE_LIMITS_UPDATED:
                snaps = _limit_snapshots(msg.get("params"))
                self._trace("<", _limits_trace(msg, "params", snaps))
                self._note_limits(snaps, start=False)
            else:
                self._trace("<", msg)
            if msg.get("method") == MODEL_REROUTED:
                self.model_rerouted.append(_rerouted(msg.get("params"), self.model))
            self._queue_of(msg).put(msg)
            self.agent_trace.observe(msg)

    def _queue_of(self, msg: dict[str, Any]) -> queue.Queue[dict[str, Any] | None]:
        """The queue of the conversation a message belongs to: the only one there is, or
        the one of its thread or of the request it answers. What names neither (the
        account, the settings) goes to the conversation that plays."""
        if not self._queues:
            return self._inbox
        key: Any = None
        if "method" in msg:
            params = msg.get("params")
            if isinstance(params, dict):
                key = params.get("threadId") or (params.get("thread") or {}).get("id")
        elif isinstance(msg.get("id"), int):
            key = msg["id"] // ID_RANGE
        found = self._queues.get(key, self._inbox)
        result = msg.get("result")
        if isinstance(result, dict) and isinstance(result.get("thread"), dict):
            # A thread that starts: its first message can come right behind this one.
            self._queues[str(result["thread"].get("id"))] = found
        return found

    def _note_limits(self, snaps: dict[str, dict[str, Any]], *, start: bool) -> None:
        """Merge rate-limit snapshots, each into its own limit. Updates are
        sparse: a window an update leaves out keeps its last value, within
        that limit only."""
        with self._limits_lock:
            for limit_id, windows in snaps.items():
                held = self._limits.setdefault(
                    limit_id, {"at_start": None, "last": {}, "updates": 0}
                )
                if start:
                    if held["at_start"] is None:
                        held["at_start"] = dict(windows)
                else:
                    held["updates"] += 1
                held["last"].update(windows)

    @property
    def rate_limits(self) -> dict[str, Any] | None:
        """The rate-limit windows Codex reported, or None when it reported none.
        ``limits`` maps each limit id Codex named (``"unnamed"`` when it named
        none) to ``at_start`` (the read when the app server started), ``last``
        (the latest value of each window) and ``updates`` (how many updates
        came). A window is ``{"used_percent", "resets_at", "window_mins"}``,
        with ``resets_at`` in Unix seconds, as Codex gives them."""
        with self._limits_lock:
            if not self._limits:
                return None
            return {
                "source": "codex app-server",
                "limits": {
                    k: {
                        "at_start": v["at_start"],
                        "last": dict(v["last"]),
                        "updates": v["updates"],
                    }
                    for k, v in self._limits.items()
                },
            }

    def _trace(self, way: str, msg: dict[str, Any]) -> None:
        """Every message whole, an image's base64 replaced by its size and hash."""
        if self._log is None:
            return
        text = _IMAGE_DATA.sub(_image_ref, json.dumps(msg))
        if self._lean_route:
            text = text.replace(json.dumps(self._lean_route.key)[1:-1], "<redacted>")
        with self._log_lock:
            if self._log is not None:
                line = f"{time.strftime('%H:%M:%S')} {way} {text}\n"
                self._log = agent_cli.log_line(self._log, line)

    def _close_log(self) -> None:
        with self._log_lock:
            if self._log is not None:
                agent_cli.close_log(self._log)
                self._log = None

    def _send(self, msg: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        params = msg.get("params")
        if (
            self._uses_profile
            and isinstance(params, dict)
            and ({"sandbox", "sandboxPolicy"} & params.keys())
        ):
            # A sandbox mode on any request replaces the permission profile
            # and opens every read: never sent while the profile is on.
            raise AdapterError(
                f"codex {msg.get('method')}: a sandbox mode with the permission "
                "profile on would replace it; not sent"
            )
        self._trace(">", msg)
        try:
            with self._send_lock:
                self._proc.stdin.write(json.dumps(msg) + "\n")
                self._proc.stdin.flush()
        except (BrokenPipeError, ValueError) as exc:
            raise self._exited() from exc

    def _call(self, method: str, params: dict[str, Any], *, timeout: float) -> Any:
        self._next_id += 1
        rid = self._next_id
        self._send({"id": rid, "method": method, "params": params})
        deadline = time.monotonic() + timeout * self._timeout_scale
        held: list[dict[str, Any]] = []
        try:
            while True:
                msg = self._get(deadline)
                if msg.get("id") == rid and "method" not in msg:
                    if "error" in msg:
                        raise AdapterError(f"codex {method}: {msg['error']}")
                    return msg.get("result")
                held.append(msg)
        except TimeoutError as exc:
            raise AdapterError(f"codex {method}: no answer in {timeout:g} s") from exc
        finally:
            for m in reversed(held):  # keep events for the turn reader
                self._inbox.queue.appendleft(m)

    def _get(self, deadline: float) -> dict[str, Any]:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            try:
                msg = agent_cli.next_message(self._inbox, left)
            except queue.Empty as exc:
                raise TimeoutError from exc
            if msg is None:
                self._inbox.put(None)  # every later read fails the same way
                raise self._exited()
            if msg.get("method") != RAW_ITEM:
                return msg
            told = msg["params"]
            self._tail.add(told["turnId"], told["item"])

    def _exited(self) -> AdapterFatal:
        """The app-server's exit ends the game: this adapter never starts it
        again in a game, so every later turn could only fail (harness 10: both
        tracks end the game as failed on :class:`AdapterFatal`)."""
        if self._cut_off:
            return AdapterFatal("the game ended")
        code: int | None = None
        if self._proc is not None:
            try:
                code = self._proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        how = "" if code is None else f" (exit code {code})"
        return AdapterFatal(
            f"codex app-server exited{how}; it is not started again in a game; "
            "ending the game as failed. What it says when it starts: run "
            "`codex app-server`"
        )

    # ------------------------------------------------------------- thread

    def _start_thread(self, inp: ConverseInput) -> None:
        self._skill_file.parent.mkdir(parents=True, exist_ok=True)
        # The model reads these bytes: the same line ends on every system.
        self._skill_file.write_text(
            skill_text(inp.system, self.skill_description(inp)),
            encoding="utf-8",
            newline="\n",
        )
        self._call(
            "skills/extraRoots/set", {"extraRoots": [str(self._skill_root)]}, timeout=60
        )
        listed = self._call(
            "skills/list",
            {"cwds": [str(self.workdir)], "forceReload": True},
            timeout=60,
        )
        if SKILL_NAME not in json.dumps(listed):
            raise AdapterFatal(f"codex does not list the {SKILL_NAME} skill")
        self._open_thread(inp)

    def _open_thread(self, inp: ConverseInput) -> None:
        tools = [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "inputSchema": t.input_schema,
            }
            for t in inp.tools
        ]
        params: dict[str, Any] = {
            "model": self.model,
            "dynamicTools": tools,
            "approvalPolicy": "never",
            "cwd": str(self.workdir),
            "ephemeral": True,
        }
        if self.accepts_audio:  # for _shed_sound; its files go into the game's home
            params |= {"ephemeral": False, "historyMode": "paginated"}
            params["experimentalRawEvents"] = True
        if not self._uses_profile:
            # Commands write only in the work folder and have no network; under
            # read_deny the permission profile says the same (see argv()), and
            # a sandbox mode here would replace it (_send refuses one).
            params["sandbox"] = "workspace-write"
        res = self._call("thread/start", params, timeout=120)
        model, effort = res.get("model"), res.get("reasoningEffort")
        self._thread_default_model = model if isinstance(model, str) else None
        self._thread_default_effort = effort if isinstance(effort, str) else None
        if self._uses_profile:
            active = (res.get("activePermissionProfile") or {}).get("id")
            if active != DENY_PROFILE:
                raise AdapterFatal(
                    f"codex did not apply the {DENY_PROFILE} permission profile "
                    f"(active: {active!r}); the game does not start"
                )
        self._thread_id = res["thread"]["id"]
        self._tail = hearing.Tail()

    def _user_input(self, turns: list[UserTurn]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if not self._skill_sent:
            items.append(
                {"type": "skill", "name": SKILL_NAME, "path": str(self._skill_file)}
            )
            self._skill_sent = True
        for t in turns:
            items.append({"type": "text", "text": t.text})
            for img in t.images:
                items.append({"type": "text", "text": img.label})
                items.append({"type": "image", "url": _data_url(img)})
            items += self._sound(t.audio_wav)
        return items

    def _sound(self, wav: bytes | None) -> list[dict[str, Any]]:
        """An act's sound for a model that hears: one recording for each ear."""
        if wav is None or not self.accepts_audio:
            return []
        items: list[dict[str, Any]] = []
        for words, recording in hearing.ears(wav):
            items.append({"type": "text", "text": words})
            items.append({"type": "audio", "url": hearing.data_url(recording)})
        if items:
            self._sound_s += hearing.seconds(wav)
        return items

    def _give(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        """A message for the model. When Codex itself does not take its sound (too much
        of it, a format it does not know), the same message without it."""
        items = params["input"]
        try:
            return self._call(method, params, timeout=timeout)
        except AdapterError as err:
            silent = _no_sound(items)
            if silent == items or not hearing.refused({"message": str(err)}):
                raise
            self._stop_sound()
            items[:] = silent
        return self._call(method, params, timeout=timeout)

    def _stop_sound(self) -> None:
        """From here on the game has its sound as files, as with a model that does not
        hear."""
        self.accepts_audio = False
        self.recovered["sound_refused"] += 1

    def _shown(self, r: ToolResult) -> list[dict[str, Any]]:
        """A result as a message: its text, its images and the act's sound."""
        lead = "Images for the" if r.images else "The"
        items: list[dict[str, Any]] = [
            {"type": "text", "text": f"{lead} {r.name} result: {r.text}"}
        ]
        for img in r.images:
            items.append({"type": "text", "text": img.label})
            items.append({"type": "image", "url": _data_url(img)})
        return items + self._sound(r.audio_wav)

    def _answer(self, results: ToolResultsTurn) -> list[dict[str, Any]]:
        """Answer the open tool call. Its images go into the running turn as user
        input first (``turn/steer``), and the tool output says so. A refusal goes
        there too, without images: a GPT model calls the tool in a script, and one
        that does not print the answer would hide it. It waits ``REFUSAL_S`` at most;
        then the call is answered without it. When Codex has ended the turn
        meanwhile, nothing waits for the answer: the same input is returned, and a
        new turn starts with it."""
        req = self._pending
        assert req is not None
        call_id = req["params"]["callId"]
        found = [r for r in results.results if r.call_id == call_id] or results.results
        r = found[0]
        self._tail.acted()
        text = r.text
        told = [] if r.name == "act" and not r.is_error else self._newest
        self._newest = [
            *told,
            {"type": "text", "text": f"The {r.name} result: {text}"},
        ]
        if not r.images and self._turn_has_ended():
            self._pending = None
            self._read_off_ended_turn()
            return [{"type": "text", "text": f"The {r.name} result: {r.text}"}]
        if (r.images or r.is_error) and self._turn_id:
            steer = self._shown(r)
            # Codex can report the message before it answers.
            if self.accepts_audio or self._sound_s:
                self._tail.sent(steer[0]["text"], r)
            try:
                self._give(
                    "turn/steer",
                    {
                        "threadId": self._thread_id,
                        "expectedTurnId": self._turn_id,
                        "input": steer,
                    },
                    timeout=60 if r.images else REFUSAL_S,
                )
            except AdapterError as err:
                self._tail.not_sent(steer[0]["text"])
                if isinstance(err, AdapterFatal):
                    raise
                ended = not r.images and self._turn_has_ended()
                if ended or NO_TURN in str(err):
                    self._pending = None
                    self._read_off_ended_turn()
                    return steer
                if r.images:
                    raise
                # A refusal is whole in the tool output: the call goes on.
            else:
                self._newest = told + _no_sound(steer)
                what = "Its images follow" if r.images else "This text follows"
                text += f" ({what} as a user message.)"
        self._send(
            {
                "id": req["id"],
                "result": {
                    "contentItems": [{"type": "inputText", "text": text}],
                    "success": not r.is_error,
                },
            }
        )
        self._pending = None
        return []

    def _turn_has_ended(self) -> bool:
        """Whether the open turn's end is already here, unread: a result without
        pictures asks Codex nothing that would say so (``turn/steer``)."""
        with self._inbox.mutex:
            waiting = [m for m in self._inbox.queue if m is not None]
        return self._turn_id is not None and any(
            m.get("method") == "turn/completed"
            and ((m.get("params") or {}).get("turn") or {}).get("id")
            in (None, self._turn_id)
            for m in waiting
        )

    def _read_off_ended_turn(self) -> None:
        """Take the open turn as over: read its end, keep its token reports for the
        next act, and end the game when the turn ended on the usage limit."""
        ended, self._turn_id = self._turn_id, None
        deadline = time.monotonic() + TURN_END_S * self._timeout_scale
        kept: list[dict[str, Any]] = []
        try:
            while True:
                msg = self._get(deadline)
                if msg.get("method") == "turn/completed":
                    turn = (msg.get("params") or {}).get("turn") or {}
                    if turn.get("id") in (None, ended):
                        err = turn.get("error")
                        limited = self._usage_limited(err)
                        if limited is not None:
                            raise limited
                        self.limit_refusals += _limit_refused(err)
                        return
                elif "id" not in msg:  # nothing waits for a request's answer now
                    kept.append(msg)
        except TimeoutError:
            pass  # a later end names its own turn, and the next one ignores it
        finally:
            for m in reversed(kept):
                self._inbox.queue.appendleft(m)

    def _interrupt(self) -> None:
        if self._thread_id and self._turn_id:
            try:
                self._call(
                    "turn/interrupt",
                    {"threadId": self._thread_id, "turnId": self._turn_id},
                    timeout=30,
                )
            except AdapterError:
                pass
            deadline = time.monotonic() + 30 * self._timeout_scale
            try:
                while self._get(deadline).get("method") != "turn/completed":
                    pass
            except (AdapterError, TimeoutError):
                pass
        self._turn_id = None
        self._pending = None

    # ----------------------------------------------------------- harness API

    def decide(self, inp: DecisionInput) -> Decision:
        raise AdapterError("the codex adapter plays the zero-shot harness only")

    def read_rules(self, inp: ConverseInput) -> dict[str, Any] | None:
        """Before the first frame: start Codex and give it the rules (a turn of
        their own), so that the first decision needs only the frame. Returns that
        turn's tokens and answer; the tokens are counted with the first act."""
        deadline = time.monotonic() + inp.timeout_s
        if self._proc is None:
            self._start()
        if self._thread_id is None:
            self._start_thread(inp)
        if self._skill_sent:
            return None
        before = dict(self._usage_prev)
        samplings = 0
        own: dict[str, Any] = {"calls": 0, "answer": "", "tools_refused": []}
        try:
            self._start_turn([UserTurn(RULES_ONLY)], [])
            while True:
                turn = self._until_call_or_end(max(deadline - time.monotonic(), 0.0))
                samplings += (turn.usage.calls or 0) if turn.usage else 0
                if turn.usage is not None:
                    own["calls"] = samplings
                    for key in (
                        "input_tokens",
                        "cached_input_tokens",
                        "output_tokens",
                        "reasoning_tokens",
                    ):
                        own[key] = own.get(key, 0) + (getattr(turn.usage, key) or 0)
                own["answer"] = "\n".join(
                    t for t in (own["answer"], turn.assistant.text) if t
                )
                own["tools_refused"] += [c.name for c in turn.assistant.tool_calls]
                if self._turn_id is None:
                    return own
                refused = [
                    ToolResult(c.id, c.name, NO_FRAME_YET, is_error=True)
                    for c in turn.assistant.tool_calls
                ]
                if self._answer(ToolResultsTurn(refused)):
                    return own  # the turn had ended meanwhile
        except AdapterFatal:
            raise
        except AdapterError:
            self._skill_sent = False  # the first decision brings the rules again
            raise
        finally:
            self._usage_prev = before
            self._samplings += samplings

    def converse(self, inp: ConverseInput) -> ModelTurn:
        if self._proc is None:
            self._start()
        if self._thread_id is None:
            self._start_thread(inp)
        new = inp.turns[self._seen :]
        self._seen = len(inp.turns)
        results = [t for t in new if isinstance(t, ToolResultsTurn)]
        users = [t for t in new if isinstance(t, UserTurn)]
        unread: list[dict[str, Any]] = []
        shed: list[ToolResult] = []
        if self._pending is not None and results:
            shed = self._shed_sound(results[-1], inp)
            again = [item for r in shed for item in self._shown(r)]
            unread = again or self._answer(results[-1])
        if users or unread:
            if self._turn_id is not None:
                self._interrupt()  # the harness moved on (a missed decision)
            self._start_turn(users, unread)
            self.recovered["turn_reopened"] += bool(unread) and not shed
        if self._turn_id is None:
            raise AdapterError("no open turn and no new message")
        return self._until_call_or_end(inp.timeout_s, inp)

    def _start_turn(self, users: list[UserTurn], first: list[dict[str, Any]]) -> None:
        params: dict[str, Any] = {
            "threadId": self._thread_id,
            "input": first + self._user_input(users),
            "summary": self._summary,
        }
        if self._effort:
            params["effort"] = self._effort
        try:
            res = self._give("turn/start", params, timeout=60)
            turn = res.get("turn") if isinstance(res, dict) else None
            turn_id = turn.get("id") if isinstance(turn, dict) else None
            if not isinstance(turn_id, str) or not turn_id:
                # No turn to wait on: not an acknowledgement.
                raise AdapterError("codex turn/start answered without a turn id")
            self._turn_id = turn_id
            self._tail.turns.append(turn_id)
        except BaseException:
            self._turn_start_refused = True
            raise
        self._newest = [i for i in _no_sound(params["input"]) if i["type"] != "skill"]
        self._turns_acknowledged += 1
        if "effort" in params:
            self._accepted_efforts[params["effort"]] += 1

    def _refuse_request(self, msg: dict[str, Any]) -> None:
        self._send(
            {
                "id": msg["id"],
                "error": {"code": -32601, "message": "not supported"},
            }
        )

    def _until_call_or_end(
        self, timeout_s: float, inp: ConverseInput | None = None
    ) -> ModelTurn:
        t0 = time.monotonic()
        deadline = t0 + timeout_s * self._timeout_scale
        thoughts: list[str] = []
        reasoning_kind = ReasoningKind.summary
        texts: list[str] = []
        self._turn_error = None  # an error before this wait has recovered
        limited: AdapterFatal | None = None
        try:
            while True:
                msg = self._get(deadline)
                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "item/tool/call" and "id" in msg:
                    self._pending = msg
                    args = params.get("arguments")
                    call = ToolCall(
                        params["callId"],
                        params["tool"],
                        args if isinstance(args, dict) else {},
                    )
                    if not isinstance(args, dict):
                        call.error = "arguments must be an object"
                    return self._turn([call], texts, thoughts, t0, reasoning_kind)
                if "id" in msg and method:  # another server request
                    self._refuse_request(msg)
                    continue
                if method == "item/completed":
                    item = params.get("item") or {}
                    if item.get("type") == "reasoning":
                        summary = [s for s in item.get("summary") or [] if s]
                        content = [s for s in item.get("content") or [] if s]
                        thoughts += summary or content
                        if not summary and content:
                            reasoning_kind = ReasoningKind.raw
                    elif item.get("type") == "agentMessage" and item.get("text"):
                        texts.append(item["text"])
                    elif item.get("type") == "contextCompaction":
                        self._tail.summed = True
                elif method == TOKEN_REPORT:
                    self._note_tokens(params)
                elif method == "error":
                    # Codex retries most of these by itself, so a turn that
                    # runs out of time has only this to say why.
                    if params.get("turnId") in (None, self._turn_id):
                        self._turn_error = _error_text(params) or self._turn_error
                        limited = self._usage_limited(params.get("error"))
                        self.limit_refusals += _limit_refused(params.get("error"))
                elif method == "turn/completed":
                    turn = params.get("turn") or {}
                    if turn.get("id") not in (None, self._turn_id):
                        continue  # the late end of an earlier turn
                    self._turn_id = None
                    if turn.get("status") == "failed":
                        limited = self._usage_limited(turn.get("error")) or limited
                        if limited is not None:
                            raise limited
                        err = turn.get("error") or {}
                        if self._sound_s and inp and hearing.refused(err):
                            self._without_sound(inp)
                            continue
                        if not self._answered and _first_refused(err):
                            raise refused_at_first(
                                "codex", self.model, str(err.get("message"))[:400]
                            )
                        raise call_missed(
                            f"codex turn failed: {err.get('message')}"
                            + self._sign_in_again(err),
                            limited=_limit_refused(err),
                        )
                    return self._turn([], texts, thoughts, t0, reasoning_kind)
        except TimeoutError as exc:
            self._interrupt()
            if limited is not None:
                raise limited from exc
            late = "the model did not answer in time"
            if self._turn_error:
                late += f"; Codex's last error: {self._turn_error}"
            raise call_missed(late, timed_out=not self._turn_error) from exc

    def _shed_sound(
        self, results: ToolResultsTurn, inp: ConverseInput
    ) -> list[ToolResult]:
        """Once the conversation holds much sound (:data:`hearing.SHED_AT_S`), take the
        recordings out and leave everything else: the turns since the last time are taken
        back and put in again without them; what came before stays in the provider's
        cache. Codex's own summary leaves the recordings out too, but a turn that holds
        one cannot be taken back: there only a new turn starts. Returns the results that
        a new turn has to start with, or none: nothing has changed. A model that does
        not hear has no seconds of sound."""
        req, r = self._pending, results.results[-1]
        summed = self._tail.summed and self._sound_s > 0
        if (
            not (summed or self._sound_s >= hearing.SHED_AT_S)
            or not (self._shed and r.name == "act" and r.images)
            or not (req and req["params"]["callId"] == r.call_id and self._tail.turns)
        ):
            return []
        items = self._tail.silent(f"{r.text} (Its images follow as a user message.)")
        if items is None:
            return []
        thread = {"threadId": self._thread_id}
        end = {**thread, "turnId": self._turn_id}
        back = {**thread, "beforeTurnId": self._tail.turns[0]}
        try:
            self._call("turn/interrupt", end, timeout=30)
        except AdapterFatal:
            raise
        except AdapterError:
            return []  # the turn is over: its next one can be taken back
        self._pending = None
        show = [*self._tail.unread, r]
        self._read_off_ended_turn()
        self._note_waiting_tokens()  # before the totals go back with the turns
        try:
            if not summed:
                self._call("thread/revert", back, timeout=30)
        except AdapterFatal:
            raise
        except AdapterError:
            self._shed = False  # the game goes on with its recordings
            return show
        self._tail, self._sound_s = hearing.Tail(), 0.0
        if summed:
            return show
        self._counts_anew = True
        try:
            self._call("thread/inject_items", {**thread, "items": items}, timeout=60)
        except AdapterFatal:
            raise
        except AdapterError:
            self._shed = self._skill_sent = False  # the rules went back too
            self._begin_again(inp)
        else:
            self.recovered["sound_shed"] += 1
        return show

    def _begin_again(self, inp: ConverseInput) -> None:
        """A new conversation in the place of this one; its first turn brings the rules."""
        self._open_thread(inp)
        # The new conversation counts from 0; what no act has carried stays owed.
        self._usage_prev = {k: -self._owed(k) for k in self._usage_total}
        self._usage_total = {}
        self._counts_anew = False
        self._turn_error = None
        self._sound_s = 0.0
        self._skill_sent = False

    def _without_sound(self, inp: ConverseInput) -> None:
        """The provider refused a call because of the sound in the conversation. Codex
        0.177.3 keeps a refused recording, so it would send it again with every later
        call: a new conversation starts, with the rules and what the model was told since
        its last act, without the sound. If that fails too, the decision is missed and the next one tries."""
        self._begin_again(inp)
        self._stop_sound()
        try:
            self._start_turn([], self._user_input([]) + self._newest)
        except AdapterError:
            self._skill_sent = False  # the rules may not have arrived
            raise

    def _note_tokens(self, params: dict[str, Any]) -> None:
        """One model call's token report: the thread's running totals."""
        report = params.get("tokenUsage") or {}
        before = int(self._usage_total.get("inputTokens") or 0)
        if self._counts_anew:  # the totals went back with the turns (_shed_sound)
            self._counts_anew = False
            total, last = report.get("total") or {}, report.get("last") or {}
            self._usage_prev = {
                k: int(n or 0) - int(last.get(k) or 0) - self._owed(k)
                for k, n in total.items()
            }
        self._usage_total = report.get("total") or {}
        self._answered = True
        self._samplings += 1
        newest = (report.get("last") or {}).get("inputTokens")
        if newest is None:
            newest = int(self._usage_total.get("inputTokens") or 0) - before
        self._context = int(newest)

    def _owed(self, key: str) -> int:
        """Tokens that Codex has reported and no act has carried yet."""
        return int(self._usage_total.get(key) or 0) - int(
            self._usage_prev.get(key) or 0
        )

    def _sign_in_again(self, err: dict[str, Any]) -> str:
        """What to do when Codex's login stops working in the middle of a game: the
        game has a copy of it, made at the start."""
        if (
            err.get("codexErrorInfo") != "unauthorized"
            or not (self._home / LOGIN_FILE).is_file()
        ):
            return ""
        return (
            ". The Codex login was refused, and a game does not see a new one: run "
            "`codex login`, stop the game with Ctrl-C and go on with the "
            "`aubg play --session` line it prints"
        )

    def _usage_limited(self, err: Any) -> AdapterFatal | None:
        """The end of the game when ``err`` says that the account's usage limit is
        reached (as Antigravity's log does), else None."""
        if not isinstance(err, dict):
            return None
        how = _usage_limit_code(err)
        if how is None:
            return None
        again = TRY_AGAIN_AT.search(str(err.get("message") or ""))
        return usage_limit("codex", how, again.group(1).strip() if again else "")

    def _turn(
        self,
        calls: list[ToolCall],
        texts: list[str],
        thoughts: list[str],
        t0: float,
        reasoning_kind: ReasoningKind,
    ) -> ModelTurn:
        return ModelTurn(
            assistant=AssistantTurn("\n".join(texts), calls, raw=None),
            reasoning="\n\n".join(thoughts) or None,
            reasoning_kind=reasoning_kind,
            usage=self._take_usage(round(time.monotonic() - t0, 3)),
        )

    def unreported_usage(self) -> Usage | None:
        """For the game's end: the samplings that Codex has reported since the last act.
        Nothing more is asked of it, and its other messages stay where they are."""
        self._note_waiting_tokens()
        return self._take_usage(None) if self._samplings else None

    def _note_waiting_tokens(self) -> None:
        with self._inbox.mutex:
            waiting = list(self._inbox.queue)
            self._inbox.queue.clear()
            for msg in waiting:
                if msg is not None and msg.get("method") == TOKEN_REPORT:
                    self._note_tokens(msg.get("params") or {})
                else:
                    self._inbox.queue.append(msg)

    def _take_usage(self, wall_s: float | None) -> Usage:
        """What no act has carried yet. Each act carries the samplings Codex finished
        since the previous act (its running totals, differenced): each counts once."""
        tot, prev = self._usage_total, self._usage_prev
        keys = (
            "inputTokens",
            "cachedInputTokens",
            "cacheWriteInputTokens",
            "outputTokens",
            "reasoningOutputTokens",
        )
        delta = {k: max(0, int(tot.get(k) or 0) - int(prev.get(k) or 0)) for k in keys}
        self._usage_prev = dict(tot)
        samplings, self._samplings = self._samplings, 0
        # Codex fills in 0 where it has no count, and one that does not fit into the
        # input would take the price from the whole act.
        written = delta["cacheWriteInputTokens"]
        fits = delta["cachedInputTokens"] + written <= delta["inputTokens"]
        return Usage(
            provider=self.provider,
            model=self.model,
            calls=samplings,
            input_tokens=delta["inputTokens"],
            cached_input_tokens=delta["cachedInputTokens"],
            cache_write_input_tokens=written if written and fits else None,
            output_tokens=delta["outputTokens"],
            reasoning_tokens=delta["reasoningOutputTokens"],
            model_wall_s=wall_s,
            billing="api" if self.login == "api_key" else "subscription",
        )

    # ------------------------------------------- a second conversation (aside.py)

    @property
    def context_tokens(self) -> int:
        return self._context

    @property
    def context_weight(self) -> int:
        return self._context + round(self._sound_s * hearing.SECOND_AS_TOKENS)

    def _second(self) -> Self:
        """A second thread of the same app server."""
        if self._thread_id is None or not self._still_there():
            raise AdapterError("Codex does not play yet")
        if not self._queues:  # the game's first conversation
            self._queues = {0: self._inbox, self._thread_id: self._inbox}
        self._opened += 1
        agent = self._copy()
        agent._trace = self._trace  # type: ignore[method-assign]  # one log, one state
        agent._inbox = queue.Queue()
        agent._next_id = self._opened * ID_RANGE
        self._queues[self._opened] = agent._inbox
        agent._thread_id = agent._turn_id = agent._pending = agent._turn_error = None
        agent._seen = agent._samplings = agent._context = 0
        agent._newest, agent._sound_s = [], 0.0
        agent._tail, agent._counts_anew = hearing.Tail(), False
        agent._skill_sent = False
        agent._usage_total, agent._usage_prev = {}, {}
        agent._turns_acknowledged, agent._accepted_efforts = 0, Counter()
        agent.recovered = dict.fromkeys(self.recovered, 0)
        return agent

    def _get_ready(self, inp: ConverseInput) -> None:
        deadline = time.monotonic() + inp.timeout_s * self._timeout_scale
        self._open_thread(inp)
        self._start_turn([t for t in inp.turns if isinstance(t, UserTurn)], [])
        refused = 0
        try:
            while True:
                msg = self._get(deadline)
                method, params = msg.get("method"), msg.get("params") or {}
                if method == "item/tool/call" and "id" in msg:
                    refused += 1
                    if refused > MOST_REFUSED:
                        raise AdapterError("it kept calling tools instead of answering")
                    content = [{"type": "inputText", "text": NOT_PLAYING}]
                    answer = {"contentItems": content, "success": False}
                    self._send({"id": msg["id"], "result": answer})
                elif method and "id" in msg:
                    self._refuse_request(msg)
                elif method == TOKEN_REPORT:
                    self._note_tokens(params)
                elif method == "error":
                    self.limit_refusals += _limit_refused(params.get("error"))
                elif method == "turn/completed":
                    self._turn_id = None
                    turn = params.get("turn") or {}
                    if turn.get("status") == "failed":
                        err = turn.get("error") or {}
                        self.limit_refusals += _limit_refused(err)
                        raise AdapterError(f"codex turn failed: {err.get('message')}")
                    return
        except TimeoutError as exc:
            raise call_missed("it did not answer in time", timed_out=True) from exc

    def _still_there(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _cut(self) -> None:
        self._cut_off = True
        self._inbox.put(None)

    def _leave(self) -> None:
        asked = self._turn_id is not None and self._pending is None
        counted = self._samplings
        try:
            if self._thread_id and self._turn_id:
                deadline = time.monotonic() + LAST_WORD_S * self._timeout_scale
                stop = {"threadId": self._thread_id, "turnId": self._turn_id}
                self._call("turn/interrupt", stop, timeout=LAST_WORD_S)
                while True:
                    msg = self._get(deadline)
                    if msg.get("method") == "thread/tokenUsage/updated":
                        self._note_tokens(msg.get("params") or {})
                    elif msg.get("method") == "turn/completed":
                        break
        except (AdapterError, TimeoutError):
            pass
        self._turn_id = self._pending = None
        with self._inbox.mutex:
            left = [m for m in self._inbox.queue if m is not None]
            self._inbox.queue.clear()
        for msg in left:
            if msg.get("method") == "thread/tokenUsage/updated":
                self._note_tokens(msg.get("params") or {})
        if asked and self._samplings == counted:
            call_not_counted(self)  # cut off before its token report

    def _own_usage(self) -> Usage | None:
        # No wall time: the player waited for none of these calls.
        usage = self._take_usage(0.0)
        return usage if usage.calls else None

    def _add_up(self, agent: Any) -> None:
        self._turns_acknowledged += agent._turns_acknowledged
        self._accepted_efforts += agent._accepted_efforts

    def close(self) -> None:
        """Stop the app server, copy a refreshed login back (only when the main
        login is unchanged since the start, by metadata), close the trace and
        remove the game's folders (the work folder's sound files are in the run
        folder)."""
        self._gate.shut()
        if self._proc is not None:
            stop_program(self._proc)
            self._proc = None
        self._stop_asides()  # their program has ended with it
        game_login = self._home / LOGIN_FILE
        main_login = self._login_home / LOGIN_FILE
        if self._login_writeback and _refreshed(
            self._login_start, game_login, main_login
        ):
            try:
                _copy_private(
                    game_login,
                    main_login,
                    unchanged=self._login_start[0],
                    src_root=self._home,
                )
            except OSError as e:  # e.g. a link the agent left: never followed
                print(f"aubg: Codex login not copied back: {e}", file=sys.stderr)
        self._close_log()
        if self._reader_thread is not None:  # the agent's last messages
            self._reader_thread.join(timeout=5)
        self.agent_trace.close()
        if hasattr(self, "_agent_box"):
            self._agent_box.close()
        self.agent_trace.keep_harness_log(self._home)
        remove_game(self._dir, self._alive)
        self._alive = None
        if self._lock is not None:
            self._lock.close()  # releases the user's Codex game lock
            self._lock = None


#: The request ids of a second conversation start at a multiple of this.
ID_RANGE = 1_000_000

#: Codex's own error codes for an account whose allowance is used up. A short rate
#: limit (``rateLimitExceeded``) or an overloaded server is not one: it passes.
USAGE_LIMIT_CODES = frozenset(
    {
        "usageLimitExceeded",
        "apiKeySpendLimitExceeded",
        "projectSpendLimitExceeded",
        "organizationSpendLimitExceeded",
        "gatewaySpendLimitExceeded",
    }
)
#: Words that only a used-up usage limit has. When the refusal comes inside an open
#: answer, Codex passes them on as a broken stream, with the code "other" and no status.
USED_UP_WORDS = re.compile(r"hit your usage limit|usage_limit_reached", re.IGNORECASE)
#: The same said in words beside an HTTP 429, when Codex gives no such code.
QUOTA_WORDS = re.compile(
    r"insufficient_quota|exceeded your current quota|quota exceeded",
    re.IGNORECASE,
)
#: When the words say the limit resets: "try again at Dec 25th, 2026 4:59 PM."
TRY_AGAIN_AT = re.compile(r"[Tt]ry again (at [A-Za-z0-9:, ]{1,40}|in [a-z0-9 ]{1,40})")


def _http_status(info: Any) -> Any:
    """The status in ``codexErrorInfo``, such as
    ``{"responseTooManyFailedAttempts": {"httpStatusCode": 429}}``; None without one."""
    for detail in info.values() if isinstance(info, dict) else ():
        if isinstance(detail, dict):
            return detail.get("httpStatusCode")
    return None


def _first_refused(err: dict[str, Any]) -> bool:
    """Whether the login or the model is refused, so that no later turn can play."""
    info = err.get("codexErrorInfo")
    return info in ("modelNotFound", "unauthorized") or first_call_refused(
        _http_status(info), str(err.get("message") or "")
    )


def _rerouted(params: Any, asked: str) -> dict[str, Any]:
    """One ``model/rerouted`` notice for the game's record (:func:`rerouted`)."""
    said = params if isinstance(params, dict) else {}
    return rerouted(
        said.get("fromModel") or asked, said.get("toModel"), said.get("reason")
    )


def _limit_refused(err: Any) -> bool:
    """Whether a limit refused the request, a short one included."""
    if not isinstance(err, dict):
        return False
    info = err.get("codexErrorInfo")
    return (
        info == "rateLimitExceeded"
        or _http_status(info) == 429
        or _usage_limit_code(err) is not None
    )


def _usage_limit_code(err: dict[str, Any]) -> str | None:
    """How ``err`` (a turn's or a notice's error) says the usage limit was
    reached: Codex's code, "HTTP 429", "usage_limit_reached" for the words alone, or
    None when it says no such thing."""
    info = err.get("codexErrorInfo")
    if isinstance(info, str) and info in USAGE_LIMIT_CODES:
        return info
    said = " ".join(
        s
        for s in (err.get("message"), err.get("additionalDetails"))
        if isinstance(s, str)
    )
    refused = _http_status(info) == 429 or re.search(r"\b429\b", said) is not None
    if USED_UP_WORDS.search(said):
        return "HTTP 429" if refused else "usage_limit_reached"
    return "HTTP 429" if refused and QUOTA_WORDS.search(said) else None


def _error_text(params: dict[str, Any]) -> str | None:
    """An ``error`` notice's own words: its message, and the details when it
    has them."""
    err = params.get("error")
    if not isinstance(err, dict):
        return None
    said = [err.get("message"), err.get("additionalDetails")]
    parts = [s.strip() for s in said if isinstance(s, str) and s.strip()]
    if len(parts) == 2:
        return f"{parts[0]} ({parts[1]})"
    return parts[0] if parts else None


UNNAMED_LIMIT = "unnamed"


def _limit_windows(snap: Any) -> dict[str, Any]:
    """The primary and secondary windows of a rate-limit snapshot (only the
    ones it holds). Account fields (plan, credits, account id) are not kept."""
    out: dict[str, Any] = {}
    if not isinstance(snap, dict):
        return out
    for name in ("primary", "secondary"):
        w = snap.get(name)
        if isinstance(w, dict) and isinstance(w.get("usedPercent"), int | float):
            out[name] = {
                "used_percent": w["usedPercent"],
                "resets_at": w.get("resetsAt"),
                "window_mins": w.get("windowDurationMins"),
            }
    return out


def _limit_snapshots(payload: Any) -> dict[str, dict[str, Any]]:
    """The windows of each limit a read answer or an update names, keyed by
    its limit id: ``rateLimitsByLimitId`` (several limits) and ``rateLimits``
    (the single-limit view, which names its limit in ``limitId``)."""
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(payload, dict):
        return out
    by_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_id, dict):
        for key, snap in by_id.items():
            windows = _limit_windows(snap)
            if windows and isinstance(key, str):
                out[key] = windows
    snap = payload.get("rateLimits")
    windows = _limit_windows(snap)
    if windows:
        limit_id = snap.get("limitId") if isinstance(snap, dict) else None
        key = limit_id if isinstance(limit_id, str) and limit_id else UNNAMED_LIMIT
        out.setdefault(key, windows)
    return out


def _limits_trace(msg: dict[str, Any], field: str, snaps: Any) -> dict[str, Any]:
    """A rate-limit message as the message log keeps it: only the windows, so
    the log holds no account id, plan or credits either."""
    return {**{k: v for k, v in msg.items() if k != field}, field: {"kept": snaps}}


class CodexLeanAdapter(CodexAdapter):
    """``--adapter codex-lean``: the Codex adapter with a leaner prompt and tool
    list. Against :class:`CodexAdapter`, Codex's image viewer is off (the harness
    sends every frame) and the skill description names the frames tool only when
    the game offers it.

    With ``base_url`` (``--compat-base-url``) Codex talks to that server's
    ``/v1/responses`` (for example a model you serve) in place of the login's
    provider; the key is read from ``CODEX_LEAN_API_KEY`` (any text when the
    server asks for none). The login folder's ``models_cache.json``, when it has
    one, is copied into the game's Codex home: it is where Codex learns an open
    model's tools and context size.

    An HTTP proxy may refuse loopback targets, so Codex reaches a lean server
    on an IPv4 loopback address directly; other requests keep the proxy.
    Under required isolation, the trusted launcher must also grant this
    model that exact endpoint. Only its private Responses bridge is visible."""

    harness_wrapper = WRAPPER + "-lean"
    keep_env = ("CODEX_LEAN_API_KEY",)
    features_off = (*FEATURES_OFF, "view_image")

    def __init__(
        self,
        model: str,
        *,
        base_url: str | None = None,
        lean_route: isolation.LeanRoute | None = None,
        context_window: int = 262144,
        **kwargs: Any,
    ) -> None:
        if isolation.required() or lean_route is not None:
            if (
                not isolation.required()
                or lean_route is None
                or model != lean_route.model
                or base_url != lean_route.url
            ):
                raise AdapterError("missing or mismatched isolated model route")
            self._lean_route = lean_route
            kwargs["login_writeback"] = False
            base_url = f"http://{BRIDGE_AUTHORITY}/v1"
        self._base_url = base_url
        self._context_window = context_window
        super().__init__(model, **kwargs)
        if base_url:  # that server is called, and the login pays for nothing
            self.login = None
        if self._lean_route is not None:
            self._loginless = True
            return  # No login, provider cache or writeback on this route.
        cache = self._login_home / "models_cache.json"
        if cache.is_file():
            shutil.copyfile(cache, self._home / "models_cache.json")
        # A served model with no login to copy: Codex reads its key from the
        # environment, so the game's Codex home holds no login to hide and may
        # start empty.
        self._loginless = (
            bool(base_url) and not (self._login_home / LOGIN_FILE).exists()
        )

    def _child_env(self, env: dict[str, str]) -> dict[str, str]:
        if self._lean_route is not None:
            # popen adds just this game's key after clearing the host environment.
            return {"CODEX_HOME": str(self._home)}
        if not self._base_url:
            return env
        env.setdefault("CODEX_LEAN_API_KEY", "none")
        try:
            host = urlsplit(self._base_url).hostname
            if not host:
                return env
            # IPv4 loopback literals only: a name such as localhost may
            # resolve elsewhere, and no IPv6 route to a lean server exists.
            if not IPv4Address(host).is_loopback:
                return env
        except ValueError:
            return env

        for name in ("NO_PROXY", "no_proxy"):
            entries = (entry.strip() for entry in env.get(name, "").split(","))
            unique = {entry.lower(): entry for entry in entries if entry}
            unique[host] = host
            env[name] = ",".join(unique.values())
        return env

    def skill_description(self, inp: ConverseInput) -> str:
        frames = any(t.name == "frames" for t in inp.tools)
        return SKILL_DESCRIPTION_LEAN.format(
            tools="the act and frames tools" if frames else "the act tool"
        )

    def argv(self) -> list[str]:
        cmd = super().argv()
        if not self._base_url:
            return cmd
        provider = (
            f'model_providers.lean={{name="lean",base_url={_toml(self._base_url)},'
            'wire_api="responses",env_key="CODEX_LEAN_API_KEY",supports_websockets=false}'
        )
        extra = [
            "-c",
            provider,
            "-c",
            'model_provider="lean"',
            "-c",
            f"model_context_window={self._context_window}",
            # compaction at 95% of the window
            "-c",
            f"model_auto_compact_token_limit={int(self._context_window * 0.95)}",
        ]
        if self._lean_route:
            extra += ["-c", 'shell_environment_policy.exclude=["CODEX_LEAN_API_KEY"]']
        i = cmd.index("app-server") + 1
        return cmd[:i] + extra + cmd[i:]


def _on_linux() -> bool:
    return sys.platform.startswith("linux")


def _container_sockets(games_dir: Path) -> list[Path]:
    """The user's runtime folder (a rootless docker or containerd socket lives
    there), the system docker sockets and a unix ``DOCKER_HOST`` socket itself.
    Codex's Linux sandbox does not block unix sockets, and a container started
    through one could mount every denied folder. A runtime folder that holds
    the games folder is refused: denying it would deny the game. A path rule
    stops a ``connect()`` only where the sandbox enforces it on the path itself
    (not for an abstract socket); before running games next to a container
    daemon, check on that machine that an agent command such as ``docker ps``
    fails."""
    paths = [
        Path(f"/run/user/{os.getuid()}"),
        Path("/run/docker.sock"),
        Path("/var/run/docker.sock"),
    ]
    run = os.environ.get("XDG_RUNTIME_DIR", "")
    if run:
        run_dir = Path(run)
        games = games_dir.resolve()
        if not run_dir.is_absolute() or games.is_relative_to(run_dir.resolve()):
            raise AdapterError(
                f"XDG_RUNTIME_DIR ({run}) is not an absolute folder apart from the "
                "games folder; the permission profile denies it"
            )
        paths.append(run_dir)
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        sock = Path(host.removeprefix("unix://"))
        if not sock.is_absolute():
            raise AdapterError(
                "DOCKER_HOST names a relative unix socket; the permission profile "
                "denies the socket by its absolute path"
            )
        paths.append(sock)
    return paths


def _account_lock_path() -> Path:
    """``ACCOUNT_LOCK`` under the user's home from the password database: the
    same file for every process of the uid, whatever its environment."""
    import pwd  # noqa: PLC0415  (POSIX only; the client also runs on Windows)

    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    return home / ".cache" / "aubg" / ACCOUNT_LOCK


def _take_account_lock() -> Any:
    """The user's Codex game lock (``ACCOUNT_LOCK``), held until ``close``."""
    import fcntl  # noqa: PLC0415  (POSIX only; the client also runs on Windows)

    try:
        path = _account_lock_path()
    except KeyError as exc:
        raise AdapterError(
            f"uid {os.getuid()} has no entry in the password database; the "
            "per-user Codex lock lives at <home>/.cache/aubg/codex.lock with the "
            "home from that database (add the user, or run as a user that has one)"
        ) from exc
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = path.open("a")
    except OSError as exc:
        raise AdapterError(
            f"cannot make the per-user Codex lock {path} ({exc.strerror}); the "
            "home in the password database must be writable for its user"
        ) from exc
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        f.close()
        if exc.errno not in (errno.EAGAIN, errno.EACCES):
            raise no_locks(path.parent, exc) from exc
        raise AdapterError(
            f"another Codex game of this user is running ({path} is locked); on "
            "Linux one user runs one Codex game at a time (a game folder made "
            "after a game starts is readable by that game's commands); run games "
            "side by side under separate user accounts"
        ) from exc
    return f
