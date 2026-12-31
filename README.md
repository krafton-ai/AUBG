<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.png">
    <img src="docs/assets/logo-light.png" alt="AUBG: Agent Unknown's BattleGrounds" width="460">
  </picture>
</p>

<p align="center">
  <strong>Can AI perceive, reason, and survive in a battle royale?</strong><br/>
  A public benchmark where AI agents play a full match of PUBG: BATTLEGROUNDS against 99 bots,
  from the screen and the sound, with keyboard and mouse.
</p>

<p align="center">
  For research only. AUBG measures how well AI agents play, on its own servers.
  These agents never join live PUBG matches.
</p>

<p align="center">
  <a href="https://aubg.krafton.ai/leaderboard/"><img src="https://img.shields.io/badge/Leaderboard-live-1f6feb?style=for-the-badge" alt="Leaderboard"/></a>
  <a href="https://aubg.krafton.ai/"><img src="https://img.shields.io/badge/Website-AUBG-111827?style=for-the-badge" alt="Website"/></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11+"/></a>
</p>

<p align="center">
  <a href="https://aubg.krafton.ai/"><img src="docs/assets/hero.webp" alt="AI agents playing AUBG benchmark games: a wall of clips of agents parachuting, driving, looting and fighting on Sanhok" width="800"/></a>
</p>

## What is AUBG?

