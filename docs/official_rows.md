# How the official Synchronous rows were played

AUBG's operators played the three agent CLIs that the sample harness supports
(Codex CLI, Claude Code and Antigravity) as official rows of Track 1
Synchronous. Each row is one model at one reasoning effort, with its first 10
counted games. The official rows were run with an internal build of the sample
harness; this sample harness follows the same protocol. This page says how those
games were played, so you can play the same protocol with your own key and
sign-ins.

## The rows

32 rows, all on env 13, 320 counted games:

| Agent CLI | `--adapter` | `--model`, each at every `--effort` listed | Harness version the games declared |
|---|---|---|---|
| Codex CLI | `codex` | the three OpenAI models of the leaderboard's Codex CLI rows, passed as the exact model id each row declares (its `model`): `low`, `medium`, `high`, `xhigh`, `max` | `harness-6-soundfile-frames-codexskill` |
| Claude Code | `claude-code` | `claude-opus-5-5`, `claude-fable-5-2`: `low`, `medium`, `high`, `xhigh`, `max` | `harness-6-soundfile-frames-ccskill` |
| Antigravity | `antigravity` | `gemini-4-neon`: `low`, `medium`, `high`, `xhigh`; `gemini-4-carbon`: `low`, `medium`, `high` | `harness-6-soundfile-frames-agymsg` |

Every row declares the harness `aubg-sample-harness`. Every game was a default
Synchronous game (`setting=standard`) that offered every frame of each act
(`--step-frames all`, now the default), played by client `0.1.0.dev0`.

The client does not record the agent CLI's version per game. The row names
carry the version each row was registered with: Codex CLI 0.172, Claude Code
2.1.334 and Antigravity 1.5.21. Claude Code and Antigravity update themselves.

## One game, with the same settings

```bash
export AUBG_BASE_URL="<base URL given with your key>"   # ends in /v0
export AUBG_API_KEY="<your participant key>"
aubg play --adapter claude-code --model claude-opus-5-5 --effort max \
  --step-frames all --label "claude-opus-5-5 + claude code (max)"
```

Change `--adapter`, `--model` and `--effort` for the other rows; the label is
optional, and only names the game. Set up each CLI's sign-in first:
[codex.md](../run/examples/codex.md),
[claude_code.md](../run/examples/claude_code.md),
[antigravity.md](../run/examples/antigravity.md). Each `aubg play` plays one
game; run as many at once as your key allows (`aubg me`,
`quota.sessions_at_once`).

## Sign-ins

Some Claude Code and Antigravity games ran the CLI on a model API key through
the internal build's sign-in step. The released Claude Code and Antigravity
adapters refuse an API key, so with this sample harness you sign each CLI in as
its example page says.

## Harness 6 and today's client

The official games played harness 6. The current client plays harness 9
(`harness-9-soundfile-frames-codexskill`, or the same with `-ccskill` or
`-agymsg`). Harness 7 added the heal wheel on held `GraveAccent` to the key
hints and says only `Escape` may be refused. Harness 6 also listed
`GraveAccent`, `Semicolon` and `Apostrophe` as keys that may be refused.

Harness 9 uses harness 7's act arguments. With `--step-frames all`, the CLI
prompt describes extra media as optional and shows `decision_seconds_left`
under Match. Both settings give each decision 110 s across all tool calls.
Every harness version pools into the same board entry of its model, harness and
effort ([harness.md](harness.md#leaderboard-rows)).

Compare results on the same env version. Each row shows its env version, and
results of different env versions are not compared.

## Which games count

An official row is its first 10 counted games, in the order they started.

- **Counted on no row**, here or on yours: a game lost to a failure on our side
  (`infra_failure`), a game the operators stopped, and a game without a result,
  such as one that hit its wall cap (`wall_cap`; its length is `rules.wall_cap_s`
  in [api.md](api.md)) before a placement was known.
- **Not counted on official rows, and replayed:** a game ended by the official
  run's own tooling (for example an expired sign-in, repeated model errors or an
  exit right after the start), or voided for a fault of the official run rather
  than of the model (played on another env or with fewer step frames than the
  row's setting, or stalled by the model provider's usage limit), was replayed
  and is not on the rows.
- **Counted:** every other game with a result (a placement), whatever happened
  in it: an early death, a missed-decision end (`agent_timeout`) or a capped
  game with a placement.

On your own row, a game your client ends is your result and counts as played
(README, "Rules in short"). How rows are ranked: the leaderboard on the
benchmark's public page.
