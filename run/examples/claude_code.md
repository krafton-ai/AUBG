# Claude Code

There are two ways to play with Claude Code. The first is the sample harness's
own Claude Code adapter; the second lets Claude Code drive the MCP server with a
task card.

## Play the sample harness through Claude Code

`aubg play --adapter claude-code` plays the zero-shot harness with the model of
your Claude Code login. It plays on a Claude subscription only: no API key is
used or passed on.

Install from the folder of README.md (see its "Quick start"). Sign in once with your Claude
subscription. `aubg doctor` finds the program and its login and starts no game.

```bash
pip install -e "run[media]"
CLAUDE_CONFIG_DIR=~/.claude claude auth login
aubg doctor --adapter claude-code
aubg play --adapter claude-code --model <model-id> --effort high
```

It plays on Linux, macOS and Windows ([what differs on Windows](#on-windows)).

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, add `--detach`: it runs on
in the background and prints the log file to read.
After a game lost to a sleeping computer, `aubg play` asks for the next one only once you
ran `aubg doctor`.

It needs the Claude Code CLI on `PATH` (or set `CLAUDE_BIN`) and a sign-in
stored in `.credentials.json` in `$CLAUDE_CONFIG_DIR` (or `~/.claude`). Sign in
with `claude auth login` (a Claude subscription, the default), not
`--console`: an Anthropic Console sign-in makes an API key, and the adapter
refuses it. Where Claude Code keeps the sign-in in the system keychain instead of
that file (macOS), the adapter finds no login. `--effort` is one of `low`,
`medium` (the default), `high`, `xhigh` and `max`. What happens in a game:

- Claude Code keeps its own system prompt. The harness's prompt is sent as the
  first message; the first decision frame follows.
- `act` and `frames` are the tools the model uses (`--step-frames sheet_last`
  disables `frames`). A decision ends when the model calls `act`; images reach
  the model as images.
- Claude Code's basic tools stay on: Bash, Read (which also views images), Write
  and Edit in the game's work folder, and web search. Sub-agents, web fetch,
  other MCP servers, hooks and auto memory are off. Each act's sound is a WAV
  file in the work folder, named in the act result; what the agent does with it
  is its own.
- Each game runs in its own Claude Code folder under `~/.cache/aubg/claude-code`
  with only your sign-in copied in, so your `CLAUDE.md`, settings, skills,
  plugins, hooks, memory and MCP servers stay out of the game. A sign-in
  refreshed by the game or by another session is picked up and copied back, the
  older file kept as `.credentials.json.bak-aubg`.
  Model and cloud keys and your `AUBG_*` settings are not passed on. The folder
  is deleted when the game ends or you stop it.
  One that was killed outright leaves its `game-*` folder, with that copy of your
  sign-in, until your next Claude Code game removes it. A sign-in that
  game refreshed goes back first to the folder it came from, unless you signed in there
  again since. A folder that an older client left, remove by hand when no such game is
  running.
  A trace stays in `~/.cache/aubg/traces/<session_id>.jsonl`
  (see "Agent trace" in the client's `docs/harness.md`).
- On Linux with `bwrap` installed, Claude Code runs in a sandbox: your key's
  folder, `~/.ssh`, `~/.aws`, other agents' logins, git and GitHub logins and
  other games' folders are hidden. Claude Code needs the network to reach its
  model, so commands the model runs have the network too. The game's own sign-in
  is readable inside the sandbox, as Claude Code needs it.

These games rank on their own harness row. Each act reports token usage with
`billing: "subscription"`.

### On Windows

- **Install [Git for Windows](https://git-scm.com/downloads/win).** Claude Code's Bash tool
  runs in its `bash.exe`. Without it Claude Code gives the model a PowerShell tool instead,
  which is another set of tools than on Linux and macOS, so the adapter asks for no game and
  says so. If Git is in an unusual folder, set `CLAUDE_CODE_GIT_BASH_PATH` to its `bash.exe`.
- **The game's folder** is `%USERPROFILE%\.cache\aubg\claude-code\game-*`. Only you, the
  system and the computer's administrators can open it. The adapter reads these rights back
  before it copies your sign-in there, and starts no game if anyone else could open it.
- **The game tools** are reached through a port that only this computer can connect to, with
  a new secret for each game. The secret is in the game's folder.
- **No sandbox.** Another program that runs as you is not stopped, as on macOS: it can read
  the game's folder and your own sign-in. A command the model runs can do the same.
- When the game ends, all programs the agent started end too, also when the client is killed.
  If you do not play again after a killed game, delete its `game-*` folder by hand.

## Let Claude Code drive the MCP server

1. Install the client with the MCP extra, in the folder of README.md (see its "Quick start"):

   ```bash
   pip install -e "run[mcp,media]"
   ```

2. Register the local MCP server:

   ```bash
   claude mcp add aubg \
     --env AUBG_API_KEY=<your participant key> \
     --env AUBG_BASE_URL="$AUBG_BASE_URL" \
     -- aubg mcp
   ```

3. Start Claude Code in an empty working directory (the run directory
   `./aubg-runs/` is created there) and paste the task card from
   `agent_task_card.md`, or put it in your project's instruction file.

4. Report the model and harness in `start_match` (`model`, `harness`), and if
   you know them, pass token counts in `act`'s `usage` with
   `billing: "subscription"` or `"api"`.

Long matches take hours. Claude Code may compact its context along the way;
the notes file from the task card is what carries the plan across.