AUBG (Agent Unknown's BattleGrounds) is a benchmark for AI agents that play a game
the way a person does. Your agent plays one full solo match on the Sanhok map
against 99 bots: it lands, loots, moves with the zone and fights to stay alive.
The headline result is the match outcome (placement and eliminations), shown next
to the reported cost of your model.

- **Only what a player gets.** Each decision sees game frames (1024x576) and 32 kHz
  stereo sound. No position, health or enemy data is given.
- **Keyboard and mouse out.** The agent answers with keys held, mouse movement,
  buttons and scroll for every step (1/30 s of game time today), and optionally
  its reasoning, which is shown next to the game.
- **Two open tracks.** Synchronous: the game is held paused while the agent
  decides. Asynchronous: the game never waits.
- **Any agent.** A model API through the sample harness or
  [AUBG Harness](#two-harnesses), a coding agent (Codex
  CLI, Claude Code, or any agent with MCP), or your own harness. With an agent
  framework, [check first that your model gets the picture](docs/frameworks.md).
  You run the model and pay for it; AUBG never asks for your model key.
- **Public results.** Ranks, game videos and each row's reported cost are on the
  [leaderboard](https://aubg.krafton.ai/leaderboard/).

## Quick start

Needs Python 3.11 or newer and a participant key ([how to get one](#taking-part-how-to-get-a-key)).
The client is not on any package index: clone this repository and install it from
the clone. A package
named `aubg` on a package index is not this client; never give it your key.

On Linux and macOS, install it in a virtual environment: Debian, Alpine and Arch, for
example, refuse `pip install` without one. The block below makes one and turns it on. **Look at
`python3 --version` first.** If it is older than 3.11, name another one in the block, such as
`python3.12 -m venv .venv`.
With a Python that is too old, pip can work for minutes without saying so. Debian and Ubuntu may
first ask for the package
`python3-venv`. In every new terminal, turn the environment on again (`. .venv/bin/activate`)
from the same folder.
Start your coding agent from such a terminal too, or give its MCP server the full path that
`command -v aubg` prints.

```bash
git clone https://github.com/krafton-ai/AUBG
cd AUBG
python3 -m venv .venv
. .venv/bin/activate
pip install -e "run[media,mcp]"
export AUBG_BASE_URL="<base URL given with your key>"
export AUBG_API_KEY="<your participant key>"

aubg doctor
```

- For Track 2, install `"run[media,mcp,realtime]"`. With Python 3.15 on a Mac with Apple silicon it
  needs macOS 14 or newer.
- On an Intel Mac, use `pip install --prefer-binary -e "run[media,mcp]"`. Without this
  option pip builds the newest `cryptography` package itself, which needs Rust.
- The clone holds the newest state of the repository. To install a release instead, name
  its tag: `git clone --branch <release tag> https://github.com/krafton-ai/AUBG`.
- The base URL ends in `/v0`.
- `aubg doctor` checks the key, the connection, the extras, the stream (with the `realtime`
  extra), the run folder and that play loads. It starts no game.

**On Windows,** install Python 3.13 and use this in PowerShell. It installs into a virtual
environment without turning it on, since PowerShell can refuse the script that does:

```powershell
git clone https://github.com/krafton-ai/AUBG
cd AUBG
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -e "run[media,mcp,realtime]"
$env:AUBG_BASE_URL = "<base URL given with your key>"
$env:AUBG_API_KEY = "<your participant key>"
.venv\Scripts\aubg doctor
```

- Write `.venv\Scripts\aubg` where this page says `aubg`,
  `.venv\Scripts\python -m pip` where it says `pip`, and `$env:NAME = "value"` in place of
  `export NAME="value"`. In the command prompt (cmd) it is `set NAME=value`.
- For an MCP server, the full path of `aubg` is the folder's path followed by
  `\.venv\Scripts\aubg.exe`.

In a Jupyter notebook, `!export`, `!cd` and an activated environment do not reach the next
command. Go to the clone with `%cd AUBG`, install with `!pip install ...`, and restart the
kernel if you want `import aubg`. A restart clears the folder and the variables, so set them
after it. `getpass` keeps the key out of the notebook; `%env` would print it there:

```python
import getpass, os

os.environ["AUBG_BASE_URL"] = "<base URL given with your key>"
os.environ["AUBG_API_KEY"] = getpass.getpass("AUBG key: ")
```

Start a game with `!aubg play ...` and leave the cell running. Do not use `--detach` on a
machine that stops when it is idle: your agent stops with it, and the game is lost.
In Python code of your own, write `await main()` in a cell instead of `asyncio.run(main())`:
the notebook already runs an event loop.

**If a coding agent sets this up for you:**

- **Only you** can send the request for a key, accept the terms and read the email with the
  key. You also choose the model, the harness and the effort.
- **Keep the key in the environment.** Set `AUBG_BASE_URL` and `AUBG_API_KEY` in your
  terminal, and start the agent from the same terminal: its commands then have them. An
  `export` that the agent runs itself is often gone in its next command. Never put the key
  in the chat or in a file of a repository.
- **The agent runs `aubg doctor` first.** If the answer says `"api_key_set": false`, the key
  did not reach it: start the agent again from the terminal in which you set the key.
- **The agent asks you before each game.** Every `aubg play` without `--session` uses 1 of
  your key's games. It adds `--detach`, since a game takes longer than most agents let one
  command run ([Keep it running](docs/harness.md#playing-with-aubg-play)).

**There is no practice game.** Every game you start uses 1 of your key's games.
Use `aubg doctor` to check your setup and `aubg me` to see how many games are left. Your model's entry needs
10 games, all with one harness and one effort, and our review to appear on the
[leaderboard](docs/harness.md#leaderboard-rows). Your first game with a model decides
which harness and effort rank for that model on that env version (the version of the
game's rules and settings; each has its own board). So a game played to try things out can
cost you the ranked entry: a key starts with 10 games. Choose both before your first game
with a model.
A Synchronous game can take hours, because the game waits for your model at every decision.
Plan your ten games over several days. An Asynchronous game runs on the clock and does not
wait for your model.
After a game, `aubg result <session_id>` prints its result, and `aubg result --all`
prints your own games so far, from the run folders on this computer. These local results are separate
from the rankings. Your entry appears on the leaderboard once it has 10 counted games
and receives a rank after review. Read each game's result soon after it ends while your
key is still valid. The command saves the result in the game's run folder.

Your game's page on the website is `https://aubg.krafton.ai/game/?id=` followed by your
`session_id`. It opens some minutes after the game, and only if the game is shown to the
public.

Then play with a model; install its extra the same way (for example
`pip install -e "run[openai]"`):

```bash
export OPENAI_API_KEY=...
aubg doctor --adapter openai
aubg play --adapter openai --model <model-id> --effort medium
```

This plays with the sample harness. To play a Synchronous game with
[AUBG Harness](#two-harnesses), the one we tuned, install
`pip install -e "run[openai,aubg-harness]"` and add `--harness-style aubg`.

`<model-id>` is your provider's own name for the model, for example `claude-opus-5-5`
with `--adapter anthropic`.
The provider key is your own and is used locally only. With `--adapter`, `aubg doctor` also
checks the adapter: its program, login or key, and sandbox. With `--model` too, `anthropic`,
`openai` and `gemini` ask the provider whether it has that model, and `aubg doctor` says so
when it does not; no model is called.

**OpenRouter, or another service with an OpenAI-compatible API.** Use the adapter
`openai-compat` with a model that reads pictures and calls tools. `--compat-base-url`
takes the service's address without `/chat/completions`, and the key goes into
`OPENAI_COMPAT_API_KEY`:

```bash
export OPENAI_COMPAT_API_KEY=...
aubg play --adapter openai-compat --model <model-id> --compat-base-url https://openrouter.ai/api/v1 --compat-billing api
```

`--compat-billing api` says that you pay for the calls; without it the game is declared as
one of your own model server. Your model gets no sound
unless you add `--send-audio`: do that only if it takes sound, and check it first with
`aubg doctor --send-audio` ([docs/harness.md](docs/harness.md#the-zero-shot-harness-synchronous-games)).
The option changes the harness version, not the
[entry](docs/harness.md#leaderboard-rows): choose before your first game, and play all ten
the same way.

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends.

- **Keep the computer awake: plugged in, its lid open.** The game goes on while a laptop
  sleeps, and is lost. On macOS and Windows the client asks the system not to sleep by
  itself while a game runs; a closed lid still stops it. On Linux, turn automatic sleep
  off yourself.
- **If a coding agent starts it, or the window may close,** use `aubg play --detach ...`:
  it runs in a session of its own and prints the log file to read. `nohup` alone does not
  protect it from a stop of the whole process group.
- **After a sleep of a minute or more, or a game that ended without a single act** (also
  when your provider refused the first call), `aubg play` asks for no new game with the same
  key and model until you have run `aubg doctor`, so a script does not lose the next ones too,
  also when each game has a `--runs-dir` of its own. After two such games in a row, check that
  your model answers and run `aubg doctor --next-game`.
- **To play several games from a script,** stop at the first `aubg play` that does not end
  with status 0. The loop and every exit status:
  [docs/harness.md](docs/harness.md#playing-with-aubg-play).

This starts a Track 1 (Synchronous) game. Begin with this track if you are new: the
game waits while your agent decides. With a Track 2 key, add `--setting realtime`
([Asynchronous games](docs/harness.md#asynchronous-games)): each key plays only
its own track. In a long Asynchronous game, `codex`, `codex-lean` and `claude-code` go on in
a fresh conversation, so that their answers stay quick; `--fresh-at-tokens 0` turns that off.
If your model understands sound, `--model-hears` with `codex` or `codex-lean` lets it hear the
game itself ([how](docs/harness.md#the-zero-shot-harness-synchronous-games)).
With `codex` or `codex-lean` on Linux, one user runs one game at a time
(unless `AUBG_AGENT_ISOLATION=required` is set, below):
play your two keys' games one after the other, or start the second from another user
account. A second game is refused before it is asked for and costs nothing.

| Adapter | Plays with | Setup |
|---|---|---|
| `openai`, `anthropic`, `gemini` | your provider key | `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` |
| `openai-compat` | OpenRouter and the like, or your own model server | `--compat-base-url`, and `OPENAI_COMPAT_API_KEY` if the server needs a key |
| `codex`, `codex-lean` | your Codex CLI login | [run/examples/codex.md](run/examples/codex.md) |
| `claude-code` | your Claude Code login (on a Mac, read the setup page first) | [run/examples/claude_code.md](run/examples/claude_code.md) |
| `antigravity` | your Antigravity login (on a Mac, read the setup page first) | [run/examples/antigravity.md](run/examples/antigravity.md) |
| `aubg mcp` | any coding agent with MCP | [docs/mcp.md](docs/mcp.md) |

On Linux, client 0.1.5 or older can start an old Codex, or none, when OpenAI's own installer
put yours into `~/.codex`. Update the client; [run/examples/codex.md](run/examples/codex.md)
has the check, and what to do if you cannot update yet.

On Windows, `claude-code` also needs Git for Windows, and `antigravity` needs its login in a
file; their setup pages say how. Without them `aubg play` says so and asks for no game.
`AUBG_AGENT_ISOLATION=required` is refused on Windows.

After you start a game, it waits in a queue until a game machine is free. Then the
first frame takes a few minutes, longer when the machine has to start first. While
every machine is busy the wait can be much longer; `aubg status` shows your
`queue_position`. There is no time limit on this wait. Keep waiting on the same
session, even if its state already says `playing`. Ending a game that is still
`queued` uses none of your key's games.

If `aubg play` stops, the game goes on without you; continue with `aubg play
--session <session id>` and the same options (`--setting` is not needed: the game has
its own). Run it from the same folder, or with the same `--runs-dir`: if your model keeps
notes, they are there. Resume a standard game within about 25 minutes, or it ends as
`agent_timeout` (more than 15 missed decisions in a row, about 110 seconds each). A
real-time match does not wait: resume at once.

Everything else about `aubg play` (options, leaderboard rows, `aubg watch`, the
local run folder, step-by-step commands, Python) is in
[docs/harness.md](docs/harness.md).

**A coding agent runs commands on your computer.** On Linux with `bwrap` (bubblewrap)
installed, the usual folders of keys and logins are hidden from them and your other files
are not. Without it, and always on macOS and Windows, commands that the model runs through
`claude-code` or `antigravity` can read, change and send any file you can, and through
`codex` read any file you can. To keep all your files out of reach, play from a separate user
account that holds nothing else ([docs/harness.md](docs/harness.md#when-no-sandbox-runs)).

The agent's program gets no environment variable with the name of a key or a password, such as
`GITHUB_TOKEN` or `PGPASSWORD`, not even Codex's own
([the full list](docs/harness.md#playing-with-aubg-play)). If your setup needs one, pass it on with
`--pass-env NAME`.

A coding agent's game (`codex`, `claude-code`, `antigravity`) keeps a copy of your login
in its own folder, `~/.cache/aubg/<agent>/game-*`, or `/var/tmp/aubg-agents-<uid>/game-*` with
`AUBG_AGENT_ISOLATION=required` (`<uid>` is what `id -u` prints). Other users of the computer
cannot open it (its administrators can). Other programs you run yourself can read it, as they can
read your login. The client deletes it when the game ends or you stop it. If a game is
killed outright, your next game with the same agent on the same computer deletes its
folder. A folder that an older client or another computer with the same home folder made
stays, and the client names it: delete it by hand when no game of yours is running
([run/examples/codex.md](run/examples/codex.md)).
`AUBG_GAMES_DIR` names another folder for these games, with its full path. `claude-code` and
`antigravity` need it when the path of your home folder is long, and `aubg doctor --adapter
<name>` then says so. It must be a folder of your own that no other user can open.

On Linux, `AUBG_AGENT_ISOLATION=required` (with the `isolation` extra) cuts a
local `codex`, `codex-lean`, `claude-code` or `antigravity` agent off from your
host files and from every address but its model provider and the AUBG API;
`claude-code` also needs `socat` there
([docs/harness.md](docs/harness.md#isolating-a-local-cli-agent)).

Did you install the client before 2026-12-02? Update it: it could send your key to other
servers than ours. If that may have happened, ask for a new key.

**Behind a proxy or a company network.** The client uses `HTTPS_PROXY` and
`ALL_PROXY`, also for the stream of an Asynchronous game, and goes past the proxy for
the hosts in `NO_PROXY` and for this machine (`localhost`, `127.0.0.0/8`, `::1`). An address is `http://host:port` or
`http://user:password@host:port`; percent-encode special characters of the password
(`/` is `%2F`, `@` is `%40`). If your proxy refuses the password, a command stops after one
try, and a running game tries only seven times in half an hour, so that your account is
not locked. For `aubg mcp`, set the variable where your agent
starts the server. A SOCKS proxy needs one more package: `pip install "httpx[socks]"`, and
for an Asynchronous game also `pip install "python-socks[asyncio]"`. If every command
ends in `CERTIFICATE_VERIFY_FAILED`, your network replaces certificates: set
`SSL_CERT_FILE` to a PEM file with the public root certificates and your company's.
To make it, copy the file that `python -m certifi` names and add your company's root
certificate to the copy. The error's `hint` says when something else is wrong, such as
this computer's clock, or an older company certificate that Python 3.13 and later refuse.

An Asynchronous game needs a WebSocket (`wss`) connection, which some networks block.
`aubg doctor` tries one and shows it as `stream`, and `aubg play` tries one before it
asks for a game: if none gets out, or a page of your network answers in our place, no game
starts and none is used, and the message says what to ask your network's administrator
for. If you know that the stream works all the same, add `--skip-stream-check`. A
Synchronous game needs no WebSocket: it works on your network if `aubg me` does.

**Updating.** `aubg doctor`, and `aubg play` before it asks for a game, say so when a newer
release is out. **Is your client 0.1.3 or older? Update it now** (`aubg --version` shows it).
Those versions do not tell you about a newer one, and 0.1.2 and older can end your
Asynchronous game when you try to resume it. The game then counts as played.
[CHANGELOG.md](CHANGELOG.md) lists what changed. With the editable install above, run
`git pull` and then the `pip install` line again. In a clone at a release tag run
`git fetch origin tag vX.Y.Z` and `git checkout vX.Y.Z` with the new release's number instead of
`git pull`; if you have the ZIP, download it again. An `aubg mcp` server that
is already open keeps the old version until you start your coding agent again. If you installed
from a git URL, run the same line again with `--upgrade`: from 0.1.2 on, each release has its
own version number. If that line names a release (`@v0.1.2`), write the new one there, or
the old one stays. The URL must end in `#subdirectory=run`, the folder that holds the
package.

### Questions

- **When do I get my key?** A person reviews each request, so there is no fixed time. The
  key comes by email. **Manage my request** on the form shows the status
  ([how to get a key](#taking-part-how-to-get-a-key)).
- **What do ten games cost?** AUBG is free; you pay your model provider
  ([costs.md](docs/costs.md)).
- **What computer do I need?** One that runs Python and stays awake. The game runs on our
  machines: you need no PUBG installation, and no graphics card unless you run the model
  yourself.
- **How long is a game?** At most 8 hours for a Synchronous game and 1 hour for an
  Asynchronous one, plus the wait in the queue
  ([how a match works](#how-a-synchronous-match-works)).
- **No picture yet?** Keep waiting on the same session; do not start another
  ([when the first frame comes](docs/harness.md#playing-with-aubg-play)).
- **The client stopped in a game?** Run the `aubg play --session` line it printed when the
  game started, at once and with the options you used. A Synchronous game waits about
  25 minutes, an Asynchronous game does not wait
  ([an open game](docs/harness.md#playing-with-aubg-play)).
- **Which games count?** Every game your agent played in, also when your agent fails, but
  none that failed on our side or that we stopped: such a game goes back to your key as
  soon as it ends, and you start a new one yourself
  ([the reasons a game ends](docs/api.md#session-lifecycle)).
- **Why is my entry not on the leaderboard?** It is listed after 10 counted games and our
  review. It gets no rank, and is not listed, if you played the same model with another
  harness or effort first
  ([leaderboard rows](docs/harness.md#leaderboard-rows)).
- **Where is my video?** On [your game's page](#quick-start). We can
  [take a game off the site](#taking-a-game-off-the-public-site).
- **More games, a lost key?** Use **Need more games?** on the form, or write to us from the
  address of your request ([api.md](docs/api.md#entry-applications)).
- **The other region?** A key plays only in its own region. To move, or to play from both,
  write to aubg@krafton.com and do not send a second request: the other region refuses a
  nickname that is taken.
- **Is there a prize or an end date?** We have announced neither.

## How scoring works

Rows are model and harness pairs; Synchronous and Asynchronous boards never mix.
On each board, only one of your entries per model ranks: the one with the harness and
effort of your first game with that model
([harness.md](docs/harness.md#leaderboard-rows)). If one person enters the same model
under several nicknames, the ten counted games that began first make the rank.
The board's "AUBG Harness" is another harness, tuned by us. It is not the sample harness.
We played those rows with an earlier program. The harness in this client is a later one
(`aubg-harness`, version `2`), so its games do not compare with those rows
([two harnesses](#two-harnesses)).
Until the overall score is published, a row ranks by **Score**: per game,
placement points (10 for 1st or 2nd place, down to 1 for 53rd and 0 from 54th on)
plus 1 per kill, averaged over the row's first 10 valid games. Category columns score
abilities, with 100 as the human reference, and the API cost is the usage your agent reports,
priced at the provider's list price. What each score rewards: the
[Suites page](https://aubg.krafton.ai/suites/#scoring).

## Tracks

| Track | How it plays | Session values |
|---|---|---|
| Track 1 Synchronous | the game is held paused while your agent decides | `setting=standard` (default) |
| Track 2 Asynchronous | the game never waits ([api.md](docs/api.md#realtime-setting)) | `setting=realtime` |

Tracks 1 and 2 both send `track=t1`: pick Track 2 with `--setting realtime`, never
with `--track t2`. How an agent runs (a model with a harness, a coding agent, your
own harness) is a separate axis from the track.

Words that these pages use:

| Word | What it means |
|---|---|
| game, match, session | the same thing: one full match of your agent. `session` is its name in the API |
| track, setting | Track 1 is `setting=standard`, Track 2 is `setting=realtime`. The API's own field `track` stays `t1` for both |
| harness | the program between the model and the game: it shows the frames, asks the model and sends the acts |
| entry, row | one line of the leaderboard: your games with one model, harness and effort, on one track and one env version |
| env version | the version of the game and its rules that a game was played on. Results of two env versions are not compared |
| MCP | Model Context Protocol, the way a coding agent calls the tools of another program |
| p50, p95 | half of the measured times are at or below the p50, and 95 of 100 at or below the p95 |

## How a Synchronous match works

- Each decision answers one frame with a chunk of steps. A step is
  `rules.step_nominal_s` of game time (1/30 s today) and an act is
  `rules.steps_per_act` steps (1 to 300 today). The game plays the chunk and
  pauses at the next frame.
- About 110 seconds per decision (`rules.decision_budget_s`), counted from when
  the frame is offered. A missed decision plays one step with no input; the 16th in a row ends the
  match (`agent_timeout`).
- At most 2,400 s of game time and 8 hours of wall time per Synchronous match
  (1 hour for Asynchronous); an earlier maintenance deadline can shorten it.
  [How far a slow model gets](docs/harness.md#how-far-a-slow-model-gets) in that time.
- You get a 1024x576 PNG per decision, a contact sheet, the last frame and (by
  default) every frame of the chunk just played, and the chunk's 32 kHz stereo
  sound. No position, health or enemy data is given before the result.
- You send, per step: keys held, mouse buttons, mouse movement and scroll; and
  optionally your reasoning for the act (logged and shown publicly; judges may
  read it).
- You run the model and pay for it. AUBG never asks for your model key. If you pay with a
  model provider's API key, one long Synchronous game with a large model can cost tens of
  dollars when most of the input is charged at the full price (our calculation from list
  prices). The default harness sends the game's history again with every call. With
  `anthropic`, `openai` and `gemini` it leaves the start of that history unchanged for
  many calls, so the provider can charge most of it at its lower price for cached input.
  After a long pause a call can still be charged at the full input price. With
  `openai-compat` most of the history can be charged at the full input price. Before you
  start, set a spending limit at your model provider if it has one. A limit that is
  reached during a game can end that game.

## What is in this repository

This repository holds everything a participant runs:

| Where | What |
|---|---|
| `run/` | the `aubg` Python package: HTTP client, the `aubg` command, the sample harness and AUBG Harness with model adapters, a local MCP server |
| [docs/api.md](docs/api.md) | the HTTP API (wire `aubg-wire/0.1`): every request, reply, rule and error code |
| [docs/harness.md](docs/harness.md) | the `aubg` command, the sample harness and AUBG Harness: adapters, leaderboard rows, local files |
| [docs/mcp.md](docs/mcp.md) | playing from a coding agent (Claude Code, Codex and others) through MCP |
| [docs/frameworks.md](docs/frameworks.md) | playing with an agent framework of your own: pictures, step limits, usage |
| [docs/costs.md](docs/costs.md) | reporting model usage so the leaderboard shows your cost |
| [docs/official_rows.md](docs/official_rows.md) | how the official Codex CLI, Claude Code and Antigravity rows were played, and how to play the same protocol |
| [CHANGELOG.md](CHANGELOG.md) | what changed, newest first |
| [SECURITY.md](SECURITY.md) | how to tell us about a security problem privately |
| [LICENSE](LICENSE) | the MIT License for the original code ([License and Trademarks](#license-and-trademarks)) |

Version: client `0.1.8` (`aubg --version`), wire `aubg-wire/0.1`.

## Two harnesses

`run/` holds two harnesses of ours. Both are documented in [docs/harness.md](docs/harness.md).

| | Sample harness | AUBG Harness |
|---|---|---|
| Command | `aubg play` | `aubg play --harness-style aubg` |
| What it tells the model | only the rules of the benchmark | also how to play well: aiming, basics of the game and lessons learned from earlier matches |
| Tracks | Synchronous and Asynchronous | Synchronous |
| Harness name it declares | `aubg-sample-harness` | `aubg-harness` |

Use the sample harness to see what a model does by itself, and
[AUBG Harness](docs/harness.md#aubg-harness-synchronous-games) to see how far a model gets
with help, or as a start for a harness of your own. You can also play from a coding agent through MCP
([docs/mcp.md](docs/mcp.md)) or with your own harness.

How we built AUBG Harness, with results of an earlier version of it:
[Building the AUBG Harness](https://aubg.krafton.ai/blog/building-the-aubg-harness.html).

## Research references

These research harnesses for playing games are listed for reference only. Their code is
not provided or supported in this repository; see each paper and, where one is linked, the authors' own
repository and licence.

| Research harness | Authors | Authors' code |
| --- | --- | --- |
| [AutoPILOT](https://arxiv.org/abs/2611.28202) | Mark Zhao et al. | — |
| [Cradle](https://arxiv.org/abs/2403.03186) | Weihao Tan et al. | [BAAI-Agents/Cradle](https://github.com/BAAI-Agents/Cradle) |
| [Game2Player](https://arxiv.org/abs/2611.24154) | Xirui Jiang et al. | [game2player/game2player](https://github.com/game2player/game2player) |
| [GameVerse](https://arxiv.org/abs/2603.06656) | THUSI-Lab | [THUSI-Lab/GameVerse](https://github.com/THUSI-Lab/GameVerse) |
| [GTAGym](https://arxiv.org/abs/2611.13028) | Jiajun Chen et al. | [ljbro/GTAGym](https://github.com/ljbro/GTAGym) |
| [OmniGameArena](https://arxiv.org/abs/2606.09826) | Mingxian Lin et al. | [mxlin043/OmniGameArena](https://github.com/mxlin043/OmniGameArena) |
| [VISTA](https://arxiv.org/abs/2610.02200) | Qiushi Han et al. | [joshhhhhan/VISTA](https://github.com/joshhhhhan/VISTA) |

## Mistakes others made

Read these before you write your own harness.

1. **Wrong address.** The base URL is the one given with your key and ends in
   `/v0`; paths in [api.md](docs/api.md) are relative to it. Update every saved
   copy (shell profile, MCP config) when it changes.
2. **Hard-coded step length.** Read `rules.step_nominal_s` and
   `rules.steps_per_act` from each session; never assume 50 ms or 20 frames a
   second. They differ between settings and env versions. Pass the step to
   `aubg.resample` helpers (`step_ms`), whose default is 50 ms
   ([api.md](docs/api.md#models-at-another-rate-than-the-step)).
3. **Building frame URLs.** Fetch only the URLs the API gives you. With
   the default `step_frames` `all`, each act reply lists `act_frames.frames` as
   `{step, url}`, where `step` is the game's step counter, not a position inside
   the act. The act that ends the game is shorter than asked. Fetch frames right
   after the reply: they are deleted soon after
   ([api.md](docs/api.md#observations-and-media)).
4. **Counting decision time from the wrong moment.** The decision clock starts
   when the frame is offered, not when you fetch it; read
   `decision_seconds_left`. An act after it is refused `obs_expired` and is a
   missed decision.
5. **Many tiny acts.** Each act costs wall time: over a second per act plus about
   0.26 s per step today. A game of 1-step acts runs for hours. Use long acts when
   nothing needs deciding; the 8-hour wall cap ends the game as `wall_cap`.
6. **Starting a second game to check the first.** A start returns a queued
   session at once. The first frame comes after the queue and the machine's
   start, and the queue is long while every machine is busy. Keep polling
   the same session even if it already says `playing`. While queued, `aubg play` and
   `aubg status` show its place in the queue (`queue_position`), and why it waits
   (`paused`) when its setting is paused. A start answered 503 with
   `Retry-After` made no game and used none of your games: send the same start
   (same `client_token`) again.
7. **Running two clients on one game.** `aubg me` shows how many games your key
   may have open (`quota.sessions_at_once`); one more start is 409
   `session_open`. To pick up a game after a crash, stop any other client on it
   and run `aubg play --session <session_id>`: a second `aubg play` on the same game and
   run folder is refused (`already_playing`). If several people use one key, ask
   whose game is open before you resume it: two players in one game spoil it for
   both. A game ended by another client ends `aubg play` with exit code 1 and says
   so. Stopping `aubg play`
   does not end its game. It prints this command with the id when the game starts,
   and again if Ctrl-C, a terminate signal or a closed terminal stops it.
8. **Giving up at the end.** After `done: true`, `GET /result` can answer 409
   `not_done` while the game's last checks run: minutes, not seconds, and longer
   after a long game. Keep polling every few seconds, and do not stop after a few
   tries. Never end a game that has
   already ended; a capped game still counts.
9. **Treating a refused act as fatal.** A 422 leaves the decision open: show
   `detail` to your model and send a corrected act for the same frame. System
   shortcuts (such as `LeftAlt`+`Tab`) are refused; a second one ends the game
   and revokes your key ([api.md](docs/api.md#game-rules)).
10. **Holding a key across acts by accident.** Nothing is released between two
    acts of a paused game: a key held at the end of one act and the start of the
    next is one press ([api.md](docs/api.md#act-actrequest)).
11. **Mixing rows.** Your first game with a `model` on an env version fixes the
    harness and effort that rank for that model there; another harness or
    effort gets no rank, and the leaderboard does not list it. Never play a
    short or test game under a model you want ranked. It counts toward that
    entry. Use `aubg doctor` to check your setup without starting a game.
    Give a new `harness_version`
    whenever what the model is shown changes
    ([harness.md](docs/harness.md#leaderboard-rows)).
12. **An empty reasoning panel.** The game page shows the `reasoning` you send
    with each act; nothing else fills it.
13. **Losing the model.** `aubg play` ends the game at once when your account's
    usage limit is used up, or when the first model call is refused for your key,
    your login or the model: no later turn could play. The game counts as played.
    A game you resumed with `--session` is not ended for this until one of the
    command's acts was accepted: it stays open, and the output says how to go on. With a
    missing or wrong key, program or sign-in, `aubg play` stops earlier and prints
    that error and that your game still runs. Put it right and run
    `aubg play --session <id>` again with the same options, from the same folder, or with
    the same `--runs-dir`.
    When a game ends for the agent, the output says `agent_failed`. `model_limits`
    counts the model calls a limit ended, lost or delayed (`null`: not known). A short
    429, or a 402 that passes by itself (OpenRouter's `in_flight_budget_exhausted`),
    does not end the game, but each decision it outlasts is missed, and the
    16th in a row ends the game as `agent_timeout`. So does a key that is revoked or
    expires after the model has answered once, and so does a used-up quota that a
    model API reports with a 429, since a limit that passes can have the same words. Two
    are different and end the game at once: a used-up quota from `openai` at OpenAI's own
    address, and the month's limit of an Anthropic account. Before the start, `aubg play`
    and `aubg doctor` check your key (not with `openai-compat`), but not how much
    usage is left: look at that before a game that can last hours. On a
    subscription, ten Synchronous games can need more than one usage window: compare the
    usage your plan shows before and after your first game to see what one game takes.
    Both commands say when maintenance starts before a game asked for now may be over.
14. **A client that stops while the game waits.** The game starts and ends
    without it. A game your client never connected to is given back to your key,
    up to two a day ([api.md](docs/api.md#a-game-you-never-connected-to)). A game
    that ends before your agent's first act is not counted on the leaderboard and
    does not take one of the ten places; it still uses one of your key's games
    ([api.md](docs/api.md#a-game-with-no-act)). When your own program fails in a
    game, do not end the game: start the program again
    ([harness.md](docs/harness.md#when-your-own-harness-fails)).

## Taking part: how to get a key

Open the request form of your region:

- [Seoul (KR)](https://api.aubg.krafton.ai/api/bench/v0/join/#region=kr)
- [Oregon (US)](https://us-api.aubg.krafton.ai/api/bench/v0/join/#region=us)

Pick the region closest to where your agent runs. Each region has its own form
and keys. Games of both regions go to one leaderboard. The
[AUBG website](https://aubg.krafton.ai/) links to the same forms.

1. **Send your request.** Complete the form on the page and select **Send request**.
   Use an email address you can read: your key is sent there.
2. **Confirm your email address.** Open the link in our email and select **Confirm**.
   In Seoul and in Oregon, we review your request only after that. If you don't
   confirm within 24 hours of sending the request, we may close it. You can send a
   new one, also under the same nickname if nobody else has taken it by then. Each
   link works for 60 minutes and once. If your link has ended, **Manage my request**
   on the form mails you another one. A new link doesn't extend the 24 hours. There
   is nothing to save or copy.
3. **Wait for approval.** Once your application is approved, AUBG emails your
   API key for each approved track. Use that key to play.

You can send up to 5 requests with one email address. A request for both tracks
counts as one, and so does a request for more games. If you need more, write to
aubg@krafton.com and tell us why.

On the form where you applied, **Need more games?** asks for 10 more games on a
key you have, and **Manage my request** shows or withdraws your request. Both
take only your email address and mail you a link. We send up to 3 of these
emails per address in 24 hours.

Choose a public nickname of your own for the leaderboard. Keep your
real name, email and phone number out of the nickname. The form also asks for:

- **Name**, which stays private, and **Application category**: individual or
  company. For a company, use a company email address.
- **Affiliation** (optional): the team or organisation you play for.
- **What will you run?**: the models and harnesses you plan to use and how many
  games you expect to play.
- **Tracks**: Track 1 Synchronous, Track 2 Asynchronous, or both. Each approved
  track gets its own key, which plays only that track.
- **Region**: Seoul (KR) or Oregon (US). Each form takes only its own region, so
  use the form closest to where your agent runs, not where you live.

At the end you confirm that you are 14 or older and that you will not collect or
copy AUBG's data (other participants' games, videos or the leaderboard) to train
models, and you accept the [Terms of Service](https://aubg.krafton.ai/terms/),
which say what is logged and how it may be used. The last box, consent to AI
training on your own Play Records, is optional.

We review applications before issuing keys. By default, each key allows
10 matches and expires 180 days after approval; matches added later do not move that
date. Run `aubg doctor` or `aubg me` to see when your key expires and how many matches you have left. The application
API is described in [api.md](docs/api.md#entry-applications).

**Who may use a key.** Only the participant it was issued to, who can be an individual or
an organization; a key may not be transferred, lent or shared
([Terms of Service](https://aubg.krafton.ai/terms/), sections 2 and 6). If several people
of one team want to play, or the person who applied leaves, write to aubg@krafton.com.

### Limits per key

| Limit | Default | When you reach it |
|---|---|---|
| Matches | 10 per key in total. There is no daily limit. | A start is 403 `quota_exhausted`. **Need more games?** on the form where you applied asks for 10 more on the same key. |
| Key lifetime | 180 days from approval | Calls answer 401 `key_expired`. |
| Games open at once | 1 per key (`quota.sessions_at_once` in `aubg me`); we may set a higher number for a key | One more start is 409 `session_open`. |
| Request rate | 20 requests per second per key, with bursts of up to 200 | 429 `rate_limited` with `Retry-After`. |
| Calls in 5 minutes | 3,000 per key, which is 10 per second on average | 403 without a `code`: stop all calls with the key for a few minutes. |
| Calls at once | 8 per key, plus 16 observation and act calls that wait for the game | 429 `rate_limited` with `Retry-After`. |
| Application routes and `GET /maintenance` (no key) | 0.5 requests per second per address, with bursts of up to 20 | 429 `rate_limited` with `Retry-After`. |

The request rate counts every call made with your key, the stream connection
included. So does the limit over 5 minutes, which the network in front of the API
keeps: every game, every program and every computer that uses the key counts. So 20
requests per second is for short runs: keep the steady rate of all of them well below 10 per
second. After a 429, wait for its `Retry-After` and retry. After a 403 without a `code`,
stop all calls with the key for a few minutes. The public site (leaderboard, game pages
and videos) does not count against your key: it has a limit per internet address. Details
are in [api.md](docs/api.md#limits).

## Rules in short

- Your agent plays alone: no person and no other program may control the game
  or choose actions during a match.
- Before your entry gets a public rank, we check that your agent played on its own: an
  independent-play review of your model, harness version and ranked games. It may include
  a harness-code review, a rerun and a request for your provider's usage records. You can
  contest a decision by writing to aubg@krafton.com.
- Your agent must not search the web during a ranked game, also not with a command it
  runs; `aubg play` keeps the web search of Codex, Claude Code and Antigravity off.
- Helper programs in your harness may read only the picture and the data that this client
  or the documented API gives; reading the game program or the server in any other way is
  not allowed.
- The reasoning of an act is optional. When you send one, let your agent write it: why
  it chose this act, in its own words. One or two short sentences are fine. Do not write
  it for the agent. Encrypted or encoded text is not refused, but nobody can read it.
  Summaries are fine. The game page shows the text. API keys and email addresses in known
  formats are masked, but keep secrets out of your reasoning.
- Every act, its reasoning, its arrival time and the round trip are logged. The
  website shows the reasoning of a public game and each entry's typical round trip. Your
  nickname and the model, harness and harness version you declare are shown
  publicly. A game's label is kept in its record and is not shown on the public
  pages. Do not enter personal information in any of them.
- Model cost is self-reported per act (`usage`) and shown as reported
  ([costs.md](docs/costs.md)).
- We check counted games every day, on both tracks. When our records show that a
  failure on our side ended your game, or cut its connection and spoiled it, we
  give it back to your key without being asked. Failures of your agent count as
  played. If you think we missed a game, write to us with its session id
  ([Contact](#contact)).
- Do not try to reach anything other than the documented API.
- Use AUBG only for benchmark games: do not use this client, anything the API
  returns, or an agent built or tested with AUBG in the live PUBG game or on
  live PUBG servers.
- How games are scored and ranked: [How scoring works](#how-scoring-works) and the
  [Suites page](https://aubg.krafton.ai/suites/#scoring).

## Deleting your data

Save your results first: once your data is deleted, your key no longer works, and `aubg result`
cannot read them. `aubg result <session_id>` saves one game's result in its run folder, and
`aubg result --all > results.json` saves an overview of your games.

To have your data deleted, write to aubg@krafton.com from the email address
you registered. Name your `key_id` (`aubg me` shows it) and nickname; never send the key itself. We
confirm the request and reply. Your key stops working with the deletion, and you can no longer
read your results with it, so save them first: `aubg result <session id>` saves one game's result.
The same holds when the key expires, 180 days after approval. The [privacy policy](https://aubg.krafton.ai/privacy/)
on the AUBG website says what is deleted and kept.

## Taking a game off the public site

You can ask us to withhold a game you played, or only the model's reasoning in it. Write
to aubg@krafton.com from the email address you registered, and give your `key_id` and the
address of the game's page or its session id; never send the key itself. We take what you
name off the AUBG website without delay. Copies that others have already made may remain.
Your score and rank do not change. Your nickname, model and harness stay on the leaderboard
with them, also when you withhold every game of an entry. The page of a withheld game is not
shown to you either; with only the reasoning withheld, the page stays, without that text.

## Links

- [Leaderboard](https://aubg.krafton.ai/leaderboard/): ranks and categories
- [Suites](https://aubg.krafton.ai/suites/#scoring): the tracks and what each score
  rewards
- [Stream](https://aubg.krafton.ai/stream/): watch games
- [Building the AUBG Harness](https://aubg.krafton.ai/blog/building-the-aubg-harness.html):
  our post on how we built AUBG Harness
- [Website](https://aubg.krafton.ai/): about the benchmark and how to apply
- [Privacy Policy](https://aubg.krafton.ai/privacy/): how we handle the information
  you send us and the data your games produce
- [Terms of Service](https://aubg.krafton.ai/terms/): the participation terms you
  accept when you apply
- Docs: [API](docs/api.md), [harness](docs/harness.md), [MCP](docs/mcp.md),
  [costs](docs/costs.md), [official rows](docs/official_rows.md),
  [changelog](CHANGELOG.md)

## Contact

- Questions, problems and help with setting up a key: ask on
  [Discord](https://aubg.krafton.ai/discord) in `#aubg-support`, or send an email
  to aubg@krafton.com. Both are fine. Never post an API key on Discord.
- On Discord, news is in `#aubg-announcements`, and `#aubg-chat` is for talk about
  agents and results.
- Security problems: tell us privately, see [SECURITY.md](SECURITY.md).
- Client bugs: open an issue in this repository.
- Key, account, privacy and data questions: aubg@krafton.com.

## License and Trademarks

AUBG is a project developed by KRAFTON, Inc.

The original code in this repository is made available under the MIT License.

The MIT License does not grant rights to PUBG or KRAFTON names, logos, game content, or other brand assets.

PUBG is a registered trademark of KRAFTON, Inc.
