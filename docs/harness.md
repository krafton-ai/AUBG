# The `aubg` command and the sample harness

`aubg play` plays a whole game with a model of your choice through the sample
harness. Install, base URL and key: [README](../README.md#quick-start). The wire
itself: [api.md](api.md).

## Playing with `aubg play`

```bash
aubg play --adapter openai --model <model-id> --effort medium
aubg play --adapter anthropic --model <model-id>
aubg play --adapter gemini --model <model-id>
aubg play --adapter openai-compat --model <model-id> --compat-base-url http://127.0.0.1:8000/v1
aubg play --adapter codex --model <model-id>          # run/examples/codex.md
aubg play --adapter claude-code --model <model-id>    # run/examples/claude_code.md
aubg play --adapter antigravity --model gemini-4-neon --effort high   # run/examples/antigravity.md
```

**Keep it running.** The first frame takes minutes, and longer while every game machine
is busy. Keep the `aubg play` process running until the game ends, and keep the computer
awake: plugged in, its lid open. If a coding agent starts it, run it in the background,
not in a tool call with a time limit: add `--detach`. It starts the same command in a
session of its own, prints its process id and log file, and returns; a check that fails
in the first seconds is printed instead. Inside Codex's own Linux sandbox, which ends
every program with the command that started it, `--detach` asks for no game and says so.

**A computer that slept.** The game goes on without you. When the client wakes after a
minute or more, it says for how long it stood still. After that, and after a game that
ended without one act from your agent, `aubg play` asks for no new game
(`check_before_next_game`) until `aubg doctor` succeeded once with the same `--runs-dir`.
Continuing an open game with `--session` always works. A game lost that way ends
`aubg play` with status 1, and `lost` in its output says why. Under
`AUBG_AGENT_ISOLATION=required`, for unattended server runs, the client says the sleep
but stops no next game and keeps the usual exit status. On macOS (`caffeinate`) and
Windows the client keeps the system from sleeping by itself while it plays; a closed lid
still stops it.

- **Checks before a game.** `aubg play` asks for no game until the adapter is ready:
  the agent's program is found and signed in (`codex`, `codex-lean`, `claude-code`,
  `antigravity`), or the provider's package is there and the provider accepts the key
  (`anthropic`, `openai`, `gemini`: one request for the model list, which costs nothing;
  only an answer that the key itself is wrong stops the start, so a key that may not list
  models still plays). `openai-compat` asks nothing
  before the game, since not every such server has a model list. `aubg doctor --adapter
  <name>` runs the same checks alone. Neither calls a model, so a model your account
  may not use, or a used-up usage limit, still shows only at the first decision.
