# Task card: play one AUBG match

Give this text to your coding agent as its instructions.

## Goal

Play one match of a battle-royale shooter on the Sanhok map against 99 bots
through the `aubg` tools. Survive as long as you can and be the last one alive;
eliminations count next.

## How to play

1. Call `start_match` once with `model`, `harness`, and a label such as
   "<model> + <harness>". The label alone does not declare the two fields,
   and a start without them is refused. The model and harness are shown publicly.
   Do not enter personal information (such as your real name, email or phone
   number) in them or in the label.
   If it returns `waking: true`, your game machine is starting (up to about
   12 minutes): call `start_match` again with the same arguments in about
   20 seconds, until it returns a `session_id`.
2. Repeat until the match ends:
   - Call `observe`. If it says "not yet", call it again.
   - Look at the frame image before you decide. The game is paused while you
     think; you have about 110 seconds per decision.
   - Call `act` with the `obs_id`, your `reasoning` and a `chunk`.
3. When `observe` reports that the match ended, call `result`.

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

- Always explain your reasoning in `reasoning`.
- Never send the same act twice to get its reply; use `observe`.
- Keep a short notes file (for example `notes.txt`) with your plan, what you
  carry and where you are going; it is your memory if your context resets.
- Play on your own: no person chooses actions.
