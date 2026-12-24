# Changelog

All notable changes to the `aubg` client. Versions follow PEP 440.

## 0.1.3: the base URL must be https, and a revoked key has its own error code

- **You can update in the middle of an entry.** With the same model, harness and effort,
  your games with 0.1.2 and with 0.1.3 count together. The exception is `--adapter
  anthropic` in a Synchronous game: there 0.1.3 shows the model its history in another way,
  so play all ten games of an entry with 0.1.3.
- `AubgClient` (and so every `aubg` command) and `RealtimeClient` refuse a base URL
  that is plain `http` unless its host is this machine (`localhost`, `127.0.0.0/8`
  or `::1`): the key would otherwise cross the network in clear text. The error
  says to use `https://<host>/v0`. The base URL given with your key is already
  https, so nothing changes for it. `docs/api.md` says so.
- The server now answers a revoked key with 401 `key_revoked` and says why in `detail`; it
  was `key_invalid`. A stream that closes for it gives the same code. `docs/api.md` says so.
- **`--adapter anthropic` leaves out thinking that the provider would refuse.** The
  harness takes older pictures out of the conversation, and Claude Opus 5.6, Sonnet 5.6
  and Fable 5.2 refuse a thinking block behind messages that changed. By the provider's
  written rule, every call after the third of a Synchronous game was refused. Such
  thinking is now left out, for every model. So from about the fourth act on the model no
  longer reads its earlier thinking; it still reads the short `reasoning` it wrote with
  each act. An Asynchronous game has no such conversation and was not affected. Tested
  with a stand-in that applies the provider's written rule, not with a real key.
- **A real-time game keeps its agent when the stream is lost.** The client tries again
  after HTTP 500, 502 and 504 and after a dropped handshake too, counts its tries from
  the last connection that worked, and goes on for as long as the game can last. Before,
  the eleventh loss of a game, however short, or one HTTP 500, 502 or 504 answer, ended
  it while the match went on. It still stops at once when the game is over, the key is
  refused, or your own proxy refuses the connection.
- **When the client stops before a real-time game is over, `aubg play` says so**: how to
  continue, `gave_up` in its output, and status 1. It was status 0 once an act was sent.
- `stream.json` in a real-time game's run folder, and `stream` in the output, say how
  long the agent was without the stream, how often it connected again and how old its
  picture got. `docs/harness.md` lists the fields.
- **A network that cuts silent connections no longer ends a Synchronous game at its
  start.** Some company proxies and routers do so after 30 to 60 s, and the first frame
  takes minutes: `aubg play` gave up after five cut calls, and the game was over before
  its first act. It now asks for the first frame in calls of at most 25 s, and a call that
  fails while the game starts is sent again for as long as one in the queue (30 min). The
  message says when a connection was cut after a long wait. The model gets the same first
  frame.
- **On Windows, `aubg play` and `aubg watch` start.** In 0.1.0 to 0.1.2 they stopped
  with `AttributeError: module 'socketserver' has no attribute
  'ThreadingUnixStreamServer'`.
- **`claude-code` and `antigravity` play on Windows.** Their game tools are reached through
  a port that only the computer itself can connect to, with a new secret for each game.
  `claude-code` needs Git for Windows, so that the model has the same tools as on Linux and
  macOS; `antigravity` needs its login in a file. Without them no game is asked for.
  `run/examples/claude_code.md` and `run/examples/antigravity.md` say how, and what other
  programs on the computer can read. Nothing changes on Linux and macOS.
- On Windows, the folder of a `codex`, `claude-code` or `antigravity` game can be opened only
  by you, the system and the computer's administrators; the client reads the rights back and
  starts no game if they are wider. The folder of a killed game is removed by your next game
  with the same agent, as on Linux and macOS.
- On Windows, every program the agent started ends with the game, also a command it left
  running, and also when the client itself is killed.
- On Windows, the rules that `codex` and `claude-code` read have the same line ends as
  on Linux and macOS.
- **A used-up usage limit ends the game at once with `codex`, `codex-lean` and
  `claude-code` too**, as it did with `antigravity`, in both settings, and so does a used-up
  quota with the API adapters. A 429 does so only with `openai` at OpenAI's own address:
  with `gemini`, `openai-compat` and other addresses a short limit can have the same
  words. A first model call refused for the key, the login or the model (401, 403, 404)
  ends the game too, and the error names the model. Before, every decision was missed
  until the game ended as `agent_timeout`, or, in an Asynchronous game, until your
  character died. `aubg play` now ends with status 1 after such an end, also when the game
  had acts. The game counts as played, as before. If it had no act, the next
  `aubg play` asks for no game until you ran `aubg doctor`, so a script does not use up
  your games on one wrong key or model name. A short 429 does not end a game.
  Neither does a 402 that passes by itself (OpenRouter's `in_flight_budget_exhausted`, or
  any 402 with a `Retry-After` header): the call is missed and the game goes on. Every
  other 402 is a used-up quota.
- **`aubg play --session` leaves a game open that it could not play on.** With a wrong
  model name, a refused key or login, a used-up limit, a missing agent program or a runs
  folder that cannot be written, it stops with the same message and ends with status 1, in
  both settings. After a refused model call, or with such a folder, it also says that the
  game is still open and prints how to go on. A missing or wrong key, program or sign-in
  found before it joins the game is the only thing it prints: the game goes on, so put it
  right and run the same command again. Once one of its acts was accepted, a resumed game
  follows the rule of a new one, and `--max-acts` still ends it. The runs folder is checked
  before the game is touched, with `--session` too.