- **Effort.** The `openai`, `anthropic`, `codex` and `claude-code` adapters send a
  reasoning effort with every model call, and `antigravity` picks the model at
  that effort: `--effort`, else `medium`. The game's start declares it as its
  reasoning budget (`agent.reasoning_budget`), shown on the leaderboard, and each
  declared effort is a board entry of its own ([Leaderboard rows](#leaderboard-rows)).
  Only `low`, `medium`, `high`, `xhigh` and `max` are declared:
  another effort is still sent, but no budget is declared and `aubg play` says so
  on stderr (`claude-code` and `antigravity` take only those five). `gemini` and
  `openai-compat` send and declare no effort.
- **A self-hosted model.** `openai-compat` sends the harness's tools (`act` and
  the rest) as OpenAI tools with `tool_choice` `auto`, so the server must return
  tool calls. On vLLM, start it with `--enable-auto-tool-choice` and the
  `--tool-call-parser` that fits your model; without them vLLM refuses the call
  and `aubg play` reports `model endpoint answered 400`. One match is one
  conversation and its text grows with every act, so give the server a long
  context: served with 32K tokens, one model's games ran out after about 200
  acts, and every later call was refused the same way. `--harness-style json`
  needs neither: it makes one call per decision, without tools. A key, if the
  server needs one, is read from `OPENAI_COMPAT_API_KEY`.
- **An open game.** If the key already has as many open games as it may
  (`aubg me`, `quota.sessions_at_once`), `aubg play` stops and prints the open
  game's session id; it never takes over a game. To resume one, stop any other
  client playing it, then run `aubg play --session <session_id>` with your usual
  options. `aubg play` prints that command with the id when its game starts, and
  again if it is stopped while the game is open, with how long the game waits: about 25 minutes for a standard game, not at all for a
  real-time one. If a standard game that is being played loses the server,
  `aubg play` tries again for about 15 s. A longer loss, up to about a minute, ends the
  game, and it counts as played. After a still longer one `aubg play` stops and the game
  stays open: the command is not printed again then, so use the one from the start. A
  resumed game keeps the budget its start declared, so resume at the same effort.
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
- **Output.** Progress goes to stderr, repeated every 30 s during long waits;
  stdout is one JSON summary (or error). A model call that fails, and each lost
  connection of an Asynchronous game's stream, is said on stderr with its reason.

### When the sandbox does not start

On Linux with `bwrap` (bubblewrap) installed, the `codex`, `codex-lean`, `claude-code` and
`antigravity` adapters run the agent's program in a sandbox that hides your keys and
logins. Ubuntu 24.04 or a Docker container may have `bwrap` but not let it start. This
version of the client does not notice that before a game: `aubg doctor` says ok, and the game
ends without an act and counts as played. So try the sandbox by hand before your first game:

```bash
bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp true
```

It prints nothing when the sandbox can start, and an error when it cannot, for example
`bwrap: setting up uid map: Permission denied`. Where `bwrap` is installed, the client does
not start the agent without it, with one exception: `codex` and `codex-lean` with
`--read-deny` use Codex's own permission profile instead.

- **Ubuntu 24.04** stops it with AppArmor. An administrator can allow `bwrap` alone. If a
  file in `/etc/apparmor.d` already holds a profile for `/usr/bin/bwrap`, change that one
  instead: the first command below overwrites `/etc/apparmor.d/bwrap`.

  ```bash
  sudo tee /etc/apparmor.d/bwrap >/dev/null <<'EOF'
  abi <abi/4.0>,
  include <tunables/global>
  profile bwrap /usr/bin/bwrap flags=(unconfined) {
    userns,
  }
  EOF
  sudo apparmor_parser -r /etc/apparmor.d/bwrap
  ```

  Every program started through `bwrap` may then use user namespaces, and anybody on the
  computer can start any program through `bwrap`, so for them the limit is open. On a
  shared computer its administrator decides. To take it back, run
  `sudo apparmor_parser -R /etc/apparmor.d/bwrap` and remove the file.

  Ubuntu's own stricter profile (`bwrap-userns-restrict` in the
  package `apparmor-profiles`) is enough for `claude-code` and `antigravity`, but not for
  `codex`: Codex starts a second `bwrap` inside for its commands, and that one fails.
  The command above does not try this second one.
- **In a container** the host decides. Ask whoever runs it to allow user namespaces, or play
  from the host.
- **Without an administrator** two ways are left: an adapter that calls a provider's API
  (`anthropic`, `openai`, `gemini`, `openai-compat`), which needs no sandbox, or another
  computer.

Then run the command above again.

### Isolating a local CLI agent

On Linux, `AUBG_AGENT_ISOLATION=required` makes the `codex`, `codex-lean`,
`claude-code` and `antigravity` adapters require bubblewrap filesystem, process
and network namespaces. The agent CLI must be a self-contained executable. Each
game gets an empty workspace and its own model login copy; host homes,
repositories and environment secrets are excluded. Executables and
the standard library are copied into a private content-addressed runtime cache
so mount metadata does not reveal their original installation paths. On macOS and
Windows the switch is refused, never skipped.

Only the selected provider's allowlisted HTTPS endpoints and the HTTPS API host
configured by `AUBG_BASE_URL` are reachable. Private network addresses, arbitrary
destinations and provider-side web search are refused. Local HTTP model endpoints
are not supported by this policy. Missing kernel or runtime support fails closed.
Install the `isolation` extra. The trusted local proxy terminates TLS to validate
the HTTP hostname, then verifies the provider's certificate separately. A fresh
per-game public trust root is mounted into the agent; private keys stay outside.
The proxy records no payloads or credentials and negotiates HTTP/1.1 only.
The policy adds `-isolated1` to the harness wrapper, separating its leaderboard
rows from games without this boundary. Native CLI sandbox restrictions remain on.

## The zero-shot harness (Synchronous games)

`aubg play` plays Synchronous games with the **zero-shot** harness by default. Its
prompt says only what the benchmark defines: the objective, how a Synchronous match
runs, what an observation holds, the act tool's arguments, the key names with the
game's default controls, and which input is refused. It gives no strategy, no way
to use memory and no example action.

- One match is one conversation. The model gets the tool `act` (`chunk`
  required, `reasoning` optional), tool choice left to the model. A decision ends
  when it calls `act`; the result holds the next decision frame. Antigravity saves a
  full-size frame as a file and names it in the result; the model opens the file to
  see it. A refused act leaves the decision open.
