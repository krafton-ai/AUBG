# Changelog

All notable changes to the `aubg` client. Versions follow PEP 440.

## 0.1.8: harness 12, and a game goes on with the harness that started it

- **A long Asynchronous game goes on in a fresh conversation.** `codex`, `codex-lean` and
  `claude-code` kept the whole match in one conversation, and every answer took longer the
  more of it there was to read, while the game went on. Now a second conversation is
  prepared in the background, with the match so far in one message, and the agent goes on
  in it once an answer has read 40,000 input tokens. The player never waits for it.
  `--fresh-at-tokens N` sets another number, and `0` turns it off; the harness name then
  ends in `custom-...`.
- **Harness 12: the prompt says what the server does.** It said that a key outside the
  list ends the match. The server refuses such a key and the game goes on; now the prompt
  says so, and that switching to another window or program ends the match. In Synchronous
  games it now says that nothing is released between two acts, so a key must be left out
  for one step to be pressed again, and that a model call is stopped when 15 of the 110
  seconds are left.
- **`anthropic`, `openai` and `gemini` keep up to 20 pictures in a Synchronous game.** An
  old picture was taken out before almost every call, so the provider could not read the
  conversation from its cache and charged most of it at the full input price. Pictures
  now stay until a call would hold more than 20; then all but the newest three messages
  with pictures lose them at once. The harness version of such a game holds
  `pictures20`. `openai-compat` and Asynchronous games are as before.
  With `anthropic` the model now also reads its own earlier thinking until the next cut;
  it no longer did from about the fourth act on.
- **A model that understands sound hears the game in `codex` and `codex-lean`.** They named
  a sound file in each act's result, for every model. Now a model that the list in
  `aubg/adapters/model_needs.py` names gets each act's sound beside the act's picture, one
  recording for each ear. `--model-hears` does the same for another model that understands
  sound, `--no-model-hears` goes back to files. A Codex whose own model list does not name
  sound for the model (0.172.0 for this one) would leave it out without a word, so the
  agent gets files there and `aubg play` says it. If the
  provider refuses the sound, the decision is asked again without it, in a new conversation,
  and the game goes on with files. An Asynchronous game with the sound goes on in a fresh
  conversation sooner, after about a minute of sound. In a Synchronous game the recordings
  leave the conversation after every 90 seconds of sound, because they make each later
  answer slower; everything else stays. Every other model gets what it got before.
- With these three adapters, a call that the provider refuses because the model's context
  is full is asked once more after the older pictures are taken out. The decision was
  missed.
- `acts.jsonl` lists each model call of a decision in `model_calls`: the number of
  pictures it held and the provider's own counts. `early_cuts` says why pictures went
  before there were 20: `size` or `context`.
- With `openai`, input that the provider writes to its cache is sent as
  `cache_write_input_tokens`.
- **With `claude-code` the model you named plays the whole game.** After its safeguards
  refused several requests, Claude Code went on with another Claude model for the rest of
  the game. The harness now turns that off (`switchModelsOnFlag`); a refused request is a
  missed decision, as before. Another model also wrote Claude Code's summary of a long
  conversation when the first one refused it; `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK` stops
  that.
- **With `claude-code` a long summary no longer costs the game.** When Claude Code needed
  more than one decision's time to summarize a long conversation, the harness stopped it,
  and it began again at every frame until the game ended after 16 missed decisions. The
  summary now runs on: the decisions that end meanwhile are missed, and the model then
  gets the newest frame. `compactions` counts these decisions as `missed`.
- **AUBG Harness keeps the conversation when the provider is busy during a summary.** When
  a request is refused three times, the harness sums the conversation up and goes on from
  that. A busy answer (429, 503) during the summary cost everything since the last one.
  Now the conversation stays, and the summary is asked for up to three times.
- **With `codex` the model reads the answer to its act where it made the call.** On Codex
  0.177.3 most GPT models read there only that their script was still running, and could
  spend one more model call on waiting. The harness now turns Codex's `instant_interrupt` off. The answer
  also came with the act's pictures, as it still does. `codex-lean` too.
- **With `codex` and `codex-lean` the model plays alone.** Codex 0.177.3 offered most models
  its tools for a second agent, such as `spawn_agent`, and showed them its own text about
  these, although the client had turned the feature off. Both are gone.
- **With `codex` a refusal without a picture comes as a message too.** GPT models call `act`
  and `frames` in a script. When the script did not print the answer, the model did not read
  that an act of a Synchronous game, or a `frames` call in either track, was refused.
  `codex-lean` too.
- API adapters in an Asynchronous game, and `--harness-style json`, now get the same rules
  in the same words as coding agents, and no longer any advice on how to play or an example
  action. After a decision that did not play, the text says whether the call failed, the
  answer was refused or it came too late; it always said that the server refused it.
- `--harness-style json`, and an API adapter in an Asynchronous game, ask for a short note on
  why the model chose the act, and the note is optional, as in the default style. They told
  the model to always explain its reasoning; a Claude model's own safeguards can stop an
  answer to such a request.
- In an Asynchronous game with an API adapter, the model is told the server's reason for a
  refused act once. When the client itself refused the next answer, the old reason came
  again and the new one never. In a game resumed with `--session`, the `frames` tool no
  longer says that no act has played yet. The JSON style now tells how many steps the last
  chunk played; it told one fewer.
- When the server refused an act, the game's end names that act's model calls without token
  counts, because the server need not keep them; the same for an Asynchronous act that the
  server never answered. The board then marks the cost as partial. With `claude-code` a
  Synchronous game said `calls: 0`, and the cost looked complete.
- With the adapters of the model APIs the end also names a model call that failed or was cut
  off, and a try whose connection broke before the next one succeeded; with `claude-code` a
  call sent again after a broken connection, a failed call that it reports nothing of, and
  each summary of its conversation. After `--max-acts` the board showed such a game's cost as
  complete.
- When the client itself refuses a system key or a system shortcut, the answer says that the
  act was not sent, and that the server ends the game as `security_violation` and revokes
  the key at the second such act it receives. It said that the server refuses
  it and, for a shortcut, that repeated attempts end the game. `aubg mcp` hands the same
  words to your agent.
- The `act` tool of `aubg mcp` says what a `dx` or `dy` over the limit of one step does:
  the same turn is played over more steps, in which no key or button is held.
- **With `antigravity` the model sees each frame at once.** Antigravity shows its model an
  image in a tool's result only under 16 KB. It saved a decision frame as a file, and the
  model had to open the file first, one more answer for every act. Now the act's text and
  frame come as the next message, in both tracks.
- **`antigravity` gets the harness's prompt while a Synchronous game starts.** The model
  answers that message before it sees a frame, and it did so in the time of the first
  decision: a slow model missed that decision. The messages and their order are the same.
  `rules_early` in the run's result (also `rules_early.json` in the run folder) says
  whether the prompt went out early, the seconds until the model had answered it, and
  whether it had to be sent a second time.
- **The agent gets the rules of an Asynchronous game while its match is set up** (`codex`,
  `codex-lean`, `claude-code`, `antigravity`), in a turn of their own. The first decision
  then needs only the first frame. The same `rules_early.json` holds that turn's seconds
  and, with Codex, its tokens. They count with the first act. `AUBG_RULES_EARLY=0` sends
  rules and first frame together as before; the game's harness name then ends in `-late`.
- The first frame that `aubg mcp` gives in a game says in its text that a picture comes
  with it. Some agent frameworks pass on only the text, and the model then played blind.
- A game played with an edited prompt declares it: `aubg play` adds `-custom-` and six
  digits to the harness version. `docs/harness.md` names the files to edit.
- **With `--harness-style json`, a model that does not answer no longer plays.** A failed
  model call sent an act without input, so a game in which the model never answered went on
  and counted under its name. Now nothing is sent, as in the default style: the decision is
  missed, and more than 15 in a row end the game as `agent_timeout`. A game without a
  single act does not count toward your entry.
- With `--harness-style json` an answer whose `chunk` breaks a rule of the game is asked for
  again on the same frame, with the time that is left, up to `max_refusals` times; then the decision is missed. It played a
  short act without input. An act answered 409 on a frame that still waits is one of these
  refusals. The token counts of an answer that the client refused, or of an act that came
  after the end of the game, go with the game's end.
- `openai-compat`: a server that gives its model's thinking and refuses it in a request
  (HTTP 400 or 422) is asked again without it, and gets none for the rest of the game.
- A web page in the place of the model's answer, as a proxy or a sign-in page gives it, is
  named in one sentence instead of its source. With HTTP 200 it ended a running game; now
  it costs one decision, and as the first answer it stops the game before an act.
- **Asynchronous games with an API adapter count missed decisions**, as the documents
  said and as the coding agents did. With a model that always failed, your character
  stood still until the game was over. Now a decision may take 110 s across all of its
  calls; one that runs out, or whose third answer is refused, is missed, and more than 15
  in a row end the game as `agent_timeout`.
- Asynchronous games with an API adapter no longer cut each model call at 30 s: a slower
  model never got an act through. A call may take what is left of its decision's 110 s.
  `--model-timeout` now sets that budget for every adapter.
- `aubg doctor` checks the packages an Asynchronous game needs (`asynchronous` in its
  output) when your key may play one, and says how to install them. `docs/harness.md` says
  how fast a model must be.
- An Asynchronous game goes on when its sound file cannot be saved, for example on a full
  disk. The error used to end your play.
- An Asynchronous harness that is told to resume a Synchronous game leaves it open; it
  ended it.
- `--send-audio` with `openai-compat` or `gemini` now reaches the model in an Asynchronous
  game and with `--harness-style json`. The game was declared as one with sound, and the
  text could name it, but the model got none.
- `--send-audio` with `openai` or `anthropic`, which send no sound, stops with one line
  before a game is asked for. An Asynchronous game ended in a Python error, and a
  Synchronous one ignored the option or declared a sound that the model did not get.
