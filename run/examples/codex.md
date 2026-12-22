# Codex

There are two ways to play with Codex. The first is the sample harness's own
Codex adapter; the second lets Codex drive the MCP server with a task card.

## Play the sample harness through Codex

`aubg play --adapter codex` plays the zero-shot harness with the model of your
Codex login (a ChatGPT sign-in works; no API key is used or passed on):

```bash
pip install -e "run[media]"          # beside README.md; see its "Quick start"
codex login                          # once, if you have not signed in
aubg play --adapter codex --model <model-id> --effort high
```

It needs the Codex CLI with `codex app-server` on `PATH` (or set `CODEX_BIN`).
What happens in a game:

- Codex keeps its own instructions. The harness's prompt is sent as the first
  turn.
- `act` and `frames` are Codex tools (`--step-frames sheet_last` disables
  `frames`). A decision ends when the model calls `act`; images reach the model
  as images.
- Codex's basic tools stay on: shell commands in the game's work folder (no
  network), viewing images and web search (`--no-web-search` turns web search
  off). Its screen, browser, app, plugin, MCP and sub-agent features are off.
  Each act's sound is a WAV file in the work folder, named in the act result;
  what the agent does with it is its own.
- Each game gets its own Codex home under `~/.cache/aubg/codex` with your login
  copied in, so your `AGENTS.md`, memories, skills and settings stay out of the
  game. A login Codex refreshed during the game is copied back only if your main
  login did not change meanwhile. On Linux, a game killed before its end is
  cleaned up by your next Codex game. On macOS, and for any client from before
  2026-12-09, remove leftover `game-*` folders in `~/.cache/aubg/codex` by hand
  when no Codex game is running: they hold a copy of your login. The folder is
  deleted at the end; a trace stays in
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

1. Install the client with the MCP extra:

   ```bash
   pip install -e "run[mcp,media]"    # beside README.md; see its "Quick start"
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
aubg play --adapter codex --setting realtime --send-audio --label pcm-check
```

Codex still runs through app-server with the AUBG skill and dynamic tools. The
agent receives a relative `sound/realtime-<first>-<last>.wav` path. This condition
uses its own `soundfile-pcmchunks` identity. It establishes file delivery, not
that the model hears or interprets sound. Partial input is labelled; envelope
ticks do not establish acoustic alignment. Omitting `--send-audio` preserves
the existing real-time no-sound condition. No account or server switch is changed
by this example.