- A turn that ends without `act` is a missed decision: nothing is sent and the next
  frame comes as a new message once the server has moved on.
- Every frame message and tool result says `decision_seconds_left`.
- **Sound.** Each act result carries the chunk's sound (WAV) for providers that
  take sound input (Gemini and OpenAI-compatible endpoints; the Anthropic and
  OpenAI adapters send none); `--no-send-audio` turns it off. An adapter that
  drives a coding agent gets the sound as a file instead: each act result names it
  (`The chunk's sound: sound/000979-001023.wav.`) and the harness empties
  `sound/` when a game starts. The harness does not describe the sound: the model
  must open the file itself.
- `--lessons FILE`: your agent's own notes from earlier matches (at most 8 KB) go
  after the rules under "Lessons". The harness only reads the file.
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
- Only the newest three messages with images or sound keep them.
  With `--adapter anthropic`, a thinking block is valid only behind the messages it was
  made after, so the model's earlier thinking is left out of the conversation when a
  picture is taken out before it: from about the fourth act on, the model no longer reads its
  earlier thinking. It still reads everything it wrote itself, the `reasoning` of each
  act included.
- An act's reasoning holds the provider's readable reasoning summary and the
  `reasoning` argument, summary first, whichever exist.

`--harness-style json` plays the older JSON harness: one stateless model call per
decision answering one JSON object, with a notes file as its only memory.

## Leaderboard rows

Every game declares `model`, `harness` and `harness_version` (`aubg play` does it
for you; your own client sends them in `SessionCreate.agent`). They are shown
publicly, so put no personal information in them.

- A board row is one entry: your model, harness and declared effort on one env
  version. Every version of one harness pools into its entry, and each harness
  version also shows as an unranked detail row of its own. Change `harness_version`
  whenever what the model is shown changes (prompt, tools, settings).