- `aubg doctor --adapter openai-compat --model <name> --send-audio` asks your model once
  what a small picture shows that comes with a sound. Some proxies drop the picture of such
  a message without an error, and the model then plays blind. `aubg play` names the check
  when sound goes to `openai-compat`. Works with `gemini` too. Without `--adapter` it says
  that nothing was checked.
- `usage.model_wall_s` of the API adapters, the board's Model time, is the time of the
  answered call alone. It held the waits after a rate limit and the refused tries.
- An answer that a filter of an `openai-compat` server stopped is named as that, as with the
  other adapters since 0.1.4, and a refusal in words is shown. Such an answer read as "no
  text" or "no content".
- `model_rerouted` also lists when Claude Code goes on with another model by itself, as it
  can after two refusals in a row, and `aubg play` says it once. Nothing told you.
- With `claude-code` each act's usage names the model that answered, `mixed` when several
  did. It named the model you asked for, also after Claude Code had changed it.
- With `claude-code` the output of `aubg play` has `compactions` (and `compactions.json` in
  the run folder): how many summaries of a long conversation Claude Code made, `done` and
  `failed`, and in `done_since_named` those whose model it has not named. `model_rerouted` also lists a model that gave no act but that Claude Code's own
  count names, as one that wrote such a summary, and is `null`, not known, when the game
  ended before Claude Code gave that count.
- An act of an `antigravity` game may take longer than 180 s, as when the game server is
  away for some minutes. `agy` cut it off, and the model was told that no act was sent.
- An answer that Anthropic cut off at the end of the model's context is no longer played.
- `claude-code` no longer hands `ENABLE_PROMPT_CACHING_1H` and `FORCE_PROMPT_CACHING_5M` of
  your shell to the agent: they change what a game costs.
- The same holds for `DISABLE_PROMPT_CACHING…`, `MAX_THINKING_TOKENS`,
  `DISABLE_INTERLEAVED_THINKING`, `DISABLE_COMPACT`, `DISABLE_AUTO_COMPACT`,
  `BASH_DEFAULT_…`, `BASH_MAX_…`, `MAX_MCP_OUTPUT_TOKENS`, `ENABLE_TOOL_SEARCH` and `ENABLE_CLAUDEAI_MCP_SERVERS`: they
  change the cost, how long the model thinks whatever `--effort` says, or its tools.

### `openai-compat`: servers with rules of their own

Checked with stand-ins that apply the providers' documented rules, not with the real
services.

- The model's own thinking (`reasoning_content` or `reasoning`) goes back to the server
  with its answer. DeepSeek documents that it refuses the next call without it, so a
  default Synchronous game there ended after one act.
- Sound goes to the server only with `--send-audio`. It was sent by default, and a server
  whose model takes no sound refuses such a call.
- An answer in chunks, as Mistral documents for its reasoning models, is read. It ended
  the client with `'list' object has no attribute 'strip'`.
- A tool call whose arguments are not valid JSON goes back with empty arguments, next to
  the result that says what was wrong. Some servers refused every later call because of it.
- New option `--compat-max-tokens`: the most tokens in one answer, thinking included. The
  default stays 4096. A thinking model that reaches it loses that call.
- When the server refuses a call, `aubg play` prints the server's reason, not only the
  status.
- A server that refuses `response_format` `json_object`, such as LM Studio, is asked again
  without it. With `--harness-style json` every decision there was refused.
- The start of a game declares a model on your own server as self-hosted, so the board
  says "Self-hosted, no API price". It said that the cost was missing.
- A first call that ends in a 404 names the address, the model's name and picture input as
  the things to check, not the key.
- When the first answer of a game has no tool call, `aubg play` names the server's
  tool-call parser.

### Model APIs: a call that fails for a moment is sent again, in one time limit

- With `anthropic`, `openai`, `gemini` and `openai-compat` a call that meets a short limit
  (429, or a 402 that passes by itself), a server error or a broken connection is sent
  again, three tries at most. `openai-compat` sent it once and lost the
  decision.
- All tries and the waits between them stay inside the time of one call. The `openai` and
  `anthropic` packages gave each try the whole time, so a call without an answer could
  take three times as long. Such a call is now not sent again.
- `model_limits` counts these short limits as `delayed` for the four adapters. It was
  `null`, "not known".
- Half an emoji in the model's answer (an escape such as `\ud83d` alone) is replaced by
  `�`. The act was refused as a bad chunk, and with `openai`, `anthropic` and
  `openai-compat` no later call could be sent.
- An error that stops `aubg play` in an Asynchronous game after an act now ends the game
  with a crash report, as in a Synchronous one. The game went on without input until its
  missed decisions ended it. A game given back after a crash is still only a Synchronous
  one.
- At the end of a game `aubg play` says that no model call is missing from the acts
  (`calls: 0`), when it knows that. Without it the board marked the cost of a finished
  game as partial. `codex` and `antigravity` do not say it: the counts of their last call
  can come too late (`docs/costs.md`).
- When the provider's reasoning summary and the model's own `reasoning` are together over
  the size limit of an act, the summary is cut. The model's own words were dropped.
- A game goes on with the harness that started it: `aubg play --session` refuses to resume a game
  with another `--harness-style` than its start had. It also refuses a game that another version
  of the harness started, and names the client to go on with. Before, such a game went on with
  the other harness, under the name and version its start had declared.
  The run folder says how the game was started. From another folder, or for a game of an older
  client, it does not: then `aubg play` says that it is not known and what to look out for.
- The command that `aubg play` prints to resume a game names the `--harness-style` that the game
  was started with, unless it is the default one.
- AUBG Harness: for an act that came too late, `acts.jsonl` in the run folder keeps the time when
  the frame arrived that the model answered. It named the arrival of the next one.
- The README, `docs/api.md` and the wire schema show no example of a nickname any more: choose
  one of your own. A nickname that looks like AUBG's own team is not accepted.

## 0.1.7: no web search in ranked games, and the model's time without refused calls

- An agent must not search the web during a ranked game. `codex`, `codex-lean`, `claude-code`
  and `antigravity` now play with the web search tool off; it was on, unless Codex ran with
  `--no-web-search`. `aubg play` says so in one line before the game. That option is still
  taken, and `--web-search` is refused. Games already played keep counting. The prompt did
  not change.
- The task card for an agent that plays through `aubg mcp` has the same rule, and the pages for
  Claude Code and Codex say how to turn the agent's own web search off.
- The README's rules say which helper programs a harness may use: only those that read the
  picture and the data that the client or the API gives.
- The README and `docs/api.md` say when to confirm your email address. In Seoul and in Oregon,
  a person reviews your request only after that, and a request you don't confirm within 24
  hours of sending it may be closed.
- The README and `docs/harness.md` say which games make the rank when one person enters the same
  model under several nicknames: the ten counted games that began first.
- Track 2 installs with Python 3.15: there the `realtime` and `all` extras take PyAV 17.1 to 19,
  which has a ready-made package for it (on a Mac with Apple silicon from macOS 14 on). With
  Python 3.11 to 3.14 they take the same versions as before.
- `AubgClient.observe` takes at least two seconds over an answer that says only "nothing yet", or
  the wait you asked for when that is shorter. While a Synchronous game was starting, the server
  could answer at once, and the client asked again up to 20 times a second.
- `antigravity` on a Mac: the setup page has a part "On a Mac", and the README and the message
  about a missing login point to it. The page said that it plays on macOS, and the message named
  the page's Windows part. The way it names is still not tried on a Mac.
- The guides for Claude Code say that `claude mcp add --env AUBG_API_KEY=...` shows the key in
  the computer's process list while it runs, and how to add the server without it.
- `run/examples/codex.md` says what happens when Codex does not report the block of `--read-deny`
  as active: the client ends the game at its first model call, before the agent runs a command,
  and the game counts as played. The page said that such a game does not start.
- The picture of a game's states in `docs/api.md` shows that a game whose machine does not start
  goes from `starting` straight to `failed`. It drew `failed` only behind `playing`.
- The commands in `docs/official_rows.md` have no comments behind them any more: zsh, the shell
  of a Mac, takes them as words of the command.
- When `aubg play` or `aubg start` is refused because of maintenance, it says in the same sentence
  that no game was used, after the server's reason and the time when new games open again. If an
  earlier try of the same start got no answer, it says instead that a game of yours may be open.
- When the server is not reachable before a game is asked for, `aubg play` and `aubg start` no
  longer say that a game of yours may be open: the start had not been sent.
- An agent that plays through `aubg mcp` could read "Service Unavailable" from `observe` while
  its own act was still playing, in a healthy game. `observe` now waits on, and says "not yet;
  call again" when its time is over.