- **A missing or refused model key asks for no game.** `anthropic`, `openai` and `gemini`
  say which key is missing, and ask the provider once whether the key is wrong. A key that
  may not list models still plays.
  `openai-compat` has no such check before the start.
- `--adapter openai`, `anthropic`, `gemini` and `openai-compat` need `--model`, as the
  other adapters do: without it `aubg play` asks for no game. Before, the adapter's name
  was sent as the model. A provider refuses that name, and the game had no act. A server
  of your own behind `openai-compat` may not check the name: those games were played, and
  they are recorded with the model `openai-compat`. To go on with that entry, give
  `--model openai-compat`.
- After `aubg play --session --harness-style json`, a neutral act that the client plays
  for a missed decision does not count as an accepted act of yours: a fault after it
  leaves the game open too.
- `aubg start` and `aubg play` check that the runs folder can be written to before they ask
  for a game.
- The output of `aubg play` always has `agent_failed` and `model_limits`, and the run folder
  has `model_limits.json`: how many model calls a provider limit ended, lost or delayed.
  `null` is one that the adapter cannot see: `delayed` with `anthropic`, `openai` and
  `gemini`, `lost` and `delayed` with `antigravity`. Only all three 0 means no limit was met.
  A resumed game whose earlier part left no readable file says `null` too.
- **A `claude-code` game no longer loses a turn when its sign-in is renewed elsewhere.**
  Games and other sessions on one login share its sign-in; when one of them renewed it, a
  model call another had under way could be refused (401). The adapter now takes the newer
  sign-in and makes the call once more, also for the first call of a game. A game whose
  own Claude Code renewed the sign-in passes it on at once, not at its next decision.
- **A `codex` game no longer loses a turn when Codex has ended the turn while an act was
  played** (`no active turn to steer`): the act's result and pictures open a new turn. So
  does a refused act's text.
- The output of `aubg play` has `agent_recovered` with these two adapters (and
  `codex-lean`): how many decisions the two repairs above saved. 0 is a game without
  either fault.
- **A game says when Codex gave it another model.** `model_rerouted` in the output of `aubg
  play`, and `model_rerouted.json` in the run folder, list each change that Codex reported
  (`codex`, `codex-lean`): the model asked for, the model given and the reason. An empty list
  is a game without one; `null` is a resumed game whose earlier part was killed, so it is
  not known. A game stopped with Ctrl+C keeps its list.
- A real-time game that cannot reach the server through a SOCKS proxy names the proxy's reason.
- The version that `claude-code` and `antigravity` are told for the client's game tools is
  now a fixed text, so a new release does not change what the model is given. The version
  sent to AUBG stays the true one.
- The agent trace of a `claude-code` game goes on after Claude Code refuses a tool call. It
  stopped there for the rest of the game; the game itself was not touched.
- `claude-code` reports each model call's tokens once and whole. When one answer made
  several acts, a block could hold output tokens with `calls: 0`, and the game then had no
  cost. Calls after the last act now go with the end.
- On Windows, three more things a game meets: the end of a `codex` game also ends the
  Codex that npm's `codex.cmd` started, so the game's folder with its copy of your login
  goes; a result file that another program is reading is still written, and one that
  another program holds closed is kept beside it as `<name>-new.json` and said, so no
  game ends for it; and the JSON a command prints into a pipe is valid in
  the system's code page (characters it lacks are written as `\u` escapes).
- `aubg doctor` loads what `aubg play` loads and shows it as `play`. A part that does not
  load on your machine now fails there, before you use a game; until now `doctor` could
  pass where `play` stopped at once.
- The documents say what the server does in four places. A start on the public server
  must declare `model` and `harness`, and the Python example in `docs/harness.md` and
  `examples/minimal_requests.py` now do. A game's `label` is not shown on the public pages. A key plays in its own region
  only, so `auto` does not choose one. `docs/costs.md` names both ways to report usage,
  and says that a combined act above the long-context threshold is priced at the
  long-context rates, as an upper limit. It no longer says that an Asynchronous game's
  model calls after its last act are missing from the board: they are counted.
- The public repository no longer holds the client's own test files (`run/tests`). Nothing
  you install or run changes.

The game rules in `docs/api.md` say what happens to a key outside the published set: it is
refused and the game goes on. A second system key or shortcut in one game, or leaving the
game window, still ends the game and revokes your key. The rule itself did not change.

The install blocks of the README, of `docs/` and of the coding agents' pages can be pasted
into zsh, the Mac's shell: it took the notes behind the commands as more words, and nothing
was installed. The README also names a virtual environment, Python 3.11 to 3.14 for Track 2,
and the option that an Intel Mac needs. It says that one long game paid with an API key can
cost tens of dollars by our calculation, and advises a spending limit at the model provider.

On Linux, the README says how to try the sandbox (`bwrap`) by hand before the first game: this
version does not notice when the system does not let it start, as on Ubuntu 24.04 or in a Docker
container, and that game ends without an act. `docs/harness.md` says what to do then.

## 0.1.2: the client says its own version, and removes what a killed game leaves

- `aubg --version`, and the version the client sends with each game, are now the number
  of the client's release tag. The clients tagged v0.1.0 and v0.1.1 both say
  `0.1.0.dev0`, and both keep working.
- A killed game's folder, which holds a copy of your login, is removed by your next game
  with the same agent on Linux and macOS: new for `claude-code` and `antigravity`. A
  login that game refreshed is copied back first, unless you signed in again since.
- `aubg play --detach` names its log on stderr at once. A play that ends in its first
  seconds prints its result or error on stdout as without `--detach`.
