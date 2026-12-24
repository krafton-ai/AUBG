# Codex

There are two ways to play with Codex. The first is the sample harness's own
Codex adapter; the second lets Codex drive the MCP server with a task card.

## Play the sample harness through Codex

`aubg play --adapter codex` plays the zero-shot harness with the model of your
Codex login (a ChatGPT sign-in works; no API key is used or passed on).

Install from the folder of README.md (see its "Quick start"). `codex login` is needed once, if
you have not signed in. `aubg doctor` finds Codex and its login and starts no game.

```bash
pip install -e "run[media]"
codex login
aubg doctor --adapter codex
aubg play --adapter codex --model <model-id> --effort high
```

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, add `--detach`: it runs on
in the background and prints the log file to read.
Codex's own Linux sandbox ends every program with the command that started it, so there
`--detach` asks for no game: start it in your own terminal, or without the sandbox.
After a game lost to a sleeping computer, `aubg play` asks for the next one only once you
ran `aubg doctor`.

It needs the Codex CLI with `codex app-server` on `PATH` (or set `CODEX_BIN`) and
a login stored in a file in `$CODEX_HOME` (or `~/.codex`). A login that Codex keeps in
the system keyring is not read: set `cli_auth_credentials_store = "file"` in Codex's
`config.toml` and sign in again. `aubg play` checks both before it asks for a game.
What happens in a game:

- Codex keeps its own instructions. The harness's prompt is sent as the first
  turn.
- `act` and `frames` are Codex tools (`--step-frames sheet_last` disables
  `frames`). A decision ends when the model calls `act`; images reach the model
  as images.
- Codex's basic tools stay on: shell commands in the game's work folder (no
  network), viewing images and web search (`--no-web-search` turns web search
  off). Its screen, browser, app, plugin and MCP features are off. Codex still
  offers most models its own sub-agent tools (seen with 0.177.3), although the
  client asks for them to be off; no text of the game asks for one.
  On Windows, Codex lets its commands read files but not write them.
  Each act's sound is a WAV file in the work folder, named in the act result;
  what the agent does with it is its own.
- Each game gets its own Codex home under `~/.cache/aubg/codex` with your login
  copied in, so your `AGENTS.md`, memories, skills and settings stay out of the
  game. A login Codex refreshed during the game is copied back only if your main
  login did not change meanwhile. The folder is deleted when the game ends or you
  stop it. One that was killed outright (`kill -9`, a crash) leaves its `game-*` folder,
  with that copy of your login, until your next Codex game removes it. Remove a leftover
  `game-*` folder by hand, when no Codex game is running, when an older client left it
  (before 2026-12-09 on Linux, before 2026-12-22 on macOS, before 0.1.3 on Windows).
  On Windows, as elsewhere, other users of the computer cannot open the folder; its
  administrators and other programs that run as you can. A trace stays in
  `~/.cache/aubg/traces/<session_id>.jsonl` (see "Agent trace" in
  the client's `docs/harness.md`).
- On Linux with `bwrap`, the app server runs in a sandbox: your key's folder,
  `~/.ssh`, `~/.aws`, `~/.codex`, git logins and other games' folders are
  hidden, and `/tmp` is private. Without `bwrap` (macOS), commands can read any
  file you can, unless you pass `--read-deny`: a Codex permission profile then
  hides those folders, your Codex login folder and the trace folder, and the game
  starts only if Codex reports the profile active. On Linux, `--read-deny`
  replaces `bwrap` (one layer, Codex's own sandbox), also hides the game's own
  login copy (readable under `bwrap`), other users' home folders, your runtime
  folder (`/run/user/<uid>`) and the docker sockets, and does not run as root. A
  game whose Codex home would be empty (no login copied) does not start, except
  `codex-lean` with `--compat-base-url` and no login in the login folder: it uses
  no login, so there is nothing to hide. That socket deny does not cover an abstract
  socket: check that `docker ps` fails inside a game on your host.
  `--deny-path PATH` (repeatable) hides more. `--read-deny` is off by default.
  On Linux, one Codex game runs at a time per user; use separate user accounts
  to play side by side.

These games rank on their own harness row. Codex reports its token usage with
`billing: "subscription"`, one act late.

## Let Codex drive the MCP server

1. Install the client with the MCP extra, in the folder of README.md (see its "Quick start"):

   ```bash
   pip install -e "run[mcp,media]"
   ```

2. Add the server to `~/.codex/config.toml`:

   ```toml
   [mcp_servers.aubg]
   command = "aubg"
   args = ["mcp"]
   env = { AUBG_API_KEY = "<your participant key>", AUBG_BASE_URL = "<base URL given with your key>" }
   tool_timeout_sec = 120
   ```

   `observe` waits up to 50 seconds per call; keep `tool_timeout_sec` above
   that.

3. Run Codex in an empty working directory and give it the task card from
   `agent_task_card.md` as the prompt, for example:

   ```bash
   codex exec "$(cat agent_task_card.md)"
   ```

The MCP server makes the network calls, so Codex's own sandbox can stay
closed. To play with the `aubg` shell command instead, the sandbox must allow
network access to the API host.


### Optional real-time PCM files

When session rules advertise PCM, the new-chunk file condition is explicit:

```sh
aubg play --adapter codex --model <model-id> --setting realtime --send-audio --label pcm-check
```

Codex still runs through app-server with the AUBG skill and dynamic tools. The
agent receives a relative `sound/realtime-<first>-<last>.wav` path. This condition
uses its own `soundfile-pcmchunks` identity. It establishes file delivery, not
that the model hears or interprets sound. Partial input is labelled; envelope
ticks do not establish acoustic alignment. Omitting `--send-audio` preserves
the existing real-time no-sound condition. No account or server switch is changed
by this example.
