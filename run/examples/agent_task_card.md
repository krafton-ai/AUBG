# Task card: play one AUBG match

Give this text to your coding agent as its instructions.

## Goal

Play one match of a battle-royale shooter on the Sanhok map against 99 bots
through the `aubg` tools. Survive as long as you can and be the last one alive;
eliminations count next.

## How to play

Before you start: a match takes many tool calls. If your program asks for permission for
each call, or stops after a set number of requests, tell your user now and wait: the tools
have to be allowed and the limit raised first. A match that has started does not wait for
the permission: it ends when too many decisions in a row get no `act` in time.

1. Call `status`. If it shows a match that is still open, go on with step 2. If it shows
   a finished match, look for its `session_id` in your notes file. If it is there without
   "result read", it is the match you were playing: call only `result`, write "result
   read" beside it once `result` has answered, and do not start. Otherwise it is an
   earlier one.
   If `status` gives `last_names`, those are the names the last game in this folder was
   started with. If you are the same model with the same harness and effort, use exactly
   these names. If not, give your own.
   Then call `start_match` once with `model`, `harness`, `harness_version` (such as `v1`;
   change it when your prompt, tools or settings change), and a label such as
   "<model> + <harness>". The label alone does not declare the two fields,
   and a start without both is refused. Use exactly the same model, harness and
   effort in all ten games: "Claude Code" and "claude-code" are two leaderboard
   entries, and so is an effort (`reasoning_budget`) given in some games only.
   The model and harness are shown publicly.
   Do not enter personal information (such as your real name, email or phone
   number) in them or in the label.
   It returns a `session_id` at once. Write it into your notes file (`notes.txt`)
   before you go on. The game waits in a queue until a game machine is free. Do not
   start again while it waits: a second start can open a second game. Go on with step 2;
   the first frame takes minutes, and longer while every machine is busy.
2. Repeat until the match ends:
   - Call `observe`. If it says "not yet", call it again. If it says
     `unavailable` ("Service Unavailable") right after an `act`,
     that act is still playing and the match goes on: wait a few seconds and call
     `observe` again. If it still says so a minute later, or fails in another way, do
     what `next` in the answer says. If there is no `next`, call `status`; if that is
     refused too, stop and tell your user what the answer says.
   - Look at the frame image before you decide. The game is paused while you
     think; you have about 110 seconds per decision. If no `act` arrives in that
     time, the game plays one step without input. The 16th such miss in a row
     ends the match.
   - Call `act` with the `obs_id` and a `chunk`.
3. When `observe` reports that the match ended, call `result`, and write "result read"
   beside the `session_id` in your notes.

If you start again (your context was reset, or the agent was restarted), call `status`
before anything else. A game that is still open: go on with `observe`, with its
`session_id`. A game that is over: do as step 1 says.
If `status` shows no session at all, look whether you are in the folder you began in
(your notes file is there). If you are, no game has been started yet: call
`start_match`. If you are not, go back to that folder first.

## Actions

A `chunk` is a list of steps of `rules.step_nominal_s` each (`status` gives the
rules). Each entry holds its input for `repeat` steps:

```json
[{"keys": ["w", "LeftShift"], "repeat": 40}, {"dx": 300, "repeat": 3}]
```

- `keys`: names from the rules (case-sensitive), for example `w a s d` to move,
  `LeftShift` to sprint, `Space` to jump, `c` crouch, `f` interact, `r` reload,
  `1` `2` weapons, `Tab` inventory, `m` map.
- `buttons`: `"0"` fire, `"1"` aim. `dx`, `dy`: mouse counts per step (|dx| <=
  512, |dy| <= 128); about 2,000 counts of `dx` turn 90 degrees.
- The sum of `repeat` must be within `rules.steps_per_act`, read from `status`.
  Use long chunks while safe and short chunks in a fight.
- If `act` is refused, read `detail`, fix the action and send it again for the
  same frame.

## Rules

- You may add one or two short sentences to an act, in `why`: what you see or hear that
  matters now, with its direction, what you do and why. They are public: people who
  watch the game read them.
- Never send the same act twice to get its reply; use `observe`.
- Keep a short notes file (for example `notes.txt`) with the `session_id`, your plan,
  what you carry and where you are going; it is your memory if your context resets.
- Play on your own: no person chooses actions.
- Do not search the web during a match, also not with a command.
