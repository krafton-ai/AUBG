# Antigravity

`aubg play --adapter antigravity` plays the sample harness's zero-shot harness
through the Antigravity CLI (`agy`) with the model of your Antigravity login. It
plays on the subscription of a personal Google sign-in only: no API key is used
or passed on.

Install from the folder of README.md (see its "Quick start"). Start `agy` once, sign in with
Google and quit it. `aubg doctor` finds the program and its login and starts no game.

```bash
pip install -e "run[media]"
agy
aubg doctor --adapter antigravity
aubg play --adapter antigravity --model gemini-4-neon --effort high
```

It plays on Linux, macOS and Windows. On Windows the login needs one more step
([below](#on-windows)).

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, add `--detach`: it runs on
in the background and prints the log file to read.
After a game lost to a sleeping computer, `aubg play` asks for the next one only once you
ran `aubg doctor`.

It needs `agy` on `PATH` or in `~/.local/bin` (or set `AGY_BIN`) and a login in
`~/.gemini/antigravity-cli/antigravity-oauth-token` (set `AGY_GEMINI_DIR` for
another folder than `~/.gemini`). Sign in with the Google account whose
Antigravity subscription should pay for the games. The adapter accepts only
that kind of login (`"auth_method": "consumer"` in the file) and refuses a
Gemini API key, a Gemini Enterprise or a pay-as-you-go cloud login, whose use
is billed by the token. Where `agy` keeps the login in the system keyring
instead of that file, the adapter finds no login.

`--model` is an Antigravity model, for example `gemini-4-neon` or
`gemini-4-carbon` (the names `agy` shows, such as `Gemini 4 Neon`, work too),
and `--effort` one of `low`, `medium` (the default), `high`, `xhigh` and `max`.
The adapter picks the model the session offers at that effort (`gemini-4-neon`
at `high` is `Gemini 4 Neon (High)`); a model offers only some efforts (Gemini
4 Carbon: `low`, `medium` and `high`), and an effort it does not offer stops
the game before it starts, naming the models it does offer.

What happens in a game:

- Antigravity keeps its own system prompt. The harness's prompt is sent as the
  first message, then the first decision frame. A decision ends when the model
  calls `act`.
- `act` and `frames` are the tools the model uses (`--step-frames sheet_last`
  disables `frames`). Images reach the model as images.
- Antigravity's basic tools stay on: commands in the game's work folder, reading
  and viewing files, writing and editing files in the work folder, and web
  search. Anything else is off. Each act's sound is a WAV file in the work
  folder, named in the act result; what the agent does with it is its own.
- Each game runs in its own Antigravity home under `~/.cache/aubg/antigravity`
  with only your login copied in, so your settings, skills, plugins and memory
  stay out of the game. A login refreshed during the game is copied back, the
  older file kept as `antigravity-oauth-token.bak-aubg`. Model
  and cloud keys and your `AUBG_*` settings are not passed on. The folder is
  deleted when the game ends or you stop it.
  One that was killed outright leaves its `game-*` folder, with that copy of your
  login, until your next Antigravity game removes it. A login that
  game refreshed goes back first to the folder it came from, unless you signed in there
  again since. A folder that an older client left, remove by hand when no such game is
  running.
  A trace stays in `~/.cache/aubg/traces/<session_id>.jsonl`
  (see "Agent trace" in the client's `docs/harness.md`).
- On Linux with `bwrap` installed, Antigravity runs in a sandbox: your key's
  folder, `~/.ssh`, `~/.aws`, `~/.gemini`, `~/.config/gcloud`, other agents'
  logins, git and GitHub logins and other games' folders are hidden. Antigravity
  needs the network to reach its model, so commands the model runs have the
  network too. The game's own login is readable inside the sandbox, as
  Antigravity needs it.

These games rank on their own harness row. Antigravity reports token usage with
`billing: "subscription"`. Antigravity waits at most 3 minutes for one tool call,
so an act whose answer takes longer fails for the model, which can call `act`
again.

## On Windows

**The login.** `agy` keeps it in the Windows Credential Manager, where a game cannot use it.
To play, sign in once more with `agy` told to keep it in a file. In PowerShell:

```powershell
$env:AGY_CLI_FORCE_FILE_TOKEN_STORAGE = "1"   # for this window only
agy                                           # sign in with Google, then quit
aubg doctor --adapter antigravity             # finds the login file
```

This changes how your login is kept: it is now also in the file
`%USERPROFILE%\.gemini\antigravity-cli\antigravity-oauth-token`, which every program that
runs as you can read. Other users of the computer cannot, as long as the file stays in your
user folder. The client never sets this for your own `agy`. To undo it, delete that file when no
game is running, and close the window; `agy` in a new window uses the Credential Manager
again.

**The game.**

- Its folder is `%USERPROFILE%\.cache\aubg\antigravity\game-*`. Only you, the system and the
  computer's administrators can open it. The adapter reads these rights back before it copies
  your login there, and starts no game if anyone else could open it.
- The game tools are reached through a port that only this computer can connect to, with a
  new secret for each game. The secret is in the game's folder.
- There is no sandbox. Another program that runs as you is not stopped, as on macOS: it can
  read the game's folder and your own login. A command the model runs can do the same.
- When the game ends, all programs the agent started end too, also when the client is killed.
  If you do not play again after a killed game, delete its `game-*` folder by hand.