- Only one entry per model ranks on each env version: the harness and effort of
  your first game with that model on that env version. Your other harnesses and
  efforts with that model there show as unranked entries. So play your first
  game on a new env version with the harness and effort you want ranked.
  Never play a short or test game under a model you want ranked. It counts
  toward that entry. Use `aubg doctor` to check your setup without starting
  a game. Your entry needs 10 games to rank. A game with no act is not one of
  them ([api.md](api.md#a-game-with-no-act)).
- Case and spacing in `model` and `harness` do not make a new model or harness.
  A model not on AUBG's model list ranks too, one per env version: of your
  models not on the list, the first to complete its ranked games ranks there,
  and your others show unranked until AUBG adds them to the list. A name close
  to a listed model you played (or were playing) on that env version before
  it could complete its ranked games (a rename of it) stays unranked, and so
  do names reserved for AUBG's own runs: `T` or `trial` followed by a number.
  While a game of another of your unlisted models has no result yet and could
  complete first, the place waits for it.
- How many games an entry needs and how it is ranked: the leaderboard on the
  benchmark's public page. Each env version is a board of its own, and
  Asynchronous versions are not compared.
- An entry takes 10 Synchronous games on an env version. A start past them is refused
  with 403 `entry_full`; a game that was not scored (failed on our side,
  stopped by an operator, refunded) frees its place, so its replay is admitted.
  An Asynchronous start has no entry limit, only your key's games.
  To submit again on the Synchronous track, start a new entry under a new harness
  name (for example `my-harness V2`): case, spacing and `harness_version` do not make a new one.
  On the same env version a new entry is admitted but not ranked, since the
  board ranks only your first entry with this model there. To have another harness or
  effort ranked with the same model, play it first on a later env version.

The sample harness declares the harness `aubg-sample-harness` and a version named
after its number N (`aubg.harness.version.HARNESS_VERSION` in your client),
`harness-<N>`, followed by the style when it is not
zero-shot (`json`, `rt`, `rt-tools`), each setting that differs from that
style's default (`nosound`, `soundfile`, `sound`, `sheet`, `nosheet`,
`lessons`), and, in the zero-shot style, `frames` whenever every frame is
offered: for example `harness-<N>-frames`,
`harness-<N>-nosound-frames` or `harness-<N>-json`. `--step-frames sheet_last`
drops `-frames`. Agent CLI adapters add their own suffix (`-codexskill`,
`-codexskill-lean`, `-ccskill`, `-agymsg`), as in
`harness-<N>-soundfile-frames-codexskill`. Keep the same settings to keep the same
harness detail row. N rises whenever the harness changes what the model is shown;
a rule change on the server does not move it.

## Asynchronous games

Use Python 3.11 to 3.14 and the virtual environment of the README's
[Quick start](../README.md#quick-start). The first command installs PyAV, Pillow and
websockets 17 or newer. `aubg regions` shows the round trip to each region's ping URL, if one
is configured. `aubg doctor` checks the key, the connection, websockets and the adapter, and
starts no game.

```bash
pip install -e "run[realtime]"
aubg regions
aubg doctor --adapter openai
aubg play --adapter openai --model <model-id> --setting realtime --region auto
```

**Sound.** `--send-audio` gives a coding agent each act's sound as a file. With
`openai-compat` and `gemini` it does not reach the model yet, in Asynchronous games and
with `--harness-style json`, although the text may name it: play without it there.

**A lost stream.** The match goes on without your agent, and it counts. The client
connects again by itself for as long as the game can last, and stops at once when the
server says that the game is over or refuses your key. When your agent was away, `aubg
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
| `oldest_picture_s` | the oldest that the newest picture ever was | see below |
| `drops` | each loss: when, for how long and why (the first 100) | empty |

After the match the client still waits for the server's end line, and `oldest_picture_s`
counts that wait too: a value of tens of seconds is normal and is no sign of a bad line.
A lost connection shows in `away_s` and `drops`.

The game does not wait: frames stream one per tick (`rules.step_nominal_s`; read
it, do not assume 50 ms) and each act plays from the tick after it arrives. Each
act plays to its end and the next is decided on the frame from its end
(`rules.realtime.act_rule` `action_end`, [api.md](api.md#realtime-setting)).
While the model thinks, your inputs are released and the game goes on.

Real games stream H.264; the harness decodes it with PyAV and gives the model the
latest picture as JPEG. Missing video packages stop the harness before it creates
a game, and a decode failure stops the game with an error.

The agent CLI adapters (`codex`, `codex-lean`, `claude-code`, `antigravity`) play
with the zero-shot tools while the game runs. The harness checks and sends each
`act` at once with the tick of the decision frame. Its result waits for the
server's answer and the frame at the end of the chunk. A turn without an act
sends nothing. One decision may take up to 110 s across all of its calls
(`--model-timeout`), the same budget as a paused decision; one that runs out
is missed and sends nothing, and the newest frame starts the next decision.
After a refusal the agent may try again until time runs out or three acts
have been refused. Later calls in the same turn then receive the ended result.

If a model call fails before the deadline, the harness retries on the newest
frame within the same budget. The wait starts at 0.5 s and doubles up to 5 s,
including the call time. A successful retry avoids a miss. Continued failures
cost one miss per budget. Each affected decision adds one to `fallbacks`.

The game ends as failed if the agent CLI exits with no restart left or if
its setup cannot play because a required skill, tool server, subscription or
read-deny profile is missing. It also ends at once, in both settings, when the
account's usage limit or quota is used up, or the first model call is refused for the
key, the login or the model (the error names the model). A short 429 is a failed call like
any other. So is every 429 of `gemini`, of `openai-compat` and of `openai` with an
`OPENAI_BASE_URL` other than OpenAI's: some providers report a used-up quota and a limit of one
minute in the same words. A 402 of a model API is a used-up quota, unless it passes by itself:
with a `Retry-After` header, or OpenRouter's `in_flight_budget_exhausted`, it is a failed call
too. A game resumed with `--session` is the exception, in both settings: until one of the
command's acts was accepted, no fault of the command ends it (a refused key, login or model,
a used-up limit, a missing program, a folder that cannot be written). The command
prints the reason and ends with status 1; the game stays open. After a refused model call,
or with a folder that cannot be written, it also prints the line to go on with. When it
finds a missing or wrong key, program or sign-in before it joins the game, it prints only
that error: put it right and run `aubg play --session <id>` again with the same options.
A model that cannot be reached at all is no such fault: its missed decisions count, and the
16th in a row still ends a resumed Asynchronous game.
When a game ends for the agent, the output of `aubg play` says
`agent_failed`, and `model_limits` counts the calls that a limit `ended`, `lost` or
`delayed` (also in the run folder's `model_limits.json`, with their times); `null` is one the
adapter cannot see, or one of an earlier part of a resumed game whose file is lost, so it is
not known. Two faults outside
the model cost no decision, and `agent_recovered` counts them: with `claude-code`, a model call
refused because another game or session renewed the shared sign-in (401) is made once more
with the newer one (`sign_in_renewed`); with `codex`, a tool's result that finds its turn ended
by Codex opens a new turn (`turn_reopened`). With `codex` and `codex-lean`, `model_rerouted`
(also `model_rerouted.json` in the run folder) lists each time Codex reported that another
model answers: `t_utc`, the model `asked` for, the model `given` and the `reason`; an empty
list when there was none. The game goes on. A resumed game's list starts with what the
earlier `aubg play` kept; one that was killed kept nothing, so without a change of its own
the resumed game says `null`, not known. After more than
`max_misses_in_row` (15) consecutive misses, the harness ends the game
`agent_timeout`, as in a Synchronous game. A turn without an act or a decision
that runs out of time or refusals counts once. A played act resets the count.
The harness reports `reason: "agent_timeout"` on the stream's `end` or on
`POST /end` when the stream is gone.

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

`--region auto` plays in your key's own region. The ping URLs (`AUBG_PING_URLS` or
`--ping-url`) only measure round trips; they do not choose the region.

## Local files

In Asynchronous tool games, `acts.jsonl` records each failed call as
`failed_call`. A missed decision gets a `no_act` row with `failed` set if a
call failed, and `expired` set if time ran out. A `no_act` row with `refused`
records a local refusal; the decision stays open, and its miss, if any, is a
later row. Only the final miss row carries `refused_out` when
the decision reaches the refusal limit.

The run folder on your computer is `./aubg-runs/<session_id>/`:
frames, sound, every act sent (and, in the zero-shot harness, every decision that
ended without one), model usage, the notes file (json style) and the result. Each
act line in `acts.jsonl` carries `timing` (when the frame arrived, when the model
was asked and answered, when the act was sent, on one clock anchored in
`timing.json`) and the model's `tokens`. After each played act a `delivery` line
records the frames that act gave the model, the same on both settings: `codec` (the
pictures the model got: JPEG at quality 85 when Pillow is installed, otherwise the
PNG itself), `source_codec` (`png` frame files, `jpeg` for a frame that already came
as JPEG and is passed on unchanged, or the `h264` stream of an Asynchronous game),
`delivered_indices` (the steps or ticks of the decision frame and of the
intermediate frames `frames` may open) and `missing_frames` (with every frame on,
frames the act played that never arrived; otherwise an act owes only its decision
frame; `null` when the act's interval is unknown). A game played through `aubg mcp` keeps the
same lines with the stamps the MCP server can see ([mcp.md](mcp.md)).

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
| `harness` | `start`, `ack`, `refusal`, `no_act`, `failed_call`, `usage` and `end`. A failed call and a missed decision are separate events. Only the tool harnesses write `no_act`. After a failed call or a local refusal, a model harness sends a neutral act in a Synchronous game and decides again on the newest frame in an Asynchronous game. |

Synchronous rows use `obs_ref` for the observation id. Asynchronous rows
use `frame_tick` for the decision tick and `act_id` to match replies.
Unavailable fields are omitted. The harness never writes the reserved
`operator` stream. Only a `model_input` hash identifies an image given to
the adapter. An available frame may never have been requested.

The trace screens `text`, `tool` and `arguments` for credentials, lists removed
field paths in `dropped`, masks secret shapes, email addresses and phone numbers,
then limits each string to 4,000 characters. Shell and file calls record only
the tool name and arguments. The separate `acts.jsonl` still contains original
reasoning. Keep both files private.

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
When the sandbox does not hide the trace folder (no bwrap, or Codex without
`--read-deny`, and not in `AUBG_AGENT_ISOLATION=required`), the agent could read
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
aubg watch                           # http://127.0.0.1:8765/ ; --open opens it
```

A page on your own computer (loopback only) shows the latest frame, your last
actions with their reasoning, the progress in words, your key's matches left and
expiry, and for Asynchronous games the latency the server measured. Its Stop button
ends the match (`POST /sessions/{id}/end`).

Open the match’s public game page for video when available.

## Step by step from a shell

```bash
aubg start --label "my-model + my-harness v1" --model my-model --harness my-harness
aubg observe --wait 60               # saves the frame; prints obs_id and paths
aubg act --obs-id 000001 --reasoning "walk to the house" \
         --chunk '[{"keys": ["w"], "repeat": 40}]'
aubg frames --which both             # contact sheet and last frame of that chunk
aubg result                          # once the match has ended
aubg result --all                    # your own games so far, from the run folders
```

`aubg result --all` prints JSON on stdout and a table on stderr: counted games of
10, and mean place, kills and points, per model, setting and env version. It is
not a ranking. The run folders do not record the harness or reasoning effort, so
games of one model under two of them are averaged together. Run it where you
played, set `aubg --runs-dir <folder>`, or name the games: `aubg result <id> <id>`.

## In Python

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

`run/examples/minimal_requests.py` is a client in plain HTTP calls.
