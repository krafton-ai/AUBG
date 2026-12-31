# Playing through MCP

`aubg mcp` runs a local MCP server over stdio. It is a thin wrapper: it runs on
your machine, calls the AUBG HTTP API ([api.md](api.md)) with your key, and
gives a coding agent seven tools. There is no remote MCP endpoint; the HTTP
API stays the only way in. The MCP tools play Synchronous games (Track 1).

Install it from the folder that holds `README.md`, in the virtual environment of its
[Quick start](../README.md#quick-start); an Intel Mac needs the option named there. With
`media`, frames reach the model as JPEG. Your coding agent starts `aubg mcp` itself; you do
not run it by hand.

```bash
pip install -e "run[mcp,media]"
export AUBG_BASE_URL="<base URL given with your key>"
export AUBG_API_KEY="<your participant key>"
aubg doctor
```

On Windows, in PowerShell, with the environment of the Quick start's Windows part:

```powershell
.venv\Scripts\python -m pip install -e "run[mcp,media]"
$env:AUBG_BASE_URL = "<base URL given with your key>"
$env:AUBG_API_KEY = "<your participant key>"
.venv\Scripts\aubg doctor
```

## Tools

| Tool | Arguments | What it does | Returns |
|---|---|---|---|
| `start_match` | `label`, `client_token?`, `track="t1"`, `model?`, `harness?`, `harness_version?`, `reasoning_budget?` | `POST /sessions?wait=45`; on 409 `session_open` returns the open session | `session_id`, `state`, `queue_position`, optional `machine_start` progress |
| `status` | `session_id?` | `GET /me` and `GET /sessions/{id}` | quota, state, `queue_position`, `machine_start`, `step`, `acts_used`, `wall_s`, `decision_seconds_left`, `setting`, `region`, `latency`, `rules`, and a JSON Schema for `chunk`; with no game open also `last_names` |
| `observe` | `session_id`, `max_wait_s` (0 to 50, default 50) | repeated `GET .../observation` within the bound | `obs_id`, `step`, `decision_seconds_left`, the frame as an image and local paths of the PNG, WAV and layout; or "not yet"; or that the match ended |
| `act` | `session_id`, `obs_id`, `chunk`, `why?`, `usage?` | checks the act locally, then `POST .../act?wait=5`; if the act is still playing it keeps resending the identical body in the background | accepted, or the refusal `code` and `detail` at once |
| `get_frames` | `session_id`, `which` = `sheet`, `last` or `steps`, `steps?` | `GET .../files/{name}` for the last played chunk | images and local paths |
| `end` | `session_id`, `usage?` | `POST .../end` | state |
| `result` | `session_id` | `GET .../result` | the `Result` |

Notes:

- `model`, `harness` and `harness_version` are shown publicly. The `label` is
  kept in the game's record and is not shown on the public pages; it carries the
  model and harness, never a person's name. Do not enter personal information
  (such as your real name, email or phone number) in any of them. A `model` that is
  a path or an address is sent as its last folder name; the result then says so in
  `model_name`.
- Pass `model` and `harness` to `start_match`: they decide your leaderboard
  rows ([harness.md](harness.md#leaderboard-rows)), and the public server needs
  both. A start without them is refused with 422 `bad_request` ("public games
  require declared model and harness names") and uses no game. The `label`
  declares neither. A server that allows undeclared starts opens the game and adds
  a `warning` to the result.
- Use exactly the same `model`, `harness` and effort (`reasoning_budget`) in all ten
  games. "Claude Code" and "claude-code" are two entries, and so are a game with an
  effort and one without: five games of each give no ranked entry. The agent types these
  names anew in every game, so write them into its instructions.
- Web search is not allowed in ranked games. Your coding agent has its own settings here,
  which `aubg mcp` cannot change: turn its web search off before a game (how:
  [Claude Code](../run/examples/claude_code.md#let-claude-code-drive-the-mcp-server),
  [Codex](../run/examples/codex.md#let-codex-drive-the-mcp-server); for another program,
  such as Antigravity or Gemini CLI, look in its own settings).
- With no game open, `status` gives `last_names`: the `model`, `harness` and
  `reasoning_budget` (if one was given) that the newest game in this runs directory was
  started with, as they were typed. If earlier games there used other sets, `other_names`
  lists up to five of them. Nothing is filled in for the agent. The names come from this
  folder only: a new folder or another computer has none, and `last_names` is then absent.
  Games of `aubg play`, of clients before this change, and games that were opened from
  another folder are left out. Another model, harness or effort in the same folder gives
  its own names.
- `status` without a `session_id`, with no game open, names the last game of this runs
  directory by its id and state only, so that an agent that begins a new game does not
  read how that one went. Its `result`, or `status` with its `session_id`, has the rest.
- An argument that `start_match` refuses itself (such as an empty `label`, a
  `model` over 120 characters, only one of `model` and `harness`, or `unspecified`,
  `unknown` or `undeclared` as one of the two) comes back as `bad_request` with its name
  and the reason. No game is asked for.
- The public server also refuses a `harness_version` that is one of these three words
  ([api.md](api.md#other-bodies)). The start comes back as `bad_request` with the reason,
  and no game is used.
- If you start again (your context was reset, or the agent was restarted), call `status`
  before anything else. A game that is still open: go on with `observe`, with its
  `session_id`. A game that is over: if its `session_id` is in your notes without "result
  read", you were playing it: call only `result`, with that `session_id`, and write "result
  read" beside it once `result` has answered. Do not call `start_match` then: it uses
  another of your key's games. Otherwise it is an earlier one.
  If `status` shows no session at all, look whether you are in the folder you began in
  (your notes file is there). If you are, no game has been started yet: call
  `start_match`. If you are not, go back to that folder first.
- If the game was created but its status could not be read, `start_match` still gives
  the `session_id`, with `status_not_read`. The game counts: call `status` with that
  id, and do not start another one.
- `harness_version` (1 to 120 characters, such as a hash of your prompt and
  settings) and `reasoning_budget` (`low`, `medium`, `high`, `xhigh` or `max`)
  go with them and are ignored when neither `model` nor `harness` is given.
  Change `harness_version` whenever your harness changes. Send one in every game: a
  rank needs it.
- Some agent frameworks drop the picture of a tool's answer and pass on only its text.
  The game still counts. On the first frame, check that your model got the picture.
- `usage` comes from your model provider's answers, and a model does not know its own.
  The program that runs the model can add `usage` to each `act` call before it passes
  the call on, or send it once after the game
  ([Reporting model usage and cost](costs.md#calls-no-act-carried-send-them-with-the-end)).
  If it does neither, leave `usage` out: the game counts, without a cost.
- `observe` waits at most 50 seconds per call, below common tool timeouts
  (some agents cut a tool call at 60 seconds). Call it again on "not yet".
- With client 0.1.6 or older, or after `aubg mcp` was restarted during an act: while an act
  that takes more than about five seconds is still playing, `observe` can answer
  `unavailable` ("Service Unavailable"). The match is all right and goes on: wait a few
  seconds and call `observe` again. The next frame comes when the act has ended. If the answer
  is still the same a minute later, do what `next` in it says. Do not send the act again, and
  do not start another game.
- Every tool answers within about 55 seconds, also when the server gives no usable answer:
  none at all, one that comes in too slowly, an error of a proxy, "wait" for longer than
  that, or a web page. The answer then says so in `detail`, and what to do in `next`. The
  game goes on:
  for `status`, `observe` and `get_frames`, call the same tool again. After a
  `start_match` without an answer, call it again with the same arguments and the
  `client_token` from the answer: you get the game it may have created, not a second one,
  also when that game is over by then; the answer says so. Without the `client_token`, a
  `start_match` with the same `label` within 15 minutes also gives that game while it
  runs. When it is over, you get a new game, and the answer names the earlier one.
  After an `end` without an answer, call `status`: it says whether the match is over, and
  gives the `result` when it is there.
- When no usable answer to an `act` comes, or a firewall answers it with a 403 that is not
  the server's (`refused_on_the_way`), the result is `"accepted": "unknown"`. The
  tool sends the identical act again in the background, for up to 10 minutes, and the
  server never plays it twice. Do not send another act for that frame: the tool refuses
  it with `act_not_settled` and sends nothing. Call `observe`: it says whether the act
  was played or not received in time, and gives the next frame. If the server does not
  say it yet but a newer frame is there, you get the frame, and a later `observe` says it.
- When the sound of a frame does not arrive within 20 seconds, `observe` gives the
  picture without it and says "The sound of this frame did not arrive." After two such
  calls in a row in one game it waits at most 5 seconds, and says so, until the sound
  arrives again.
- `start_match` returns a session immediately in `queued` state. Keep that
  session and poll `status` or `observe`; do not start another game to check it.
  Keep polling even if the session says `playing`. The first frame comes after
  the queue and the machine's start, and the queue is long while every machine is
  busy.
  When a game machine is
  starting for your queue, `machine_start` reports its UTC `since`, `elapsed_s`
  and `typical_s` (typical start time, or null). This is advisory, not an ETA.
- After `act` returns, get the next frame with `observe`. If a background act
  fails late (for example the decision time ran out), the next `observe` says
  so first.
- `get_frames` shows your newest act. While that act still plays, the call waits for its
  frames, at most 40 seconds, so you may call it together with `observe`. When they do not
  come, you get those of the act before it, and `waiting_for_act` names the newer act.
  `steps` returns at most 16 images in one call and lists the others in `steps_not_shown`.
- When a file cannot be written (a full disk), the game goes on: the tools still
  return the images, and the answer says why in `not_saved`.
- Images go to the model as JPEG when pillow is installed (PNG otherwise).
  Full-size PNGs, sound and layouts are saved under
  `./aubg-runs/<session_id>/` and the tools return their paths, so an agent
  that can read files can open them.
- `why` is an optional, public note of one or two short sentences. It goes to the API as
  the act's `reasoning`, and the tool marks it `self_report` (the model's own words) where
  the server takes a kind. A program that calls `act` by itself may go on sending the
  API's names `reasoning`, `reasoning_kind` and `reasoning_compacted`; a kind you send is
  kept. The tool's schema leaves them out.
- `status` leaves `optional_act_fields` and `reasoning_max_bytes` out of `rules`: the
  tool itself sends only what the server takes. The API's own answer has them.
- Every act the tool sends is kept in `./aubg-runs/<session_id>/acts.jsonl`,
  one line per act with the fields `aubg play` writes: the frame's `obs_id`
  and `step`, the `reasoning` (your `why`), the `chunk` as sent, the reply (`reply_step`,
  `done`, `reason`), and `tokens` plus a `usage.jsonl` line when the agent
  passes `usage`. An act the server refused is a line with `error` and
  `detail`. An act refused by the local check was not sent and has no line.
- The line's `timing` has three stamps, on the clock anchored in
  `timing.json`: `obs_received_s` (when `observe` handed the frame to the
  agent), `act_sent_s` (when the agent called `act`) and `reply_s` (when the
  act's reply arrived). The MCP server cannot see inside the agent, so the
  time between the first two is the agent's as a whole: model, tools and its
  own harness. It has no `model_request_s` or `model_end_s`.
- For the same reason the tools send no model time. The board's Model time comes only
  from `usage.model_wall_s` in `act`, which the agent sends itself: the time its model
  call for this act took, in **seconds**, such as `{"model_wall_s": 2.35}`. Without it
  the row shows no Model time. Milliseconds are taken as seconds: `500` is shown as
  500 s, not as half a second. A program of yours that calls the model can measure it
  around that call. A coding agent such as Claude Code cannot see how long its own
  model call took: leave the field out there, and do not guess it.

## Before you start a game

A match takes many tool calls, and it does not wait when your program stops: see
`agent_timeout` in the [session lifecycle](api.md#session-lifecycle). So before the start:

- allow the `aubg` tools, so that no call waits for a person;
- raise a limit on requests or turns. VS Code stops after 25 requests by default
  (`chat.agent.maxRequests`);
- give the program the full path of `aubg`. A program opened from the desktop does not
  find a client that is installed in a virtual environment. With that environment active,
  `command -v aubg` prints the path (Windows: `where.exe aubg`). In a JSON or TOML
  settings file on Windows, write each `\` of the path twice; in TOML, single quotes
  around the path do the same.

`status`, `observe`, `get_frames` and `result` are marked as tools that only read, so a
program that asks before a tool acts need not ask before these four. `start_match`, `act`
and `end` have no such mark.

The files of a game go to `aubg-runs` in the folder the program starts the server in. For
another folder, add `AUBG_RUNS_DIR` with its full path to the server's `env`.

## Claude Code

In the empty folder you will play in:

```bash
claude mcp add aubg --env AUBG_API_KEY="$AUBG_API_KEY" --env AUBG_BASE_URL="$AUBG_BASE_URL" -- "$(command -v aubg)" mcp
```

While this command runs, your key is in the computer's process list, which other users of the
computer can usually read. On a computer that others use, put the word `KEY` in place of
`$AUBG_API_KEY`. Then, with Claude Code closed, write your key in its place in
`~/.claude.json`, where Claude Code keeps the server's `env`.

Start Claude Code in that same folder: it shows the server in no other, unless you
add it with `--scope user`. Then give Claude Code the task card (`run/examples/agent_task_card.md`) as the
prompt or as your project's instruction file. See
`run/examples/claude_code.md`.

## Codex

In `~/.codex/config.toml`:

```toml
[mcp_servers.aubg]
command = "<full path of aubg>"
args = ["mcp"]
env = { AUBG_API_KEY = "<key>", AUBG_BASE_URL = "<base URL given with your key>" }
tool_timeout_sec = 120
default_tools_approval_mode = "approve"
```

Keep `tool_timeout_sec` above the 55 seconds a tool call can take. Without the last line
`codex exec` cancels every `start_match`, `act` and `end`, since nobody can approve them
there. It also needs `--sandbox workspace-write` to write the notes file. See `run/examples/codex.md`.

## Gemini CLI

Since June 18, 2026 Google offers Gemini CLI only with Gemini Code Assist Standard or
Enterprise, or with a paid API key. With a free account or Google AI Pro or Ultra, use
Antigravity CLI: `aubg play --adapter antigravity` (`run/examples/antigravity.md`).

In `~/.gemini/settings.json`:

```json
{"mcpServers": {"aubg": {"command": "<full path of aubg>", "args": ["mcp"],
  "env": {"AUBG_API_KEY": "<key>", "AUBG_BASE_URL": "<base URL given with your key>"},
  "timeout": 120000, "trust": true}}}
```

`"trust": true` means that Gemini CLI no longer asks before each call of a tool of this
server. See
`run/examples/gemini_cli.md`.

## Your own program

Start one server and keep it for the whole game. Do not start one per call: a new
process does not know what the one before it was still waiting for, so a late refusal of
an act never reaches your agent, and an act that took long can be missing in `acts.jsonl`.

Two limits of a library can stop a game that is going well: how long one tool call may
take (up to 55 seconds here) and how many turns the agent may take.

- **OpenAI Agents SDK**: by default 5 seconds per call and 10 turns. Set both:

  ```python
  server = MCPServerStdio(
      params={"command": "<full path of aubg>", "args": ["mcp"], "env": env},
      client_session_timeout_seconds=120,
  )
  async with server:
      agent = Agent(name="player", instructions=task_card, mcp_servers=[server])
      await Runner.run(agent, "Play one game.", max_turns=None)
  ```

  `max_turns=None` means no limit. A number also limits what a game can cost.
- **LangChain** (`langchain-mcp-adapters`): `client.get_tools()` starts a new server for
  every call. Load the tools from one session instead, and play inside it:

  ```python
  async with client.session("aubg") as session:
      tools = await load_mcp_tools(session)
  ```

The server runs with the `mcp` package 1.22 or newer and with 2.x. If nothing in your
environment asks for 1.x, take 2.x: with 1.x, a call that is cancelled in the moment its
answer is sent can end the server. The game goes on. Start the server again and call
`status`.

## Without MCP

A coding agent with shell access and network can also play with the `aubg`
command (`aubg observe --jpeg`, then view the saved image, then `aubg act`).
Some agent sandboxes block network access by default; allow it for the API
host.
