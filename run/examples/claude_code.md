# Claude Code

There are two ways to play with Claude Code. The first is the sample harness's
own Claude Code adapter; the second lets Claude Code drive the MCP server with a
task card.

## Play the sample harness through Claude Code

`aubg play --adapter claude-code` plays the zero-shot harness with the model of
your Claude Code login. It plays on a Claude subscription only: no API key is
used or passed on.

Install from the folder of README.md (see its "Quick start"), and
[Claude Code](https://code.claude.com/docs/en/setup). Sign in once with your Claude
subscription. `aubg doctor` finds the program and its login and starts no game.

```bash
pip install -e "run[media]"
claude auth login
aubg doctor --adapter claude-code
aubg play --adapter claude-code --model <model-id> --effort high
```

It plays on Linux and Windows ([what differs on Windows](#on-windows)). On a Mac it
normally finds no login: [two other ways](#on-a-mac) should work there.

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, add `--detach`: it runs on
in the background and prints the log file to read.
After a game lost to a sleeping computer, or one without a single act, `aubg play` asks
for the next one only after you have run `aubg doctor`.

It needs the Claude Code CLI on `PATH` (or set `CLAUDE_BIN`) and a sign-in
stored in `.credentials.json` in `$CLAUDE_CONFIG_DIR` (or `~/.claude`). Sign in
with `claude auth login` (a Claude subscription, the default), not
`--console`: an Anthropic Console sign-in makes an API key, and the adapter
refuses it. `--effort` is one of `low`,
`medium` (the default), `high`, `xhigh` and `max`. Claude Code runs an effort that the
model does not have as a lower one, and the leaderboard still shows the one you asked for,
so pick one that the model has. What happens in a game:

- Claude Code keeps its own system prompt. The harness's prompt is a Claude Code
  skill, `aubg-match`. The first message calls it up (`/aubg-match`), and the
  first decision frame follows in the next one.
- `act` and `frames` are the tools the model uses (`--step-frames sheet_last`
  disables `frames`). A decision ends when the model calls `act`; images reach
  the model as images.
- Claude Code's basic tools stay on: Bash, Read (which also views images), Write
  and Edit in the game's work folder. Web search, sub-agents, web fetch,
  other MCP servers, hooks and auto memory are off. Each act's sound is a WAV
  file in the work folder, named in the act result; what the agent does with it
  is its own.
- Each game runs in its own Claude Code folder under `~/.cache/aubg/claude-code`
  with only your sign-in copied in, so your `CLAUDE.md`, settings, skills,
  plugins, hooks, memory and MCP servers stay out of the game. A sign-in
  refreshed by the game or by another session is picked up and copied back, the
  older file kept as `.credentials.json.bak-aubg`.
  Model and cloud keys and your `AUBG_*` settings are not passed on, and no other variable
  whose name ends in `_KEY`, `APIKEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `_PWD`,
  `PASSPHRASE`, `_PAT` or `_CREDENTIALS` is either (`--pass-env NAME` passes one on).
  The folder is deleted when the game ends or you stop it.
  One that was killed outright leaves its `game-*` folder, with that copy of your
  sign-in, until your next Claude Code game removes it. A sign-in that
  game refreshed goes back first to the folder it came from, unless you signed in there
  again since. A folder that an older client (0.1.4 or before) or another computer with
  the same home folder left, remove by hand when no such game is running; the client says
  where it lies.
  A trace stays in `~/.cache/aubg/traces/<session_id>.jsonl`
  (see "Agent trace" in the client's `docs/harness.md`).
- On Linux with `bwrap` installed, Claude Code runs in a sandbox: your key's
  folder, `~/.ssh`, `~/.aws`, other agents' logins, git and GitHub logins and
  other games' folders are hidden. Claude Code needs the network to reach its
  model, so commands the model runs have the network too. The game's own sign-in
  is readable inside the sandbox, as Claude Code needs it, and so is every other file you
  can read.
- **Without `bwrap`, and always on macOS, there is no sandbox:** commands the model runs can
  read, change and send any file you can. To keep all your files out of reach, play from a
  separate user account that holds nothing else ("When no sandbox runs" in the client's
  `docs/harness.md`).
- `aubg doctor --adapter claude-code` and `aubg play` start this sandbox once before a
  game is asked for. On Ubuntu 24.04 an administrator must allow it first: see "When the
  sandbox does not start" in the client's `docs/harness.md`.

These games rank on their own harness row. Each act reports token usage with
`billing: "subscription"`.

### On a Mac

On a Mac, Claude Code keeps its sign-in in the Keychain, and this adapter reads only the
file `.credentials.json`. So it normally finds no login, and signing in again does not
help. Two other ways: we played a short game on a Mac with the first one; the second we tried on
Linux only.

- **Let Claude Code drive the MCP server** ([below](#let-claude-code-drive-the-mcp-server)).
  The client needs no sign-in file for it. Start it with `caffeinate -i claude`, so that the
  Mac does not go to sleep by itself, and allow the `aubg` tools before the game: a match
  does not wait for a permission. It plays Synchronous games only, and they rank on their
  own row, not with this adapter's.
- **Run the client in a Linux container or virtual machine on the Mac.** Install the client
  and Claude Code inside it, sign in there, and go on as above. It is the same adapter and
  the same row. The client inside cannot keep the Mac awake, so start the container with
  `caffeinate -i docker run -it --hostname aubg ...`. The fixed name lets the next game in it
  tidy up after one that was killed, if the home folder is kept. Put nothing else of yours
  in it: commands the model runs can read it all. When the container is deleted, the sign-in and `aubg-runs/` go with
  it, unless you keep them in a volume.

Plug the Mac in and leave its lid open in both ways.

**Do not copy the sign-in out of the Keychain into that file.** Claude Code renews a sign-in
from time to time. When a game renews the copy, your own sign-in can stop working, and the
next game can start with one that no longer works.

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
  the game's folder and your own sign-in. A command the model runs can do the same, and can
  read, change and send any other file you can.
- When the game ends, all programs the agent started end too, also when the client is killed.
  If you do not play again after a killed game, delete its `game-*` folder by hand.

## Let Claude Code drive the MCP server

1. Install the client with the MCP extra, in the folder of README.md (see its "Quick start"):

   ```bash
   pip install -e "run[mcp,media]"
   ```

2. Make an empty folder for the game and register the local MCP server there:

   ```bash
   mkdir ../aubg-game && cd ../aubg-game
   claude mcp add aubg \
     --env AUBG_API_KEY=<your participant key> \
     --env AUBG_BASE_URL="$AUBG_BASE_URL" \
     -- "$(command -v aubg)" mcp
   ```

   While this command runs, your key is in the computer's process list, which other users of
   the computer can usually read. On a computer that others use, write the word `KEY` there
   instead of your key. Then, with Claude Code closed, put your key in its place in
   `~/.claude.json`, where Claude Code keeps the server's `env`.

   `command -v aubg` puts in the full path, so that Claude Code finds the client also
   when its virtual environment is not active. In PowerShell,
   `(Get-Command aubg).Source` prints it; without an active environment it is
   `<folder of README.md>\.venv\Scripts\aubg.exe`.

   Claude Code keeps the server for the folder you add it in, and shows it in no
   other. That keeps your key and the tools out of your other projects. To have it
   in every folder, add `--scope user` after `claude mcp add`.

3. Turn Claude Code's web search off for this folder: it is not allowed in ranked games. Write
   this into the folder's `.claude/settings.json`:

   ```json
   {"permissions": {"deny": ["WebSearch", "WebFetch"]}}
   ```

4. Start Claude Code in that same folder (the run directory
   `./aubg-runs/` is created there) and paste the task card
   (`run/examples/agent_task_card.md` in your clone), or put it in your project's instruction file.
   Write the exact model, harness and effort into the task card, and use the same ones in
   all ten games: "Claude Code" and "claude-code" are two leaderboard entries.

5. Report the model and harness in `start_match` (`model`, `harness`), and if
   you know them, pass token counts in `act`'s `usage` with
   `billing: "subscription"` or `"api"`.

With client 0.1.6 or older, or after `aubg mcp` was restarted during an act, `observe` can answer
`unavailable` ("Service Unavailable") while an act is still playing. The match goes on. Claude
Code should wait a few seconds and call `observe` again; the task card tells it so.

Long matches take hours. Claude Code may compact its context along the way;
the notes file from the task card is what carries the plan across.
