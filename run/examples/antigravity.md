# Antigravity

`aubg play --adapter antigravity` plays the sample harness's zero-shot harness
through the Antigravity CLI (`agy`) with the model of your Antigravity login. It
plays on the subscription of a personal Google sign-in only: no API key is used
or passed on.

Install from the folder of README.md (see its "Quick start"), and the
[Antigravity CLI](https://antigravity.google/download). Start `agy` once, sign in with
Google and quit it. `aubg doctor` finds the program and its login and starts no game.

```bash
pip install -e "run[media]"
agy
aubg doctor --adapter antigravity
aubg play --adapter antigravity --model gemini-4-neon --effort high
```

It plays on Linux and Windows. On Windows the login needs one more step
([below](#on-windows)). On a Mac it normally finds no login, and the step that should help
is not tried yet: read [On a Mac](#on-a-mac) first.

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, add `--detach`: it runs on
in the background and prints the log file to read.
After a game lost to a sleeping computer, or one without a single act, `aubg play` asks
for the next one only after you have run `aubg doctor`.

It needs `agy` on `PATH` or in `~/.local/bin` (or set `AGY_BIN`) and a login in
`~/.gemini/antigravity-cli/antigravity-oauth-token` (set `AGY_GEMINI_DIR` for
another folder than `~/.gemini`). Sign in with the Google account whose
Antigravity subscription should pay for the games. The adapter accepts only
that kind of login (`"auth_method": "consumer"` in the file) and refuses a
Gemini API key, a Gemini Enterprise or a pay-as-you-go cloud login, whose use
is billed by the token.

**Signed in, and still no login found?** Google's page says that `agy` keeps the login in
the system keyring on Linux desktops too, and the adapter reads only the file. Then run
`export AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`, start `agy` in the same window and sign in
again. The client uses this setting for the game's own `agy` on Linux; a new sign-in with it
on a Linux desktop was not tried. The login is then also in that file, which every program
that runs as you can read.

`--model` is an Antigravity model, for example `gemini-4-neon` or
`gemini-4-carbon` (the names `agy` shows, such as `Gemini 4 Neon`, work too),
and `--effort` one of `low`, `medium` (the default), `high`, `xhigh` and `max`.
The adapter picks the model the session offers at that effort (`gemini-4-neon`
at `high` is `Gemini 4 Neon (High)`); a model offers only some efforts (Gemini
4 Carbon: `low`, `medium` and `high`), and an effort it does not offer stops
the game before it starts, naming the models it does offer. For this `aubg play` opens
a session of `agy` and ends it again before it asks for a game; no prompt is sent.

What happens in a game:

- Antigravity keeps its own system prompt. The harness's prompt is sent as the
  first message, then the first decision frame. A decision ends when the model
  calls `act`.
- `act` and `frames` are the tools the model uses (`--step-frames sheet_last`
  disables `frames`). A frame that comes as a message reaches the model as an image.
  In the result of a tool Antigravity shows the model only an image under 16 KB; a larger
  one it saves as a file, which the model would have to open first. So the result of an act
  with a full-size frame says only that the result follows, that turn ends, and the result's
  text and frame come as the next message.
- Antigravity's basic tools stay on: commands in the game's work folder, reading
  and viewing files, writing and editing files in the work folder.
  Anything else is off, web search too. Antigravity can still offer such a tool to the
  model: if the model calls one, the client stops that answer at once and passes no result,
  so an answer can end early, without an act. Each act's sound is a WAV file in the work
  folder, named in the act result; what the agent does with it is its own.
- Each game runs in its own Antigravity home under `~/.cache/aubg/antigravity`
  with only your login copied in, so your settings, skills, plugins and memory
  stay out of the game. A login refreshed during the game is copied back, the
  older file kept as `antigravity-oauth-token.bak-aubg`. Model
  and cloud keys and your `AUBG_*` settings are not passed on, and no other variable
  whose name ends in `_KEY`, `APIKEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `_PWD`,
  `PASSPHRASE`, `_PAT` or `_CREDENTIALS` is either (`--pass-env NAME` passes one on).
  The folder is deleted when the game ends or you stop it.
  One that was killed outright leaves its `game-*` folder, with that copy of your
  login, until your next Antigravity game removes it. A login that
  game refreshed goes back first to the folder it came from, unless you signed in there
  again since. A folder that an older client (0.1.4 or before) or another computer with
  the same home folder left, remove by hand when no such game is running; the client says
  where it lies.
  A trace stays in `~/.cache/aubg/traces/<session_id>.jsonl`
  (see "Agent trace" in the client's `docs/harness.md`).
- On Linux with `bwrap` installed, Antigravity runs in a sandbox: your key's
  folder, `~/.ssh`, `~/.aws`, `~/.gemini`, `~/.config/gcloud`, other agents'
  logins, git and GitHub logins and other games' folders are hidden. Antigravity
  needs the network to reach its model, so commands the model runs have the
  network too. The game's own login is readable inside the sandbox, as
  Antigravity needs it, and so is every other file you can read.
- **Without `bwrap`, and always on macOS, there is no sandbox:** commands the model runs can
  read, change and send any file you can. To keep all your files out of reach, play from a
  separate user account that holds nothing else ("When no sandbox runs" in the client's
  `docs/harness.md`).
- `aubg doctor --adapter antigravity` and `aubg play` start this sandbox once before a
  game is asked for. On Ubuntu 24.04 an administrator must allow it first: see "When the
  sandbox does not start" in the client's `docs/harness.md`.

These games rank on their own harness row. Antigravity reports token usage with
`billing: "subscription"`. Antigravity waits at most 3 minutes for one tool call,
so an act whose answer takes longer fails for the model, which can call `act`
again.

## On a Mac

`agy` keeps the login in the Keychain, and the adapter reads only the file named above. So it
normally finds no login, and signing in again does not help by itself. The setting that makes
`agy` keep the login in the file on Windows should do the same on a Mac. We have not tried it
on a Mac:

```bash
export AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1
agy
aubg doctor --adapter antigravity
```

Sign in with Google in `agy` and quit it. If `aubg doctor` then finds the login, you can play
from the same window. No game is asked for as long as there is no login. The login is then
also in that file, which every program that runs as you can read. No sandbox runs on a Mac
(see "What happens in a game" above).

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
  read the game's folder and your own login. A command the model runs can do the same, and
  can read, change and send any other file you can.
- When the game ends, all programs the agent started end too, also when the client is killed.
  If you do not play again after a killed game, delete its `game-*` folder by hand.