- With `openai`, `anthropic` and `gemini`, the model time sent with an act (`model_wall_s`, the
  board's Model time) is only the time of the call that got the answer. It also held the
  refused calls before it, such as a 429, and the waits after them.
- A firewall can hide the answer to an act that was played, and the act's second form is then
  refused (`aubg play` with tools, Synchronous). If a later act of that game got no answer
  either, its token counts could be left out of the game's cost, although it was not played.
  The game's end now carries them; when the client cannot know whether the act was played, the
  end names the call without counts, and the board shows the cost as partial.
- With `codex`, an act now also carries the tokens that Codex says were written to the
  provider's cache. They were left out. On a ChatGPT login Codex has always said 0 so far.
- With `--harness-style json`, the tokens of an answer that could not be played (no JSON in it,
  or an act that the client itself refuses) are reported with the game's end, and `usage`
  counts them. They were in no act, so the game's tokens were short of them. This holds for
  `openai`, `anthropic`, `gemini` and `openai-compat`.
- With `openai`, an earlier function call goes back to OpenAI with OpenAI's own field names. The
  `openai` package calls the field `async` `async_`, so if OpenAI ever filled it, every call after
  the first would have been refused. No real answer has shown it.
- `aubg result --all` and `aubg watch` say in the server's words why a game was given back.
  They called each such game a failure on our side, also one that your client never connected
  to; without words from the server they now say "given back, not scored". When the server
  fails a game and sends no words, `aubg play` no longer says to fix the cause.
- The command that resumes a game can be pasted also when the terminal cannot show a sign of
  the folder's name, such as a Korean name with `LC_ALL=C`. The game then went on in a new
  folder, without its notes. On Windows it is as before.
- The README explains the words game, setting, harness, entry and env version. costs.md says
  what to do for a model without a list price, and harness.md which plan a coding agent needs.
  mcp.md has its setup commands for PowerShell too.
- The repository has a `.gitignore`, so a clone does not commit the records of your games.
- The README and `docs/api.md` say that we check counted games every day and give back a game that
  a failure on our side ended, or whose connection it cut and spoiled, without being asked. They
  said that such a game may be rerun, and for an Asynchronous game that you should write to us.
- The README tells you to update a client that is 0.1.3 or older now, and why.
- The page for Claude Code says that we played a short game on a Mac with the first of its two ways
  there, Claude Code with `aubg mcp`. It said that neither way had been tried on a Mac.
- `docs/harness.md` has a table: how many minutes of a Synchronous game fit into its 8 hours,
  by the time your model needs per decision and the length of its acts.
- It also says which Python works with `AUBG_AGENT_ISOLATION=required`, and what to do on a
  system that keeps Python's library in `lib64`, such as Fedora.
- The README's quick start says that an entry needs 10 games and our review to appear on the
  leaderboard, and what an env version is. `docs/api.md` says in simpler words where a first
  application is made.
- AUBG Harness (`--harness-style aubg`), what a long game remembers: when the provider does not
  take the conversation even for a summary, it is summed up in two halves, and an earlier summary
  stays. Only its end was summed up, so the model forgot the earlier part of the game. The same
  now happens when a request is too large (HTTP 413), or is refused three times in a row, for
  example because it holds too many pictures. Then the conversation started again without a
  summary. A model with a context window of 300,000 tokens or more does not meet this with the
  provider's own API. The harness now declares version `2`, because the model is shown another
  summary. Its prompt, lessons and tools are those of version `1`, and games of both versions count
  in one entry.
- AUBG Harness, smaller repairs: `--model-timeout` is refused, since it had no effect. With changed
  lessons and the old name, `aubg play` starts no game and says where to give the harness a name of
  your own. With `gemini`, a failed call is no longer tried again twice, by the adapter and by the
  harness. Token counts are no longer left out of a game's cost when the answers of two pieces of
  an act were lost.
- With `codex` and `codex-lean`, the tokens of the last call of a game go with the game's end. They
  were in no act, so the game's total was one call short.

## 0.1.6: AUBG Harness is in the client

What `aubg play` sends the model without the new option did not change: its games compare with
those of 0.1.5.

- **AUBG Harness is in this client.** `aubg play --harness-style aubg` plays a Synchronous game
  with the harness that we tuned on this benchmark. Unlike the sample harness, it tells the
  model how to play well: aiming, basics of the game and lessons learned from earlier matches.
  It needs `pip install -e "run[aubg-harness]"` and plays with `openai`, `anthropic` and
  `gemini`. It declares the harness `aubg-harness`, version `1`
  ([harness.md](docs/harness.md#aubg-harness-synchronous-games)). The sample harness did not
  change. We played the board's own "AUBG Harness" rows with an earlier program, so games with
  this one do not compare with them. Before it asks for a game, it sends the model one small
  request: when the provider refuses it, for example because of a wrong model name, no game is
  started.
- With `codex` and `codex-lean` on Linux, a Codex from OpenAI's own installer (it lies in
  `~/.codex/packages`) now plays. The client's sandbox hid that folder, so another Codex of
  your computer was started instead. When that one was too old, or there was none, the game
  ended without an act. `run/examples/codex.md` says how to look, and what to do with an older
  client.
- When the answer to a game's last act was lost, `aubg play` could send that act's token counts
  a second time with the end of the game, and the board showed the cost of one decision too
  much. It no longer does.

## Documents of 2026-12-28: your own agent may think while its act plays

The client is still 0.1.5; no program file changed.

- Asynchronous games: an agent of your own may start to think on any picture, also while its
  act is still playing. The guide said that you decide the next act only on a frame from the
  end of the last one. The server's rule did not change: the act itself is taken only when
  the playing one has ended, and an earlier one is refused with `act_in_flight`.
  `docs/api.md` says how to send such an act and what you lose by it. The sample harness
  still waits for the end of each act.
- Synchronous games through `aubg mcp`: `observe` can answer `unavailable` while a longer act is
  still playing. The match goes on; the agent has to call `observe` again. The task card,
  `docs/mcp.md` and the Claude Code page say so now. If your agent has an earlier copy of the
  task card, give it the new one.

## 0.1.5: a stopped game leaves no program running

What `aubg play` sends the model did not change: its games compare with those of 0.1.4.

- On Linux with `bwrap`, a `kill` of `aubg play` in the first moments after the agent's
  program started could leave that program running. It is ended now, also in an isolated
  game.
- In the JSON that `aubg play --setting realtime` prints, `acts` is how many acts the
  server took in the whole game. It was how many the client sent, which is more on a slow
  line, where the last acts arrive after the game. The number sent is `acts_sent`.
- Several people on one key: when a game is open, `aubg play` first says to leave it alone if
  somebody else plays it, and only then how to resume it. A game ended with your key by
  another client or `aubg end` closes `aubg play` with a reason (`ended_elsewhere` in the
  JSON) and exit code 1; it was exit code 0 and no reason. Three acts in a row that come
  after the game moved on are named on stderr as a sign of a second player.
- When AUBG stops a game, also one that still waits in the queue at a maintenance,
  `aubg play` says that it used none of your key's games, and which place in the queue a
  new start gets. It printed only the reason `operator_stop` or `infra_failure`.
  `aubg play` then ends with status 79, so a script can tell such a game from a played one
  and start again. The status was 0, or 1 for a fault before the first act.
- The line that says how to resume an open game now ends with the command itself. A note in
  brackets stood behind the command, so the line failed when it was pasted into a shell.
- That line also names the folder of the game's records with `--runs-dir`, so it works from
  any folder. Resumed from another folder, a game went on without the model's notes and
  nothing said so. `aubg play --session` now says in one line when it finds no notes of a
  game that was already played, and plays on. It concerns `--harness-style json` and
  Asynchronous games whose model keeps a notes file.
- `aubg play` says at the first frame when maintenance makes a Synchronous game shorter than
  usual, and how long it can run.
- `aubg start` with only one of `--model` and `--harness` asks for no game and says which name
  is missing; it dropped the other one without a word. `unspecified`, `unknown` and
  `undeclared` are refused as names there, and as the `--model` of `aubg play`.
- A game id of the other region (`play --session`, `status`, `result`, `watch`) says which
  region the game is in and to use that region's address and key; it was a bare `not_found`.
- `aubg play` and `aubg start` no longer time the addresses of `AUBG_PING_URLS` and
  `--ping-url`. The times had no effect, and one address without an answer held up the start
  by 30 seconds. Both commands still accept `--ping-url`.
- `aubg doctor` shows the API `address` it checked and the key's `region`. It says to update
  the client, and ends with status 1, when the server speaks a newer version of the API
  (`aubg-wire`). It said `wire_compatible: true`.
- `aubg result --all` tells where the report of an entry with 10 counted games is: the
  leaderboard lists a participant's entry after our review, and the page of one of its games
  links the report before that, if one harness played them all. It also says that the result of an Asynchronous game does not
  name its env version, so it cannot tell games of two versions apart as the leaderboard does.
- `aubg doctor --adapter codex` shows as `login` whether Codex is signed in with ChatGPT
  (`chatgpt`) or with an API key (`api_key`). With a key, doctor and `aubg play` say that
  every token of a game is billed, and the game's usage says `billing: "api"`; it said
  `"subscription"`.
- `aubg play` with `anthropic`, `openai` or `gemini` says before the game when the provider
  has no model of that name, as `aubg doctor --model` does. It is a warning: the game is
  still asked for, because a gateway may give that answer for a model that works.
- An open page of `aubg watch` says since when the server gives no answer: `Playing (no
  answer since 12:03)`. It went on showing the last state as if nothing were wrong.
- `aubg watch` can be opened through an ssh tunnel with another local port, such as
  `ssh -L 9000:127.0.0.1:8765`. It answered `wrong host`. Other host names are still refused.
- `aubg watch --open` no longer hangs with a text browser such as `w3m`, and says when no
  browser opened.
- `aubg play > result.json` no longer loses the last lines of a terminal that holds its output,
  such as after a click into a Windows console. The result goes to the file first, and the
  command then waits until the lines are out. It gave them up after half a second.
- The extras need newer packages: Pillow 13, `mcp` 1.30 (or 2.2 of the 2.x versions) and
  `cryptography` 50. Older ones have known security faults. A new install has had newer ones
  already; in an old environment run the `pip install` line again. The `all` extra installs
  `cryptography` only on Linux, where the isolated sandbox needs it.
- `aubg regions` shows an address that answers with a server error (5xx) as an error, and no
  longer calls it `nearest`.
- README: encrypted or encoded reasoning is not refused, but nobody can read it; it said that
  such text is not accepted. The leaderboard's "AUBG Harness" is not the sample harness of
  this client. The quick start's block makes the virtual environment.
- `docs/api.md`: the block on the model view no longer deletes what it has just uploaded.
- With the adapters of the model APIs, a model call that was cut off or failed is named in
  the usage sent at the end of the game: "1 of 2 model calls reported usage". The board
  showed such a game's cost as complete, though that call may have cost something. The end
  names the call also when it is the only one left, as after `--max-acts`.
- When the server refused an act of a Synchronous game, the game's end names that act's model
  calls without token counts, because the server need not keep them (not with
  `--harness-style json`). The board then marks the cost as partial. With `claude-code` the
  end said `calls: 0`, and the cost looked complete.
- When the answer to an act is lost, to a server error or a firewall, and the client cannot
  tell whether the act was played, the end no longer sends that act's token counts again: the
  board could add them twice. This also holds for a game's last act. The end names those calls
  without counts, and the game's cost is shown as partial.
- The local trace hides the value of a `Bearer` header also when it stands directly after a
  Korean, Japanese or Chinese letter, or after a circled number such as `①`. It stayed
  readable there.

### A running game goes on

- `--adapter gemini` sends a model call up to three times when Google answers with a 429, a
  500 or another short fault, or cannot be reached, as `anthropic` and `openai` do. It sent
  each call once, so one such fault cost a decision. A call that got no answer in time is not sent again.
  `model_limits` now counts the calls that a 429 only `delayed`.
- A 403 from a firewall or another part of the network no longer ends a running Synchronous
  game. The command keeps the game and asks again for as long as after a lost network. An
  open page of `aubg watch` shows such a 403 as no answer.
- An act that went out without its reasoning, because a firewall refused the text, has
  `"reasoning_sent": false` in `acts.jsonl`.
- When something on the way answers an act with a redirect that cannot be read, the client stops
  after six tries, as with any other answer that is not ours, and ends the game with a crash
  report. It tried for 27 minutes.
- One refusal of your proxy's user and password no longer ends the command while the game's
  machine starts. A SOCKS proxy that refuses them, and an open page of `aubg watch`, are asked
  as seldom as an HTTP proxy.
- An act whose answer was lost is sent again as it was. When a firewall refused that second
  try, it went out without its reasoning, and the server refused it as an act for an old
  frame, although it had played it.
- `aubg mcp`: when a firewall answers an `act` with a 403, the agent reads
  `"accepted": "unknown"`, and the next `observe` says whether the act was played. It read
  `"accepted": false`, also when the server had played the act. The
  same holds when the server then refuses the act's form without its reasoning.
- `codex` says how to go on when its login is refused in the middle of a game: sign in, stop
  with Ctrl-C, resume.
- When our server loses a running game, `aubg play` and `aubg result` say that the game does
  not count and that your key has it back. `aubg play` showed only `404 not_found`. When the
  server does not know the game, `aubg play` says that its state could not be read, and what
  to do.
- With `codex`, `claude-code` and `antigravity`, a new game or `aubg doctor` no longer deletes
  the folder of a game that runs on another computer with the same home folder. The client
  names such a folder and leaves it. The same holds for a folder that 0.1.4 or an older client
  left: it can hold a renewed copy of your sign-in, so sign in again if the agent asks for it,
  and delete the folder by hand.

### Before a game is asked for

- `aubg play --setting realtime` stops before it asks for a game when something in your
  network answers the stream in our place, such as a page with HTTP 403. It only warned, and
  each such game counted without one act. `--skip-stream-check` asks for the game all the
  same. A busy answer (429 or 5xx) still only warns.
- A proxy that refuses your user and password was asked up to 15 times before a game and every
  ten seconds during one, which can lock an account. A command now stops after one try, a
  running game tries seven times in half an hour, and the result of an Asynchronous game is
  asked for up to three times within a minute.
- A run folder whose path is too long for the files of a game is refused (on Windows, from
  about 200 characters). The game was started, and then crashed.
- `codex --read-deny` plays when the path of the home folder has an emoji or another rare
  character. Codex refused its settings and ended, after the game had begun.
- With `AUBG_AGENT_ISOLATION=required` and a full disk, `aubg play` and `aubg doctor` say that
  the isolated sandbox cannot be built. They showed only the system's error.
- On a disk that cannot lock files, the coding agents say so. `codex` said that another game
  was running, and the others ended with the system's own error.
- `aubg doctor --adapter` says when a Linux has no certificates for the `openai`, `anthropic`
  or `google-genai` package: every model call failed there, and nothing said why. With
  `openai-compat` it says that the model's server was not asked, and what to check yourself.
- A missing agent program is named before a missing sign-in. `antigravity` says that `agy` may keep the sign-in
  in the keyring of a Linux desktop, and its guide says what to do.
- `--chunk @file` and `--prices` take a UTF-8 file that begins with a byte order mark, as some
  Windows programs write it.

### During and after a game

- `aubg play` names the command that shows the game, `aubg watch`. An empty page of it says
  which folder it reads.
- The output of `aubg play` has `usage`, the calls and tokens of the game. When your agent could
  not play on, the last line repeats why. A game that ended because it reached the longest time
  a game may last says so.
- The run folder of a Synchronous game has the contact sheet, the last picture and the sound of
  the act the game ended in. They were missing. `acts.jsonl` says why the client itself refused
  an act (`detail`; `refused` in an Asynchronous game).
- With both kinds of game in one run folder, the messages say so: a game that your key does not
  have may need the key of the other track, and the message about a game without an act names
  its kind.
- MCP: `start_match` says when it gives the game your key already has open, and that the game
  keeps the model and harness it was started with.

### Your own harness

- `RealtimeClient` says when your program kept it from reading the stream for 3 seconds or more,
  and which acts a lost stream took without an answer. `wait_ack()` without `timeout_s` gives
  `None` for such an act 10 seconds after the next stream is there; it waited until the game was
  over. A refused `act_id` that is sent again waits for its new answer. A closed client that is
  run again says so.
- `examples/minimal_requests.py` counts an act's tokens once when a firewall hides the server's
  answer to it, also when the program is started again after that. They could count twice; now
  such a game's cost is shown as partial.
- `examples/minimal_requests.py` sends a call of a running game again for as long as the server
  holds the game. Before, it stopped after five tries, about 31 seconds. An act that the server
  may already have goes out as it was for the first minute of a firewall's refusals, and one
  that it has confirmed always does. Otherwise the same calls could be reported twice.

### Guides

- `docs/api.md`: the retry rule says what to do first with a firewall's 403: send the act again
  at once without its `reasoning`, but never change an act that the server already has. It said
  only to wait a few minutes.
- `docs/costs.md` no longer names a chart that the website does not have, and
  `docs/official_rows.md` no longer says that the leaderboard shows a harness version. The
  guides of the coding agents link where to install each program. `docs/api.md` says what
  happens to both keys, and to the games you have played, when we replace a lost key.
- README, "Updating": the commands for a clone at a release tag work in a clone made with
  `--depth 1` too. `git checkout main` failed there.
- The README says where the copy of your sign-in lies while a coding agent plays with
  `AUBG_AGENT_ISOLATION=required`. The messages about a sign-in that `claude-code` and
  `antigravity` cannot read name their guides where they lie in your copy, `run/examples/`.
- `docs/harness.md` says that each game flies one of ten fixed pilot routes, and that
  learning them across games is allowed. Its paragraph on a failure on our side names
  status 79.
- The entry of 0.1.4 below says what a wrong `--setting` did in 0.1.3.
- The entry of 0.1.3 below says what mixing 0.1.2 and 0.1.3 means with `--adapter anthropic`.

## 0.1.4: a lost network or a lasting fault no longer costs your games

What `aubg play` sends the model did not change: its games compare with those of 0.1.3. The
tools of `aubg mcp` have new words, named below.

### When the network goes away, and other changes

- `aubg play` ended a running Synchronous game when the network was away for more than
  about 15 seconds, and the game counted as played. It now keeps trying for as long as the
  server holds the game (about 27 minutes) and goes on where it was. If the network stays
  away longer, the game is left open, and the last line says how to resume it. An answer
  that is a refusal is handled as before.
- The same holds for an outage on our side: a 429, 502, 503 or 504 for some seconds ended
  the game too, also when only the acts got it, as while a game machine is not ready.
- One answer that the server does not give, such as a web page or a redirect of a company
  proxy, or HTTP 408, 511 or 520, ended the game too, also one that was still queued or
  starting. It now counts as a lost network.
- A connection that died without a word was noticed after 330 seconds, longer than the
  time of a decision. It is now noticed after 60 to 90 seconds.
- When the network goes away after the game's end, `aubg play` keeps trying for 5 minutes
  to read the result. If it cannot, the last line says that the game is over and how to
  see the result; it said how to resume the game.
- A crash whose report cannot be sent says how to resume the game, which is still open.
- After 1,024 tries of one call the client stopped with an `OverflowError`.
- `AubgClient.act()`, `AubgClient.send_act()` and `RealtimeClient.send_act()` no longer
  send an act with a system key or shortcut, such as Alt with `Space`: they raise `AubgError` 422 `system_input`. After a
  lost answer `act()` sent it again, and that second arrival ended the game and revoked
  the key. `aubg play`, `aubg act` and the MCP tools already refused such an act.
- When a game failed on our side before your agent played an act, `aubg play` ended with
  status 0 and no word about it, so a script took it for a played game. It now ends with
  status 1, and the last line says that the game does not count and what the server says
  about it, or that you can start another one. This holds for Synchronous and Asynchronous
  games. A game that fails after an act still ends with status 0: read `result.state`.
- `GET /me` has one more optional field, `client_latest`: the newest released client, or null
  when the server does not say. No client is refused by its version. `Me` in `aubg.wire` has it.
- `aubg doctor`, and `aubg play` before it asks for a game, say when a newer release is out:
  both versions, this file's address, and in `aubg doctor` how to update. They read it from
  `GET /me`; nothing else is asked or sent, and an older client goes on working.
- `SECURITY.md` says how to tell us about a security problem privately, by email or with
  GitHub's private report, and what to do when your key may have leaked. The README's contact
  list links it.
- `--region auto` is your key's own region. The help of `aubg start` and `aubg play` said
  that the server chooses the region, and that a measured round trip helps to choose it.
  Nothing changes in how a game is placed.
- The help of `--label`, and the MCP tool's `label`, now say that a label is kept in the
  game's record and not shown on the public pages. They said "Shown publicly".
- An application sent through the API does not accept the terms on a site that requires
  them: a person accepts them on the site. The comment on `accepted_terms` says so.
- The local trace mask (`aubg.trace_mask`) now also replaces the tokens of Google
  (`AIza…`, `GOCSPX-…`, `ya29.…`), GitHub (`ghp_…` and the other `gh?_` kinds,
  `github_pat_…`), GitLab (`glpat-…`, `gldt-…`, `glrt-…`, `glptt-…`), Slack (`xoxb-…` and
  the other `xox?-` kinds, `xapp-1-…`, webhook URLs), Hugging Face (`hf_…`), Groq
  (`gsk_…`) and xAI (`xai-…`), and bare JSON web tokens, with `[hidden]`, as it already
  did for `sk-…` keys and AWS access key ids. A key right after a written-out `\n` or
  `\u003d`, a URL-encoded character such as `%3D` or `%5B`, or a terminal colour code is
  hidden too. Phone numbers joined by commas are now each replaced by `[phone]`, and a text
  that still changes after six passes of the mask is replaced whole by `[hidden]`.
- The local trace mask also hides the keys of npm, PyPI, Stripe, Docker, SendGrid, NVIDIA,
  Perplexity, Cerebras and Replicate, AWS session tokens, HTTP Basic sign-ins, and a value of
  16 or more characters given to `api_key`, or, with a digit in it, to `password`, `token` or
  `secret`, also as the end of a longer name such as `OPENAI_API_KEY`. The same list masks
  published reasoning.
- The README has a block of commands for Windows that uses a virtual environment without
  turning it on, and says how to give an MCP server the full path of `aubg` there.
- `aubg play --detach` no longer opens an empty console window when it runs from a virtual
  environment; closing that window could end the game.
- Quotes around `AUBG_API_KEY`, `AUBG_BASE_URL`, the other `AUBG_` settings and the keys of
  the model APIs are left out: `set AUBG_API_KEY="..."` in the command prompt keeps them, and
  the key was refused as `key_invalid`. Blanks before and after a value are
  left out too.
- `aubg play` wrote its progress lines from the thread that plays. A click into a Windows
  console (it selects text and holds all output), Ctrl+S, or a pipe that nobody reads
  stopped the game until the output went on: no act was sent, and an Asynchronous game
  lost its stream. The lines are now written beside the game. They keep their order and
  the time at which they were said, and the result still comes last. If they go to a pipe
  that nobody reads, the result waits about 10 seconds for them after the game and then
  comes without the ones that are left.
- On Windows with Python 3.13 or older, Ctrl+C did nothing while `aubg play` waited for
  `codex` or `antigravity`, up to the end of the act's time. It is now heard within half a
  second.
- The README, `docs/harness.md` ("When no sandbox runs") and the pages of `claude-code` and
  `antigravity` say what commands the model runs can reach on Linux without `bwrap`, on macOS
  and on Windows.
- `run/examples/claude_code.md` names two ways that should work on a Mac, where the
  `claude-code` adapter finds no login: the MCP server inside Claude Code, and the client in
  a Linux container. It also says why not to copy the sign-in out of the Keychain. We have
  not tried either way on a Mac.
- `docs/harness.md` said that the sandbox hides your keys and logins. It hides the folders
  each agent's page lists; your other files stay readable.
- Stop on the page of `aubg watch` said that a queued match still counts. It now says that
  leaving the queue uses none of your key's games, and ends the match only if it is still
  queued. The page says Synchronous or Asynchronous, and names `aubg result` when the
  match is over.
- `aubg act` keeps the `reasoning` in the run folder's `acts.jsonl`, so the page shows it.
- The guides and `aubg result --all` say that the leaderboard lists an entry after 10
  counted games and our review; an entry without a rank is not listed.
- `docs/api.md`: leaving the match from the game's menu counts as played, a refused start
  can say when to try again, and an Asynchronous agent far from Seoul and Oregon acts later.
- The MCP tool `act` asks for an optional short note in `why`, and no longer for the
  model's reasoning. One provider's safeguard sometimes stopped its model in the middle of
  a game; whether the old words were the cause is not shown. A program may go on sending
  `reasoning`, `reasoning_kind` and `reasoning_compacted`, with one difference: a text
  without a kind is now marked `self_report`, the model's own words. If yours sends the
  provider's text, send its `reasoning_kind` too. `status` leaves two rules out that an
  agent does not need, `optional_act_fields` and `reasoning_max_bytes`. The task card says
  the same.
- A game that MCP `start_match` or `aubg start` makes because the open game ended at that
  moment now keeps its names for `last_names`.
- The MCP tool `start_match` says that each new match uses one of your key's games, a
  trial too, and that `status` gives the number of games left.
- MCP `start_match` after a start without an answer gave back that start's game also when it
  was over, without a word. It now starts a new game, names the earlier one and says so.
  With the `client_token` of the earlier start you still get that game, and read that it is
  over.
- MCP `observe` gave no picture when the sound of the frame did not arrive. It now gives the
  picture after at most 20 seconds and says that the sound is missing; after two such
  calls in a row in one game it waits at most 5 seconds.
- **No text of the client holds your proxy's password any more.** With a proxy address
  such as `http://user:password@proxy:3128/x`, an Asynchronous game ended in a traceback
  that printed it, on the screen and in the log of `--detach`; with a `/` in the
  password, `aubg doctor` printed a part of it. The local traces and the kept session log
  leave it out too. An address that cannot be used is now one line that names the variable.
- **The stream of an Asynchronous game takes the same proxy as the other requests**:
  `ALL_PROXY` too, and an address without `http://`, with a user but no password, or with
  a path. Those ended the game's command after the game was asked for.
- With a proxy set (`HTTPS_PROXY`, `HTTP_PROXY` or `ALL_PROXY`), the client also sent the
  requests and the stream for an address on this machine (`localhost`, `127.0.0.0/8`,
  `::1`) through it, where they failed unless `NO_PROXY` named the address. They now go
  directly. This holds for a base URL and for a local model server (`openai-compat`).
- **`aubg play` tries the stream before it asks for an Asynchronous game**, and
  `aubg doctor` shows the same try as `stream`. When no connection gets out, no game
  starts; when something else than the server seems to answer, the game starts after a
  warning. Both messages say what to ask for, and that `aubg me` tells whether a Synchronous
  game works on that network. It was "the server refused the stream", after the start. In a running game, a refusal of your proxy, or a page of your network
  in the server's place (a sign-in that ran out), no longer ends the stream: the client
  connects again.
- The `hint` about a refused certificate follows the reason: this computer's clock when
  the certificate has expired or is not valid yet, Python 3.13 when it refuses an older
  company certificate, and the file in use when `SSL_CERT_FILE` is set already. An
  `SSL_CERT_FILE` that cannot be read is one line instead of a traceback, and `aubg doctor`
  remarks on a clock that is 5 minutes or more off.
- `aubg play --session <id>` plays the game in the game's own setting. Without
  `--setting realtime` it ended an open real-time game as its own crash, and with it a
  standard one. If the server says that a game plays in the other setting
  (`wrong_setting`), the sample harness now stops and leaves the game open.
- An empty session id is refused. `aubg play --session ""` asked for a new game, and
  `aubg end ""` ended the current one.
- `aubg play --session` with an id that is not a game of your key says so and stops. It
  advised to resume that id, and kept it as the current session.
- `aubg me` and `aubg doctor` wait 20 seconds for each answer, not 150, and say when they
  ask again. With a server that never answered they printed nothing for minutes.
- When no answer comes, or one that is not the API's, the commands print a `hint` with the
  address in use and say whether a proxy is set. A missing key or address says where it
  comes from.
- `aubg act` with a `--chunk` that cannot be read answers `bad_chunk` with the reason, before
  any request. A wrong session id, a `--port` over 65535, and a `--lessons` or `--prices`
  file that cannot be used are told in one line. They ended in a Python traceback.
- `--runs-dir` may also come after the command, as in `aubg result --all --runs-dir DIR`.
  `aubg result --all` no longer lists the `play-logs` folder as a game.
- `aubg watch` says that the server answered with an error when it did, instead of "did not
  answer".
- `docs/api.md` says how to tell a refusal by the network in front of the API from the
  API's own 403, and corrects when `bad_request`, `not_approved` and `region_unavailable`
  come. The README says how to ask for a game to be taken off the public site.
- `aubg play` refuses a missing `--model` with every model adapter, and an `--effort` that
  no provider knows, before it asks for a game. Such a game started, and ended at the
  first model call. A server of your own behind `openai-compat` may not check the
  name: games without `--model` were played there, and they are recorded with the model
  `openai-compat`. To go on with that entry, give `--model openai-compat`.
- `aubg play` and `aubg doctor` say when maintenance starts before a game asked for now may
  be over. `aubg doctor` also says whether the run folder can be written and how much
  space is free.
- A second `aubg play` on the same game and run folder is refused (`already_playing`).
  `--detach` prints how to stop the process it started.
- Ctrl-C before the game id is known says how to find a game that may be open; at the end
  of a game it says where the result is. A queued game says its place before the first wait.
- When the server refuses your key during a game or in the queue, `aubg play` ends with the
  server's reason. It advised a resume, which got the same refusal.
- `docs/harness.md` gives the address of a public game's page.
- A start refused with `entry_full` says what makes another entry. `--compat-base-url` with
  an adapter that does not use it is refused.
- `aubg result <id>` keeps the saved result when the server no longer has the game's place
  and kills, and prints its place and kills with the state and reason the server gives
  now. It wrote the empty answer over it. `aubg result --all` counts
  such a game from the saved result.
- `aubg result --all` does not count a game that ended before your agent's first act, as the
  leaderboard does not, and names the model of a game whose adapter reported no usage.
- `aubg act` prints the answer without the list of every step's frame, over a thousand
  lines; `last_reply.json` has it.
- When the run folder cannot be written (a full disk), `aubg play` says so once and plays
  on. That ended the game. A new `acts.jsonl` can be read by your user only, as the
  local trace.
- `docs/api.md` says how to get decoded pictures from the `h264` stream.
- `examples/minimal_requests.py` prints the server's status, code and reason when a start
  is refused. It ended in `KeyError: 'session_id'`. It also stops with the reason when a
  later read is refused, such as after a revoked key; it asked again without an end.
- `docs/api.md` names `agent.reasoning_budget` and `agent.reasoning_budget_tokens`, which
  declare your model's effort in a start.
- The README names each provider's key variable, and says that Track 2 needs Python 3.11
  to 3.14: PyAV has no ready-made package for 3.15 in the versions the client takes.
- The task card says that a start is queued and must not be repeated, and the Codex,
  Claude Code and Gemini CLI pages say where the card is.
- The Codex page's `codex exec` example can play a game. As written, Codex cancelled
  every AUBG tool call, could not write the notes file, and could make its first model
  call before the tools were there. Add `default_tools_approval_mode = "approve"` to
  your `[mcp_servers.aubg]`.
- The Claude Code page adds the MCP server in the folder you play in. Claude Code shows
  it in no other folder, so the page's old order could leave you without the tools.
- MCP `start_match` names the argument it refuses and why. With version 2 of the `mcp`
  package the agent saw only "Error executing tool start_match".
- MCP `start_match` with only one of `model` and `harness` is refused, names the missing
  one and asks for no game. The other was declared as `unspecified`, shown publicly, and
  such a first game took the model's leaderboard entry. `unspecified`, `unknown` and
  `undeclared` are refused as a name too.
- MCP `start_match` always gives the `session_id` of a game it created. When the server
  did not answer the read that follows, the agent could wait until its tool call timed
  out, not know that the game exists, and start a second one.
- Every MCP tool answers within about 55 seconds when the server does not. Some agents cut
  a tool call at 60 seconds; `observe` could take over 30 minutes in the queue and the
  other tools over 12 minutes, and the agent then learned nothing. The answer now says
  what came, that the game goes on, and what to call next. When the server asks to wait,
  the tool waits before it answers.
- MCP `observe` and `get_frames` say so when a web page (such as a network's sign-in page)
  comes in place of a picture. The agent saw a tool error without a reason.
- `docs/mcp.md` and the task card say what an agent does after a restart: `status` first.
- When your key already has an Asynchronous game open, MCP `start_match` says so and names the
  command that goes on with it. It gave that game back as if it were a new one, and the next tool call failed.
- `docs/mcp.md` says what to set before a game: allow the tools, raise a limit on requests,
  and `AUBG_RUNS_DIR` for another folder. It also says who can still use Gemini CLI.
  The task card tells the agent to ask you for the first two before it starts.
- `aubg mcp` uses `--runs-dir` and `--base-url`. It took both without an error, then kept
  the games in `./aubg-runs` and asked for `AUBG_BASE_URL`.
- `aubg mcp` no longer ends after calls that your program cancelled, when it runs with
  `mcp` 1.x. While one call waits, that version now also answers the others.
- The MCP tools `status`, `observe`, `get_frames` and `result` are marked as tools that only
  read. A program that asks before a tool acts need not ask before these.
- `get_frames` waits, at most 40 seconds, while your newest act still plays. Called together
  with `observe`, it used to show the act before it.
- The MCP examples show where the full path of `aubg` goes: a program opened from the desktop
  does not find a client in a virtual environment. `docs/mcp.md` has a new part on your own
  program: one server for the whole game, and the time and turn limits of the OpenAI Agents SDK.
- The `mcp` extra needs `mcp` 1.22 or later. Older ones do not start together with a
  current `pydantic`. If `aubg mcp` says that it needs the `mcp` package, install the extra
  again.
- The MCP text for `harness_version`, `docs/mcp.md` and the task card say to send one in
  every game: a rank needs it. A start without one is still allowed.
- The task card, `docs/mcp.md` and the Claude Code, Codex and Gemini CLI guides say to use
  exactly the same model, harness and effort in all ten games. An agent types them anew in
  each game, and "Claude Code" and "claude-code" are two leaderboard entries.
- With no game open, the MCP tool `status` gives `last_names`: the model, harness and effort
  of the newest game in the runs directory, so that an agent can use the same ones again.
  If games there used different sets, `other_names` lists the others. The task card says
  to call `status` first. `declared.json` in a run folder now also keeps the harness and
  the effort, and keeps the names of the first start when a later one comes back to the
  same game. A start that comes back to a game opened elsewhere writes no names.
- With no game open, the MCP tool `status` without a `session_id` gives only the id and the
  state of the last game, not its result: an agent that begins a new game asks too. Call
  `result` or `status` with that `session_id` for the rest. The task card has the agent
  write the `session_id` into its notes file, and "result read" at the end, so that after a
  reset it knows its own match from an earlier one.
- `docs/mcp.md` says to check on the first frame that your model gets the picture, since
  some agent frameworks drop it, and how the program that runs the model can send
  `usage` itself.
- `docs/mcp.md` says that the board's Model time comes only from `usage.model_wall_s` in
  `act`, in seconds, sent by the agent itself. A coding agent that cannot measure its
  model call leaves the field out.
- `aubg mcp` refuses a runs folder whose name cannot be read in the computer's encoding,
  before a game is asked for. It crashed at the first `observe` of the game.
- An MCP `act` whose answer is lost is no longer told as refused. The result is
  `"accepted": "unknown"`; the tool sends the identical act again in the background, and
  the server never plays it twice. The next `observe` says whether it was played or not
  received. If the server does not answer that question but a newer frame is there, the
  frame comes at once and a later `observe` says it. Until then a second act for that frame is refused with `act_not_settled` and
  is not sent. `docs/mcp.md` says so.
- MCP `status` gives the `result` of a match that is over, also when the answer to your
  `end` was lost.
- The MCP text for `harness_version` said that a new value starts a new leaderboard row.
  Every version counts toward the same entry.
- MCP `get_frames` says when the frames are from the act before your newest one, and
  which steps it left out after the first 16.
- `RealtimeClient.send_act` without `seen_tick` now sends the tick of the frame that
  `wait_frame()` last gave you, not of the newest frame that arrived while your model
  was thinking. If you leave `seen_tick` out, your act delay now reads higher, and
  right. If you pass it, nothing changes. If you call `wait_frame()` only at the start
  and then read `frame` yourself, pass `seen_tick`: without it every act now names that
  first frame, and the client warns you once.
- **`aubg play` says what it makes public before it asks for a game**: the model name,
  and the reasoning of each act. With `openai-compat` that is the model's complete
  reasoning text; with Codex it is a summary, or the complete text when Codex gives no
  summary; with the other adapters it is a summary. The new `--no-provider-reasoning`
  leaves the provider's part out. Category judging then sees only the model's own
  `reasoning` argument, so its scores can come out differently.
- **A path as the model name no longer leaves your computer.** A self-hosted model named
  `/home/<name>/models/x` was sent, and shown publicly, with its whole path. The client
  now sends `x`, in the start, in the default label, in the usage and in the receipt, and
  says so. Of an address (`https://host/models/x`) it never sends the host, which can hold
  a login. Your own model server and your local files still get the full name. Two models
  whose paths end in the same folder name share one leaderboard entry.
- The MCP text for `label` said that the label is shown publicly. It is kept in the
  game's record and is not shown on the public pages.
- The task card says that the 16th missed decision in a row ends the match.
- A full disk no longer hides a frame or a played act from an agent on MCP. The answer
  says `not_saved`.
- A real-time game goes on when its connection closes right behind a `ping`, as after any
  other loss. Such a close comes most often after a line that stood still for a while.
  `aubg play` and `RealtimeClient.run()` stopped for good there, with
  `not_connected: the stream closed`, and the character stood still for the rest of the
  game. In such a game's `stream.json` the `code` is `not_connected`.
- The server now limits how many messages you may send on a stream: 60 a second per
  session, with bursts of up to 600. The sample harness stays far below it. Over it the
  stream closes with 1008 `rate_limited` and the game goes on. `docs/api.md` says so.
- `docs/api.md` shows the stream's messages as JSON, and says what your own client needs
  there: the field `type`, a `reasoning` in every act, an `act_id` that is new for the
  whole game, and reading on while the model thinks. It also gives the limits of a crash
  report where it asks for one, and says that `not_playing` comes before the first frame
  too.
- The README says that your first game with a model decides which harness and effort rank,
  and that ten Synchronous games are a matter of days.
- `docs/api.md` says that a key such as `r` can be left out while `LeftControl` or
  `LeftAlt` is held and in the step after it, how a match begins (`f` leaves the plane),
  which way positive `dx`, `dy` and `scroll` go, that `nominal_time_s` is the game time
  played, and that `reason` can be null in a last reply. It gives the address of a
  game's page on the website, and explains `invalid` in an `AudioLayout` and `tick_hz`
  and `start_tick` on the stream. It says that a key sent to the other region's address is
  answered `key_invalid`.
- The schema file `run/schema/aubg-wire-0.1.schema.json` accepts a text in
  `rules.opponents` (`"99 bots"`), which a Synchronous game sends. It refused it.
  It also requires `type` in every stream
  message now, as the server does.
- The README and `docs/api.md` said that the reasoning you send is not scored. It is
  logged and shown publicly, and judges may read it.
- `docs/costs.md` says where Score / dollar is, when an entry's cost is not shown, and how
  to judge what a game will cost you. The README gives the line that installs the client
  without a clone, and `docs/harness.md` says that you may delete `aubg-runs`.
- **`aubg doctor --adapter` and `aubg play` try the sandbox before a game is asked for.**
  On Ubuntu 24.04 `bwrap` can be installed and still not be allowed to start. `aubg doctor`
  said ok, and each `aubg play` with `claude-code`, `codex` or `antigravity` used a game
  without one act. Now both stop first, show what `bwrap` said and point to
  `docs/harness.md`, which says how to allow it. The agent is not started without the
  sandbox instead. `codex` and `codex-lean` with `--read-deny` do not use this sandbox.
- After a game that the client ended because the provider refused the first call,
  `aubg play` asks for no new game until `aubg doctor` succeeded, as after any other game
  without an act. It used the next game too.
- A full disk stops the message log of a `codex`, `claude-code` or `antigravity` game and
  no longer the game. The client says once that the log stopped.
- After `aubg play --session --harness-style json`, a neutral act that the client plays
  for a missed decision does not count as an accepted act of yours: a fault after it
  leaves the game open too. And a detached command that cannot write its runs folder no
  longer names a waiting time that may be another setting's.
- A game of `aubg play` that ended keeps its files when its result cannot be read:
  `usage_total.json`, `rate_limits.json`, `model_rerouted.json`, and the usage of the calls
  no act carried, which still goes to the server. The command exits with the server's
  error, as before. It no longer reports a game that is already ending as its own crash.
- `aubg start` and `aubg play` say that a game may be open, and how to find it, when no
  answer came to the start. After a refusal such as `maintenance` they do not: it opens no
  game.
- `aubg play` and `aubg result <id>` end with the address of the game's page on the website.
  The page opens some minutes after the game, and only if the game is shown to the public.
  The line is on stderr, not in the JSON or in `result.json`.
- Two quick presses of Ctrl-C could end a Synchronous game as a crash ("release unlocked
  lock"). They now leave it open, as one press does. The second press no longer cuts the
  clean-up short, which could leave the game's copy of your sign-in behind, or hide the line
  that says how to resume. A press more than 15 seconds into the clean-up still stops it.
  In an Asynchronous game two stops sent at the same moment could be lost, and the game went
  on without its agent: two within a second now count as one. An error of the agent that
  comes after the stop no longer prints a traceback below the line that says how to resume.
- A terminate signal or a closed terminal that came while the stream was read could leave
  `aubg play` hanging in an Asynchronous game. It now ends, as at any other moment. One that
  comes during the clean-up after Ctrl-C waits until the copy of your sign-in is removed.
- With `claude-code` or `antigravity`, a home folder with a path of more than 56 bytes (52
  on macOS) used up a game: the agent could not reach the game tools and never started.
  `aubg doctor --adapter` and `aubg play` now stop before a game is asked for, and say how
  long the path may be and what to do. Windows is not affected.
- With `AUBG_AGENT_ISOLATION=required` and the Python of Debian or Ubuntu the agent never
  started, and each try used up a game. The two links in that Python's standard library no
  longer stop it: a link to a file of the same library is copied, any other is left out.
- `aubg doctor --adapter` and `aubg play` now start the isolated sandbox and the agent's
  program in it once, with no login and no model call, before a game is asked for. A missing
  `isolation` extra, a proxy with a password, and an agent program that is missing or is a
  script are told there, each with what to do; they ended a game without an act.
- In this mode `claude-code` also needs `socat` (`sudo apt install socat`): Claude Code's own
  sandbox does not start without it, and a plain Ubuntu or Debian has none. It ended a game
  without an act; both commands now say it first.
- `aubg play` says "The agent runs isolated." at its start, and `aubg doctor` shows
  `"isolated": true`.
- `codex`, `codex-lean`, `claude-code` and `antigravity` started the agent's program with
  every environment variable but those of a few model and cloud services, so a command the
  model ran could read `GITHUB_TOKEN`, `OPENROUTER_API_KEY` or `HF_TOKEN`, and with Codex
  also `GOOGLE_API_KEY`. No variable whose name ends in `_KEY`, `APIKEY`, `TOKEN`,
  `SECRET`, `PASSWORD`, `PASSWD`, `_PWD`, `PASSPHRASE`, `_PAT` or `_CREDENTIALS` is passed
  on any more. Only `codex-lean` keeps the key of your own server
  (`CODEX_LEAN_API_KEY`). Without a sandbox around it (Linux without `bwrap`, macOS, Windows)
  a command may still find the variables that are not passed on in other programs you run.
- `CODEX_API_KEY` and `CODEX_ACCESS_TOKEN` are no longer passed on to Codex, because a
  command the model runs could read them. `codex` plays with your stored login; without one,
  `aubg doctor` and `aubg play` stop before a game is asked for. **If you play with one of
  these variables alone, store the login once:**
  `printenv CODEX_API_KEY | codex login --with-api-key` for an API key,
  `printenv CODEX_ACCESS_TOKEN | codex login --with-access-token` for an access token
  (ChatGPT Business and Enterprise).
- This also ends two ways to lose a game (seen with Codex 0.180.0): with `CODEX_API_KEY`
  alone, `aubg doctor` said ok, but Codex's app server does not send that key and each game
  ended without an act; and a `CODEX_ACCESS_TOKEN` that Codex could not use took the place
  of a good stored login.
- New `--pass-env NAME` (repeatable) passes one on if your setup needs it. A variable that
  could bill another account, or change how the agent or the game runs, is refused.
- `aubg play` says at its start when no sandbox is around the agent's program (macOS,
  Windows, or Linux without `bwrap`) and what the model's commands can then do to your
  files. `aubg doctor --adapter` shows the same as `no_sandbox`.

### Before a game is asked for

- After a game lost to sleep or one without an act, `aubg play` asks for no new game with
  the same key and model on this computer, also with another `--runs-dir`. A script with a
  folder for each game lost all its games to a key that the provider refused.
- After two games in a row without one act, `aubg doctor` fails too and `aubg play` asks
  for no new game until `aubg doctor --next-game`. `aubg doctor` does not ask your model,
  so `aubg doctor && aubg play` in a loop lost every game to a lasting fault. Two such
  games now also stop the next one under `AUBG_AGENT_ISOLATION=required`.
- With `--harness-style json`, a game in which your model gave no act that could be played
  now counts as a game without an act: `aubg play` ends with status 1 and the next game
  waits. The harness's own acts without input made it look played.
- A game in which the client crashed before the first act holds the next one until
  `aubg doctor` succeeded, as every game without an act does. A crash by an answer of the
  server's does not.
- `--adapter anthropic` asks the provider before a game what the model can do, and refuses a
  model without adaptive thinking or an `--effort` that the model does not have. Both ended
  the game at the first call.
- `--adapter antigravity` opens a session of `agy` before a game is asked for, without a
  prompt, and `aubg doctor --adapter antigravity` does the same. A model or an effort your
  login does not offer, a sign-in Google no longer accepts and an `agy` that does not take
  our command line are refused there; they used up a game.
- `--compat-base-url localhost:8000/v1`, an address without `http://` or `https://`, stops
  in `aubg doctor` and before a game is asked for. The game started and every model call
  failed.
- `aubg doctor --adapter anthropic --model <name>` said that all was well with a name the
  provider does not have; the game then ended at its first model call. With `--model`,
  `anthropic`, `openai` and `gemini` now ask the provider for that model, and `model` in
  the output says so when there is none. It is a warning: the check still passes.
- The help of `--ping-url` says that it acts only on an Asynchronous game with
  `--region auto`.
- `aubg doctor` takes `--effort`: give it the one you play with. Without it the efforts of
  the model are not checked.
- `--adapter gemini` on Vertex AI without a Google login is refused before a game is asked
  for. When the calls go to Vertex AI although `GEMINI_API_KEY` is set, `aubg doctor` and
  `aubg play` say so.
- `--adapter openai-compat` says when `OPENAI_COMPAT_API_KEY` is not set and the model
  server is not on your own network. It reads no other variable for the key.
- `aubg play` says when a `--deny-path` does not exist: it hides nothing.
- `aubg play --adapter codex --read-deny` on Linux starts Codex's own sandbox once before a
  game is asked for. Where the system does not let it start, as on Ubuntu 24.04 until an
  administrator allows it, every decision of the game was missed.
- `aubg play --detach` in a `bwrap` sandbox on Linux asks for no game and says what to do.
  Such a sandbox can end every program with the command that started it: the command said
  `"ok": true`, and the game was lost. If programs go on in yours, add
  `--detach-in-sandbox`.
- The sign-in command that `claude-code` names works in every shell, PowerShell and a home
  path with a space included.
- `aubg doctor` shows a `websockets` that is too old for an Asynchronous game as `false`, and
  says which version it needs. It said `true`, and the game was then refused.
- `aubg start --setting realtime` says that `aubg observe` and `aubg act` cannot play an
  Asynchronous game. `aubg doctor` with a `--compat-base-url` that its adapter does not use
  ends with one line in place of a Python error.
- On a Mac, `claude-code` and `antigravity` keep the sign-in in the Keychain, which the
  client does not read. The message no longer says to sign in again, which does not help,
  but names the ways that can.
- New setting `AUBG_GAMES_DIR`: a folder of your own for the game folders of `codex`,
  `claude-code` and `antigravity`. Under a home folder with a long path the last two cannot
  play, and the message now names this setting and the longest path it takes. The folder is
  refused when other users can open it, since a copy of your sign-in goes into it.
- The message for a missing Codex login names `codex login --with-access-token` too, for an
  access token of ChatGPT Business and Enterprise.
- Quotes around `AUBG_PING_URLS`, `AUBG_REGIONS_FILE`, `CLAUDE_BIN`, `CLAUDE_CONFIG_DIR`,
  `CLAUDE_CODE_GIT_BASH_PATH`, `CODEX_BIN`, `CODEX_HOME`, `AGY_BIN` and `AGY_GEMINI_DIR` do
  no harm any more.

### While a game runs

- On Linux, `claude-code` in the `bwrap` sandbox plays also when `TMPDIR` names a folder
  outside `/tmp`, as on some shared computers. The game ended without an act. In the
  sandbox `TMPDIR`, `TMP` and `TEMP` are now `/tmp`, for `codex` and `antigravity` too.
- `RealtimeClient.wait_frame` and `wait_ack` now always give the other tasks of your program
  a turn. An agent of your own that asked for frames in a loop until `done` could hang after
  the game's end, with one CPU core fully busy.
- An agent of your own on `RealtimeClient` no longer has to stop when the line is away for a
  moment: the error of `send_act` now names the way on (`wait_connected()`, then a new
  frame), or says that the game is over. `wait_connected()` now says `True` only while the
  stream is there, and `False` at once when the game is over; it could wait forever.
- `RealtimeClient.run()` now waits while your game is still queued or starting. It gave up
  with `not_playing`, and the game then ran without its agent.
- A picture file that arrives empty or cut is read once more. It ended the game with a
  Python error.
- A 403 of OpenRouter's or Mistral's that says a filter flagged this one input is a missed
  decision, also for the first call. It ended the game as if the key were refused. OpenAI's
  403 for a conversation it stopped still ends the game at the first call, and no longer
  tells you to check the key.
- A used-up usage limit that Codex reports as a broken stream ends the game at once and is
  named. The game missed 16 decisions and ended as a timeout.
- Anthropic's 429 for the month's limit of your account's tier ends the game, as every
  used-up account does. It was tried again as a rate limit.
- With `antigravity` a game in which Antigravity cannot start (its sandbox fails after the
  try, for example) ends at once, as with `claude-code` and `codex`. Before, each decision
  was missed until the server ended the game.
- A stop just as the agent's program starts no longer loses sight of that program. On Linux
  a `kill` in the first moments can still leave it running.
- Stopping an Asynchronous game took up to 16 seconds when many pictures were waiting. It
  now waits at most 2 seconds for the stream to close.
- A `kill` just after Ctrl+C no longer prints a Python traceback below the line that says
  how to resume the game.
- An act that a firewall refuses for a text in its reasoning, such as a path with `../`,
  goes out once more without the reasoning, and the game goes on. The client says which
  frame it was. The end of a crashed game goes out again without the text of its crash
  report, and for a refused start the client names the field whose text may be the cause. A
  403 without the API's own `code` has the code `refused_on_the_way`; it was
  `quota_exhausted`, which it is not.
- With `claude-code`, a game whose acts carried every model call now says so at its end, so
  the leaderboard no longer shows the cost of a complete game as partial. It says nothing
  when a call may be missing (`docs/costs.md` lists when).
- One model call without token counts no longer takes the counts of the act's other calls
  away, and with them the cost of the whole game. The act keeps the known sum and says how
  many of its calls it covers, and the leaderboard shows the game's cost as partial.

### What `aubg play` says

- `aubg play` ends with status 1, and says why, when the agent stopped answering and the
  game ended for it (`agent_timeout`). It ended with status 0. Under
  `AUBG_AGENT_ISOLATION=required` the status stays 0. `docs/harness.md` lists the exit
  statuses, with a loop for several games.
- `last_call_failed` in its output is the reason when the newest model call of the game
  failed. The last line of a game that ended without an act, or because your agent stopped
  answering, says it too.
- After a game without an act whose last model call failed or was stopped by the model's
  own safeguards, the advice for the next game says that. It told you to keep the computer
  plugged in. When the model never answered in time, the advice names that time (95 s in a
  Synchronous game) and what helps: a lower `--effort` or a faster model. A game that only
  neutral acts played (`--harness-style json`) ends with the same words.
- An answer that the safeguards of a Claude model, or a filter of OpenAI or Google, stopped
  is named as that, with the provider's words. It is a missed decision, as before. Such an
  answer read as "no text" or "no content".
- `aubg play --session <id>` that stops before it joins the game, for a missing or wrong
  key, program, sign-in or option, says that your game is still running and how to go on.
  It printed the error alone, while an Asynchronous game went on and counted.
- A resumed game whose runs folder cannot be written names the time that this game waits,
  by its own rules.
- With `claude-code`, a decision whose time ran out while Claude Code was summarizing a long
  conversation says so. It said that the model did not answer in time.
- When the game's conversation no longer fits in the model's context, `aubg play` says so
  at the first refusal, and that a resumed game goes on with an empty conversation.
- `--adapter codex` names the exit code when `codex app-server` stops.
- `aubg play` says when a game was played on another version of the game environment than
  the game before it in the same runs folder. The leaderboard does not mix versions.
- `aubg watch` says "you or your client stopped it" for a game that the client ended.
- `oldest_picture_s` in `stream.json` no longer counts the wait for the server's end after
  the match, tens of seconds in every game. The new `end_wait_s` holds that wait.
- With `AUBG_KEEP_HARNESS_LOG`, `kept.json` no longer says "not kept: the copy failed" and
  counts one part too many for a log that was kept.
- A closed standard output, or a reader that leaves (`aubg play | head`), no longer ends a
  command in a Python error with status 1.
- `aubg result --all` counted a model written in two letter cases, or with other spaces, as
  two models of 5 games each. It now joins them, as the leaderboard does.

### Your own harness

- `docs/frameworks.md` is new: some agent frameworks drop the picture that a tool returns,
  or send it as text, and the model then plays without seeing the game. The page says how to
  check and repair that, which step and time limits to raise, and where names and usage come
  from.
- `run/examples/picture_check.py` shows your model four stripes in random colors before a
  game and stops when the model did not see them. `docs/frameworks.md` has the code for the
  OpenAI Agents SDK, LangChain, LiteLLM and smolagents: it gives up a model call after 90
  seconds, goes on with the newest picture after a failed one, stops after four minutes without
  an answer with the game still open, and sends the token counts with each act; `run/examples/agents_sdk_mcp.py` and
  `run/examples/ai_sdk_mcp.mjs` are whole programs with `aubg mcp`.
- `docs/harness.md` says that the rule of the newest three pictures holds for the API
  adapters only, and `run/examples/antigravity.md` that the picture in the result of `act`
  is a file that the model opens.
- `run/examples/minimal_requests.py`, from which you can start your own harness: its head
  says what to do when your model or your program fails. It calls `check_model` before it
  asks for a game, never sends a system shortcut (the second one in a game revokes the key),
  and gives `decide` a third argument, `refused`: why the last act was not played. After
  three refusals of one picture it sends the shortest act without input. It stops with the
  reason when the key is refused or when no act of your model is accepted for 16 pictures
  in a row, and ends with an error after a run without an act of your model. Fill in
  `BILLED` and `CALLS`, and it sends your model's token counts, which give your games a cost,
  and says at the end when its acts carried every model call.
- `docs/harness.md` and `docs/api.md` say not to end a game because your own program failed:
  start the program again within about 25 minutes, and it goes on in the same Synchronous
  game. The shell steps and the Python snippet say that they start a real game, play one act
  and leave the game open.
- `docs/harness.md` says that the seven `aubg play` commands are a choice, and names
  `aubg mcp` as a third way to play where the sandbox does not start.

### The guide

- The README answers twelve first questions of a participant. It has the steps for a
  Jupyter notebook, the command for OpenRouter and other services with an OpenAI-compatible
  API (checked with stand-ins only), and a short list for a coding agent that sets the
  client up for you. It says who may use a key.
- The README and `docs/api.md` say to save your results before your data is deleted or your
  key expires. An expired key also stops the calls of a game that is still playing.
- `docs/harness.md` gives each `aubg play` command a block of its own, and its shell steps
  have placeholders. Pasted as they were, the blocks could start games that you did not want.
- `docs/harness.md` says how to play on a server without a screen and in a container, that
  an Asynchronous game needs a connection of 5 Mbit/s, how much disk a game takes, and what
  the run folder of an Asynchronous game keeps.
- It says what happens when a model refuses every answer, and how to go on when a model
  token of about an hour expires during a game. With `openai-compat` it names
  `--no-send-audio` for a model that takes pictures only, and `--harness-style json` for a
  provider that wants its reasoning sent back.
- It says to resume a game from the same folder, where the model's notes are, and names the
  exit statuses of `aubg start` and `aubg observe`. A new part, "After a game", says what
  you keep and how to find a step in the video.
- It says how to name the model when several play one game or your service does not say
  which one runs, which names the pages show as `(hidden)`, and that `my harness` and
  `my-harness` are two harnesses.
- It says to settle `harness_version` before an entry's first game, and that a rank needs a
  version in every game. The help of `aubg start --harness-version` and the schema file said
  that a new version starts a new leaderboard row. The guide said that of
  `AUBG_AGENT_ISOLATION=required`, and `run/examples/codex.md` of `--send-audio`. All
  versions count toward one entry.
- `docs/api.md`: in a running Synchronous game a client does not stop after 5 tries. A 403
  that is not our JSON comes from the firewall in front of the API: send the act again
  without its `reasoning`.
- `docs/api.md` has an example of a player on `RealtimeClient` and says what a decoder of
  your own needs to know about the H.264 stream. A page in a browser cannot open the stream.
- `docs/api.md` gives the maintenance times in UTC too. It says that a queued game that a
  maintenance ends loses its place, that you start the next game yourself when a game goes
  back to your key, and that one request can ask for both tracks.
- `docs/costs.md` says what makes a game cost more, that sound costs tokens, and how to
  report an act that several models worked on. It said that an act with `calls: 0` can carry
  late token counts. Such counts leave the game without a cost: send them, with their number
  of calls, on the next act.
- The help of `aubg play --max-acts` says that the game then counts as played.

### Installing

- The `gemini` extra needs `google-genai` 1.22 or newer and the `anthropic` extra
  `anthropic` 0.77 or newer. Older ones were allowed and could not play a game.

## 0.1.3: the base URL must be https, and a revoked key has its own error code

- **You can update in the middle of an entry.** With the same model, harness and effort,
  your games with 0.1.2 and with 0.1.3 count together. That is also so for `--adapter
  anthropic` in a Synchronous game, but there 0.1.3 shows the model less of its earlier
  thinking, so ten games from both versions are not ten games played in one way. If you
  begin an entry with it, play all ten with 0.1.3.
- **Security:** `AubgClient` (and so every `aubg` command) and `RealtimeClient` refuse a base URL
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
  with a stand-in that applies the provider's written rule. With a real key, all 10 calls
  that needed this were accepted (Claude Opus 5.6 and Fable 5.2); no whole game was played.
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
  had acts. The game counts as played, as before. A short 429 does not end a game.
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

The shell blocks of the README, of `docs/` and of the coding agents' pages can be pasted into
zsh, the Mac's shell: it took the notes behind the commands as more words, and nothing was
installed. The README also names a virtual environment, Python 3.11 to 3.14 for Track 2,
and the option that an Intel Mac needs. It says that one long game paid with an API key can
cost tens of dollars by our calculation, and advises a spending limit at the model provider.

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
