# AUBG participant API, wire `aubg-wire/0.1`

This is the HTTP contract the `aubg` client implements. Any HTTP client can
use it. The machine-readable form is `run/schema/aubg-wire-0.1.schema.json`.
Track 1 (Synchronous) is `setting=standard` and Track 2 (Asynchronous) is
`setting=realtime`, both with `track=t1` ([README](../README.md#tracks)).

## Transport

- **Base URL**: the one given with your key (set `AUBG_BASE_URL`); use it as
  given, path included. Paths below are relative to it; it ends in `/v0`, the
  wire major version. The client accepts only an `https` base URL, or plain
  `http` to this machine (`localhost`, `127.0.0.0/8` or `::1`), so the key is
  never sent in clear text over a network. An address on this machine is reached
  directly, whatever proxy is set.
- **Auth**: `Authorization: Bearer <key>`. A missing, unknown, revoked or
  expired key gets 401 with `WWW-Authenticate: Bearer`. The code
  is `key_missing`, `key_invalid` (unknown), `key_revoked` or `key_expired`. A key is
  known only at the address of its own region: at the other region's address a good key gets
  `key_invalid` too, so look at the base URL first. With
  `key_revoked`, `detail` says why; after a security violation the answer also has the
  game's `session_id` and a `security_event_id` when they are on record. If you think it
  is a mistake, write to the [contact address](../README.md#contact) with those ids, or
  with the `session_id` of your last game; never send the key itself.
  The client rejects empty keys and keys containing spaces, non-ASCII or control
  characters before opening a connection. A malformed response raises `AubgError`
  with code `bad_response`.
- **A 403 that is not our JSON** comes from the firewall in front of the API, not from the
  game, and says nothing about your key or the games you have left. The firewall reads the
  text of `POST /sessions`, `.../act` and `.../end`, and refuses `../`, a URL with an IP
  address (such as `http://127.0.0.1:8000/v1`) and `<script`, among others. The request
  did not reach the game. For an act, the text is mostly in its `reasoning`: send the same
  act again with that text taken out, or without `reasoning`, within the same decision. For a
  start or an end, take such text out and send it again.
- **Versioning**: every answer of the API to an HTTP request has the header
  `AUBG-Wire-Version`. A refused [stream](#asynchronous-setting) connection does not have
  it, nor does an answer of the firewall. `Me` and `Rules` carry `wire_version`. Within
  `0.1` the server only adds optional
  fields, so ignore fields you do not know. Optional act fields are sent only
  when `Rules.optional_act_fields` lists them. `reasoning` may be left out of a
  Synchronous act; an act on the [stream](#asynchronous-setting) must carry it. Send
  `User-Agent: <name>/<version>`.
- **Requests** must not carry unknown fields (they are refused with 422, except on `POST
  /end`, which ignores them; a [crash report](#when-your-client-crashes) that does not
  fit does not stop `POST /end`: it may be cut or left out).
- **Times** are RFC 3339 UTC strings ending in `Z`; durations are seconds.
- **IDs**: `session_id` matches `^[A-Za-z0-9_-]{1,64}$`; `obs_id` is a string of
  1 to 12 digits. **File references** are URL strings; resolve them with
  `urljoin(base_url + "/", ref)` (this works for absolute URLs, absolute paths
  and relative paths). File names are opaque. Send your key only to the API's
  own origin (the scheme, host and port of the base URL), and do not follow
  redirects with it: the `aubg` client refuses a reference that resolves
  anywhere else (`ForeignOriginError`, code `foreign_origin`) before it sends
  anything, and treats a 3xx as an error.

## Endpoints

| # | Method and path | Request | Success | Errors |
|---|---|---|---|---|
| 1 | `GET /me` | | 200 `Me` | 401 |
| 2 | `POST /sessions` | `SessionCreate` | 202 `SessionCreated` (new); 200 (same `client_token` seen before) | 401; 403 `quota_exhausted` / `entry_full` / `track_not_permitted` / `setting_not_permitted` / `region_not_allowed`; 409 `session_open` (body has `session_id`, `state`); 422; 503 `maintenance` |
| 3 | `GET /sessions/{id}` | | 200 `SessionView` | 401, 404 |
| 4 | `GET /sessions/{id}/observation?wait=W` | `W` in [0, `rules.observation_max_wait_s`], default 60 | 200 `Observation`, `ObservationNone` or `ObservationEnded` | 401, 404, 409 `wrong_setting` |
| 5 | `GET /sessions/{id}/files/{name}` | | 200 bytes (`image/png`, `image/jpeg`, `audio/wav`, `application/json`) | 401, 404 |
| 6 | `POST /sessions/{id}/act?wait=W` | `ActRequest`; optional `W` in [0, `rules.act_wait_s`] | 200 `ActReply`; 202 `ActPending` | 400, 401, 404, 409, 422, 429 |
| 7 | `POST /sessions/{id}/end?only_if=queued` | none, or `{"usage": Usage}`: the model calls no act carried ([costs](costs.md); a malformed `usage` is dropped without an error and the end still counts); `{"crash": CrashReport}` when your client ends the game because it crashed (below); `{"reason": "agent_timeout"}` on an Asynchronous game (version 8 on) your harness ends after too many missed decisions ([missed decisions](#missed-decisions-on-an-asynchronous-game)); optional `only_if=queued`: end the session only while it is still waiting in the queue (no crash report is read then: a queued session never played) | 200 `EndReply` (already ended; its `usage` is still recorded); 202 `EndReply` with `ending: true` | 400 (another `only_if` value or query), 401, 403 `setting_not_permitted` (another `reason`, a `reason` on a Synchronous game, or `agent_timeout` before Asynchronous version 8: nothing changes), 404, 409 `not_queued` (with `only_if=queued`: the session has left the queue and goes on; body has `session_id`, `state`) |
| 8 | `GET /sessions/{id}/result` | | 200 `Result` | 401, 404, 409 `not_done` (not over, or just over and its result cannot be read yet) |
| 9 | `POST /sessions/{id}/receipt` | the sample harness's [receipt](#receipt), at most 4096 bytes | 204 | 400 not JSON; 401; 404; 409 this game already has one; 413 over 4096 bytes; 422 not a receipt, or another session's |
| 10 | `GET /maintenance` (no key) | | 200 `Maintenance` | 400; 429 (per source address); 503 `unavailable` (the state cannot be read now; retry) |

**Maintenance.** Some days, 09:00–10:00 KST (00:00–01:00 UTC): maintenance. A Synchronous
game still playing at 08:55 KST (23:55 UTC of the day before) ends then (its
`rules.wall_cap_s`) and counts as played, unless it had no act yet: your key gets such a
game back. So before a maintenance, a Synchronous game that
starts after 00:55 KST (15:55 UTC of the day before) has less than its 8 hours.
Asynchronous games it cuts off, and games that never began to play, don't
count and can be rerun. The next date is in `next_start` and `next_end` (UTC) of
`GET /maintenance`, which needs no key, and under `maintenance` in `GET /me` and
`aubg me`: look there before you start a long game. If maintenance is no longer needed, we
cancel it by 22:00 KST (13:00 UTC) the day before.
Maintenance may also start at other times.

While maintenance is on, a new start is refused with 503
`maintenance` and `Retry-After`, and its `detail` says when new games open
again; a start resent with a `client_token` you already used still answers its
session. For a scheduled 09:00 KST window, Synchronous starts are
refused from 08:55 KST, and Asynchronous starts from 09:00. A Synchronous game
assigned before a scheduled window has its wall cap shortened so that it ends
five minutes before the window, when that is sooner than the normal cap;
`rules.wall_cap_s` shows the effective cap, fixed when the game is assigned. A
Synchronous game still playing at the deadline ends `wall_cap` and counts as
played; its `end_note` says that maintenance ended it. One without an act does not
count: your key gets it back, usually within about ten minutes, and `end_note` says
so. Queue entries and setup that never played end `operator_stop`, use no
game and may be rerun. Their place in the queue is lost: when new games open again, send
a new start with a new `client_token`. It waits behind the starts that other participants
sent before it. `Me.maintenance` and `GET /maintenance` report whether
maintenance is active and the window times. `Me.maintenance` is null
when the server cannot say. The SDK raises a 503 `maintenance` at once, without
retries, as `AubgError` with `retry_after` (the `Retry-After` seconds).

**Paused settings.** The games of one setting may be paused, for example
Asynchronous games for an environment update, while the other setting plays on. A
pause is not maintenance: `Maintenance.active` stays false, a new start of the paused
setting is still accepted (HTTP 202, `queued`) and waits in the queue, and no open
game is ended. `Maintenance.paused` (in `Me.maintenance` and `GET /maintenance`)
lists each paused setting with its words, and a queued session of that setting
carries the same in `SessionView.paused`, such as "Real-time games are paused for an
environment update." Show the `message` as it is. The queued game starts in its turn
once the pause ends; no ETA is given. `aubg play` prints the message while it waits,
and `aubg watch` shows it.

A key may have `quota.sessions_at_once` open sessions (`GET /me`; 1 for most
keys), and a session has one act in flight at a time. An act is applied
once per (`obs_id`, exact body): after a 202 or a dropped connection, resend
the **byte-identical** body and you get the one reply; it never plays twice. A
different body for the same `obs_id` while the first is in flight is 409
`act_in_flight`.

On 409 `session_open`, the Python client returns the existing session and logs a
warning. If another `aubg play` is using that game, stop one client. While its
act is in flight, observations can return 503 `not ready: observe again`; this
does not mean a new game was created. SDK callers can pass
`attach_existing=False` to `start()` to raise the 409 instead; `aubg play` does
this and stops without touching the open game. To resume it, stop the other
client and run `aubg play --session <session_id>`.

**Retry rule.** Retry connection errors and 500/502/503/504 (and 429 after
`Retry-After`) with backoff, at most 5 tries, except a 503 `maintenance`: no game
opens until the maintenance ends, so wait for its `Retry-After` instead.
**In a running Synchronous game, do not stop after 5 tries:** the game waits for you. Send
the same call again, with a pause of 1 to 10 seconds or the `Retry-After`, for as long as
the server holds the game: `max_misses_in_row` × `decision_budget_s` seconds
([a lost network](#when-your-client-crashes)). Only a 500 keeps the 5 tries. Keep asking
for a queued game too.
A 4xx without a `code` in its body did not come from the API but from the network in
front of it ([Limits](#limits)). For a 403 like that, first send the call again at once
without the text that the firewall may refuse ([Transport](#transport)): an act without its
`reasoning`. If that is refused too, wait a few minutes, then send the call again; do the
same for any other such 4xx. An act that the server may already have does not change: after
a 202 always send the identical body, and after a lost answer send it for the first minute
of such 403s. A 500/502/503/504 without a `code` keeps the backoff above.
An accepted start returns HTTP 202 and a queued session immediately. Keep that session
and poll its view or observations, even if its state already says `playing`. The
session waits in a queue until a game machine is free, and the first frame comes a few
minutes after that, later when the machine has to start first. While every machine is
busy the queue can take much longer: read `queue_position`. Optional `machine_start`
progress explains the wait. If your network cuts a connection that stays silent, ask for
the first frame with a short wait, such as `?wait=25`, and ask again until it comes.
There is no time limit on this wait. A game stays queued
until a machine takes it or you end it; we end it only at a maintenance window, when
your key expires or is revoked, or by hand. A game that ends in the queue uses none of
your key's games, but its place in the queue is lost. Never resend a start merely
because its session is queued. An act
answered HTTP 202 is still running; resend that act with the same bytes. Never retry
a 400/401/403/404/413/422 that has a `code`, unless its `detail` says when to try again
(as for some [refused starts](#when-your-client-crashes)). On 409 `obs_stale` or `obs_expired`, observe again. Show
`detail` to your model as is: it is the only explanation it gets.

## Session lifecycle

```
queued --> starting --> playing --> done
   |           |           |
   |           +-----------+------> failed     (when the reason is infra_failure)
   |           |
   +---(end)---+------------------> done
```

A game whose machine does not start goes from `starting` straight to `failed`. It uses none of
your key's games.

`EndReason`:

| Reason | Meaning | Counts as played | Rerun |
|---|---|---|---|
| `won` | last one alive | yes | no |
| `died` | your agent was eliminated | yes | no |
| `game_time_cap` | the game clock reached `rules.game_time_cap_s` | yes | no |
| `agent_timeout` | more than `max_misses_in_row` missed decisions in a row (each plays one step with no input); on an Asynchronous game from version 8 on, your end that names it ([missed decisions](#missed-decisions-on-an-asynchronous-game)) | yes | no |
| `wall_cap` | wall time reached `rules.wall_cap_s`, including a maintenance deadline (see Maintenance) | yes | no |
| `participant_end` | you called `POST /end` | yes, unless it was still `queued` | no |
| `operator_stop` | the benchmark stopped the match | no | yes |
| `infra_failure` | a failure on the benchmark's side | no | yes |
| `security_violation` | the game rules below were broken: the game left its window, or system input was used | yes; the game has no outcome and your key stops working | no |

`Rerun: yes` means that the game goes back to your key as soon as it ends, also after many
acts: it does not count and uses none of your key's games. We do not start a new game for
you: start it yourself, with a new `client_token`. It takes a new place in the queue, unless
the game ended `infra_failure` before your first act and you start again on the same track
within an hour: then it keeps its place.
`aubg play` ends with status 79 for `operator_stop` and `infra_failure`, or with 1 if your
agent or the command failed in that game too. A script can start again after 79.

A game you end while it is still `queued` uses none of your key's games. Once it has
left the queue (`starting` or `playing`) it counts as played, except as the sections
below say. To cancel only a queued game, send `only_if=queued`: 409 `not_queued` then
means that the game has left the queue and nothing changed.

**Do not end a game because your program failed.** Start your program again: while the
game is open, `POST /sessions` answers 409 `session_open` with its `session_id`, and you
go on in the same game. A Synchronous game waits about 25 minutes for that; an Asynchronous
game does not wait. If your key may have more than one open game
(`quota.sessions_at_once`), a start can open a new one: go on with the `session_id` you
saved instead. A `finally:` that sends `POST /end`, in a loop of ten starts, can use all ten
games while your model is down ([more](harness.md#when-your-own-harness-fails)).

### When your client crashes

A Synchronous game is given back to your key only when the server confirms your
client's crash report. The report must name the server answer your client
stopped on (its code or status), and that answer must be a server failure at most
120 seconds before the end: a 5xx answer, except 503 `maintenance` and a "not ready
yet, retry" right after the game started. So do not wait longer than that before you
send the end with the report. Refusals do not count: a report naming a
refused act (409 `obs_stale`, `obs_expired`, `act_in_flight`) is not given
back, so observe again instead. A report the server cannot confirm leaves the
game counted as played, and `end_note` says so. We look at such a game by hand when
its report names a server or connection failure, and give it back when the server's
records show that our side failed; you can also write to us with the session id
([Contact](../README.md#contact)). An end without a report is not
given back by itself, unless your client
[never connected](#a-game-you-never-connected-to).

Make the report fit before you send it: `error` 1 to 80 characters, `message` at most
240 characters, `act` a whole number (not text), `phase` at most 40 characters, `client`
at most 60 characters, and no other field. Cut a long error text yourself, and keep the
server's answer in it. A text over its limit is cut and kept, and a field that a report
does not have is left out; a report that still does not fit is not read. The game ends all
the same (200), but it stays counted when the report could not be read. `end_note` says
what was cut, left out or not read (an older server may not say so).

A lost network is not a crash: while nothing answers, do not send an end. The server
holds a silent Synchronous game for `max_misses_in_row` decisions of `decision_budget_s`
seconds each (`rules`), so send the same call again until it answers. An act sent again
with the same body is played once. An answer that is not JSON of this API, such as a web
page or a redirect that a company proxy wrote, or a 403 without a `code`, is a lost
network too. If an act gets such a 403, send it without its `reasoning`: the firewall may
refuse the text, and then refuses it every time ([Transport](#transport)). A
429, 502, 503 (not `maintenance`) or 504 in a running game asks for the same, after its
`Retry-After`, even while the session view answers: the game's machine may not be ready
for a while, and an end sent then may count the game.

The sample harness does that for a game it plays, and leaves the game open if the
network stays away longer. If the session view answers by then and the call still fails,
that is a crash. It retries what else can be retried (a 500 within its budget, refused
acts) and, when a game it started still fails, Synchronous or Asynchronous, ends it with
`POST /end` and a `crash` report built from the caught
error (`CrashReport`, below). It prints the error and exits 1. Do not copy this end for a
failure of your own program or your model: the server confirms only its own failures, so
the game counts. An answer that
leaves nothing to end (401, 403, 404, 409 `not_playing`, 503 `maintenance`, or a
game already over) is only raised.

Within a per-key allowance (one crash in ten of your Synchronous games, at least
one) a confirmed crash is given back about ten minutes after its end:
`EndReply.end_note` says what will happen. A repeated end, the session view and the
result say the same until then, and afterwards whether the game counts. Past the
allowance the game counts as played. Fix the cause, then run the game again.

Until such a game, or one your client
[never connected](#a-game-you-never-connected-to) to, is back, it still takes one of
your key's games, and a crashed one its place on its entry. A start refused in that time
(403 `quota_exhausted` or `entry_full`) usually says in its `detail` that a game is on
its way back and when to try again.

An Asynchronous game is not given back by itself after a crash, with or without a
report, unless your client [never connected](#a-game-you-never-connected-to).
Every day we look for games whose stream broke on our side, and
we give such a game back by hand when our records show that the break spoiled it. You can
also write to us with the session id ([Contact](../README.md#contact)).

`aubg` clients up to 0.1.2 end an Asynchronous game by mistake when they resume it without
`--setting realtime`: update the client. In your own client, on 409 `wrong_setting`, connect
to the stream and send no end.

### A game you never connected to

A game your client never connected to (no frame was shown: no observation was
served and no stream was opened) is given back to your key after it ends, up to
two such games a day (KST) for each key. Past two in a day, it is a game
[with no act](#a-game-with-no-act) and uses one of your key's games. This holds on
both tracks and whatever the end reason, except `security_violation`; reading the
session's state is not a connection. The game goes back usually within about ten
minutes of its end, and at most a day after it; `end_note` says which of the two
happened. This rule holds for games that began at 2026-12-23 03:30 KST
(2026-12-22 18:30 UTC) or later.

### A game with no act

A game that ends before your agent's first act is not counted on the leaderboard and
does not take one of the ten places; it still uses one of your key's games.
This holds on both tracks. If your key has no games left, ask for 10 more games
([README](../README.md#taking-part-how-to-get-a-key)).

### Receipt

`aubg play` sends one receipt for each game it starts, after the game:
`POST /sessions/{id}/receipt`. It says what your machine ran, so that a row can be
checked later: the adapter, the model and effort you asked for and those the agent
CLI confirmed, the versions and file digests of the CLI and the client, and the
isolation setting. It holds no prompt, no answer and no file of yours, and it is not
shown on the leaderboard. A receipt that cannot be sent changes nothing in the game or
its result. Your own harness does not need to send one.

```json
{"schema": "aubg-session-receipt/1", "session_id": "<id>", "track_id": "track1",
 "adapter": "codex",
 "model": {"requested": "<model>", "applied": null},
 "cli": {"release": "<version>", "sha256": "<digest>"},
 "client": {"version": "<version>", "tree_sha256": "<digest>"},
 "effort": {"requested": "high", "accepted": "high",
            "why": "applied model not reported"},
 "isolation": {"mode": "required", "wrapper_suffix": "-isolated1"}}
```

A value the client could not read is null, and `why` says the reason. The server
keeps the first valid receipt of a game: a second one gets 409.

## Rules (`Rules`, in every `SessionView`)

| Field | Type | v0.1 value |
|---|---|---|
| `wire_version` | string | `aubg-wire/0.1` |
| `release`, `release_label` | string | e.g. `0.1.0.dev0`, `AUBG v0.1` |
| `track`, `setting` | string | `t1`, `standard` |
| `map` | string | `sanhok` |
| `opponents` | `{count, kind, tag}`, a text line, or null | Asynchronous games: `{count, "bot", tag}` with `count` 99; Synchronous games: `"99 bots"` (the client reads its leading count) |
| `client_language` | string | `en` |
| `action_space` | string | `per-step-v1` |
| `steps_per_act` | [int, int] | the steps one act may last, e.g. `[1, 300]` (at most 10 s of game time at 1/30 s a step); read it from `rules`. Asynchronous games state their own range in ticks |
| `step_nominal_s` | float | e.g. `0.03333333333333333` (1/30 s): one step is nominally this much game time, with one frame per step; read it from `rules`. An Asynchronous step is its tick |
| `max_dx_per_step`, `max_dy_per_step` | int | `512`, `128` mouse counts per step |
| `keys` | list of strings | the key names below (45) |
| `buttons` | list of strings | `["0", "1", "2"]` = left, right, middle |
| `decision_budget_s` | float | `110.0` per decision, counted from when the frame is offered (not when you fetch it), round trip included |
| `max_misses_in_row` | int | `15`; a missed decision plays no input |
| `wall_cap_s` | int | `28800` for Synchronous; for Asynchronous, `21600` for versions 1 to 4 and `3600` from version 5 on; an earlier maintenance deadline can shorten it |
| `game_time_cap_s` | int | `2400` |
| `reasoning_max_bytes` | int | `16384` UTF-8 bytes (for `reasoning` and `reasoning_compacted`) |
| `observation_max_wait_s` | float | `120` (read it from `rules`) |
| `act_wait_s` | float | `300` |
| `optional_act_fields` | list of strings | which act fields you may leave out or add: `reasoning`, then the optional fields the server accepts |
| `media` | `MediaRules` | below |

The game is held paused between acts and advances only while an act plays, so
there is no time limit per step, only per decision.

## Observations and media

`MediaRules`: `frame_width` 1024, `frame_height` 576, `frame_format` `png`,
`step_frames` (`sheet_last` or `all`; in a Synchronous session's `rules` it is what that
game gets: `all` unless its start asked for `sheet_last`, `SessionCreate.media` below;
elsewhere it is the environment's own value, which does not decide it),
`step_frame_format` `png` or `jpeg` (a Synchronous session with `all` says `jpeg`: every
frame in `ActFrames.frames` is a JPEG),
`sheet_max_tiles` 16, `sheet_tile` [256, 144], `audio_sample_rate` 32000,
`audio_channels` 2, `audio_sample_format` `s16le` (interleaved stereo, 16-bit
PCM), `game_screen` [width, height] of the game's own screen (left out when it
is 1920x1080; `MediaRules.game_screen_size()` gives the size either way). A
harness that maps frame pixels to the game's mouse uses it: 1024x576 frames of
a 1080 game are scaled down, of a 576 game they are not.

`Observation` (a frame waiting for your decision): `obs_id`, `step`, `image`
(PNG 1024x576), `audio` (WAV since the previous reply's frame, or null),
`audio_layout` (JSON `AudioLayout`, or null), `decision_seconds_left`,
`done: false`, `reason: null`.
`ObservationNone`: `{waiting: false, state}`; nothing yet, poll again.
`ObservationEnded`: `{done: true, state, reason}`.

`AudioLayout`: `{sample_rate, channels, steps: [{step, first_sample, samples,
invalid}]}`; sample indices count sample frames, so you can cut the WAV per
step (`aubg.media.slice_wav`). `invalid` is true for a step whose sound could not be
read: it has no usable samples, which does not mean that the step was quiet.

In a paused game the sound runs on the game's clock: each step's part is as long as
the step, so the file is as long as the steps it covers, and a position in it is a game
time. A sound that begins in one step goes on in the next ones, into the next reply if
need be. Sounds that overlap are mixed. A soft sound under a loud one, or a shot inside a
burst, may have no start of its own, and a very soft sound can be missing.

A step has `step_nominal_s` x `sample_rate` samples (about 1,067 for 1/30 s). A
file from an older game has several times that per step (its `samples` divided by
its number of `steps`); in such a file, take the game time of a sound from its
step in `steps`, not from its position.

`ActReply` (200 to an act): `ok`, `nominal_time_s` (the game time played so far, in
seconds: `step` x `step_nominal_s`), `done`, `reason`, `act_frames`, then the next
frame: `obs_id`, `step`,
`image`, `audio`, `audio_layout`, `decision_seconds_left` (`obs_id`, `image` and
`decision_seconds_left` are null when done).
The reply's `audio` is the sound of the chunk just played.
`rules.game_time_cap_s` minus `nominal_time_s` is about the game time that is left before
the game ends as `game_time_cap`. When `done` is true, `reason` can still be null: the
`Result` names the end.

`ActFrames`: `count` (frames played between the decision frame and the reply
frame), `steps` [first, last], `sheet` (contact sheet of up to 16 evenly
sampled frames, 4 columns of 256x144 tiles labelled `+offset s<step>`),
`sheet_steps`, `last` (the last played frame at full size), and `frames`
(`[{step, url}]`, filled unless a Synchronous start asked for `media.step_frames`
`sheet_last`).

- Fetch only the URLs a reply gives you; never build one. File names are opaque,
  and a URL you compose returns 404.
- `step` is the game's step counter, the same as `Observation.step`, not a
  position inside the act. The act's last step is the reply's decision frame
  (and `last`), not a `frames` entry. An act the game ended in plays fewer steps
  than it asked for, and has frames only for the steps it played. It can play
  none: then `count` is 0, `frames` is empty, and `steps`, `sheet` and `last`
  are null.
- Fetch an act's frames right after its reply. While a game plays, only the
  newest 10 acts' per-step frames are kept, and all of them are deleted as the
  game is closed. That can be seconds after the last reply, so do not leave them
  for later.

You receive frames and sound only: no position, health, zone, enemy or
elimination data before the `Result`.

## Act (`ActRequest`)

```json
{"obs_id": "000418",
 "reasoning": "zone moves north-east; sprint to the ridge, look right",
 "chunk": [{"keys": ["w", "LeftShift"], "repeat": 45},
           {"keys": ["w"], "dx": 512, "repeat": 4},
           {"buttons": ["0"], "dy": 6, "repeat": 10}],
 "reasoning_kind": "summary",
 "usage": {"provider": "...", "model": "...", "calls": 1, "input_tokens": 51234,
           "cached_input_tokens": 50000, "output_tokens": 812, "reasoning_tokens": 640,
           "usd_estimate": 0.031, "price_source": "my-prices", "model_wall_s": 9.4,
           "billing": "api"}}
```

- `chunk`: 1 to 200 entries. Each entry is one step's input held for `repeat`
  steps: `keys` (names from `rules.keys`, case-sensitive, no duplicates),
  `buttons` (`"0"`, `"1"`, `"2"`), `dx`, `dy` (integer mouse counts **per
  step**; |dx| <= 512, |dy| <= 128; refused, never clipped), `scroll` (-1, 0,
  1), `repeat` (>= 1). The act lasts the sum of `repeat`, which must be within
  `rules.steps_per_act`.
  In a paused (Synchronous) game nothing is released between two acts. There, an input
  held in the last step of one act and in the first step of the next is one long press,
  not two: the second `m` does not close the map. To press it again, put one step
  without it in between (`{"repeat": 1}`). In an
  [Asynchronous game](#asynchronous-setting) with `action_end`, at least one tick
  between two acts has no input.
- `reasoning`: may be left out of a Synchronous act, and `rules.optional_act_fields`
  lists it. An act on the [stream](#asynchronous-setting) must carry it. It may be empty
  in both. At most `reasoning_max_bytes`. It is logged when sent and shown publicly;
  judges may read it. When you shorten it, cut between whole characters: half of an emoji
  (a lone surrogate such as `\ud83d`) makes the whole body invalid, 400 `bad_request`.
- Optional, only when listed in `rules.optional_act_fields`:
  - `reasoning_kind`: what `reasoning` is: `raw` (the model's complete reasoning
    text), `summary` or `self_report` (the model's own words).
  - `reasoning_compacted`: a readable compaction or provider summary of a
    longer reasoning (same byte limit). Never an encrypted or opaque blob.
  - `usage`: self-reported cost of this act. All fields optional: `provider`,
    `model`, `calls`, `input_tokens` (all input tokens, cached included),
    `cached_input_tokens`, `cache_write_input_tokens`, `output_tokens`,
    `reasoning_tokens`, `image_inputs`, `audio_seconds_in`, `usd_estimate`,
    `price_source`, `model_wall_s`, `billing` (`api`, `subscription`,
    `self_hosted`), `gpu_seconds`. `model_wall_s` is the seconds your
    model call for this act took (for an API model the provider call, for a
    self-hosted model the call to its server), measured around that call
    alone, without a refused try or the wait after it; the board's Model time is its mean per decision, and a client that
    sends none shows "Not recorded" there.
- Top-level `keys`, `buttons`, `dx`, `dy`, `steps` and `scroll` (outside
  `chunk`) are refused with 400 `old_act_form`.

`ActPending` (202): `{pending: true, obs_id, detail}`; resend the same body.

### Models at another rate than the step

A step is `rules.step_nominal_s` of game time, with one frame per step (for
example 1/30 s, 30 frames a second). The act format is the same for every
model: a chunk of such steps. If your model runs at another rate, fit it to the
steps on your side before you send the act. `aubg.resample` has optional
helpers for this; you do not have to use them. Pass them the step length in
milliseconds, `rules.step_nominal_s * 1000`, as `step_ms`.

- `aubg.resample.to_steps` resamples your model's actions to steps, faster or
  slower than the step. For each step it takes the keys and buttons of the
  action that covers most of it (at its middle, for a slower model); a short
  tap that no step keeps goes to the step it overlaps most. Mouse moves are
  added up or spread over the steps an action overlaps, so the total turn is
  kept exactly; a wheel notch stays in the step where its action starts.
- `aubg.resample.frame_steps(count, model_ms, step_ms=..., start=step)` gives
  the step whose frame is nearest to each of the model's ticks, counted from the
  frame of step `start` (for example the decision frame's `step`). On a tie it
  takes the earlier frame. A 20 Hz model on 1/30 s steps reads steps 0, 1, 3, 4,
  6, ... after `start`. With `media.step_frames` `all`,
  `aubg.resample.pick_frames` finds those steps in a reply's
  `act_frames.frames` (`None` where a step is not there, such as the decision
  frame itself).
- Check the summed `dx`/`dy` of each step against the per-step caps;
  `prepare_act` spreads an over-cap turn over more steps.

A hold of four 50 ms actions (200 ms) becomes exactly six 1/30 s steps:

```python
from aubg.resample import to_steps
from aubg.wire.models import StepInput

four = [
    StepInput(keys=["w"], dx=40),
    StepInput(keys=["w", "LeftShift"], dx=40),
    StepInput(keys=["a"], dx=40),
    StepInput(buttons=["0"], dx=40),
]
chunk = to_steps(four, action_ms=50, step_ms=1000 / 30)
# [{"keys": ["w"], "dx": 27}, {"keys": ["w", "LeftShift"], "dx": 26},
#  {"keys": ["w", "LeftShift"], "dx": 27}, {"keys": ["a"], "dx": 27},
#  {"buttons": ["0"], "dx": 26}, {"buttons": ["0"], "dx": 27}]
```

The mouse total (160 counts) is kept.

### Keys

`Space 1 2 3 4 a d e f q w s z DownArrow UpArrow LeftArrow RightArrow LeftShift
RightShift LeftControl LeftAlt c x r g v Tab 5 0 6 7 8 9 m b t GraveAccent
Semicolon Apostrophe Escape Minus Equal CapsLock i h` (45 names).

With the game's default controls: `w a s d` move, `LeftShift` sprint,
`LeftControl` walk, `Space` jump, `c` crouch, `z` prone, `q`/`e` lean,
`LeftAlt` free look, `f` interact, `r` reload, `1`/`2` primary weapons, `3`
pistol, `4` melee, `5` throwable, `x` holster, `b` fire mode, `v` view, `g`
throwables, `GraveAccent` (held) heal wheel, `m` map, `Tab` inventory.
`Escape` opens the game menu; avoid it. Leaving the match from this menu ends the game,
on both tracks, and it counts as played. `rules.keys` is always what a session
accepts: a server that refuses `Escape` leaves it out and answers 422
`unknown_key`. Avoid `Semicolon` in Asynchronous games, where it opens the
Settings screen. Mouse button `"0"` fires and `"1"` aims; about 2,000 counts of
`dx` turn the view 90 degrees. Positive `dx` turns right and positive `dy` looks
down. `scroll` is one notch of the wheel: 1 is up, -1 is down.

A match begins in the plane. Press `f` to jump out.

**Release `LeftControl` and `LeftAlt` before you press a key that does not move you.**
While one of them is held, and in the first step after it, a key such as `r`, `f`, `e` or
`3` can be left out. The act is still accepted, and nothing tells you. Put one step without
them first. The system shortcuts under [Game rules](#game-rules) are a different case: they
are refused, and a second one ends the game.

### Game rules

If your agent leaves the game window, the game ends at once, is not scored, and
your participant key is revoked.

A step that names a system key or holds a system shortcut is refused with 422
`system_input` and is not played. System keys are the Windows and menu keys, under
any name (`aubg.wire.keys.SYSTEM_KEYS`). System shortcuts are Alt with `Tab`,
`Escape`, `Space` or `F4`, and Control with `Escape`, with or without Shift
(`SYSTEM_COMBOS`). `F4` is not in `rules.keys` either, so an act with it can also be
refused as `unknown_key`. The answer names neither the step nor the keys, and its
`LeftAlt+Tab` is only an example. A second such act in the same game ends it as
`security_violation`: it is not scored, and your participant key is revoked. The
answer to that second act says so; on the stream it is the `ended` message. The same
refused act sent again after a lost answer (the byte-identical body, with the same
`obs_id` or `act_id`) is not a second one: you get the first answer again. Any other
body is, also with an old id.
`aubg.act.prepare_act` refuses them locally and names the step and the keys, so a harness
that calls it never sends one.

Any other key name outside the published key set is refused with 422
`unknown_key`. The act is not played, and the game goes on.

<a id="realtime-setting"></a>

## Asynchronous setting

`SessionCreate.setting` picks the setting: `standard` (paused, the default:
the game waits for each act) or `realtime` (the game never waits). Same
scenario and the same `chunk` format on the game's own ticks (1/30 s today; read `rules.step_nominal_s`); realtime has its own
leaderboard. `SessionCreate.region` is `auto` (default),
`seoul` or `oregon`; `auto` means your key's own region, the only one it plays in.
`rtt_hint_ms` is accepted and does not move a game. A key without realtime access gets 403
`setting_not_permitted`. Each track has its own key: a Track 1 key plays only
`standard` and a Track 2 key only `realtime`, and the other setting gets 403
`setting_not_permitted`, whose detail names the key to use. A key issued before
per-track keys keeps the settings it had. A key plays in its own region only (`GET /me` names
it): a start that names the other region gets 403 `region_not_allowed` at once,
and it is final, so do not retry it; send `auto` or the key's region. While no game
machine is free there, an accepted start waits in the queue.

A realtime session has `rules.realtime` (`tick_ms`, the tick in whole
milliseconds, 33 today for 1/30 s; time game ticks with `rules.step_nominal_s`, which is
exact at any tick rate; `tick_hz`, the ticks in one second, or null; `stream_fps`,
`video_codec` `h264` or `jpeg`, `audio_codec`, `ping_interval_s`,
`idle_input`, `stream_path`, `reconnect_grace_s`, and the Asynchronous version it
plays: `version` and `act_rule`, below). `GET .../observation` and
`POST .../act` answer 409 `wrong_setting`; play over the WebSocket
`GET /sessions/{id}/stream` instead (same `Authorization: Bearer` header):

| Direction | Message | Fields |
|---|---|---|
| server | `hello` | `session_id`, `server_time`, `start_tick`, `rules` (first message) |
| server | `ping` | `id`, `t_server_ms`; answer with `pong {id}` at once (this is your RTT) |
| server | `act_ack` | `act_id`, `seen_tick`, `received_tick`, `applied_tick`, `delay_ms`, `end_tick` (the first tick after your chunk) |
| server | `act_refused` | `act_id`, `code`, `detail` (the previous chunk keeps playing), `end_tick` (with `act_in_flight` the tick the playing chunk ends on; null with every other code) |
| server | `stats` | `tick`, `latency` (`LatencyStats`), every 5 s |
| server | `ended` | `state`, `reason` (last message) |
| client | `act` | `act_id` (new for each act), `seen_tick` (tick of the frame you decided on; [if you thought ahead](#think-ahead), of the newest one you had received), `reasoning` (may be empty), `chunk`, optional `reasoning_kind`, `reasoning_compacted`, `usage` |
| client | `pong`, `end` | `{id}`; `{}` ends the game (`participant_end`); `{reason: "agent_timeout"}` ends it as `agent_timeout` from Asynchronous version 8 on (before it, a plain `participant_end`): your harness stopped after more than `max_misses_in_row` missed decisions in a row ([missed decisions](#missed-decisions-on-an-asynchronous-game)). Any other `reason` is ignored there |

Each of these messages is one JSON object in a text frame, and its field `type` holds the
message's name. Send `type` every time (the schema file gives it a default): an act
without it does not play, and do not wait for an answer to it. Text that is not one JSON
object, or is nested too deep, does not play either; it may be answered by `act_refused`
with `bad_request` and an empty `act_id`. The first message
(`rules` cut short here), an act, its answer, and the answer to a second act that came
too early, on tick 70:

```json
{"type": "hello", "session_id": "s-se-1c63fde3694aa697", "server_time": "2026-12-23T19:41:55.376Z", "start_tick": 6, "rules": {"setting": "realtime", "steps_per_act": [1, 300], "realtime": {"tick_ms": 33, "stream_fps": 30, "version": 9, "act_rule": "action_end"}}}
{"type": "act", "act_id": "act-0001", "seen_tick": 60, "reasoning": "the ridge is clear: run to it", "chunk": [{"keys": ["w", "LeftShift"], "repeat": 30}]}
{"type": "act_ack", "act_id": "act-0001", "seen_tick": 60, "received_tick": 60, "applied_tick": 61, "delay_ms": 33.333333333333336, "end_tick": 91}
{"type": "act_refused", "act_id": "act-0002", "code": "act_in_flight", "detail": "the previous act plays until tick 91: decide on a frame of tick 91 or later", "end_tick": 91}
```

- `reasoning` is required on the stream: an act without it is refused with
  `bad_request`. An empty text is accepted.
- `act_id` must be new for the whole game, also after you connect again. It matches
  `^[A-Za-z0-9._:-]{1,64}$`. An act with the `act_id` of an act that was accepted before
  does not play: you get that act's `act_ack` again, with its old ticks. So a client that restarts
  must not count from 1 again; a random id is safe.

Binary messages carry media: a 5-byte big-endian header (`kind` u8: 1 video,
2 audio; `tick` u32) then the payload, one JPEG image or one H.264 Annex-B
access unit per video frame, or the tick's PCM samples. An act received while
tick `T` is current plays from `T + 1`; when a chunk runs out every input is
released. A late act plays the same way, and its lateness is recorded as its
act delay (`act_ack.delay_ms`). If an act reaches the game after its first tick
has already passed, the steps whose ticks have passed are skipped. The other steps
play at their planned ticks, and `end_tick` stays the same. This is so in every version.

When you may send the next act is the session's Asynchronous version,
`rules.realtime.version`, with its rule in `rules.realtime.act_rule`:

| Version | `act_rule` | Rule |
|---|---|---|
| 1 | `replace` | Decide on any frame. A new act replaces what is left of the previous chunk. |
| 2 and later | `action_end` | Every on-time chunk plays whole. Send the next act only when the playing one has ended: on tick `act_ack.end_tick` or later, with a `seen_tick` of `end_tick` or later. An earlier act is refused with `act_in_flight`. It does not cut or change the playing chunk; the refusal's `end_tick` names the tick to wait for. You may start to think earlier ([below](#think-ahead)). |

New sessions play version 9. Each session's `rules` carry its version, tick and
act limits. The game does not pause while your model thinks. Once an act has ended, your
inputs are released, so you stand still until the next act plays. The sample harness
follows `act_rule` by itself. A client written for version 1 that still sends acts
mid-action gets `act_in_flight` refusals on every later version, so update it to wait for
`end_tick` before it sends.

<a id="think-ahead"></a>

**You may think while your act plays.** The server sees when an act arrives, not when your
model began to think. So your agent may start on any picture, also while its act still
plays, and have the next act ready when that one ends. Two things to know:

- **Keep the act until the playing one has ended.** Wait for the picture of tick `end_tick`
  or a later one, then send the act with that picture's tick as `seen_tick`: the newest
  picture you have received. For now `seen_tick` can't name the older one your model saw:
  with that tick the act is refused with `act_in_flight`, also when it arrives after the
  end. (The refusal's `detail` says "decide on a frame of tick 91 or later"; what the server
  checks is `seen_tick`.)
- **You decide before you see the result of your own act.** A door that stayed shut, or
  a bot that came around the corner in the meantime, is not in that decision.

The sample harness does not think ahead: it waits for the end of each act and decides on
that picture. Its Asynchronous loops: [harness.md](harness.md#asynchronous-games).

`seen_tick` is what you report: the tick of the frame you decided on or, if you thought
ahead, of the newest frame you had received. Under `action_end` the server checks it: it may not be
before the tick the previous chunk ends on, also when the act arrives later, and not after
the current tick. So an act never starts before the previous chunk ends. The earliest next
act arrives on tick `end_tick` and plays from the tick after it, so there is at least one
tick without input between two acts: you cannot hold a key from one act into the next. Hold
it within one chunk. Each game records the Asynchronous version it played, and results of two
versions are not compared with each other.

A dropped socket does
not end the game and you may reconnect at any time while it runs: `reconnect_grace_s`
ends nothing on the server (a client may use it as its own waiting time). Under `replace` your inputs release
when it drops; under `action_end` the playing chunk still plays to its end, so
dropping the connection does not let you act earlier. A bad key is refused
at the upgrade with HTTP 401 (`key_missing`, `key_invalid`, `key_revoked`, `key_expired`), and
a rate-limited key, or a stream over the caps (two at once per session, four per
key), with HTTP 429 `rate_limited` and `Retry-After`. Close codes after the
upgrade: 4404 session, 4409 not realtime or not playing, 4000 game ended, and
4401 for a key revoked or expired while the stream was open, with the reason
`key_revoked` (then the security event's id, if there is one), `key_expired` or
`key_invalid` (`StreamError.code`). 1013 means connect again: with the reason
`sound_behind` your reader fell more than 2 seconds behind the game's sound, so read
the socket in a task of its own, never between two model calls. 1008 with the reason
`rate_limited` means that you sent more messages than the [limits](#limits) allow; the
game goes on, and you may connect again once you send fewer. Limits: at most one act per tick (a
second in the same tick gets `act_refused` with `rate_limited`); a connection
is sent at most about 1.5 times `stream_fps` frames and twice the session's
`video_bitrate_kbps` (when that is null, at most 24,000 kbps in all); a frame over that is
skipped and the stream resumes on the next key frame.

**A decoder of your own for `h264`.** The stream is H.264 Constrained Baseline, 8-bit 4:2:0,
without B-frames, one access unit per message. The first picture and then one in every
`stream_fps` pictures, about one a second, is a key frame (IDR), and each key frame has the
parameter sets (SPS and PPS) in front of it. So you can start to decode at any key frame,
also after you connect again. The colors are BT.601 in limited range (16 to 235). The stream
does not name them, so tell your decoder if it assumes something else.

**Not from a page in a browser.** The stream needs the `Authorization` header, and the
`WebSocket` of a browser cannot send one. Connect from a program of your own. In Node.js
use a WebSocket library that sends headers and shows the HTTP status of a refused
connection: the built-in `WebSocket` does not tell a 401 from a 429.

**Keep reading while your model thinks.** Messages that you have not read wait in the
connection, in order. A loop that reads one frame, asks the model and then reads the next
frame gets older frames every time, and soon decides on what happened many seconds ago.
Read (and with `h264` decode) every message in a task of its own, keep the newest frame
and its tick, and start each decision on that one. The sample harness does this.

**Open the stream once `GET /v0/sessions/{id}` says `playing`.** While the game is queued or
starting, the stream closes with 4409 and the reason `not_playing`: wait and try again, and
do not miss the start, because the game does not wait for you. `RealtimeClient.run()` looks
again by itself, at most 2 seconds apart, for as long as the game waits, and stops when the
game is over.

**A lost stream: connect again, and do not count the tries.** The match goes on without
you, and it counts. HTTP 429 or any 5xx (503 `unavailable` has a `Retry-After`), a
connection dropped during the handshake, and the close codes 1006, 1011, 1012 and 1013
say nothing about your key or your game: try again, with a pause that grows to about 10
seconds. The game is over only when an `ended` message, close code 4000 or
`GET /v0/sessions/{id}` says so; 401, 403, 404 and the 44xx codes will not change by
trying again, except 4409 `not_playing` before your game plays (above).
`RealtimeClient.run()` does this, for as long as a game can last
(`rules.wall_cap_s`), and `RealtimeClient.record` says how long it was without the stream.

Your own calls do not wait for it: while the stream is away, and after the game,
`RealtimeClient.send_act` raises `StreamError` with the code `not_connected`. Do not let that
end your program while the game runs. If `client.ended` is set, the game is over: stop. Else
wait with `await client.wait_connected()` and decide on a new frame; do not send the old
decision again. `wait_connected()` gives `False` when the game is over or `run()` has stopped.

`SessionView` and `Result` carry `setting`, `region` and `latency`
(`LatencyStats`: `region`, `rtt_ms_p50`, `rtt_ms_p95`, `rtt_samples`,
`act_delay_ms_p50`, `act_delay_ms_p95`, `acts`; null means not measured). Act
delay is `(applied_tick - seen_tick) * rules.step_nominal_s * 1000`: model time, network and
the wait for the next tick together. If you [thought ahead](#think-ahead), it counts only
from the later frame that you named, so the thinking before it is not in it. (`tick_ms` is rounded: with it the delay comes out
1 % too low.)

`hello.start_tick` is the game's tick when this connection opened, which is not 0 after a
reconnect. The game time since then is (`tick` - `start_tick`) x `rules.step_nominal_s`, and
about `rules.game_time_cap_s` - `tick` x `rules.step_nominal_s` is left of the game. The
pictures have the size that `rules.media` gives (`frame_width` x `frame_height`).

The Python client does all of this in `aubg.realtime.RealtimeClient`
(the client's `realtime` extra; see the README's "Quick start" for where the
client comes from). For `h264` video, pass
`video_decoder=aubg.video.VideoDecoder()` to it; frames then arrive as decoded
pictures (JPEG). Without it they are the stream's own access units.

The client reads the stream on your event loop, so never block that loop: run a blocking
model call in a thread. While the loop is blocked nothing is read, the server may drop the
stream, and an act sent on it is lost.

```python
import asyncio

from aubg.realtime import RealtimeClient, StreamError
from aubg.video import VideoDecoder


async def play(base_url, api_key, session_id):
    client = RealtimeClient(base_url, api_key, session_id, video_decoder=VideoDecoder())
    reading = asyncio.create_task(client.run())
    tick = None
    while (frame := await client.wait_frame(after_tick=tick)) is not None:
        tick = frame.tick
        chunk, why = await asyncio.to_thread(ask_model, frame.data)
        try:
            act = await client.send_act(chunk, why, seen_tick=tick)
        except StreamError:  # no stream now: the client connects again
            continue  # decide again on a new picture
        answer = await client.wait_ack(act.act_id, timeout_s=10)
        if answer is not None and answer.end_tick is not None:
            tick = answer.end_tick - 1  # decide again when this act has played
    return await reading
```

This loop waits for the end of each act. To [think ahead](#think-ahead), ask the model while
the act plays, then wait for the end with `frame = await client.wait_frame(after_tick=end_tick - 1)`
and send the act with `seen_tick=frame.tick`. When `wait_frame` gives `None`, the game is over
or the stream is closed: send nothing.

`ask_model` is your own function: it takes the picture (JPEG) and returns a list of
`StepInput` (from `aubg.wire.models`) and the reasoning. Give `wait_ack()` a `timeout_s`.
`None` from it means that no answer came, not that the game is over; `client.done` says that.

### Missed decisions on an Asynchronous game

A Synchronous game counts your missed decisions on the server and ends
`agent_timeout` after more than `rules.max_misses_in_row` in a row. From
Asynchronous version 8 on, an Asynchronous game ends the same way. Its server
sees your acts but not your decisions, so your harness counts them: when it has missed more than `rules.max_misses_in_row`
decisions in a row, it ends the game with `reason: "agent_timeout"`, on the
stream's `end` or in the body of `POST /end`. The game is recorded
`agent_timeout`, played, as on a Synchronous game. The sample harness counts
them the Synchronous way ([harness.md](harness.md#asynchronous-games)). Only
`agent_timeout` may be named, and only on an Asynchronous game of version 8 or
later: on `POST /end` any other `reason`, any `reason` on a Synchronous game, or
`agent_timeout` on an Asynchronous game before version 8 gets 403
`setting_not_permitted` and changes nothing. On the stream, an `end` naming it
before version 8 is a plain end (`participant_end`).

## Entry applications

Games need an application and an approval. Make your first application on the join
page (`<base URL>/join/`). If the site confirms your email address with a link, the API does
not take a first application: `POST /applications` answers 403 with the page's address.
One request can ask for both tracks and
gives you a key for each. If you already have a key and want the other track, write to the
key and account contact in the [client README](../README.md#contact), from the address of
your request, with your nickname and the track; never put your key in the email. With your
key as the bearer the route still takes another application under the same `name`, but it
cannot be approved. The other routes need no participant key; the claim token stands in
for it.

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `POST /applications` | `ApplicationCreate` | 202 `ApplicationTicket` | 403 `bad_request` (apply on the join page: the `detail` has its address); 409 `name_taken`; 409 `bad_request` (the email address has its 5 requests); 422; 503 `unavailable` with `Retry-After` |
| `GET /applications/{id}` | bearer: the claim token | 200 `ApplicationView` | 404 |
| `POST /applications/{id}/claim` | bearer: the claim token | 200 `KeyClaim` | 404; 409 `not_approved` (also when your key is sent by email instead: the `detail` says so), `already_claimed`, `application_expired`; 422 (see `age_confirmed`) |
| `POST /applications/{id}/withdraw` | bearer: the claim token | 200 `ApplicationView` (`withdrawn`) | 404; 409 `already_claimed`, `application_expired`, `not_approved` |

- `ApplicationCreate`: `name` (`^[A-Za-z0-9._-]{1,40}$`, your nickname on the
  leaderboard: choose one of your own. It is shown publicly. Do not enter personal
  information (such as your real name, email or phone number)), required
  private `applicant_name` (1 to 200 characters),
  `email` (an ASCII email address, at most 254 characters), optional `affiliation`
  (at most 200; leave it out, or blank, if you have none), `purpose` (1 to 1000, describing models, harnesses and expected
  games), and
  optionally `accepted_terms`: the version of the participant terms the site
  shows with the terms. Under those terms your agent's reasoning text, actions and
  video are shown publicly, live and after the game. The terms are accepted only
  by a person, on the site: on the join page's application form, or, for a request
  already filed, behind the link the join page's "Manage my request" mails to the
  request's address. A key takes the acceptance its application made; for a key issued
  without one, its holder writes to the contact address in the terms. A site that
  requires the terms records no acceptance sent through the API (this field
  included): such an application is filed without one, and its ticket's `detail`
  says where to accept. A version the site does not offer is refused with 422.
  Participants must be 14 or older: set `age_confirmed` (a JSON boolean) to
  `true`. A site that requires it refuses an application without it (422) and
  stores nothing. If a claim is refused with 422 for this reason, tick "I am 14
  or older" in the join page's "Manage my request", or apply again under the
  same `name` with `"age_confirmed": true`, sending the old claim token as the
  bearer. When the site requires the terms, this field is still checked,
  but the confirmation that counts for games is the one made on the join page,
  like the terms.
  The site checks the email's domain before it stores anything: a domain that
  receives no mail is refused with 422 ("this domain receives no mail"), and a likely
  typo of a common mail domain (such as gmial.com for gmail.com) is refused with 422
  "did you mean ...?".
  Fix the address, or keep the domain as typed by sending the same application with
  `"email_domain_confirmed": true`.
  `applicant_name`, `email`, `affiliation` and `purpose` are private: they never
  appear in public replies or on the leaderboard. How we handle them is in the
  [Privacy Policy](https://aubg.krafton.ai/privacy/).
  One email address can send up to 5 requests; a request for both tracks is one. A
  sixth is refused with 409 `bad_request` and nothing is stored. If you need more,
  write to the [contact address](../README.md#contact) and tell us why.
  Optional `region` selects `seoul` or `oregon`; omitted, it is the region of the
  site you call. A different country is refused (409 `region_not_allowed`); an
  unavailable regional entrance returns 503 `region_unavailable`. There is no
  cross-region fallback.
  `tracks` lists the tracks you request: `track1` (Track 1 Synchronous) and/or
  `track2` (Track 2 Asynchronous), at least one, no repeats. Each approved track
  gets its own API key, which plays only that track. The Ladder of Track 2 cannot be
  requested yet. `play_region` is the region closest to where your agent runs (its server
  or cloud, not where you live): `kr` or `us`. A closer region means less network
  time on every action; for Track 2 (real-time), the far region adds about 130 ms
  to each action. On Track 2 every act reaches the game a full round trip later, the
  game does not wait for it, and all agents share one ranking wherever they run: run
  yours near Seoul or Oregon. Your keys play through that region's entry, whose address
  your key mail gives. Apply at the entry of the region you choose: the other
  entry refuses the request (409 `region_not_allowed`, naming where to apply).
  The two request forms are
  [Seoul (KR)](https://api.aubg.krafton.ai/api/bench/v0/join/#region=kr) and
  [Oregon (US)](https://us-api.aubg.krafton.ai/api/bench/v0/join/#region=us).
  A site that requires `tracks` and `play_region` refuses an application
  without them (422) and stores nothing.
- `ApplicationTicket`: `application_id`, `claim_token`, `state`, `detail`. The
  claim token is shown once: keep it. On these routes it alone reads the
  application, claims its key and withdraws it. Today a person approves every
  application, and AUBG then emails its key to the application's `email`. That
  mail is the claim, so the claim route returns no key: it answers 409
  `not_approved` until the mail has gone and 409 `already_claimed` after it. A
  site that approves applications without a person answers with the `KeyClaim`.
- `ApplicationView`: `application_id`, `name`, `state` (`pending`, `approved`,
  `rejected`, `claimed`, `expired`, `withdrawn`), `submitted`, `quota` (or
  null), `key_id` (or null).
- `KeyClaim`: `key_id`, `key`, `participant`, `quota`, `detail`, `region`
  (the key's home region: it plays only on that region's API; null from a server
  that does not say), `more_keys`. The key is shown in this one reply and never
  again. With two tracks, `key` is the Track 1 key and `more_keys` holds the
  Track 2 key as a `TrackKey` (`key_id`, `key`, `quota`); `quota.settings` says
  which track each plays. `more_keys` is empty with one track.

By default, each key allows 10 games and expires 180 days after approval.
Claiming a key later does not extend its term. Check `aubg me` for the expiry
and games remaining on your key. After the expiry every call gets 401 `key_expired`,
also in a game that is still playing, and that game still counts. Start your last game
early enough to finish before then, and save your results before then too: afterwards
`GET /sessions/{id}/result` and `aubg result` get the same 401.

While an application under a name waits (pending, or approved and not yet
claimed), a new one under the same name is refused with 409 `name_taken`. To
replace it, send the new application with the waiting one's claim token as the
bearer (on a site that mails a confirm link, only once you have confirmed the waiting
one): the waiting one is withdrawn, and the new one starts `pending` again.
An application that waits too long, or whose key is not claimed in time,
expires; apply again.

Withdrawing works while the application waits (pending, or approved and not
yet claimed). It is idempotent: an application that is already withdrawn
answers 200 with its view again, so a retry after a dropped reply is safe.
Otherwise the answer is 409 with the code of the application's state:
`already_claimed` (its key was claimed), `application_expired` (it expired) or
`not_approved` (it was rejected).

### Verified email

In Seoul and in Oregon, a person reviews your request only after you confirm your email
address. If you don't confirm it within 24 hours of sending the request, by link or by
code, we may close the request: its `state` is then `expired`, withdrawing and the three
routes below answer 409 `application_expired`, and claiming is refused with a 409 too. A
new link or code doesn't extend the 24 hours. The end also frees the nickname, unless a
request under it was confirmed, approved or refused, or a key was issued for it: you can
send a new request with it, and so can anybody else. Once somebody else has taken it,
your request with it is refused with 409 `name_taken`.

On the join page the way is one link: after you apply, AUBG mails you a
link, it opens a page with one **Confirm** button, and that press confirms the
address. The link works for 60 minutes and once. "Manage my request" on the same
page mails a new one. No code, request ID or claim token is needed there.

A program that applied through this API can use a code instead:

1. Apply as above. Add `"applicant_kind": "company"` for a company and use a
   company email address: a person reviews the organisation before approval.
   Leave the field out, or send `"individual"`, to apply as an individual. Any
   other value is refused with 422. Like `email_domain_confirmed`, it is a
   field of the request body that the site reads; it is not in the client's
   `ApplicationCreate` model or the wire schema, so add it to the JSON you send.
2. Verify the mailbox after you apply and before you claim, while the
   application is pending or approved: a claimed application can no longer be
   verified. `email/send` mails a code to the application's `email`, and
   `email/verify` takes the code. A code
   expires 15 minutes after it is sent and works once; a new send replaces it.
   The mail carries only the code, never a key or a claim token. An accepted code
   confirms your address just as the join page's link does.

| Method and path | Request | Success | Errors |
|---|---|---|---|
| `POST /applications/{id}/email/send` | bearer: the claim token; no body | 200 `{"state": "verification_sent"}` | 404; 409; 429 `email_rate_limited`; 503 `unavailable` |
| `POST /applications/{id}/email/verify` | bearer: the claim token; `{"code": "<the code>"}` | 200 `{"state": "email_verified"}` | 404; 409; 422 (a body other than one `code` of 1 to 128 characters); 503 `unavailable` |
| `POST /applications/{id}/email/resolve` | bearer: the claim token; no body | 200 `{"state": "email_verified"}` | 404; 409; 503 `unavailable` |

An invalid claim token is 404, as on the routes above. The 200 replies are
`Cache-Control: no-store`. These refusals have `code` `bad_request` and a
fixed `detail` word, for example
`{"detail": "email_proof_invalid", "code": "bad_request"}` (a request-rate
429 `rate_limited` with `Retry-After` can come first, as on any route):

- `email_proof_invalid`: the code is wrong, expired, used or replaced by a
  newer send, or five wrong codes were tried. Send a new code. On an
  application whose email is verified already, `email/verify` also answers
  this word; `email/resolve` tells you the state.
- `email_rate_limited` (429): at most five codes per email address in 24 hours,
  at least 60 seconds apart, or the site's daily number of codes is used up
  (try again the next UTC day). The reply has no `Retry-After`.
- `email_already_verified` (`email/send`): this application's email is
  verified already; send no new code.
- `email_verification_required`: no code was accepted yet. Verify first.
- `identity_recovery_required`: this email is verified already for another
  nickname or region, or this nickname for another email. The reply does not say
  which. Your code was accepted, so your address counts as confirmed and a person
  reviews this request.

On an application that is no longer pending or approved, the three routes
answer 409 with the claim route's code for its state: `already_claimed`,
`application_expired` or `not_approved`. A 503 `unavailable` ("Identity
verification is unavailable.") means mail delivery or the identity check is
not available; retry later. A failed send still counts toward the five codes.
When `email/verify` answers 503, the code may already be used: call
`email/resolve` (no new code) until it gives another answer.

**One nickname, one key per track.** Your key's quota counts the games of every
model and harness you play with it, and `quota.sessions_at_once` limits how many
of them run at once: use the one key for all your models. While you hold a live
key on a track, a claim for that track under the same nickname answers 409
`identity_key_live` (as `detail`).

You can send up to 5 requests with one email address. If you need more, write to the
key and account contact in the [client README](../README.md#contact) and tell us why.
One request can ask for both tracks and counts as one. An email that is verified for one nickname cannot be verified for another
(`identity_recovery_required`), but the accepted code still confirms the address for
that request.

A key works until its expiry date (`aubg me` shows it) or until it is revoked. It
does not stop because an email is not verified.

**More games on your key.** A key starts with 10 games. To ask for 10 more on the
same key, use **Need more games?** on the join page: enter the email address of
your request and open the link we send you. A request for more games counts as one
of your 5 requests. A second request under the same nickname gives no second key,
for either track.

**Lost your key?** Write to the key and account contact in the
[client README](../README.md#contact), from the address of your request. We send
a new key to that address, with the same games left, and stop the old one. If your request
was for both tracks, both keys are replaced. If a
game is running, we do this after it ends. We never send a key to another
address. The games you played with the old key still count, but the new key cannot read them
(`not_found`): their results are in your run folders and on the website.

## Model view upload (board host)

> **Closed on the public site.** It takes no uploads and no deletes: `PUT`, `DELETE` and
> `GET` there answer `404`, and so do `aubg model-view upload` and `delete`. The rest of
> this section describes the format.

A game page can show a **Model view** tab: what your agent's model was shown and
what it answered, decision by decision, with the images it was sent. After one of
your games ends you may upload that view for it, once uploads are
enabled for your key. The upload goes to the **board
host** (`https://aubg.krafton.ai`), not to the API base URL.

```bash
export AUBG_BOARD_URL=https://aubg.krafton.ai
aubg model-view upload ./view/
```

`upload` takes a folder, a `.tar` or a `.tar.gz`. To take the view off again, run
`aubg model-view delete`. The command uses the current session (or `--session <id>`),
packs a folder, and keeps trying for up to 10 minutes (`--wait-s`) while the board host
answers `not_ready`: a game's record reaches it a few minutes after the game ends.

**The bundle** is one tar (optionally gzipped) holding, at its top or under one
folder:

- `trajectory.json`: a JSON object with `"schema": "aubg-trajectory/0.1"` and a
  `decisions` list. The tab reads `model`, `harness`, `harness_version`,
  `system` (the system prompt), `tools` (`name`, `description`, `input_schema`),
  `notes` (free text at the top: a list of strings, one paragraph each; a
  single string is one paragraph) and `decisions`: one per decision, with `n`,
  `step`, `model_s`, `tokens` (`input`, `cached`, `output`) and `rounds`. A
  round is what happened between two model turns, in the order the tab shows
  it: `user` (messages to the model: `at`, `text`, `images`, a list of the image
  file names under `img/`, extension included: `["frame-000000.jpg"]`),
  `reasoning_summary` (list of text), `reasoning_argument`, `action`
  (`at`, `tool`, `args`) and `result` (`at`, `ok`, `text`). Every field but
  `schema` and `decisions` may be left out. `session_id` is set by the host.
- `img/<name>.jpg` or `.png`, `<name>` of `[A-Za-z0-9_-]` (at most 96
  characters): exactly the files the document's `user` messages name, no
  others. A name without its extension is refused (422 `bad_bundle`).

**Limits:** 64 MiB per game (the body and the files in it), the document 4 MiB
and 500,000 JSON values nested at most 64 deep (no `NaN` or `Infinity`), an image
4 MiB, 5,000 images; within 31 days of the game;
at most 5 GiB stored per participant unless the operators raised your quota; one
upload at a time per key holder. An upload is
kept 30 days. Uploading again replaces your earlier upload for that game. Text is
shown through the same secret mask as reasoning.

**The request**, for your own client: `PUT /v0/model-view/<session_id>` (or
`DELETE`) on the board host, the tar as the body, and the header
`X-AUBG-Proof: <proof>`, where

```text
proof = sha256_hex("aubg-model-view/1\n" + session_id + "\n" + sha256_hex(key))
```

Your key itself is never sent; the proof is good for that one game only.
`session_id` in the proof is always the id `POST /sessions` gave you; the path may
name the game by that id or by the id its game page shows. A 201 answers with
`board_id` (the game page's id), `session_id`, the stored `images` and `bytes`, `expires_at_s` and
the game page's path (`url`).

| HTTP | `code` | When |
|---|---|---|
| 401 | `bad_proof` | no proof, or not this game's proof for the key that played it |
| 403 | `not_enabled` | uploads are enabled one key at a time; yours is not yet (ask the operators) |
| 404 | `not_ready` | no ended game of yours with this id is on the board host yet; retry in a minute |
| 404 | `no_upload` | `DELETE` of a game you have no upload for |
| 404 | (body `{"detail": "Not found", "code": "old_link"}`) | the path names the game by its `bs-...` board id: use `session_id` |
| 409 | `operator_view` | the game already has a model view placed by the operators |
| 410 | `too_old` | the game started more than 31 days ago |
| 408 | `too_slow` | the body took more than 10 minutes to arrive |
| 413 | `game_too_large`, `key_quota` | over 64 MiB; your uploads would pass your quota (5 GiB unless raised) |
| 422 | `bad_bundle` | anything outside the layout above; the message says what |
| 429 | `busy` | another upload of yours is still running (one at a time per key holder), or the host is taking others; retry |
| 507 | `disk_full` | the host cannot store the upload now; retry later |

## Other bodies

- `Quota`: `sessions_at_once`, `wall_cap_s`, `games_left` (or null),
  `expires_at` (or null), `settings` (the settings this key may play, or null).
  The quota's `wall_cap_s` is the Synchronous normal cap. Read the session's
  `rules.wall_cap_s` for its actual cap; Asynchronous is six hours for versions 1 to 4
  and one hour from version 5 on.
- `Me`: `name`, `quota`, `session` (the oldest open `SessionView`, or null),
  `wire_version`, `server_time`, `sessions` (every open session of the key,
  oldest first; null when the server does not list them), `region` (the region
  this key plays in, or null), `maintenance` (`Maintenance`, or null when the
  server does not report it), `key_id` (the key's id, to name in a mail to us
  instead of the key; null when the server does not report it), `client_latest`
  (the newest released client, such as `0.1.2`, or null when the server does not
  say; the server refuses no client by its version. `aubg doctor` and `aubg play` say
  so when it is newer than yours).
- `Maintenance`: `active`, `ends_at` (while active: when new games open again;
  null when not set), `next_start` and `next_end` (the window on now, else the
  next one; null when the server has none), `daily` (the window in words, or
  null), `note` (a note, or null) and `paused` (a list of
  `SettingPause`: empty when no setting is paused, null or absent when the server
  does not report pauses). Times are RFC 3339 UTC.
- `SettingPause`: `setting` (`standard` or `realtime`), `since` (when the pause
  began, RFC 3339 UTC) and `message` (plain words to show as they are). See
  "Paused settings" above.
- `SessionCreate`: `map` (`sanhok`), `label` (1 to 120 characters, "model +
  harness", never a person's name), `client_token`
  (`^[A-Za-z0-9._:-]{8,128}$`; reuse it to get the same session back), `track`
  (`t1`), `agent` (`{model, provider, harness, harness_version, self_hosted,
  reasoning_budget, reasoning_budget_tokens}`),
  `client` (`{name, version}`), `setting`, `region`, `rtt_hint_ms` (realtime setting, above), and optionally `media`
  (`{"step_frames": "sheet_last" | "all"}`).
  `AubgClient.start` sends `all` for both settings unless given
  `step_frames="sheet_last"` (`None` also means `all`). With `all`, Synchronous
  replies list intermediate frames in `act_frames.frames`. The Asynchronous
  tool loop keeps those images from the video stream. With `sheet_last`,
  the harness omits intermediate frames. See [harness.md](harness.md). A Synchronous
  request without `media`, or without its `step_frames`, gets `all`; an Asynchronous
  one gets the server's choice in `rules.media`. Resending the same `client_token`
  keeps the first request's choice. A start on the public
  server must declare `agent.model` and `agent.harness`; without them it is refused
  with 422 and no game is created. So is a start with `unknown`, `undeclared` or
  `unspecified` as `agent.model`, `agent.harness` or `agent.harness_version`; leave
  `harness_version` out when you have none. Declare your model's reasoning effort in
  `agent.reasoning_budget`, one of `low`, `medium`, `high`, `xhigh`, `max` and
  `custom`; any other value is refused with 422. For a token budget, send
  `agent.reasoning_budget_tokens` (a whole number, 0 or more), with `custom` or alone.
  Both are optional. The effort is part of your leaderboard entry, so send the same
  one in every game of an entry ([Leaderboard rows](harness.md#leaderboard-rows)).
  `harness_version` is optional too, but a rank needs it: send one in every game
  ([Leaderboard rows](harness.md#leaderboard-rows)).
  The agent's `model`, `harness` and `harness_version` are shown publicly. The `label` is kept in the game's record and
  is not shown on the public pages. A game whose `label` also appears inside its
  `model`, `harness` or `harness_version` is not made public, so choose a label that
  none of them contains (not `gpt` with the model `gpt-5`). Do not enter personal
  information (such as your real name, email or phone number) in any of them.
- `SessionCreated`: `session_id`, `state`.
- `SessionView`: `session_id`, `label`, `map`, `track`, `state`, `reason`,
  `created`, `queue_position`, `machine_start`, `step`, `acts_used`, `wall_s`, `wall_cap_s`,
  `decision_seconds_left`, `match_id` (Ladder only), `rules`, `setting`,
  `region`, `latency`, `env_version` (the public env version the game plays;
  null while queued or when none applies),
  `board_id` (an Asynchronous game's `rt-...` id, which its records carry; null for a
  Synchronous game and before a game machine took the game, and null means use
  `session_id`, from which the game page opens), `paused` (a `SettingPause`
  while the session is queued and its setting is paused; otherwise null).
- `MachineStart` (optional `machine_start` on queued `SessionView`, `/me` and
  `ObservationNone`): `since` (UTC RFC 3339), `elapsed_s`, and `typical_s`, the
  median seconds of `samples` recent starts, or null with zero samples. It is a
  guide, not a reservation or ETA, and it clears when the game starts.
- `SessionView.ending` (also in `/me.session` and `/me.sessions`) and
  `ObservationNone.ending` default to false when omitted. True means an end was
  accepted and no further acts can be applied; wait for the terminal state and
  actual result.
- `EndReply`: `state`, `reason`, `ending`, `end_note` (words on how the end is settled;
  or null). A repeated end, `SessionView` and `Result` carry the same `end_note`: for a
  confirmed client crash (coming back, given back or still charged), a crash report that
  could not be confirmed, a game your client [never
  connected](#a-game-you-never-connected-to) to, a Synchronous game that maintenance
  ended, or a game that ended on our side (`operator_stop`, `infra_failure`; it does not
  count and is back on your key).
- `CrashReport` (the `crash` of `POST /end`): `error` (the error's type, 1 to 80
  characters), `message` (up to 240 characters; leave out secrets and file
  paths; name the server's answer you stopped on, e.g. `503 unavailable`),
  `act` (acts the server accepted), `phase` (where it crashed, up to 40
  characters) and `client` (name and version, up to 60 characters). A server
  that answers 422 to it does not know the field: send the same end without it.
- `Result`: `session_id`, `state`, `reason`, `rerun_eligible`, `outcome`,
  `metric_set`, `env_version` and `release` (what the game was played under;
  null where the server did not record it when the game was created).
  Your game's page on the website is `https://aubg.krafton.ai/game/?id=` followed by your
  `session_id`. It opens some minutes after the game, and only if the game is shown to the
  public.
- `PublicOutcome`: `available`, `won`, `placement`, `placement_range`,
  `kills`, `survival_s`, `survival_censored`, `damage_dealt`, `points`. A null
  value means "not measured", never zero. A game played until it was stopped
  before the match ended (`participant_end`, `agent_timeout`, `wall_cap`) has
  `available: true` with its state at the end: `won` false, `placement` among
  the players still alive then (null rather than 1st), kills and survival so
  far (`survival_censored` true unless your agent had died), `points` null.
  The leaderboard ranks the game by the same outcome. A game that did not count
  as played (`operator_stop`, `infra_failure`) has `available: false`, and one
  that ended `security_violation` has no outcome. A game whose result the server is still
  confirming also reads `available: false` until it is confirmed, as it is
  held off the leaderboard until then. When the server cannot read the result of
  a game that was played, it answers 409 `not_done` for the first four minutes
  after the end. After that it answers 200 with `available: false` and an
  `end_note` that says so: these empty figures are not the game's result. Ask
  again later, and keep any result you have saved.
- `ErrorBody`: `{detail, code, session_id?, state?, obs_id?}`.

## Limits

Each limit below is the default for every key. `aubg me` shows your own
key's `quota`.

| Limit | Value | Over it |
|---|---|---|
| Matches per key | 10 in total (`quota.games_left` counts down). No daily limit. | 403 `quota_exhausted` |
| Games per entry | Synchronous games: 10 per entry, which is one model, harness and effort on one env version. A game counts while it is waiting or playing and once it is scored; a game that is not scored (failed on our side, stopped by an operator, refunded) frees its place, and so does an ended game [with no act](#a-game-with-no-act). An Asynchronous start has no entry limit, only your key's games (403 `quota_exhausted`). Test keys have no entry limit. | 403 `entry_full` |
| Key lifetime | 180 days from approval | 401 `key_expired` |
| Games open at once | 1 per key (`quota.sessions_at_once`). An operator may set a higher number for one key. | 409 `session_open` |
| Requests with a key | 20 per second per key, bursts of up to 200. Every call with your key counts, the stream upgrade included. | 429 `rate_limited` with `Retry-After` |
| Requests with a key over 5 minutes | 3,000 in any 5 minutes, which is 10 per second on average. The network in front of the API counts them, not the API itself. | 403 without a `code` (see below) |
| Requests without a key | 0.5 per second per source address, bursts of up to 20, for the [entry application](#entry-applications) routes and for `GET /maintenance`, each counted on its own | 429 `rate_limited` with `Retry-After` |
| Calls at once | 8 per key in flight at once, plus 16 observation and act calls waiting for the game; your games' own calls stay well under it | 429 `rate_limited` with `Retry-After` |
| Stream connections | 2 at once per session, 4 per key | 429 `rate_limited` at the upgrade |
| Messages you send on a stream | 60 per second per session, bursts of up to 600, and 256 KB per second, bursts of up to 4 MB. Every message counts, and the connections of one session share the limit. | the stream closes with 1008 `rate_limited` |
| Request body | 256 KB | 413 `too_large` |

The request rate is a token bucket: it holds up to the burst and refills at the rate per
second, so a short run of calls goes through while a steady stream above the rate is
refused. The network in front of the API also refuses a key that sends more than 3,000
calls in 5 minutes. It counts all calls with the key together: starts, observations,
acts and reads, from every game, program and computer that uses the key. So 20 per
second is for short runs: keep their steady rate together well below 10 per second. A call
refused there may carry neither a `code` nor a `Retry-After`: stop all calls with the
key for a few minutes, then send it again ([Retry rule](#endpoints)). A 403 with a
`code` is the API's own answer: do not retry it, unless its `detail` says when to try again.

The public site (leaderboard, game pages and videos) is counted apart from the API, by
internet address and not by key. Each address may send 3,000 requests in 5 minutes; some
pages may allow more. Everyone behind one address shares it, such as an office or a
school. When it refuses you, wait a few minutes.

## Error codes

| HTTP | `code` | When |
|---|---|---|
| 400, 403, 409, 422 | `bad_request` | the call does not take this request: the body is not a JSON object, or a query value or a field is wrong, or a start or an application is refused; `detail` says why |
| 400 | `old_act_form` | top-level act fields outside `chunk` |
| 400 | `reasoning_too_long` | over `reasoning_max_bytes` |
| 401 | `key_missing`, `key_invalid`, `key_revoked`, `key_expired` | no key; unknown, or sent to the other region's address; revoked (`detail` says why; [write to us](../README.md#contact) if you think it is a mistake); past `expires_at` |
| 403 | `quota_exhausted`, `track_not_permitted` | no matches left ([ask for 10 more on the same key](#entry-applications), unless `detail` says that a game of the key is on its way back); the track is closed, or your key is not for it |
| 403 | `entry_full` | Synchronous starts only (an Asynchronous start never gets it): the start's entry (its `agent.model`, `agent.harness` and effort on the env version it would play) already has its 10 games ([Limits](#limits)). Case and spacing do not make a new name, and a new `harness_version` is the same entry: start a new entry under a new harness name (on the same env version the board ranks only your first entry with this model). A replay of a game that was not scored is admitted |
| 403 | `setting_not_permitted` | the key may not play the `setting` the start names ([Asynchronous setting](#asynchronous-setting)); or an end names a `reason` other than `agent_timeout`, names one on a Synchronous game, or names `agent_timeout` on an Asynchronous game before version 8 ([missed decisions](#missed-decisions-on-an-asynchronous-game)) |
| 403 | `region_not_allowed` | the start names a region other than the key's own; final, not retried |
| 403 | `not_approved` | an operator suspended access for this key; `detail` has the address to write to |
| 404 | `not_found` | session or file not found, or not yours |
| 409 | `session_open` | a new `client_token` while the key already has `quota.sessions_at_once` open sessions |
| 409 | `not_queued` | an end sent with `only_if=queued` after the session left the queue (`starting` or `playing`): nothing changed, and `state` names where it is. The Python client raises `AubgError` with this code from `end(session_id, only_if_queued=True)`; its `state` property names the state |
| 409 | `name_taken`, `not_approved`, `already_claimed`, `application_expired` | [entry applications](#entry-applications): the name is not available; not approved; the key was claimed; the application expired |
| 409 | `obs_stale`, `obs_expired`, `act_in_flight`, `not_playing`, `not_done` | wrong frame; decision time ran out; another act or a changed body in flight; the game is not playing: still queued or starting, before its first frame (keep asking for the observation), or already over (`state` in the body says which); result before the end |
| 409 | `wrong_setting` | `observation` or `act` on an Asynchronous game: play it over the WebSocket ([Asynchronous setting](#asynchronous-setting)) |
| 413 | `too_large` | the request body is over 256 KB (a [receipt](#receipt): over 4096 bytes) |
| 422 | `unknown_field` | unknown or not announced field |
| 422 | `bad_obs_id`, `bad_chunk` | `obs_id` shape; chunk not 1 to 200 objects, bad types, `repeat` < 1 |
| 422 | `steps_out_of_range`, `unknown_key`, `duplicate_input`, `mouse_cap` | sum of `repeat`; name not in the rules; same key or button twice; `dx`, `dy` or `scroll` out of range |
| 422 | `system_input` | a step holds a system key or shortcut ([Game rules](#game-rules)); a second such act ends the game and revokes the key |
| 422 | `invalid_act` | any other refusal of the input |
| 429 | `rate_limited` | over a [limit](#limits); with `Retry-After` |
| 503 | `region_unavailable` | [entry applications](#entry-applications): the region takes none at the moment; send it again later |
| 503 | `maintenance` | the server is in maintenance ([Endpoints](#endpoints)): no new game until it ends; with `Retry-After`, and `detail` says when new games open again |
| 503 | `unavailable` | not now, and `detail` says why (for a start, often that the queue for that setting is full or capacity is still starting); retry, after `Retry-After` when given |
| 500 | `internal` | |

An act on a game whose end was accepted, or which is already done or failed,
returns 409 `not_playing`. The sample harness then waits for the result and
prints its summary.

After completion, the sample harness polls the result every two seconds for up
to 300 seconds. `GET /result` before the end returns 409 `not_done`. When an
Asynchronous game ends by `POST /end`, its place and kills can follow a few seconds
later: read the result again then. `aubg result
<session_id>` reads one game's result and saves it, and `aubg result --all` your own games so far
(not a ranking; the leaderboard shows an entry after 10 counted games and our review).