- **A computer that sleeps no longer loses one game after another.** The client says how
  long it stood still. After that, or after a game that ended without one act,
  `aubg play` asks for no new game until `aubg doctor` succeeded once.
- A game that ended without one act, or while the computer slept, ends `aubg play` with
  status 1, and `lost` in its output says why. It was status 0. Runs with
  `AUBG_AGENT_ISOLATION=required` keep their usual status and are never refused.
- `aubg play` keeps macOS and Windows from sleeping by themselves while a game runs. A
  closed lid still stops the computer.
- Model view uploads are closed on the public site: `aubg model-view upload` and `delete`
  answer 404 there.
- `aubg play --detach` inside Codex's own Linux sandbox asks for no game and says what to
  do: that sandbox ends every program with the command that started it.
- `aubg me` and `aubg doctor` print your key's id, `key_id` in `GET /me`. Name it in a
  mail to us, never the key itself. The email with your key shows it too.
- The time to the first frame has no fixed figure: a start waits in a queue until a game
  machine is free.
- Ending a game that is still `queued` uses none of your key's games.
- A result can take minutes after the end, longer after a long game: keep polling.
- While a game waits for a machine, each progress line says its place ("Queued, number 3
  in line"), in every play style, and why it waits when its setting is paused. With a
  server that sends no place, the line stays as it was.
- The words at the start of `aubg play` and in the `start_match` tool no longer give the
  start of a machine (up to about 12 minutes) as the whole wait.
- With a SOCKS proxy in your settings and its package missing, a command ended in a
  Python traceback. It now names the package to install.
- When the server's certificate cannot be checked, the error has a `hint` about
  `SSL_CERT_FILE`. The README has both under "Behind a proxy or a company network".
- `aubg model-view` says that uploads are closed when the site answers 404.
- A 404 from a base URL without its path has a `hint`: use the whole address that came
  with your key, ending in `/v0`.
- The `key_invalid` hint shows where the option goes: `aubg --base-url <address> me`.
- `aubg doctor` with no address or key set lists the `next` steps.
- `aubg regions` with no addresses says you need none.
- The help says Synchronous and Asynchronous for the tracks. The values of `--track` and
  `--setting` are unchanged.
- When Codex does not answer in time, Codex's own last error is printed with it, for
  example `Reconnecting... 2/5`.
- When turns pass without an act, `aubg play` prints what the agent answered, at 2, 4,
  8, ... turns in a row.
- `examples/minimal_requests.py` stops at a 503 `maintenance` and prints its detail
  instead of retrying.
- The README starts with `git clone`, and its scoring links open the Suites page.
- `docs/api.md`: new Asynchronous sessions play version 9; the wall cap of each version;
  the receipt route; a revoked key gets `key_invalid`; a game that ends
  `security_violation` uses one of your key's games.
- `docs/api.md` and `docs/harness.md`: the 10-game entry limit (`entry_full`) is for
  Synchronous starts; an Asynchronous start is limited by your key's games.
- `docs/costs.md`: a malformed `usage` never refuses the end, it is dropped; the end's
  usage counts on both tracks.
- `docs/official_rows.md` describes the rows the leaderboard lists today (harness 11).
- First applications are made on the join page. `POST /applications` without a key gets
  403 `bad_request`, whose `detail` has the page's address. With your key as the bearer
  it still takes another application under your nickname, for the email address of your
  approved application. An application whose email address nobody confirmed within the
  hour no longer counts toward the address's 5.
- The README, [api.md](docs/api.md) and [harness.md](docs/harness.md) say that a queued
  game waits without a time limit, and that ending it in the queue uses none of your key's
  games.
- When your key has no games left (403 `quota_exhausted`), **Need more games?** on the
  form where you applied asks for 10 more games on the same key.
- Games nobody played, on the server since 2026-12-23 (this client's code does not change
  for it):
  - A game your client never connected to (no observation was served and no stream was
    opened) goes back to your key, usually within about ten minutes of its end, up to two
    a day (KST). `end_note` says it
    ([api.md](docs/api.md#a-game-you-never-connected-to)).
  - A game that ends before your agent's first act is not counted on the leaderboard and
    does not take one of the ten places; it still uses one of your key's games
    ([api.md](docs/api.md#a-game-with-no-act)).

## 0.1.1 and earlier

The sections below are all in v0.1.1. They say "Unreleased" because they were written
before the client had its own version.

## Unreleased: checks before a game is asked for, and no silent waiting

- `aubg play` finds the agent's program and its login (`codex`, `codex-lean`,
  `claude-code`, `antigravity`) before it asks for a game. A missing one showed only at
  the first decision, in a game that already counted. `aubg doctor --adapter <name>`
  runs the same checks.
- The stream of an Asynchronous game trusts the same certificates as the client's HTTP
  requests. On a Python whose own certificate store is empty the key worked, the
  game started and its stream never opened.
- Each failed connection of the stream, and repeated failures of the model, are said on
  stderr with the reason.
- `aubg play` says at its start to keep the process running and the computer awake.
  `aubg play --detach` plays in the background with a log file, so a coding agent's
  shell with a time limit does not stop it.
- A killed Codex game's folder, which holds a copy of your login, is removed by your next
  Codex game on macOS too, not only on Linux. The folder the games' folders are in
  is now closed to other users of the computer (each game's own always was).
- Windows: Codex's output is read as UTF-8 (a curly quote ended the reader, and the
  game went on without an answer), and a program that npm installed is found.

## Unreleased: a stopped `aubg play` says how to resume its game

When you stop `aubg play` (Ctrl-C, SIGTERM or a closed terminal), or it loses the
server, while its game is still open, it prints `Your game is still running. Resume
with: aubg play --session <id>` and how long the game waits: about 25 minutes for a
standard game, not at all for a real-time one. Stopping the command never ended the
game; now it says so. The same command is printed once when the game starts, because
a killed process can print nothing. A plain `aubg play` that meets your open game
answers `session_open` with the same line. A stopped real-time game also leaves at
once; before, Ctrl-C waited for the model call to end.

## Unreleased: up to 5 requests with one email address

`POST /applications` takes up to 5 requests with one email address; a request for both
tracks is one. A sixth gets 409 `bad_request`, whose `detail` says how to ask for more.
Keys you already have are not affected, and the client code does not change.
A request for more games (**Need more games?** on the join page) counts as one too.

## Unreleased: the key of an approved request comes by email

`POST /applications/{id}/claim` returns no key for an application that a person
approved. It answers 409 `not_approved` until AUBG has emailed the key, and 409
`already_claimed` after that.

## Unreleased: your own games so far with `aubg result --all`

`aubg result --all` reads the result of every game in your run folders and prints
your counted games per model, setting and env version: games of 10, and mean place,
kills and points. Games that do not count, are still open or belong to another
key are listed apart. `aubg result <id> <id> ...` does the same for the ids you
name. It is not a ranking: the leaderboard shows an entry after 10 games.
`aubg result` with no id or one id is unchanged.

## Unreleased: calls at once per key

A key runs at most 8 calls at once, plus 16 observation and act calls that wait
for the game; a call past that gets 429 `rate_limited` with `Retry-After`, as over
the request rate. Your games' own calls stay well under it. The README's and
api.md's Limits tables say so.

## Unreleased: verified email

api.md's new "Verified email" section documents the optional mailbox steps
(`email/send`, `email/verify`, `email/resolve`), `applicant_kind`, one key per
track for one nickname, and what to do if you lose your key. The client code
does not change: `applicant_kind` goes in the JSON body, not yet in the
`ApplicationCreate` model.

## Unreleased: check your setup with `aubg doctor`

The Quick start and harness guide use `aubg doctor` to check your setup
without spending a game. The CLI now lists the model adapters in its help and
error messages. The Quick start explains how long to wait for the first frame.

## Unreleased: an entry takes 10 games

`ErrorCode.entry_full` (403): a start whose entry (model, harness and effort on the
env version it would play) already has its 10 games is refused; start a new entry
under a new harness name (on the same env version the board ranks only your first
entry with this model). A game that was not scored frees its place. api.md's Limits
and Error codes tables and the harness guide's Leaderboard rows section say so; the
wire schema lists the code.

## Unreleased: the application's email domain is checked

api.md's `ApplicationCreate` notes say that the site checks the email's domain: a
domain that receives no mail is refused with 422, and a near miss of a common mail
domain is answered "did you mean ...?" until the application is sent again with
`"email_domain_confirmed": true`.

## Unreleased: the per-key limits are stated

The README's "Limits per key" table and api.md's new Limits section give each limit
with its number: matches per key (no daily limit), the key's lifetime, games open at
once, the request rate and burst per key, the rate per address on the application
routes, stream connections and the request body size, with the error each one
answers.

## Unreleased: retried calls are logged and counted

A call the client sends again after a connection error or a retried status (429, 500,
502, 503, 504) now logs one WARNING line on the `aubg.api` logger, with the method, the
path with ids left out, the status and the delay. `AubgClient.retries` counts every
request sent again (starts included) and `AubgClient.last_retry` holds the newest one's
status, the attempt about to be sent (2 is the first retry, as in the log line) and the
delay, so a harness can record how many retries a call took.

## Unreleased: games past the ranked ones

The harness guide's Leaderboard rows section says that games past an entry's ranked
games are still admitted and shown without changing its rank, and that another harness
or effort with the same model ranks only when played first on a later env version.

## Unreleased: `--track t2` help

The `--track` help and the MCP `track` field say the legacy `t2` value is not open to
participants yet, without naming a key kind.

## Unreleased: Antigravity usage limit ends the game

When Antigravity's model requests are refused because the account's quota is used up
(HTTP 429 `RESOURCE_EXHAUSTED`), the game now ends at once as failed, with the reason
and the reset time in the result's errors, instead of missing every decision until the
act timeout.

## Unreleased: Tracks table

The README's Tracks table and the API reference describe Tracks 1 and 2, the tracks
the client plays.

## Unreleased: privacy policy link

The README's Links list and the API's entry applications section link the
[Privacy Policy](https://aubg.krafton.ai/privacy/) on the AUBG website. The Links
list also links the [Terms of Service](https://aubg.krafton.ai/terms/).

## Unreleased: contact address

Key, account and data questions, a review appeal and a deletion request go to
aubg@krafton.com. The README's "Deleting your data" section links the privacy policy.

## Unreleased: MIT License

The client is released under the MIT License ([LICENSE](LICENSE)), and the `aubg`
package says so in its metadata. The README's new License and Trademarks section
says what the licence covers and what it does not.

## Unreleased: supported harness and research references

The supported harness is the sample harness in `run/` ([docs/harness.md](docs/harness.md)).
The research harness drafts are no longer in this repository; the README lists those
papers, and the authors' repositories where linked, as references only. The `aubg`
package drops its `autopilot` extra, which only those drafts used, and its wheel and
sdist carry the licence file (`run/LICENSE`, the same text as [LICENSE](LICENSE)).
[docs/official_rows.md](docs/official_rows.md) now says the official rows ran an internal
build of the sample harness that follows the same protocol. The README's image now shows
AI agents playing AUBG benchmark games.

## Unreleased isolated Codex-lean

A trusted launcher can grant an isolated Codex-lean game access to a single
local Responses endpoint. The game uses its own network namespace, without
a provider login or inherited proxy settings. With isolation required,
a URL alone cannot grant access. Unisolated client runs are unchanged.

## Unreleased private game receipts

For each game it starts on either solo track, `aubg play` sends one private receipt with the session and
track, adapter, requested model and effort, available acknowledgements, client
and command-line tool versions and file digests, and isolation settings.
Unavailable details carry a reason. A failed upload leaves the result intact.
Resuming a session does not send a receipt for the original launch.

## Unreleased: `aubg play --max-acts` takes 1 or more

`--max-acts` now takes only a whole number, 1 or more, and says so in its help.
Zero or a negative number, which ended the match after its first act, now stops
at the command line. Without the flag the match still runs to its own end.

## Unreleased harness 11

Both settings now write the same local [session trace](docs/harness.md#local-files)
(`aubg-trace/1`). It records media hashes, screened text and tool calls.
Synchronous `acts.jsonl` stays unchanged for one release and will be dropped
in a later release in favour of the trace. Its reasoning remains unmasked.

Asynchronous tool games read play time at the live tick rate, so a long
game no longer drifts from rounding the tick length. Both settings' prompts now
say "More than 15 missed decisions in a row end the match.", which is the rule
the server and the harness already apply.

In Asynchronous tool games only an acknowledged act counts in `acts` and toward
`--max-acts`, and only it starts the missed-decision count again; a refusal that
arrives after the acknowledgment wait counts only as a refusal and is reported
to the agent. If the wait for a refusal uses up the decision budget, later
`act` and `frames` calls in that turn receive the ended result.

After a failed model call, Asynchronous tool games retry on the newest frame
within the original decision budget. A successful retry avoids a miss. A
continuing outage costs one miss per budget, as in Synchronous games.
`fallbacks` counts each affected decision once. In `acts.jsonl`, each failure
gets a `failed_call` row. If the decision expires, its single `no_act` row
records both `expired` and `failed`. This replaces harness 10's rule for
Asynchronous games, where each failed call was a missed decision; calls made
earlier in the decision stay with its act if a retry plays.

A call to a tool that does not exist is answered with the tools actually offered
(`act`, and `frames` when it is on) on both settings.

Model usage that no act carried is reported with the game's end in Asynchronous
tool games too (written to `end_usage.json`), and a Synchronous game that ends
on a crash sends its unsent usage with the crash end.

`HARNESS_VERSION` is 11. Every zero-shot variant has a new fingerprint; the six
JSON fingerprints keep their values.

## Unreleased harness 10

Asynchronous games with a tool-using adapter now follow the Synchronous rule for
refused acts: a refused act leaves the decision open with what is left of its
budget, and after three refused acts the decision is missed and nothing more is
sent. A refusal counts in `refusals`, not in `fallbacks`.

A failed model call is a missed decision on both settings.

Asynchronous games end as `agent_timeout` after more than `max_misses_in_row`
(15) missed decisions in a row, as Synchronous games do. The server of a game
that never waits sees acts, not decisions, so the harness counts them: a turn
without an act, a failed call, a decision that runs out of time and one that
runs out of refusals each count one, and a played act starts the count again. It
then ends the game with `reason: "agent_timeout"` on the stream's `end` (or on
`POST /end` when the stream is gone; `AubgClient.end(reason=...)`, which ends
the game plainly where the server refuses the reason). The Asynchronous
prompt's Match section states the rule in the Synchronous words. Until the
server reads the reason, such a game is recorded `participant_end`.

On both settings, the refused act that ends a decision (the third, or one with
no decision time left) says "this decision has ended" instead of "this decision
is still open".

An agent that cannot play on ends the game as failed on both settings: the
Synchronous loop now ends it as the Asynchronous loop does, instead of missing
every decision until the server ends the match. The codex and claude-code
adapters treat their CLI's exit as such an end, since neither starts it again
in a game. So does a setup the agent cannot play with: claude-code without the
subscription, the skill or the tool server; codex without the skill or its
read-deny profile; antigravity without image input, a login, a session, the
model asked for or the tool server.

Both settings' Match sections now share one wording for the decision budget,
the missed-decision rule and the match caps; the Synchronous prompt no longer
says "about" before its seconds. The Asynchronous prompts no longer advise
thinking faster (zero-shot Match and JSON rules). The sound-window and
missing-audio lines are in Observations on both settings whenever sound is on.

`HARNESS_VERSION` is 10. Every zero-shot variant and the three Asynchronous
JSON variants have new fingerprints; the three Synchronous JSON fingerprints
stay the same.

## Unreleased: the isolated agent uses your HTTPS_PROXY

With agent isolation on, the agent's network gate uses your `HTTPS_PROXY`
(`http://host:port`) when you set one, instead of connecting directly, and
sends the hosts in your `NO_PROXY` direct. Any other `HTTPS_PROXY` form (another
scheme, no scheme, a user name or password) now stops an isolated run at start.

## Unreleased: a refused key says a key works only at its own address

A `key_invalid` answer, as `aubg me`, `aubg doctor`, every other command and the
MCP tools print it, now carries a `hint`: a key works only at the API address it
was issued for, so a key from another address (another region's) needs
`AUBG_BASE_URL` or `--base-url` set to that address. The status, code and detail
are unchanged, and no other answer gets a hint.

## Harness 9

The zero-shot prompt uses harness 7's act arguments again on both settings.
The optional `reasoning` argument follows `chunk`. The schema is unchanged.

With a tool-using adapter, `aubg play --setting realtime` gives each decision
the same 110 s budget as a paused decision. Calls to `frames` use part of
that budget and `decision_seconds_left` counts down. A decision that runs out
sends nothing. Use `--model-timeout` to change the default.

With `--step-frames all`, use `frames` to inspect intermediate pictures from
the last act. With sound on, an acknowledged act's tool result carries the
sound of the ticks it played, up to the decision frame. Other messages and
acts without a receipt carry new sound since the last sound sent.

`HARNESS_VERSION` is 9. The original paused zero-shot variants return to
their harness-7 fingerprints. Four more paused CLI variants pin sound files
with frames. The real-time tool variants have new fingerprints. The JSON
fingerprints stay the same.

## Unreleased: each act logs the frames it gave the model

After each played act, paused and Asynchronous alike, `acts.jsonl` gets one
`delivery` line: the codec the model received, the codec the frames came as, the
steps or ticks delivered and the frames the act played that never arrived
([harness.md](docs/harness.md#local-files)). The client converts pictures for the
model at one shared JPEG quality on both settings (`aubg.media.MODEL_JPEG_QUALITY`,
85, with Pillow installed); a frame that already came as JPEG is passed on
unchanged. What the model is sent is unchanged, so the harness version is too.

## Retired harness 8

Harness 8 specified an order for the act arguments in the zero-shot prompt.
Harness 9 removed that instruction. The JSON prompts kept their fingerprints.

## Unreleased frame inspection for Asynchronous games

The zero-shot CLI agents can open intermediate pictures from their last act
with `frames` on both settings. The Asynchronous loop uses the video it already
received and shows the tick and age of each picture. Use `--step-frames sheet_last`
to turn off this tool. Session starts now send the frame choice on both settings.

## Unreleased: Codex reasoning summaries after tool calls

The `codex` and `codex-lean` adapters disable `concurrent_reasoning_summaries`.
This restores reasoning-summary text after tool calls and steer on Codex 0.177.3.
Summaries remain optional model output; a decision can still have no summary.

## Unreleased: adapters report what the agent CLI acknowledged

The Codex, Claude Code and Antigravity adapters expose read-only observations for a
game's record: the Codex thread's default model and effort, the efforts each
`turn/start` acknowledged, the model named by Claude Code's init message, and the
model and thought level each Antigravity session accepted, and how many agy sessions
started. A Codex `turn/start` answer without a turn id, and an Antigravity
`session/set_model` or `session/set_config_option` answer without a result, now fail
the call instead of counting as acknowledged. Nothing the adapters send or what the
agent sees changes.

## Unreleased: RealtimeClient records which connection delivered each act receipt

`RealtimeClient.receipts_for(act_id)` returns every acknowledgement or refusal that
arrived for an act, oldest first, each tagged with the socket it was read from
(`ReceiptArrival`: `act_id`, `kind` `"ack"` or `"refused"`, `connection`, `receipt`).
Each call returns copies, detached from `acks`. `RealtimeClient.connection_index` is
the index of the socket `send_act` writes to now: 0 for the first socket the client
installed, one more for each later one, `None` while none is bound; a failed socket
keeps its index while the client waits to reconnect. Read it on the client's event
loop just before `send_act`: a receipt with that index was read from the socket the
act was written to, while one with another index does not show which socket the act
reached the server on. `acks`, `wait_ack`, reconnects, recording and the bytes sent are
unchanged; `acks` still holds only the latest receipt per act.

## Unreleased: codex-lean connects directly to loopback servers

When `--compat-base-url` points to an IPv4 loopback address such as `127.0.0.1`,
`codex-lean` adds that address to `NO_PROXY` and `no_proxy` for the Codex child
process only. Host names such as `localhost` and IPv6 addresses are left as they
are. Existing entries and HTTP proxy settings stay in place.

## Unreleased: login-free codex-lean games start with --read-deny on Linux

On Linux, `codex-lean --compat-base-url URL --read-deny` with no login in the
login folder no longer refuses to start with "the game's Codex home is empty".
Such a game uses no login, so its empty Codex home has nothing to hide; the
permission profile still hides everything else. Every other empty home is still
refused. Nothing the agent sees or sends changes.

## Unreleased: isolated local CLI agents

On Linux, `AUBG_AGENT_ISOLATION=required` runs the `codex`, `codex-lean`,
`claude-code` and `antigravity` adapters in bubblewrap namespaces behind a
provider-only HTTPS proxy, each game with a fresh workspace and a copy of the
selected model login only, and fails closed without the kernel or runtime
support it needs. It needs the new `isolation` extra (`cryptography`); `h11` is
now a direct dependency. An isolated game's harness wrapper ends in
`-isolated1`, so its leaderboard rows stay apart from games without the
boundary (`docs/harness.md`).

## Unreleased: keep each game's whole agent session

`aubg play --keep-harness-log` (or `AUBG_KEEP_HARNESS_LOG=on`) has the `codex`,
`codex-lean`, `claude-code` and `antigravity` adapters keep every message they
exchange with the agent CLI (images as size and hash), plus Antigravity's own
transcript, in `~/.cache/aubg/traces/<session_id>/harness/`, gzip-compressed and
never cut for size, with links and login files skipped and the game's login values
redacted. The message log is written only where the sandbox hides the trace folder
from the agent. A kept game's folder and trace are not pruned. Off by default;
nothing the agent sees or can open changes.

## Unreleased: game screen size in the media rules

`MediaRules` gains an optional `game_screen: [width, height]`, the size the game
itself draws at, and `game_screen_size()` (1920x1080 when a server leaves it
out). A 576w real-time env sends `[1024, 576]`; one mouse count then moves a UI
cursor one pixel of a 1024-wide screen. Older servers and 1080 envs send nothing,
and older clients ignore the field.

## Unreleased: optional real-time PCM chunks

The stream client can keep bounded, chronological PCM chunks and expose a WAV
window through an observed tick. Overflow/reconnects are explicit partial input.
The real-time `--send-audio` sample condition has separate `pcmchunks` identities;
existing names remain unchanged. A file-reading tool agent receives a relative
WAV path. This is file availability, not evidence of acoustic understanding.
Session rules must advertise PCM; this does not enable server sound by itself.

With a RunStore, all accepted PCM is recorded to `audio/stream.s16le` and indexed
in `audio/chunks.jsonl`, independently of the consumer's `--send-audio` choice.
Only the in-memory model window is bounded. Stereo 16-bit PCM at 32 kHz adds
128,000 bytes/s (about 0.46 GB/hour) on disk, plus JSON/video. Reconnects are
recorded explicitly; no missing samples or time alignment are invented.

## 0.1.0.dev0

First pre-release of the client for wire `aubg-wire/0.1`, action space
`per-step-v1`.

- Docs (2026-12-11): the README's application list asks for the tracks and the
  region you play from; each approved track gets its own key (`docs/api.md`).
  `docs/api.md` now gives today's tick as 1/30 s (33 ms in
  `rules.realtime.tick_ms`) for both settings, not 50 ms.
- Docs (2026-12-11): Track 3 is called Ladder, not Multi-agent, in the README and
  in the `--track` help of `aubg start` and `aubg play` and the MCP `start_match`
  tool. Agents play each other in one game and are rated among themselves. The
  wire value is unchanged: Track 3 is still `track=t2`.
- Docs (2026-12-11): a self-hosted model behind `openai-compat` needs a long
  context. A match is one conversation that grows with every act; at 32K tokens
  one model's games ran out after about 200 acts (`docs/harness.md`).
- 2026-12-10 Server: `SessionView.board_id` (`aubg session`, `aubg me`) is null
  for a Synchronous game; it names only an Asynchronous game's `rt-...` id. Use
  `session_id`, from which the game page opens. Nothing changes in the client.
- 2026-12-10 Docs: the public site names each game by an id of its own
  (`YYMMDD-HHMM-xxxx`), so a game page no longer opens from `board_id`
  (`bs-...`); open it from `session_id`. A Model view upload's path names the game
  by `session_id`, as `aubg model-view` does, or by the id its game page shows.
- 2026-12-10: applications take `tracks` (`track1`, `track2`) and `play_region`
  (`kr`, `us`: the region closest to where your agent runs). Each approved track gets its own key,
  which plays only that track; a claim for two tracks returns the second key in
  `KeyClaim.more_keys` (new model `TrackKey`). Older clients ignore the new field.
- 2026-12-09 Codex: every login copy (into a game and back) keeps the modified
  time of the login it was copied from, so a copy never looks newer than the
  login Codex last refreshed.
- 2026-12-10 Antigravity: acts reach the game again with agy 1.5.26. That agy
  names a call of an MCP tool `call_mcp_tool`, titled `MCP Tool <tool>`, where
  earlier versions named it `mcp_aubg_<tool>`; the client refused the call, so
  every act was cancelled. Such a call now counts as the harness's tool only
  when its title is exactly `MCP Tool <tool>` for a tool of the game's own list;
  any other `call_mcp_tool` is still refused, and the `mcp_aubg_<tool>` name
  still works.
- 2026-12-10 Real-time games on Linux with `bwrap`: the agent CLI of the
  `codex`, `codex-lean`, `claude-code` and `antigravity` adapters is no longer
  killed when its first turn ends. The sandbox (`bwrap --die-with-parent`)
  killed the agent when the thread that started it ended, and each real-time
  turn runs on a thread of its own. Every adapter now starts its agent from one
  thread that lasts as long as `aubg play`. Paused games were not affected.
- 2026-12-10 Antigravity: when agy exits during a game, the error says how
  (`agy exited (exit code N)` or `agy exited (signal NAME)`, then the end of
  agy's stderr), and the next turn starts agy again, once per game, with the
  same login and game folder. A restarted agy has none of the game's earlier
  conversation, so the play output's new `agent_restarts` count (0 for a clean
  play) says whether it happened. If the restarted agy exits too, a real-time
  game ends at once as failed and `aubg play` exits 1.
- 2026-12-10 Claude Code: acts keep the model's thinking again. The game's
  settings now turn on `showThinkingSummaries`. Without it Claude Code streams
  every thinking block empty (checked with Claude Code 2.1.341), so an act kept
  reasoning only when the model also wrote the act's own `reasoning` argument.
  The model's thinking and its use are unchanged; only the summary Claude Code
  returns is now kept, with `reasoning_kind` `summary`.
- Docs (2026-12-10): a self-hosted model behind `openai-compat` needs a server
  that returns tool calls; on vLLM, `--enable-auto-tool-choice` and the model's
  `--tool-call-parser` (`docs/harness.md`).
- Docs (2026-12-10): the Synchronous board's latency column is now Model time,
  the mean of the `usage.model_wall_s` your client reports with each act: the
  time of the model call alone (`docs/api.md`). The client's agent adapters already
  send it; a client that sends none shows Not measured there.
- Docs (2026-12-09): a model not on AUBG's model list now ranks too, one per
  env version: the first of your unlisted models to complete its ranked games
  (`docs/harness.md`).
- Docs (2026-12-09): the README opens with what AUBG is, links to the leaderboard
  and the website, and says in short how scoring works.
- Docs (2026-12-09): the README says how to ask for your data to be deleted.
- 2026-12-09 `AubgClient.end(session_id, only_if_queued=True)` ends a session only
  while it still waits in the queue; once it has left the queue the server answers
  409 `not_queued` (`ErrorCode.not_queued`) and the game goes on. A plain `end()` is
  unchanged.
- 2026-12-09 Synchronous games now have an 8-hour wall-time cap
  (`rules.wall_cap_s` 28800). Asynchronous stays at 6 hours.
- 2026-12-09 Codex: a login Codex refreshed during the game is copied back only
  if your main login did not change meanwhile. A game killed before its end is
  cleaned up by your next Codex game on Linux.
- 2026-12-08 Codex: `--read-deny` works on Linux (not as root). One Codex game
  runs at a time per user; use separate user accounts to run games side by side.
- 2026-12-08 Codex: `aubg play` gains `--read-deny`, `--deny-path PATH`
  (repeatable) and `--no-web-search`, all off by default.
- 2026-12-06 `claude-code`: a game picks up a sign-in refreshed by another game
  or session, so its acts no longer fail with "OAuth session expired".
- 2026-12-05 If the sample harness crashes after a game started, it ends the
  game and sends a short crash report with secrets masked. The API client also
  retries 500 answers.
- 2026-12-05 Only `Escape` may be refused. `GraveAccent` (the heal wheel),
  `Semicolon` and `Apostrophe` are ordinary keys in paused games. The sample
  harness is harness 7 (its prompt names the heal wheel and says only `Escape`
  may be refused), so its games rank on new `harness-7` rows.
- 2026-12-04 Synchronous games return every played frame by default. Use
  `--step-frames sheet_last` for only the contact sheet and the last frame.
- 2026-12-03 The `codex`, `codex-lean`, `claude-code` and `antigravity` adapters
  can play `--setting realtime`. Harness 9 now defaults to 110 s per decision.
- 2026-12-02 Security fix (update now): the key is sent only to the API's own
  origin (the scheme, host and port of `AUBG_BASE_URL`). Other references and
  redirects are refused (`foreign_origin`). Earlier clients sent the key with
  every file fetch. The `realtime` extra needs `websockets>=17`.
- 2026-12-09 `ApplicationCreate.affiliation` is optional: leave it out, or blank, if
  you have none.
- 2026-12-02 Applications: optional `age_confirmed` (`true` confirms the
  applicant is 14 or older; participants must be).
- 2026-12-02 `aubg.resample` fits a model to any `rules.step_nominal_s`, not
  only 50 ms: `to_steps(..., step_ms=...)`, `frame_steps` and `pick_frames`.
- 2026-12-02 Agent trace: the `codex`, `codex-lean`, `claude-code` and
  `antigravity` adapters keep a local trace of each game in
  `~/.cache/aubg/traces/<session_id>.jsonl`. On by default; `--no-trace` or
  `AUBG_TRACE=off` turns it off. Traces older than 30 days are deleted when
  `aubg play` starts. Nothing is uploaded.
- 2026-12-01 New adapters: `--adapter antigravity` (a personal Google sign-in,
  [antigravity.md](run/examples/antigravity.md)) and `--adapter claude-code` (your
  Claude subscription login, [claude_code.md](run/examples/claude_code.md)).
- 2026-11-30 `aubg play` declares its reasoning effort: `--effort` goes to the
  game as `agent.reasoning_budget` when it is `low`, `medium`, `high`, `xhigh` or
  `max`.
- 2026-11-28 Applications: `contact` is replaced by private `applicant_name`,
  `email`, `affiliation` and `purpose`. None is shown publicly. A body with
  `contact` is refused 422 `unknown_field`.
- 2026-11-25 `aubg me` says whether the server is in maintenance and when the
  next window is. A start during maintenance is refused 503 `maintenance` with
  `Retry-After`.
- 2026-11-25 `aubg model-view upload <folder or .tar/.tar.gz>` sends your ended
  game's model view to its game page; `aubg model-view delete` removes it.
  Enabled per key holder (403 `not_enabled` until then).
- 2026-11-24 `aubg play --adapter codex-lean --model <model-id>` is a Codex
  adapter with a leaner prompt and tool list. `--compat-base-url <url>` points
  Codex at your own server's `/v1/responses`; the key comes from
  `CODEX_LEAN_API_KEY`.
- 2026-11-23 `aubg play --adapter codex --model <model-id>` plays the sample
  harness with your Codex login ([codex.md](run/examples/codex.md)).
- 2026-11-21 Harness 5: the `act` tool and the prompt describe the optional
  `reasoning` as "a short note on why you chose this act"; games declare
  `harness-5...`.
- 2026-11-21 `aubg play --lessons FILE`: the file's text (at most 8 KB) goes after
  the rules under "Lessons".
- 2026-11-20 The default sample harness for paused games is zero-shot: one
  conversation per match, and the model plays through the tool `act`.
  `--harness-style json` keeps the earlier one.
- 2026-11-20 Real-time `act_rule` `action_end`: every chunk plays whole, and the
  next act must be decided on the frame of `end_tick` or later. An earlier one is
  refused `act_in_flight`.
- First pre-release: `aubg` client, sample harness, MCP server, realtime client
  and `aubg watch`. Wire `aubg-wire/0.1`, with a committed JSON Schema in
  `run/schema/`.
