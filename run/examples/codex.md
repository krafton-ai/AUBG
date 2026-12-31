# Codex

There are two ways to play with Codex. The first is the sample harness's own
Codex adapter; the second lets Codex drive the MCP server with a task card.

## Play the sample harness through Codex

`aubg play --adapter codex` plays the zero-shot harness with the model of your
Codex login (a ChatGPT sign-in, or an API key stored with `codex login`).

Install from the folder of README.md (see its "Quick start"), and the
[Codex CLI](https://developers.openai.com/codex/cli). `codex login` is needed once, if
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
After a game lost to a sleeping computer, or one without a single act, `aubg play` asks
for the next one only after you have run `aubg doctor`.

It needs the Codex CLI with `codex app-server` on `PATH` (or set `CODEX_BIN`) and
a login stored in a file in `$CODEX_HOME` (or `~/.codex`). A login that Codex keeps in
the system keyring is not read: set `cli_auth_credentials_store = "file"` in Codex's
`config.toml` and sign in again. `aubg play` checks both before it asks for a game.

**On Linux with client 0.1.5 or older, look where your Codex is:**
`readlink -f "$(command -v codex)"`. OpenAI's own installer puts it into `~/.codex`, and with
`bwrap` installed the client's sandbox hides that folder. Then another, often older Codex of
your computer plays, or the game ends without an act (`codex app-server exited`), and
`aubg doctor` does not notice it. If the path is inside `~/.codex`, update the client: 0.1.6
finds that Codex. If you cannot update yet, play from a copy (about 500 MB), and make the copy
again after each Codex update:

```bash
cp -rLTf ~/.codex/packages/standalone/current ~/codex-for-aubg
export CODEX_BIN=~/codex-for-aubg/bin/codex
```

To play with an API key or an access token (ChatGPT Business and Enterprise), store it as
the login first: `printenv OPENAI_API_KEY | codex login --with-api-key`, or
`printenv CODEX_ACCESS_TOKEN | codex login --with-access-token`. Name the variable
that holds your key, for example `CODEX_API_KEY`. `CODEX_API_KEY` or
`CODEX_ACCESS_TOKEN` in the environment is not enough: neither is passed on to Codex, so
without a stored login no game is asked for.
`aubg doctor --adapter codex` shows as `login` whether the stored login is `chatgpt` or
`api_key`. With `api_key`, OpenAI bills your account for every token of a game; `aubg play`
says so before it asks for one.
What happens in a game:

- Codex keeps its own instructions. The harness's prompt is a Codex skill,
  `aubg-match`. The first turn calls it up and brings the first decision frame.
- `act` and `frames` are Codex tools (`--step-frames sheet_last` disables
  `frames`). A decision ends when the model calls `act`; images reach the model
  as images.
- Codex's basic tools stay on: shell commands in the game's work folder (no
  network) and viewing images. Its web search, screen, browser, app, plugin and MCP
  features are off, and so are the tools with which it starts a second agent.
  On Windows, Codex lets its commands read files but not write them.
  Each act's sound is a WAV file in the work folder, named in the act result;
  what the agent does with it is its own.
- Model and cloud keys, your `AUBG_*` settings and every other variable whose name ends in
  `_KEY`, `APIKEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `_PWD`, `PASSPHRASE`, `_PAT`
  or `_CREDENTIALS` are not passed on (`--pass-env NAME` passes one on).
  `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN` are never passed on, not even with `--pass-env`.
- Each game gets its own Codex home under `~/.cache/aubg/codex` with your login
  copied in, so your `AGENTS.md`, memories, skills and settings stay out of the
  game. A login Codex refreshed during the game is copied back only if your main
  login did not change meanwhile. If you sign in again during a game (`codex login`), that
  game does not see it: stop it with Ctrl-C and go on with the `aubg play --session` line
  it prints. The folder is deleted when the game ends or you
  stop it. One that was killed outright (`kill -9`, a crash) leaves its `game-*` folder,
  with that copy of your login, until your next Codex game removes it. A folder that an
  older client (0.1.4 or before) or another computer with the same home folder left, remove
  by hand when no Codex game is running; the client says where it lies.
  On Windows, as elsewhere, other users of the computer cannot open the folder; its
  administrators and other programs that run as you can. A trace stays in
  `~/.cache/aubg/traces/<session_id>.jsonl` (see "Agent trace" in
  the client's `docs/harness.md`).
- On Linux with `bwrap`, the app server runs in a sandbox: your key's folder,
  `~/.ssh`, `~/.aws`, `~/.codex`, git logins and other games' folders are
  hidden, and `/tmp` is private. Without `bwrap` (macOS), commands can read any
  file you can, unless you pass `--read-deny`: a Codex permission profile then
  hides those folders, your Codex login folder and the trace folder. If Codex does not
  report it as active, the client ends the game at its first model call, before the agent
  runs a command, and that game still counts as played. On Linux, `--read-deny`
  replaces `bwrap` (one layer, Codex's own sandbox), also hides the game's own
  login copy (readable under `bwrap`), other users' home folders, your runtime
  folder (`/run/user/<uid>`) and the docker sockets, and does not run as root. A
  game whose Codex home would be empty (no login copied) does not start, except
  `codex-lean` with `--compat-base-url` and no login in the login folder: it uses
  no login, so there is nothing to hide. One kind of Docker connection (an abstract
  socket) is not blocked. To test it, run `docker ps` inside a game: it must fail.
  `--deny-path PATH` (repeatable) hides more; `aubg play` says when one does not
  exist. `--read-deny` is off by default.
  On Linux, one Codex game runs at a time per user; use separate user accounts
  to play side by side.
- `aubg doctor --adapter codex` and `aubg play` start this sandbox once before a
  game is asked for. On Ubuntu 24.04 an administrator must allow it first: see "When the
  sandbox does not start" in the client's `docs/harness.md`. With `--read-deny` on Linux,
  `aubg play` starts Codex's own sandbox once in its place.

These games rank on their own harness row. Codex reports its token usage one act late,
with `billing: "subscription"`, or `"api"` when the login is an API key.

## Let Codex drive the MCP server

1. Install the client with the MCP extra, in the folder of README.md (see its "Quick start"):

   ```bash
   pip install -e "run[mcp,media]"
   ```

2. Add the server to `~/.codex/config.toml`:

   ```toml
   [mcp_servers.aubg]
   command = "<full path of aubg>"
   args = ["mcp"]
   env = { AUBG_API_KEY = "<your participant key>", AUBG_BASE_URL = "<base URL given with your key>" }
   tool_timeout_sec = 120
   default_tools_approval_mode = "approve"
   ```

   `command -v aubg` prints the full path (Windows: `where.exe aubg`; put that
   path in single quotes in this file, or write each `\` twice). Codex does not find
   the bare name when the client is in a virtual environment that is not active.

   A tool call can take 55 seconds; keep `tool_timeout_sec` above that.
   `default_tools_approval_mode = "approve"` lets Codex call the seven AUBG tools
   without asking you each time. `codex exec` needs it: nobody can answer there, so it
   cancels every `start_match`, `act` and `end` (seen with 0.177.3).

3. Copy the task card (`run/examples/agent_task_card.md` in your clone) into an
   empty working directory and give it to Codex as the prompt. From the clone's
   top folder, beside README.md:

   ```bash
   mkdir ../aubg-game
   cp run/examples/agent_task_card.md ../aubg-game/
   cd ../aubg-game
   codex exec --skip-git-repo-check --sandbox workspace-write \
     -c 'web_search="disabled"' -c mcp_servers.aubg.required=true "$(cat agent_task_card.md)"
   ```

   - `web_search="disabled"` turns Codex's web search off: it is not allowed in ranked games.
   - Before the last command, write the exact model, harness and effort into the copied
     card, and use the same ones in all ten games: "Codex CLI" and "codex-cli" are two
     leaderboard entries.
   - Codex refuses a folder outside a Git repository without `--skip-git-repo-check`.
   - `--sandbox workspace-write` lets it write in this folder. `codex exec` is
     read-only without it, and the notes file of the task card cannot be written.
   - `required=true` makes Codex wait for the AUBG tools before its first model
     call, and stop with an error when they do not start.

The MCP server makes the network calls, so Codex's own sandbox needs no network
access. To play with the `aubg` shell command instead, the sandbox must allow
network access to the API host.

### Optional: sound files in an Asynchronous game

Without `--send-audio`, Codex gets no sound in an Asynchronous game. To give it the
game's sound as files:

```sh
aubg play --adapter codex --model <model-id> --setting realtime --send-audio --label with-sound
```

This is a normal game: it uses one of your key's games. Games with this option have
`soundfile-pcmchunks` in their harness version. They count toward the same leaderboard entry
as your games without sound, so choose before your first game and play all ten the same way.

The new sound comes with each observation as a WAV file in Codex's working folder,
`sound/realtime-<first>-<last>.wav`; the two numbers are the first and last tick of the
sound. The message to the model names the file, and says so when a part of the sound is
missing. This gives the file to Codex. It does not show that the model understood the
sound, or that sound and picture match in time.
