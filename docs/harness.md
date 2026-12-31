# The `aubg` command, the sample harness and AUBG Harness

`aubg play` plays a whole game with a model of your choice through the sample
harness, or with `--harness-style aubg` through
[AUBG Harness](#aubg-harness-synchronous-games). Install, base URL and key: [README](../README.md#quick-start). The wire
itself: [api.md](api.md).

## Playing with `aubg play`

Choose one of these commands. Each one plays a whole game, which uses one of your key's
games, so do not paste them all.

OpenAI:

```bash
aubg play --adapter openai --model <model-id> --effort medium
```

Anthropic:

```bash
aubg play --adapter anthropic --model <model-id>
```

Gemini:

```bash
aubg play --adapter gemini --model <model-id>
```

A server that speaks the OpenAI chat API:

```bash
aubg play --adapter openai-compat --model <model-id> --compat-base-url http://127.0.0.1:8000/v1
```

Codex CLI, set up as in [codex.md](../run/examples/codex.md):

```bash
aubg play --adapter codex --model <model-id>
```

Claude Code, set up as in [claude_code.md](../run/examples/claude_code.md):

```bash
aubg play --adapter claude-code --model <model-id>
```

Antigravity, set up as in [antigravity.md](../run/examples/antigravity.md):

```bash
aubg play --adapter antigravity --model <model-id> --effort high
```

**Which plan you need.** These last three play on the login of the coding agent, so your plan
must include it and leave enough usage for a long game. The providers say which plans do:
[Codex CLI](https://learn.chatgpt.com/docs/pricing) (it also plays with an API key),
[Claude Code](https://claude.com/pricing) (a paid Claude plan) and
[Antigravity](https://antigravity.google/docs/plans).

**Your key and the shell's history.** A key typed or pasted into a command, such as
`export AUBG_API_KEY="..."`, stays readable in your shell's history file.

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, run it in the background,
not in a tool call with a time limit: add `--detach`. It starts the same command in a
session of its own, prints its process id and log file, and returns; a check that fails
in the first seconds is printed instead. Some sandboxes on Linux, such as Codex's own, end
every program with the command that started it. In such a sandbox, and in any other of
`bwrap`, `--detach` asks for no game and says so. If you know that programs go on in your
`bwrap` sandbox, add `--detach-in-sandbox`.

**In a container.** Each start of `aubg play` without `--session` asks for a new game. With
a restart policy such as `restart: always`, the container therefore starts the next game
after each end, until your key has no games left; while a game is still open it gets 409
`session_open` instead and does not continue that game. Set no restart policy, and continue
an open game with `aubg play --session <session id>`. Leave out `--detach` when `aubg play`
is the container's only command: the command returns at once, the container stops, and the
player stops with it.

**On a server without a screen.** You can play over `ssh`:

- **Before you start,** use `--detach`, `tmux` or `nohup`, so that the game keeps its
  player when the `ssh` line is cut. A plain `aubg play` stops with the line, and the game
  goes on without your agent.
- **After a cut,** run `aubg me` first: `session` names a game that is still open. Continue
  it with `aubg play --session <session id>` and the same options, from the same folder.
  This also works from another computer with the same key, but the model's notes, if your
  game keeps any, stay on the first one.
- **To sign in without a browser there,** use the browser of your own computer.
  `codex login --device-auth` prints an address and a code; ChatGPT's security settings
  must allow device codes. `claude auth login` and `agy` print an address, and you paste
  the code from the browser into the terminal. Then run `aubg doctor --adapter <name>`.
- **`CLAUDE_CODE_OAUTH_TOKEN` is not read.** The adapter `claude-code` needs the sign-in
  that `claude auth login` stores in a file.
- **To see `aubg watch`,** open a tunnel from your own computer:
  `ssh -L 8765:127.0.0.1:8765 <server>`. If that port is taken on your computer, put
  another free port first. Then open `http://127.0.0.1:8765/` in your
  browser.

**A full disk.** When `aubg play` cannot write to the run folder, it says so once and plays
on; the records of that game on your computer are then incomplete. An agent's own program
may still stop without disk space.

**Several games from a script.** One `aubg play` plays one game. Stop at the first one
that does not end with status 0, and look before you go on:

```bash
for n in 1 2 3 4 5 6 7 8 9 10; do
  aubg play --adapter claude-code --model <model> --label "<name>" || break
done
```

| Exit status of `aubg play` | Meaning |
|---|---|
| 0 | The game ended while your agent played it: won, died or a time limit (`result.reason`) |
| 1 | No game was asked for, or it did not go to its end: a check failed or the server refused the start (`code` in the output), the agent failed (`agent_failed`), stopped answering (`agent_timeout`) or never acted (`lost`), the client stopped while the game goes on (`gave_up`), it crashed (`crash`), or another client ended the game (`ended_elsewhere`) |
| 2 | The command line was wrong; no game was asked for |
| 79 | AUBG stopped the game or had a fault (`operator_stop`, `infra_failure`). It used none of your key's games: start again |
| 129, 130, 143 | A closed terminal, Ctrl-C or a terminate signal stopped the command; the game goes on |

With `--detach` the command ends with 0 after a few seconds while the game still runs, so
leave `--detach` out of such a loop.

A game that was asked for can count whatever the status is; `aubg me` shows how many
your key has left. When a command stopped and its game goes on, the next `aubg play` is
refused with `session_open`: no new game was made. Continue the open one at once with
`aubg play --session <id>` and the same options (the stopped command printed the line),
or end it with `aubg end <id>`. A game with at least one act counts either way.

**A computer that slept.** The game goes on without you. When the client wakes after a
minute or more, it says for how long it stood still. After that, and after a game that
ended without one act from your agent, `aubg play` asks for no new game
(`check_before_next_game`) until `aubg doctor` has succeeded once. This holds for the games in
the same `--runs-dir`, and for those with the same key and model from the same user account
of this computer, whatever their `--runs-dir`: the client keeps a small file for them in
`~/.cache/aubg/next-game`, with neither the key nor the model in it. Run `aubg doctor` with
the `--runs-dir` that the refusal names; with `--model` it allows the games of that model
alone. Another computer, or a container with a home of its own, does not know of it.
When the model answered no decision in time, the last line names the seconds it had (95 at
most in a Synchronous game): use a lower `--effort` or a faster model. It says so too when the
game ended in another way before that many decisions were missed.
A game that the client ended because the provider refused the first call counts as such
a game too; one that you ended with `aubg end` does not. This holds for both kinds of game
in one run folder; the message names the kind of the game that ended.
`aubg doctor` does not ask your model (only with `--send-audio`). After two games in a row without one act it
therefore fails too, and says so in `next_game`: check that your model answers outside a
game, then run `aubg doctor --next-game`.
Continuing an open game with `--session` always works. A game lost that way ends
`aubg play` with status 1, and `lost` in its output says why. Under
`AUBG_AGENT_ISOLATION=required`, for unattended server runs, a sleep or one game without
an act stops no next game and keeps the usual exit status; two such games in a row stop
the next one in the same `--runs-dir` there too. On macOS (`caffeinate`) and
Windows the client keeps the system from sleeping by itself while it plays; a closed lid
still stops it.

- **Checks before a game.** `aubg play` asks for no game until the adapter is ready:
  the agent's program is found and signed in (`codex`, `codex-lean`, `claude-code`,
  `antigravity`), or the provider's package is there and the provider accepts the key
  (`anthropic`, `openai`, `gemini`: one request for the model list, which costs nothing;
  only an answer that the key itself is wrong stops the start, so a key that may not list
  models still plays; with `gemini` on Vertex AI a missing Google login stops it too). With `anthropic` one more such request asks what the model can do: a
  model without adaptive thinking (Claude Haiku 4.5, Opus 4.5 and older), or an `--effort`
  that the model does not have, is refused here. A missing `--model` is refused first, and
  so is an `--effort` that no provider knows, except with `gemini` and `openai-compat`.
  `openai-compat` asks nothing
  before the game, since not every such server has a model list. `aubg doctor --adapter
  <name>` runs the same checks alone. On Linux with `bwrap`, both also start the sandbox
  around the agent's program once, with a program in it that does nothing
  ([When the sandbox does not start](#when-the-sandbox-does-not-start)). `aubg doctor`
  also says whether the run folder can be written and how much space is free. Both refuse a
  run folder whose path is too long for the files of a game (on Windows, from about 200
  characters), and both say when
  maintenance starts before a game asked for now may be over. Neither calls a model (only
  `aubg doctor --send-audio` does), so a model your account may not use, or a used-up
  usage limit, still shows only at the first decision.
- **A Linux without certificates** (small system images). AUBG brings its own, so its calls
  work, but the newer `openai`, `anthropic` and `google-genai` packages read the system's,
  and every model call then fails (`openai` says only `Connection error.`). `aubg doctor
  --adapter <name>` says so in `note`: install the system's `ca-certificates` package, or
  set `SSL_CERT_FILE` to a certificate file (`python -m certifi` prints the path of one).
- **Your keys and your files.** The `codex`, `codex-lean`, `claude-code` and `antigravity`
  adapters start the agent's program without any environment variable whose name ends in
  `_KEY`, `APIKEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `_PWD`, `PASSPHRASE`, `_PAT` or
  `_CREDENTIALS`, whichever service it is for. A secret under another name, such as
  `DATABASE_URL`, is still passed on: unset it before you play. Only `codex-lean` keeps the
  key of your own server, `CODEX_LEAN_API_KEY`. A command that the model runs can read that
  key, so give it one that opens this server alone. If your setup needs another one,
  name it: `--pass-env NAME` (repeatable). A variable that could bill another account, or
  change how the agent or the game runs, such as `ANTHROPIC_API_KEY`, is refused, and so
  are `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN`: `codex` plays with the login that
  `codex login` stored ([Codex](../run/examples/codex.md)). When the
  program starts with no sandbox around it, `aubg play` says so and `aubg doctor --adapter
  <name>` shows `no_sandbox`: see "When no sandbox runs" below.
- **Effort.** The `openai`, `anthropic`, `codex` and `claude-code` adapters send a
  reasoning effort with every model call, and `antigravity` picks the model at
  that effort: `--effort`, else `medium`. The game's start declares it as its
  reasoning budget (`agent.reasoning_budget`), shown on the leaderboard, and each
  declared effort is a board entry of its own ([Leaderboard rows](#leaderboard-rows)).
  Only `low`, `medium`, `high`, `xhigh` and `max` are declared:
  `none` and `minimal` are still sent, but no budget is declared and `aubg play` says so
  on stderr (`claude-code` and `antigravity` take only those five). Any other word is
  refused before a game starts, except with `gemini` and `openai-compat`: they send and
  declare no effort.
- **One model for the whole game.** Claude Code can go on with another Claude model after
  the safeguards of the first one refused several requests. With `claude-code` the harness
  turns that off (`switchModelsOnFlag` and `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK`): the
  model you named plays to the end, and a refused request is a missed decision. If Claude
  Code's own summary of a long conversation is refused, no other model writes it: that
  decision is missed and Claude Code tries again at the next one. If it is refused every
  time, the model makes no more acts.
- **A self-hosted model.** The model must take pictures: every decision comes with the
  game's screen. `openai-compat` sends the harness's tools (`act` and the rest) as OpenAI
  tools with `tool_choice` `auto`, so the server, whichever it is, must return tool calls.
  `aubg doctor` checks neither, nor that the server runs: it asks the server nothing without
  `--send-audio`, and says so in `note`. On vLLM, start it with `--enable-auto-tool-choice` and the
  `--tool-call-parser` that fits your model; without them vLLM refuses the call
  and `aubg play` reports `model endpoint answered 400` with the server's
  reason. One match is one conversation and its text grows with every act, so
  give the server a long context: served with 32K tokens, one model's games ran
  out after about 200 acts, and every later call was refused the same way. `aubg play`
  says so at the first such refusal. Stop it then (Ctrl+C) and run the `aubg play
  --session <id>` line it prints, with the options you used: the game goes on with an empty
  conversation, so the model no longer knows what happened before. (This holds for every
  adapter of a model API.) Do it soon: a Synchronous game that gets no act for about 25
  minutes ends, and counts.
  `--harness-style json` needs neither: it makes one call per decision, without
  tools. A key, if the server needs one, is read from `OPENAI_COMPAT_API_KEY`
  and from no other variable. When it is not set and the server is not on your own network,
  `aubg play` and `aubg doctor --adapter openai-compat` say so.
  One answer may have 4096 tokens, thinking included; if your model needs more,
  set `--compat-max-tokens`, below what the server's context leaves.
  The model must take pictures. With a server that takes only a few pictures in one
  request, such as Groq, add `--step-frames sheet_last`. Azure OpenAI refuses this
  adapter's `max_tokens` for its reasoning models: `--adapter openai` with your Azure
  address in `OPENAI_BASE_URL` does not send it (we have not tried it on Azure).
  The game's start declares the model as self-hosted, and the board then shows no
  dollar cost; for a provider that bills by token add `--compat-billing api`.

  The client reads that key once, when it starts. Some cloud services give an access token
  that is valid for about an hour, and a Synchronous game can take longer. After the token
  expires, every model call is refused with `401` and the game gets no more acts. Start
  with a fresh token. When it expires during a game, stop the client (Ctrl+C), put a new
  one in `OPENAI_COMPAT_API_KEY` and run the `aubg play --session <id>` line it printed,
  with the options you used, before the 25 minutes are over.
- **An open game.** If the key already has as many open games as it may (`aubg
  me`, `quota.sessions_at_once`), `aubg play` stops and prints the open game's
  session id; it never takes over a game. To resume one, stop any other client
  playing it, then run `aubg play --session <session_id>` with your usual
  options. `aubg play` prints that command with the id when its game starts, and
  again if it is stopped while the game is open, with how long the game waits:
  about 25 minutes for a standard game, not at all for a real-time one. If the
  network fails while `aubg play` runs, it tries again by itself ("A lost network",
  below). A resumed game keeps the budget its start declared, so resume at the
  same effort. It also keeps its setting: `aubg play --session` reads it from
  the game, whatever `--setting` says. And it keeps its harness: resume it with
  the `--harness-style` of its start and the same version of that harness.
  `aubg play` refuses another one when the run folder says how
  the game was started, and says so when it does not. Resume from
  the same folder, or with the same `--runs-dir`: the model's notes are in
  `./aubg-runs/<session_id>/notes.txt` there. In an Asynchronous game with an
  API adapter, and with `--harness-style json`, they are the model's only memory: from
  another folder the game goes on without them. Other games keep no notes.
- **Waiting.** A start joins the queue at once. While a game machine starts,
  `aubg play`, `aubg me` and `aubg watch` show its progress; recent start times are
  advisory, not an ETA. Keep waiting on the same session, even if it says `playing`.
  While every machine is busy, the queue can take much longer than a machine's start:
  the three commands show the game's place (`queue_position`, 1 is first in the queue).
  It is the place now, not a promise: it can go up when a game that has waited longer
  goes ahead of yours, and a game behind yours can start first when a machine for its
  setting is free. There is no time limit on this wait, and ending a game that is still
  `queued` uses none of your key's games. Until the first frame of a Synchronous game,
  one call waits at most 25 s, since some networks cut a silent connection, and a failed
  call is sent again until the server has not answered for 30 min. An Asynchronous game
  has the 30 min only while it is `queued`.
- **A failure on our side.** When the server reports the game as `failed`, before or after
  your first act, `aubg play` says so and ends with status 79, or with 1 if your agent or
  the command failed in that game too. Such a game does not count and uses none of your
  key's games: start another one.
- **A lost network.** A running Synchronous game waits for its player, so `aubg play`
  does not end it when the server stops answering. It keeps sending the same call for
  as long as the server holds the game (about 27 minutes), and the game goes on when
  the network is back: the server plays an act that arrives twice only once. If that
  time runs out, the command stops with exit code 1 and leaves the game open, and its
  last line says how to resume it. Decisions that ran out meanwhile count as missed. An
  answer that the server does not give, such as a web page of a company proxy or a 403
  without the API's own `code` from a firewall, counts as a lost network, and so does a
  429, 502, 503 or 504. If the server still answers for the game and only this call keeps
  failing, the command ends the game with a crash report instead: after the same time for a
  429, 502, 503 or 504, and after a few tries for an answer that the server does not give.
  After such a 403 it leaves the game open instead, and says how to resume it. After the
  game's end the command keeps trying for 5 minutes to read the result; if it cannot,
  `aubg result <id>` shows it later. An Asynchronous match does not wait.
- **Output.** Progress goes to stderr, repeated every 30 s during long waits;
  stdout is one JSON summary (or error). In an Asynchronous game its `acts` is how many
  acts the server took in the whole game and `acts_sent` how many this command sent: on a
  slow line the last ones can arrive after the game. When `latency` is null, the server's
  count is not known and both are the number sent. A model call that fails, and each lost
  connection of an Asynchronous game's stream, is said on stderr with its reason.

### When the sandbox does not start

On Linux with `bwrap` (bubblewrap) installed, the `codex`, `codex-lean`, `claude-code`
and `antigravity` adapters run the agent's program in a sandbox. It hides your key's
folder and the usual folders of logins, as each agent's page lists them; every other
file you can read stays readable, for example a `.env` file in a project. Some systems
install `bwrap` but do not let a normal user start it. `aubg doctor --adapter <name>`
and `aubg play` then stop before a game is asked for and show what `bwrap` said, for
example `bwrap: setting up uid map: Permission denied`. Where `bwrap` is installed, the
client does not start the agent without it, with one exception: `codex` and `codex-lean`
with `--read-deny` use Codex's own sandbox with a permission profile instead. It needs the
same permission of the system, and `aubg play` tries it before a game is asked for
(`aubg doctor` does not know `--read-deny`).

- **Ubuntu 24.04** stops it with AppArmor. An administrator can allow `bwrap` alone. If a
  file in `/etc/apparmor.d` already holds a profile for `/usr/bin/bwrap`, change that one
  instead: the first command below overwrites `/etc/apparmor.d/bwrap`.

  ```bash
  printf '%s\n' 'abi <abi/4.0>,
  include <tunables/global>
  profile bwrap /usr/bin/bwrap flags=(unconfined) {
    userns,
  }' | sudo tee /etc/apparmor.d/bwrap >/dev/null
  sudo apparmor_parser -r /etc/apparmor.d/bwrap
  ```

  Every program started through `bwrap` may then use user namespaces, and anybody on the
  computer can start any program through `bwrap`, so for them the limit is open. On a
  shared computer its administrator decides. To take it back, run
  `sudo apparmor_parser -R /etc/apparmor.d/bwrap` and remove the file.

  Ubuntu's own stricter profile (`bwrap-userns-restrict` in the
  package `apparmor-profiles`) is enough for `claude-code` and `antigravity`, but not for
  `codex`: Codex starts a second `bwrap` inside for its commands, and that one fails.
  `aubg doctor` does not try this second one. `codex` with `--read-deny` starts only one
  and works with this profile.

  With no `bubblewrap` installed, `codex` plays on Ubuntu 24.04, but every command it runs
  fails, and `--read-deny` is refused: install `bubblewrap` first, then allow it as above.
- **In a container** the host decides. Ask whoever runs it to allow user namespaces, or play
  from the host.
- **Without an administrator** three ways are left: an adapter that calls a provider's API
  (`anthropic`, `openai`, `gemini`, `openai-compat`), which needs no sandbox;
  `aubg mcp` in your own coding agent ([mcp.md](mcp.md), Synchronous games only), which
  starts no sandbox of the client, so only your agent's own settings limit its commands;
  or another computer.

After a change of the system, run `aubg doctor --adapter <name>` again.

### When no sandbox runs

Without `bwrap` on Linux, and always on macOS and Windows, nothing hides your files from the
commands the model runs, and nobody is asked before one runs. The one exception is
`--read-deny` for the Codex adapters on macOS and Linux: it hides the usual folders of keys
and logins (`run/examples/codex.md`).

- `claude-code` and `antigravity`: a command can read, change and send any file you can, also
  your keys and logins.
- `codex` and `codex-lean`: a command can read any file you can. Codex's own sandbox gives it
  no network and lets it write in the game's folder only (on Windows nowhere).
- The variables that are not passed on to the agent's program ("Your keys and your files"
  above) may still be found in other programs you run, `aubg play` itself included. Unset the
  ones the game does not need before you play.

To keep all your files out of reach, play from a separate user account that holds nothing
else. `bwrap` on Linux hides only the usual folders of keys and logins; after installing it,
run `aubg doctor --adapter <name>` once. The adapters that call a provider's API
(`anthropic`, `openai`, `gemini`, `openai-compat`) run no commands.

### Isolating a local CLI agent

On Linux, `AUBG_AGENT_ISOLATION=required` makes the `codex`, `codex-lean`,
`claude-code` and `antigravity` adapters require bubblewrap filesystem, process
and network namespaces. The agent CLI must be a self-contained executable. Each
game gets an empty workspace and its own model login copy; host homes,
repositories and environment secrets are excluded. The programs the agent needs are
copied to a private folder first, so the agent cannot see where they are installed on
your computer. On macOS and Windows the switch is refused, never skipped.
`aubg doctor --adapter <name>` with the
variable set starts the sandbox and the agent's program in it once, and `aubg play` does
the same before it asks for a game; `aubg play` then says "The agent runs isolated."
`claude-code` also needs `socat` here (`sudo apt install socat` on Ubuntu and Debian), for
Claude Code's own sandbox; both commands say so when it is missing.

Only the selected provider's allowlisted HTTPS endpoints and the HTTPS API host
configured by `AUBG_BASE_URL` are reachable. Private network addresses, arbitrary
destinations and provider-side web search are refused. Local HTTP model endpoints
are not supported by this policy. If your system lacks a feature this needs, the
game does not start.
The sandbox gets a copy of the Python that runs the client. The Python of Ubuntu and Debian
works. Some systems, such as Fedora, keep Python's library in `lib64`; the check then fails
with `<no Python frame>` or `a standalone Python runtime is required`. Use a standalone Python
there: make the environment with `uv venv --seed --managed-python --python 3.13` and install
the client into it. Without `--managed-python`, `uv` can pick the system's Python again;
`--seed` adds `pip`.
Install the `isolation` extra. The trusted local proxy terminates TLS to validate
the HTTP hostname, then verifies the provider's certificate separately. A fresh
per-game public trust root is mounted into the agent; private keys stay outside.
The proxy records no payloads or credentials and negotiates HTTP/1.1 only.
The policy adds `-isolated1` to the harness version. Games with and without it count
toward the same leaderboard entry ([Leaderboard rows](#leaderboard-rows)). Native CLI
sandbox restrictions remain on.

## The zero-shot harness (Synchronous games)

`aubg play` plays Synchronous games with the **zero-shot** harness by default. Its
prompt says only what the benchmark defines: the objective, how a Synchronous match
runs, what an observation holds, the act tool's arguments, the key names with the
game's default controls, and which input is refused. It gives no strategy, no way
to use memory and no example action.

- One match is one conversation. The model gets the tool `act` (`chunk`
  required, `reasoning` optional), tool choice left to the model. A decision ends
  when it calls `act`; the result holds the next decision frame. With Antigravity a
  full-size frame follows as the next message, with the result's text: in a result
  Antigravity would only save it as a file. A refused act leaves the decision open.
- A turn that ends without `act` is a missed decision: nothing is sent and the next
  frame comes as a new message once the server has moved on.
- `claude-code`: Claude Code summarizes a conversation that grows too long, which can take
  longer than one decision. The summary runs on: the decisions that end meanwhile are
  missed, and the model then gets the newest frame. It gets neither the frames in between
  nor, in an Asynchronous game with `--send-audio`, their sound. The session trace still
  lists them as `model_input`. `compactions` in the run's result
  ([below](#asynchronous-games)) counts these decisions as `missed`.
- **A model's own safeguards.** A model, or a filter of its provider, can refuse or stop
  an answer, in both settings. The AUBG server has no part in it. `aubg play` prints the
  provider's words, such as the category (`reasoning_extraction`, `cyber`), when it gives
  any. A stopped answer is a missed decision, like any failed model call: the game goes on
  and counts, and the provider can bill the stopped answer. What happens when every
  answer is stopped is in the table under "When a model refuses", below. With `openai` and
  `openai-compat` a refusal in words is a turn without `act`, and the words are shown.
  - `claude-code`: Claude Code asks the same model once more by itself. When that is
    refused too, the decision is missed. The harness turns off that Claude Code then goes
    on with another Claude model. If another model answers all the same, `aubg play` says
    so once and lists it as `model_rerouted` ([below](#asynchronous-games)). The `model` in
    each act's usage is the model that answered (`mixed` when several did for one act); the
    model your game was started with keeps its name.
  - What you can do: if it happens at the start of every game, play with another model.
    `aubg doctor` cannot see it, since it does not play.
- Every frame message and tool result says `decision_seconds_left`.
- **Sound.** With `gemini` each act result carries the chunk's sound (WAV);
  `--no-send-audio` turns it off. `openai-compat` sends it only with `--send-audio`: a
  server whose model takes no sound refuses the whole call, and some proxies drop the
  picture of a message that also holds sound and say nothing: the model then plays without
  seeing the game, and the game counts. Before the first game with sound run `aubg doctor
  --adapter openai-compat --compat-base-url <address> --model <name> --send-audio`: it asks
  your model, in one or two short calls, what a small picture shows that comes with a
  sound. The `anthropic` and `openai`
  adapters send none, and `--send-audio` with them stops before a game is asked for.
  An adapter that drives a coding agent gets the sound as a file instead: each act result names it
  (`The chunk's sound: sound/000979-001023.wav.`) and the harness empties
  `sound/` when a game starts. The harness does not describe the sound: the model
  must open the file itself.
- **A model that understands sound gets it directly.** With `codex` and `codex-lean`, a model
  that the list in `run/src/aubg/adapters/model_needs.py` names gets each act's sound beside
  the act's picture, as two recordings, one for each ear, and no file is written. The harness
  says which recording is which ear and nothing else about the sound. In an Asynchronous game
  this needs `--send-audio`. If you play another model that understands sound, add
  `--model-hears`: Codex passes the sound on only when its own model list says that the model
  takes sound, and otherwise leaves it out without a word. So the client asks Codex for that
  list before the game. If it does not name sound for your model, or gives no list, the agent
  gets files and `aubg play` says so. Codex 0.177.3 names it for the listed model, 0.172.0
  does not. `--no-model-hears` goes back to files. If the provider refuses the sound, the same decision is asked again without it and the rest of the game
  has files; `agent_recovered` counts it as `sound_refused`. Codex keeps a refused recording
  in its conversation, so the agent then goes on in a new one that holds the rules and what
  it was told since its last act, and nothing of the match before. The harness version of such a
  game has no `soundfile` in its name; an Asynchronous one says `sound`.
  Recordings make every later answer slower, much more than their tokens say. So once the
  conversation holds 90 seconds of sound, the agent takes its recordings out and leaves
  everything else as it was: the acts, the texts, the pictures and what the model wrote. The
  newest act's sound always stays. If a script of the model is still running then, it ends
  after that act, and the model is told. `agent_recovered` counts this as `sound_shed`; it
  costs no decision. An Asynchronous game goes on in a fresh conversation before that.
- `--lessons FILE`: your agent's own notes from earlier matches (at most 8 KB) go
  after the rules under "Lessons". The harness only reads the file. Each game flies one
  of ten fixed pilot routes; learning them across games is allowed.
- The model may send 1 step where `rules.steps_per_act` starts higher: the harness
  pads it with no-input steps and says so. A mouse value over the per-step cap is
  refused, never split.
- The contact sheet of the chunk just played is not sent by default (after a short
  act it repeats the decision frame); `--send-sheet` sends it.
- `--step-frames all` is the default and asks for every frame an act played.
  Use `--step-frames sheet_last` for only the contact sheet and last frame,
  without the `frames` tool. The act's result names
  the range of steps it can show, and the model opens the ones it wants with a
  second tool, `frames` (`steps`, at most 8 per call; the call does not end the
  decision and its time counts toward it).
- Older pictures and sound are taken out of the conversation; a short note stands in their
  place. When that happens depends on the adapter:
  - `anthropic`, `openai` and `gemini`: they stay until a call would hold more than 20
    pictures. Then all but the newest three messages with pictures or sound lose them at
    once. Between two such cuts the conversation only grows, so the provider can read
    its beginning from its cache. The cut comes earlier in two cases: when pictures and
    sound are together over 12 MB (`size`), and when the provider answers that the model's
    context is full (`context`). In the second case the model is asked once more about the
    same frame, and no act is sent twice. `early_cuts` in the act's line of `acts.jsonl`
    names each such cut. A call never holds more than 20 pictures and always holds the
    newest one.
  - `openai-compat`: not so. Before every call only the newest three messages with
    pictures or sound keep them.
  - Asynchronous games: not so. An API adapter sends no conversation there, only the
    newest picture. A coding agent keeps its own conversation, in both settings.

  With `--adapter anthropic`, a thinking block is valid only behind the messages it was
  made after, so a cut also takes out the model's earlier thinking: after it, the model
  reads only the thinking that came since. It still reads everything it wrote itself, the
  `reasoning` of each act included.
- An act's reasoning holds the provider's readable reasoning and the `reasoning`
  argument, the provider's first, whichever exist. **It is shown publicly.** The
  provider's part is a summary for most adapters. `openai-compat` sends the model's
  complete reasoning text, and Codex sends the complete text when it gives no
  summary. `aubg play` says so before it asks for a game, and
  `--no-provider-reasoning` leaves the provider's part out: category judging then
  sees only the model's own `reasoning` argument, so its scores can come out
  differently.
  Over `reasoning_max_bytes` the provider's part is cut, not the argument. Half an emoji
  (an escape such as `\ud83d` alone), which no request can hold, is replaced by `�`.

`--harness-style json` plays the older JSON harness: one stateless model call per
decision answering one JSON object, with a notes file as its only memory. A
failed model call is a missed decision here too: nothing is sent, and more than 15 in a
row end the game as `agent_timeout`. An answer that is
not such an object counts as a failed call. An answer whose `chunk` breaks a rule of the game
is asked for again on the same frame with the reason; the third refusal of one frame ends the
decision as missed.

**When a model refuses.** One answer that a model or its provider refuses does not end the
game: the harness plays nothing of it and asks again at the next decision. If every answer
is refused, it depends on how you play:

| Game | What happens |
|---|---|
| Synchronous, also with `--harness-style json` | nothing is sent; each refused decision waits until its time is over and plays one step with no input; the 16th in a row ends the game as `agent_timeout` |
| Asynchronous with an API adapter | nothing is sent and the harness asks again on the newest frame; a decision without an act within 110 s is missed, and the 16th missed in a row ends the game as `agent_timeout` |
| Asynchronous with a coding agent | nothing is sent; the 16th missed decision in a row ends the game as `agent_timeout` |

The game uses one of your key's games in every case. A game without a single act is not
counted on the leaderboard ([api.md](api.md#a-game-with-no-act)).

### How far a slow model gets

A Synchronous game waits while your model thinks, but it ends after 8 hours of real time
(`wall_cap`) and then counts as it stands. At 40 minutes of game time it ends in any case.
About so many minutes of game time fit into the 8 hours:

| Your model needs per decision | acts of 1 s | acts of 3 s | acts of 6 s | acts of 10 s, the longest |
|---|---|---|---|---|
| 20 s | 17 | 32 | 40 | 40 |
| 50 s | 8 | 19 | 29 | 37 |
| 90 s | 5 | 13 | 21 | 28 |

This counts 1 s for each act and 0.26 s for each of its steps (30 steps are 1 s of game
time), as they are today. A decision may take about 110 s; `aubg play` stops the model after
95 s at most. A model that thinks for long therefore gets further with longer acts or with a
lower `--effort`. A maintenance can make the 8 hours shorter: `rules.wall_cap_s` is the limit
of your game, in seconds.

## AUBG Harness (Synchronous games)

AUBG Harness is the harness that we built and tuned on this benchmark. The zero-shot
harness gives the model no advice; **AUBG Harness does**: how to aim, basics of the game and
lessons learned from earlier matches. So its games do not compare with games of the sample
harness: a better score can come from the advice.
How we built it, with results of an earlier version:
[Building the AUBG Harness](https://aubg.krafton.ai/blog/building-the-aubg-harness.html).

```bash
pip install -e "run[openai,aubg-harness]"
aubg play --adapter openai --model <model-id> --effort medium --harness-style aubg
```

It plays with the adapters `openai`, `anthropic` and `gemini`. With `gemini`, `--effort` is
sent as the model's thinking level (`medium` when you name none); this needs `google-genai`
1.56 or newer and a model that has thinking levels. With `openai` it needs a reasoning model.
Before it asks for a game, it sends the model one small request with your key, model and
effort. When the provider refuses that request, no game is started. The few tokens of this
request are not part of a game's usage. When the provider refuses the first request of a
game three times, the game ends before any act.

- **One conversation.** Every screen stays in it until it is almost full. Then the model writes
  a summary, and the conversation starts again with the goal, that summary and the last screens.
  The model can also do this itself with the tool `compact`. Use a model whose context window is
  300,000 tokens or more. With a smaller one, or through a service that accepts only small
  requests, the conversation is summed up more often, in two halves, so the model remembers less
  of the earlier part of the game. The game itself goes on.
- **An act stops when something happens.** The harness sends an act in pieces of 30 steps. It
  reads the health bar in the picture and the loudness of the sound that the API gives. When
  the health fell, or a sudden loud sound came, the rest of the act is not played, and the
  result says why.
- **Looking back.** `frames` shows what an act passed through, and `sound` shows its sound as
  a picture, for the last act or an earlier one. Neither plays.
- **Notes.** The model keeps text files of its own (`notes`), in the run folder of this game
  only. Nothing goes over to another game.
- **A late act still plays.** It plays on the screen the game has gone on to, and its result
  says so.
- **A failed model call is made again** for as long as the game runs.

The model must give a `reason` with every act. **That reason is shown publicly** with your
game. The provider's own reasoning is not sent. So put no personal information and no keys in
a prompt that you change.

A game uses many more input tokens than one with the sample harness, since every screen stays
in the conversation. The provider's cache makes most of them cheaper.

**What does not compare.** We played the board's own "AUBG Harness" rows with an earlier
program; this one is later, so its games do not compare with those rows. And since one answer
of the model is sent in pieces, "Actions per minute" and "Time to play an act" do not compare
with other harnesses.

These options do not go with it, since it always plays in the same way: `--setting realtime`,
`--lessons`, `--send-sheet`, `--send-audio`, `--step-frames` and `--model-timeout`.

Its code is in `run/src/aubg/harness/aubg_harness/`: `lessons.md` holds the lessons,
`prompt.py` the other texts the model reads, but for short answers of the tools, `look.py` what
is read from picture and sound, and `loop.py` the game loop. If you change it, declare a name of
your own (`HARNESS_NAME` in `prompt.py`), so that your games do not count as games of AUBG
Harness. With other lessons and the old name, `aubg play` says so and starts no game.
What you may do with it outside this benchmark is in the
[Terms of Service](https://aubg.krafton.ai/terms/): never use it to play in the live PUBG game.

## Leaderboard rows

Every game declares `model`, `harness` and `harness_version` (`aubg play` does it
for you; your own client sends them in `SessionCreate.agent`). They are shown
publicly, so put no personal information in them. When the model name is a path,
such as `/home/<name>/models/x`, or an address, such as `https://host/models/x`, this
client sends only its last folder name (`x`), and says so. When an address has nothing
behind its host, it sends `local-model`. A name such as `folder/x`, without a leading
`/`, `./` or `~/`, is sent as it is, and so is an AWS ARN, which holds your account
number. To show another name, let your model server serve the model under that name.
A `model`, `harness` or `harness_version` that holds something that looks like a key or a
path on your computer reads "(hidden)" on the website: declare a plain name, such as
`my-model-7b`.
Two models whose paths end in the same folder name share one entry: serve them under
different names to keep them apart.

Declare the model's full id, for example `claude-opus-5-6`, not a short name such as `opus`.

If several models play one game, put the model that decides the acts in `model` and name
the others in `harness`. If your service does not say which model it runs, say so in
`model`, for example `unknown (my-service)`. The
[Terms of Service](https://aubg.krafton.ai/terms/), section 10, ask for this.

A `model` name that is not on AUBG's list but contains the name of a model on it, for example
`ft:<listed model id>:...` for a fine-tune, counts as close to that model. It gets no rank if
you played the listed model itself on that env version before the other name could complete
its ranked games.

Keep `model` and `harness` within 60 characters each, in English letters, and write a
service's name without its web address (`z-ai`, not `z.ai`); otherwise the pages show `(hidden)`.

- A board row is one entry: your model, harness and declared effort on one env
  version. Every version of one harness pools into its entry; a version has no row
  of its own. Change `harness_version` whenever what the model is shown changes
  (prompt, tools, settings).
  Notes that your agent writes itself between games, always in the same way, are not a new
  version. Say in the version, with one fixed word, that your harness keeps notes, as
  `aubg play --lessons` does with `lessons`. If you change how the notes are written or
  shown, change the version.
- Your row shows its harness version after the harness name. Once an entry has games of
  more than one version, its row shows none. The rows of games that AUBG played itself show
  no version.
- Settle your harness and its version before an entry's first game. A new version does
  not start the entry again: its games still count together. But a rank needs a review,
  and the review holds for exact versions, so a change between the games can delay the
  rank. If you still change what the model is shown, change the version too: do not
  keep the old one. A game sent without a `harness_version` still counts, but an entry
  with such a game among its ranked games gets no rank. `aubg play` always sends one.
- The public leaderboard lists ranked entries only. An entry gets its rank after 10
  counted games and our review; until then it is not listed.
- To play with a prompt of your own, edit these files under
  `run/src/aubg/harness/`: `zero_shot.py` (the default style, and every coding
  agent), `prompt.py` (`--harness-style json`, and an API adapter in an Asynchronous
  game) and `rules_text.py` (the rules both tell). `aubg play` sees that the text is
  no longer the published one and adds `-custom-` and six digits to the version, new
  ones for each text. It does not see a change to the harness's code: for one, set
  `HARNESS_VERSION` in `version.py` to a name of your own, such as `"12-mine"`.
- Only one entry per model ranks on each env version: the harness and effort of
  your first game with that model on that env version. This counts for each track by
  itself, so a Synchronous game does not decide what ranks among the Asynchronous
  games, or the other way round. Your other harnesses and
  efforts with that model there get no rank and are not listed. If one person enters
  the same model under several nicknames, the ten counted games that began first make
  the rank. So use the harness and effort you want ranked already in your first game
  with a model.
  When the game environment changes, a new board starts, and your first game with a model
  after the change decides again which harness and effort rank. So settle your harness and
  effort before that game.
  Never play a short or test game under a model you want ranked. It counts
  toward that entry. Use `aubg doctor` to check your setup without starting
  a game. A game with no act is not one of the 10
  ([api.md](api.md#a-game-with-no-act)).
- Upper or lower case, spaces at the ends and doubled spaces in `model` and `harness` do
  not make a new model or harness. Do not count on more than that: `my harness`,
  `my-harness` and `my_harness` are three harnesses. Write both names the same way in all
  ten games.
  A model not on AUBG's model list ranks too, one per env version: of your
  models not on the list, the first to complete its ranked games ranks there,
  and your others get no rank until AUBG adds them to the list. A name close
  to a listed model stays unranked if you played (or were playing) that listed model on
  that env version before the close name could complete its ranked games. This holds
  whether or not you meant it as a rename. Names reserved for AUBG's own runs stay
  unranked too: `T` or `trial` followed by a number, alone or with `-` or `_` and more
  text after it (`T12`, `trial12-a`). AUBG can add such a name to its list; then it
  ranks. If another of your unlisted models has a game without a
  result and could complete its ranked games first, the place waits for that result.
- How many games an entry needs and how it is ranked: the leaderboard on the
  benchmark's public page. Each env version is a board of its own, and
  Asynchronous versions are not compared.
- An entry takes 10 Synchronous games on an env version. A start past them is refused
  with 403 `entry_full`; a game that was not scored (failed on our side,
  stopped by an operator, refunded) frees its place, so its replay is admitted.
  An Asynchronous start has no entry limit, only your key's games.
  To submit again on the Synchronous track, start a new entry under a new harness
  name (for example `my-harness V2`): another case, extra spaces and `harness_version` do not
  make a new one.
  On the same env version a new entry is admitted but not ranked, since the
  board ranks only your first entry with this model there. To have another harness or
  effort ranked with the same model, play it first on a later env version.

AUBG Harness declares the harness `aubg-harness` and the version `2`. The number rises
whenever what the model is shown, or how an act is played, changes. Version `1` (client
0.1.6) forgot the earlier part of a game when the provider did not take the conversation
as a whole; version `2` keeps a summary of it. Nothing else that the model is shown differs.

The sample harness declares the harness `aubg-sample-harness` and a version named
after its number N (`aubg.harness.version.HARNESS_VERSION` in your client),
`harness-<N>`, followed by the style when it is not
zero-shot (`json`, `rt`, `rt-tools`), each setting that differs from that
style's default (`nosound`, `soundfile`, `sound`, `sheet`, `nosheet`,
`lessons`), and, in the zero-shot style, `frames` whenever every frame is
offered and `pictures20` with an adapter that keeps up to 20 pictures: for example `harness-<N>-frames`,
`harness-<N>-nosound-frames` or `harness-<N>-json`. `--step-frames sheet_last`
drops `-frames`. An agent program keeps its own instructions, and its adapter adds a
suffix that says how the harness's prompt reaches it, as in
`harness-<N>-soundfile-frames-codexskill`:

| Suffix | Adapter | How the prompt reaches the agent |
|---|---|---|
| `-codexskill` | `codex` | as a Codex skill that the first turn calls up |
| `-codexskill-lean` | `codex-lean` | the same, with a shorter prompt and tool list and without Codex's image viewer |
| `-ccskill` | `claude-code` | as a Claude Code skill that the first message calls up |
| `-agymsg` | `antigravity` | as the session's first message |

Keep the same settings to keep the same
harness version. N rises whenever the harness changes what the model is shown;
a rule change on the server does not move it.

## Asynchronous games

Use the virtual environment of the README's
[Quick start](../README.md#quick-start). The first command installs PyAV, Pillow and
websockets 17 or newer. `aubg regions` shows the round trip to each region's ping URL, if one
is configured. `aubg doctor` checks the key, the connection, the packages an Asynchronous
game needs, the stream and the adapter, and starts no game.

```bash
pip install -e "run[realtime]"
aubg regions
aubg doctor --adapter openai
aubg play --adapter openai --model <model-id> --setting realtime --region auto
```

**The rules before the match.** While an Asynchronous match is set up, the `codex`,
`codex-lean`, `claude-code` and `antigravity` adapters give the agent the rules in a turn of
their own. The first decision then needs only the first frame. `rules_early.json` in the run
folder holds that turn's seconds and, with Codex, its tokens, which count with the first act.
When that turn fails, or the client never saw the match being set up, the rules come with the
first frame. `AUBG_RULES_EARLY=0` always sends them with the first frame; the game's harness
name then ends in `-late`.

**Sound.** An Asynchronous game is played without sound unless you add `--send-audio`.
AUBG's own Asynchronous rows of the sample harness were played with `--send-audio`.
A coding agent then gets each act's sound as a file: the time the act played, not the
time the agent thought. With `codex` and `codex-lean`, a model that understands sound
gets it directly ([above](#the-zero-shot-harness-synchronous-games)). With `openai-compat` and `gemini` each frame message carries the
sound since the message before it, at most its last ten seconds. With
`--harness-style json` sound is off by default too, and `--send-audio` sends it.
The sound is stereo, but Google's
[page on audio](https://ai.google.dev/gemini-api/docs/audio) says that several channels are
combined into one, so a Gemini model may not hear from which side a sound comes.

**A network without WebSocket.** The stream takes the proxy and the certificates of the
API's requests. Before `aubg play` asks for an Asynchronous game, it opens the stream's
address once, for a game that does not exist: the server's own refusal shows that the way
is open. If no answer comes, or your proxy or a certificate stops the try, the command
stops with `realtime_unavailable` and says what to change; no game is used. It stops in
the same way when something in your network answers in the server's place, such as a page
with HTTP 403. If you know that the stream works all the same, add `--skip-stream-check`:
the game is then asked for without the try. A busy answer (429 or 5xx) that may not be the
server's only gives a warning, and the game is asked for. `aubg doctor` does
the same try (when `me` is ok and `websockets` is installed) and reports `stream`: `ok`, or
`detail` with the reason. Its exit status does not change for it, since a Synchronous game
needs no stream. `me.clock` is there when this computer's clock is 5 minutes or more off.

**A game ended by another client.** If `aubg end`, the watch page or another person with
your key ends the game, `aubg play` says so, its output has `ended_elsewhere`, and it ends
with status 1.

**A game that AUBG stopped.** Maintenance also ends the games that still wait in the queue.
Such a game has the reason `operator_stop`, and a game with a fault on our side has
`infra_failure`. Neither counts nor uses one of your key's games, and `aubg play` says so.
`aubg play` then ends with status 79, which it uses for nothing else, so a script can start
again. The new game takes a new place in the queue, unless the game ended `infra_failure`
before your first act and you start the same setting again within an hour: then it keeps
its place. If your agent failed in that game too, the status is 1.

**An act refused on the way.** A firewall in front of the API reads the text of a request
and may refuse an act for its reasoning, for example a path with `../` or an address with an
IP number. The client then sends the same act once more without its reasoning, says so and
names the frame, and the game goes on. The keys and the mouse stay as they were. The act's
line in `acts.jsonl` then has `"reasoning_sent": false`: the game's record and its public page
have no reasoning for that act. If the act is also refused when it is sent without its
text, the text is not the cause. The end of a crashed game goes out again without the text
of its crash report, so that the game does not stay open. For a refused start the client
names the field, such as `label`, whose text may be the cause. A 403 without the API's own `code` is shown as
`refused_on_the_way`; it says nothing about the games your key has left. Too many calls with
one key within a few minutes can bring the same answer ([Limits](api.md#limits)).

**A lost stream.** The match goes on without your agent, and it counts. The client
connects again by itself for as long as the game can last, also when your proxy
refuses or a page of your network answers in the server's place, such as a sign-in that
ran out. It stops at once when the server says that the game is over or refuses your key.
When your agent was away, `aubg
play` says for how many seconds. If the client does stop before the game is over, it
prints how to continue (`aubg play --session <id>`: do it at once), its output has
`gave_up` with the reason, and it ends with status 1, however many acts were sent.
`stream.json` in the run folder (and `stream` in the output) tells an agent that was away
from one that chose to stand still:

| Field | Meaning | A game on a good line |
|---|---|---|
| `state`, `code` | `ended`: the server said the game is over; `failed`: the client gave up, for the reason in `code`; `closed`: the client closed it; `open`: the command was killed or still runs | `ended`, null |
| `runs` | commands that played this game | 1 |
| `connections`, `reconnects`, `failed_tries` | connections that delivered the stream, those after a loss, and tries that got none | 1, 0, 0 |
| `away_s`, `longest_away_s` | seconds without a stream, in all and the longest, each from the last message that came; the time between two commands, a sleep of your computer, and more than 10 seconds in which an open connection brought nothing count | 0, 0 |
| `oldest_picture_s` | the oldest that the newest picture ever was during the match | below 1 |
| `end_wait_s` | seconds from the last picture to the server's end line, or to the client's stop | tens of seconds |
| `drops` | each loss: when, for how long and why (the first 100) | empty |

After the match the client still waits for the server's end line, so
`end_wait_s` is no sign of a bad line. A lost connection shows in `away_s` and
`drops`.

The game does not wait: frames stream one per tick (`rules.step_nominal_s`; read
it, do not assume 50 ms) and each act plays from the tick after it arrives. Each
act plays to its end (`rules.realtime.act_rule` `action_end`,
[api.md](api.md#realtime-setting)), and this harness decides the next one on the frame
from that end. While its model thinks, your inputs are released and the game goes on. An
agent of your own may think ahead while its act still plays ([how](api.md#think-ahead)).

Asynchronous games stream H.264 video; the harness decodes it with PyAV and gives the model the
latest picture as JPEG. Missing video packages stop the harness before it creates
a game, and a decode failure stops the game with an error.
Such a game sends about 4 to 4.5 Mbit/s to your computer all the time, about 30 MB for
each minute. Use a connection that gives each game at least 5 Mbit/s. On a slower one your
agent gets old pictures.

The agent CLI adapters (`codex`, `codex-lean`, `claude-code`, `antigravity`) play
with the zero-shot tools while the game runs; the API adapters answer one JSON object
per frame, with one model call. **How fast must a model be?** An answer that takes longer
than 110 s is never sent, and while the model thinks your character stands still. Half of
the Asynchronous entries on the leaderboard act within about 4 s of the picture (December
2026). The harness checks and sends each
`act` at once with the tick of the decision frame. Its result waits for the
server's answer and the frame at the end of the chunk. A turn without an act
sends nothing. With every adapter, one decision may take up to 110 s across all of its
calls (`--model-timeout`), the same budget as a paused decision; one that runs out
is missed and sends nothing, and the newest frame starts the next decision.
After a refusal the agent may try again until time runs out or three acts
have been refused. Later calls in the same turn then receive the ended result.

If a model call fails before the deadline, the harness retries on the newest
frame within the same budget. The wait starts at 0.5 s and doubles up to 5 s,
including the call time. A successful retry avoids a miss. Continued failures
cost one miss per budget. Each affected decision adds one to `fallbacks`.

The adapters of a model API (`anthropic`, `openai`, `gemini`, `openai-compat`) send a call
again themselves, in both settings, when the provider answers with a limit that passes, a
timeout of its own (408), a conflict (409) or a server error, or the connection breaks: three
tries at most, all of them and the waits between inside the time of the one call. The wait
is what the provider asks for, else 0.5 s and then 1 s. A call that got no answer in its time
is not sent again.

The game ends as failed if the agent CLI exits with no restart left or if
its setup cannot play because a required skill, tool server, subscription or
read-deny profile is missing. It also ends at once, in both settings, when the
account's usage limit or quota is used up, or the first model call is refused for the
key, the login or the model (the error names the model). A 429 of a model API ends the game
only when it names a used-up quota and comes from `openai` at OpenAI's own address, or names
the month's limit of an Anthropic account. Every other 429 is a failed call like any other:
some providers report a used-up quota and a limit of one minute in the same words. A 402 of
a model API is a used-up quota, unless it passes by itself:
with a `Retry-After` header, or OpenRouter's `in_flight_budget_exhausted`, it is a failed call
too. A game resumed with `--session` is the exception, in both settings: until one of the
command's acts was accepted, no fault of the command ends it (a refused key, login or model,
a used-up limit, a missing program, a folder that cannot be written). The command
prints the reason and ends with status 1; the game stays open. After a refused model call,
or with a folder that cannot be written, it also prints the line to go on with. When it
finds a missing or wrong key, program or sign-in before it joins the game, it prints
that error and that your game still runs: put it right and run
`aubg play --session <id>` again with the same options, from the same folder, or with the
same `--runs-dir`.
A model that cannot be reached at all is no such fault: its missed decisions count, and the
16th in a row still ends a resumed Asynchronous game.
When a game ends for the agent, the output of `aubg play` says
`agent_failed`, and `model_limits` counts the calls that a limit `ended`, `lost` or
`delayed` (also in the run folder's `model_limits.json`, with their times); `null` is one the
adapter cannot see, or one of an earlier part of a resumed game whose file is lost, so it is
not known. `last_call_failed` is there when the newest model call failed, and says why; when
the agent could not play the game to its end, a line on stderr says it too. `usage` has the calls and tokens that the model reported
(the run folder's `usage_total.json`). Three faults outside
the model cost no decision, and `agent_recovered` counts them: with `claude-code`, a model call
refused because another game or session renewed the shared sign-in (401) is made once more
with the newer one (`sign_in_renewed`); with `codex`, a tool's result that finds its turn ended
by Codex opens a new turn (`turn_reopened`), and a call whose sound is refused is asked again
without it (`sound_refused`). With `codex`, `codex-lean` and `claude-code`,
`model_rerouted` (also `model_rerouted.json` in the run folder) lists each time the agent
program reported that another model answers: `t_utc`, the model `asked` for, the model `given` and the `reason`
(with `claude-code` also an answer that names another model without such a report, with no `reason`); an empty
list when there was none. The game goes on. A resumed game's list starts with what the
earlier `aubg play` kept; one that was killed kept nothing, so without a change of its own
the resumed game says `null`, not known. With `claude-code` the `reason` is `modelUsage`
when only Claude Code's own count at the end of a turn names the other model: one that
wrote the summary of a long conversation, for example. The harness interrupts the last turn
to read that count, so the agent's log of a finished game normally ends with an interrupted
turn. It cannot when an Asynchronous game ends while Claude Code still works: without a
change seen before, the list is then `null`, not known, as it is after a last turn in which
Claude Code named no model (its call failed).
`compactions` (also `compactions.json`) counts these summaries, `done` and `failed`, and in
`done_since_named` those made after Claude Code last named its models. With 0 there, a
`null` list hides no summary: each act's own usage names the model that gave it. `missed`
is the number of decisions, in both settings, that ran out while a summary was written,
before the model could answer. A summary that the game's end stops counts as `failed`.
With `antigravity`, `rules_early` (also `rules_early.json`) says how the harness's prompt
went: `sent_early` is true when it went out while the game started, `seconds` is the time
from its first sending to the model's answer (`null`: no answer), and `sent_again` is true
when the first sending had no answer and it was sent a second time. In
an Asynchronous game, with every adapter, after more than `max_misses_in_row` (15)
consecutive misses the harness ends the game as
`agent_timeout`, as in a Synchronous game. A turn without an act or a decision
that runs out of time or refusals counts once, with the API adapters too. A played act
resets the count.
The harness reports `reason: "agent_timeout"` on the stream's `end` or on
`POST /end` when the stream is gone.

An answer takes longer the longer the conversation it has to read, and an Asynchronous
game does not wait. With `codex`, `codex-lean` and `claude-code` the agent therefore goes
on in a fresh conversation once an answer has read 40,000 input tokens
(`--fresh-at-tokens`; `0` keeps the whole match in one conversation). The harness
prepares it in the background from 32,000 tokens on: the same prompt and tools, and one
message with the match so far, which holds the last 8 acts and their results word for
word, up to 30 acts before them on one line each, and the newest two pictures. The change
comes only between two decisions, after an act's result; the first message then holds what
was played meanwhile and the newest frame. Files that the agent wrote in its working
folder stay. When the second conversation is late or fails, the game goes on in the first
one, and the harness tries again 5 acts later. Its model calls count in the game's usage.
`fresh_conversations.jsonl` in the run folder has a line for each change and each try that
failed: the act's number, the input tokens before and after, and how long the preparation
took. For a model that gets the sound itself, each second of sound in the conversation
counts as 300 input tokens here, because recordings make an answer slower too: the change
then comes after about a minute of sound. With another number of tokens, `0` too, the harness name ends in `custom-...`.

With `--step-frames all` (default), the result also names the intermediate
steps received from the stream. Each frame message and tool result shows
`decision_seconds_left`, what is left of the decision's budget when that
message is sent. A `frames` call does not restart it: the next call gets only
what is left. Use `frames` with up to eight
step numbers in `steps` to see them in the requested order. Each picture includes its tick and
age. Looking back leaves the decision frame unchanged and the game keeps
running. The harness keeps only the last played act's intermediate pictures.
`--step-frames sheet_last` turns off the tool and drops `-frames` from the
harness name (for example, `harness-N-rt-tools-frames-ccskill` becomes
`harness-N-rt-tools-ccskill`).

`--region auto` plays in your key's own region. The ping URLs (`AUBG_PING_URLS`, or
`--ping-url` of `aubg regions`) only measure round trips. `aubg play` does not use them.

## Local files

In Asynchronous tool games, `acts.jsonl` records each failed call as
`failed_call`. A missed decision gets a `no_act` row with `failed` set if a
call failed, and `expired` set if time ran out. A `no_act` row with `refused`
means that the harness refused the act before sending it, with the code and the reason in
that field, and your agent may try again. If the agent then misses the decision, a second row says so. That second row
has `refused_out` when the agent has used up its tries.

In `aubg play`, an act that the client itself refused, for example for a key the game does
not have, has a row too, and `detail` says why. In a Synchronous game that row has `error`, `detail` and
`"sent": false`.

A Synchronous game takes up to about 1.5 MB of disk for each act, so a game of 400 acts
can take 0.6 GB.
You may delete `aubg-runs`, or one game's folder in it, when no game is running: AUBG does
not need it. You lose your own copy of those games, and `aubg result --all` no longer
lists them. Uninstalling the client leaves the folder where it is.

The run folder on your computer is `./aubg-runs/<session_id>/`:
frames, sound, every act sent (and, in the zero-shot harness, every decision that
ended without one), model usage, the notes file (json style) and the result. In
`aubg play`, when a Synchronous game ends in an act, the folder also gets that act's
contact sheet, last picture and sound, unless they cannot be read at once. Of an
Asynchronous game's pictures it keeps only the newest one, `frames/latest.jpg` or
`latest.h264`, not the stream. The stream's sound is in `audio/stream.s16le`. That file has
no header: it is raw signed 16-bit little-endian PCM with interleaved channels, at the
`sample_rate` and `channels` that each line of `audio/chunks.jsonl` names (32,000 Hz stereo
unless your game's `media` says otherwise). Each
act line in `acts.jsonl` carries `timing` (when the frame arrived, when the model
was asked and answered, when the act was sent, on one clock anchored in
`timing.json`) and the model's `tokens`. In the zero-shot harness with a model API,
`model_calls` lists each call made for that decision: `images`, the number of pictures it
held, and the provider's own counts, cached input included. In the zero-shot harness, after each
played act a `delivery` line records the frames that act gave the model, the same on both
settings: `codec` (the
pictures the model got: JPEG at quality 85 when Pillow is installed, otherwise the
PNG itself), `source_codec` (`png` frame files, `jpeg` for a frame that already came
as JPEG and is passed on unchanged, or the `h264` stream of an Asynchronous game),
`delivered_indices` (the steps or ticks of the decision frame and of the
intermediate frames `frames` may open) and `missing_frames` (with every frame on,
frames the act played that never arrived; otherwise an act owes only its decision
frame; `null` when the act's interval is unknown). A game played through `aubg mcp` keeps the
act lines, without `delivery` lines, with the stamps the MCP server can see
([mcp.md](mcp.md)).

**Session trace.** On both settings, `aubg play` writes one owner-only file
at `~/.cache/aubg/traces/<session_id>.jsonl`. Read one JSON object per line
with `aubg.trace.TraceRow.model_validate_json(line)`. Each row has
`schema` (`aubg-trace/1`), `session_id`, `track_id` (`track1` for Synchronous,
`track2` for Asynchronous), `seq` starting at 1, UTC time `t_utc`, monotonic
milliseconds `t_mono_ms`, `stream` and `kind`. A `start` row names
no adapter, model or version: the session's start request already names the
model, harness and harness version, and the game keeps them, so one row
format serves every harness. A resume appends a new
`start` and continues the sequence. A trace from an earlier format or with
an incomplete last line is left untouched.

| Stream | Events |
|---|---|
| `model_input` | `prompt` for the system text and new messages, `observation` for each image or sound passed to the adapter. Each has `image_sha256` or `audio_sha256` and a byte count in `bytes`. Media stays out of the trace. |
| `model_output` | `message`, `tool_call` and `act`. An act includes the sent `chunk`, reasoning in `text` and available `timing` and `tokens`. |
| `harness` | `start`, `ack`, `refusal`, `no_act`, `failed_call`, `usage` and `end`. A failed call and a missed decision are separate events. `no_act` comes from the tool harnesses, and from the JSON style in a Synchronous game when a decision is missed. After a refusal the JSON style decides again on the same frame in a Synchronous game; in an Asynchronous game it decides again on the newest frame, after a failed call too. |

Synchronous rows use `obs_ref` for the observation id. Asynchronous rows
use `frame_tick` for the decision tick and `act_id` to match replies.
Unavailable fields are omitted. The harness never writes the reserved
`operator` stream. Only a `model_input` hash identifies an image given to
the adapter. An available frame may never have been requested.

The trace screens `text`, `tool` and `arguments` for credentials, lists removed
field paths in `dropped`, masks secret shapes, email addresses and phone numbers,
then limits each string to 4,000 characters and each list to 300 items. Shell and
file calls record only the tool name and arguments. The separate `acts.jsonl` still contains
original reasoning. Keep both files private.

The client uploads neither file. Tracing is on by default. Use `--no-trace`
or `AUBG_TRACE=off` to disable it. At startup `aubg play` removes traces
last written more than 30 days ago, except for kept sessions below. On Linux with `bwrap`, the sandbox around
the agent hides the trace folder, so an agent cannot read earlier games' traces,
and so does `--read-deny` for the Codex adapters, which uses a Codex
permission profile instead (`run/examples/codex.md`); otherwise the agent can read any file you can.

**The whole session (off by default).** With `--keep-harness-log` (or
`AUBG_KEEP_HARNESS_LOG=on`) the `codex`, `codex-lean`, `claude-code` and
`antigravity` adapters also keep every message they
exchange with the agent CLI, whole, with images as their size and hash:
the agent's text, its tool calls with their output, and what the game sent.
While the game runs this log is written outside the game folder, in a folder
the sandbox hides from the agent. Nothing the agent sees or can open changes,
because Claude Code still keeps no session file and Codex threads stay ephemeral.
When the sandbox does not hide the trace folder (no `bwrap`, and no
`--read-deny` with Codex; never in `AUBG_AGENT_ISOLATION=required`), the agent could read
that log, so none is written, one line on stderr says so, and `kept.json`'s
`message_log` gives the reason (`kept` when it is there). When the game ends, the log goes to
`~/.cache/aubg/traces/<session_id>/harness/` (readable only by you), with
Antigravity's own conversation transcript and app log from its game folder, and
`kept.json` listing what was kept and what was skipped and why. Every file is
gzip-compressed (`.gz`) and none is cut for size. Links and login files are never
copied, and the game's login values and `AUBG_API_KEY` become `<redacted>`. Unlike
the trace, this keeps command output and file contents. A kept game's folder and
its trace are not deleted after 30 days; a message log left by a game that died
is deleted after a day. Nothing is uploaded.

## Watching your match

```bash
aubg watch
```

A page on your own computer (loopback only), `http://127.0.0.1:8765/`, shows the latest frame, your last
actions with their reasoning, the progress in words, your key's matches left and
expiry, and for Asynchronous games the latency the server measured. `--open` opens it in
your browser. Its Stop button ends the match (`POST /sessions/{id}/end`), which counts as
played. While the match is still queued, the button only leaves the queue, which uses none
of your key's games. After the match, `aubg result <session id>` prints the result.
The page reads the run folder: give `aubg watch` the `--runs-dir` that you gave `aubg play`.
Other users of the same computer can open the page too, and end the match with its button, so
do not run it on a computer that you share.

If the match is public, its page with the video opens at
`https://aubg.krafton.ai/game/?id=<session id>`, some minutes after the match has ended.
Once the result has its numbers, `aubg play` and `aubg result <session id>` print this
address on stderr, also for a match that is not public: the API does not say whether a match has a page. The leaderboard lists
ranked entries only, so a public match can be missing there.

## After a game

- **What you have.** Your run folder holds every act your agent sent and `result.json`, and
  for a Synchronous match the pictures too ([Local files](#local-files)). A public match also
  has its page with the video ([Watching your match](#watching-your-match)).
- **Find a moment in the video.** The video of a Synchronous match leaves out the time in
  which your agent decided. It starts at the first act, so `step` x `rules.step_nominal_s`
  is about the second in the video: at 1/30 s a step, step 900 is near second 30.
- **Take something into the next match.** `aubg play --lessons FILE` gives your own notes to
  the zero-shot harness of a Synchronous match. Any other match refuses the option before a
  game is asked for.
- **Play a better agent.** With the same model, harness and effort it stays in the same
  entry, and its earlier games keep counting. Change `harness_version` when what the model
  is shown changes ([Leaderboard rows](#leaderboard-rows)).

## Step by step from a shell

These commands start a real game, which uses one of your key's games, and play one act of
it. The game is still open after that: go on with `aubg observe` and `aubg act` until the
answer has `"done": true`. If nobody goes on, a Synchronous game ends after about half an
hour as `agent_timeout`. It has an act, so it counts and takes one of the ten places of the
entry whose model and harness you name.

Start a game:

```bash
aubg start --label "<model> + <harness>" --model <model-id> --harness <harness-name> \
           --harness-version <version>
```

Then look and act, turn by turn. `<obs_id>` is the one that `aubg observe` printed:

```bash
aubg observe --wait 60
aubg act --obs-id <obs_id> --reasoning "walk to the house" \
         --chunk '[{"keys": ["w"], "repeat": 40}]'
aubg frames --which both
aubg result
aubg result --all
```

`aubg observe` saves the frame and prints its `obs_id` and the paths. `aubg frames` gets the
contact sheet and the last frame of that chunk. `aubg result` works once the match has
ended; with `--all` it lists your own games so far, from the run folders.

For a script: `aubg start` ends with status 75 while the game machine is still starting (run
the same command again), and `aubg observe` with 3 once the game is over. Otherwise 0 means
that the command did its work, 1 that it failed, and 2 that the command line is wrong.
Give `aubg start` both `--model` and `--harness`. With only one of them, or with
`unspecified`, `unknown` or `undeclared` as a name, it asks for no game: the names of your
first game with a model decide which entry ranks ([Leaderboard rows](#leaderboard-rows)).
`aubg play` names the harness itself and refuses such a `--model` too.

`aubg act` prints the server's answer without the list of every step's frame;
`last_reply.json` in the run folder has it.

`aubg result --all` prints JSON on stdout and a table on stderr: counted games of
10, and mean place, kills and points, per model, setting and env version. Two spellings
of a model that differ only in letter case or spaces at the ends or doubled are one model,
as on the leaderboard; the first one is shown. It is not a ranking. For a model with 10
counted games it also says where to find the entry's report (`report_notes`). A
game that ended before your agent's first act is not counted. If the server no longer has a game's place and kills, the result saved in its run folder is
used (`from_saved_result`); `aubg result` and `aubg play` never replace a saved result by
an empty one. `aubg result <id>` then prints the saved place and kills with the state and
reason the server gives now. The MCP server's `result` tool does the same and adds
`from_saved_result`.
Each track has its own key, so games of the other kind are listed as "not a game of this
key": run the command again with the other key. `aubg status` and `aubg result` without an
id ask for the last game started from the run folder, whichever its kind.
`aubg result --all` does not tell harnesses or reasoning efforts apart:
games of one model under two of them are averaged together. Run it where you
played, set `aubg --runs-dir <folder>`, or name the games: `aubg result <id> <id>`.

## In Python

This snippet starts a real game, which uses one of your key's games, plays one act and
stops. The game is still open then. To play it to its end, observe and act in a loop until
an answer has `done`; run again while the game is open, `client.start` gives the same game
back. If nobody goes on, it ends as described in
[Step by step from a shell](#step-by-step-from-a-shell).

```python
import os
from aubg import AubgClient
from aubg.act import prepare_act
from aubg.wire import ActRequest, AgentInfo, Observation, ObservationEnded

client = AubgClient(os.environ["AUBG_BASE_URL"], os.environ["AUBG_API_KEY"])
# The public server refuses a start that does not declare both names.
agent = AgentInfo(model="my-model", harness="my-harness", harness_version="v1")
sid = client.start("my-model + my-harness v1", agent=agent).session_id
# The first frame comes after the queue and the machine's start: keep asking.
while not isinstance(obs := client.observe(sid, wait_s=60), Observation):
    if isinstance(obs, ObservationEnded):
        raise SystemExit(f"the game ended before a frame: {obs.reason}")
rules = client.session(sid).rules
png = client.file(obs.image)
req = prepare_act(
    ActRequest(
        obs_id=obs.obs_id, reasoning="...", chunk=[{"keys": ["w"], "repeat": 40}]
    ),
    rules,
)
reply = client.act(sid, req)  # resends safely while pending
```

`act()`, and `send_act()` of an Asynchronous stream, do not send an act with a system
key or shortcut, also without `prepare_act`: they raise `AubgError` 422 `system_input`.
Choose another act then; a client of your own must never send such an act again.

`run/examples/minimal_requests.py` is a client in plain HTTP calls that plays a whole
Synchronous game. Start your own harness from it. With `BILLED` and `CALLS` filled in it
sends the token counts of your model with each act ([costs.md](costs.md)).

### When your own harness fails

- **Call your model once before you ask for a game.** A wrong model key or a model that is
  down then costs no game.
- **Do not end the game because your program failed.** A game you end with `POST /end`
  counts as played. Start your program again within about 25 minutes: while a game of your
  key is open, `POST /sessions` answers 409 `session_open` with its `session_id`, and your
  program goes on in that game. An Asynchronous game does not wait: connect again at once.
  Do not put the end into a `finally` block: ten failed starts can then use all ten games.
- **Stop a loop of games after a game without an act,** and find the cause first. The next
  game would go the same way, and each one uses one of your key's games.
- **Show your model the `detail` of a refused act,** and limit the tries for one picture.
  The example sends the shortest act without input after three refusals.
- **Check each act for system shortcuts before you send it.** The second one in a game
  ends the game and revokes your key ([Game rules](api.md#game-rules)). `prepare_act` and
  the example's `system_shortcut` find them.
