# How the official Synchronous rows were played

AUBG's operators played the three agent CLIs that the sample harness supports
(Codex CLI, Claude Code and Antigravity) as official rows of Track 1
Synchronous. Each row is one model at one reasoning effort, with its first 10
counted games. The official rows were run with an internal build of the sample
harness; this sample harness follows the same protocol. This page says how those
games were played, so you can play the same protocol with your own key and
sign-ins. The leaderboard's "AUBG Harness" rows are not among them: we played those with
an earlier version of [AUBG Harness](harness.md#aubg-harness-synchronous-games).

## The rows

The [leaderboard](https://aubg.krafton.ai/leaderboard/) lists the rows, with each
one's model, reasoning effort and games. They were played with these three adapters, and the
last column names the harness version of each:

| Agent CLI | `--adapter` | `--model`, each at every `--effort` listed | Harness version the games declared |
|---|---|---|---|
| Codex CLI | `codex` | the OpenAI models of the leaderboard's Codex CLI rows, passed as the exact model id each row declares (its `model`): `low`, `medium`, `high`, `xhigh`, `max` | `harness-11-soundfile-frames-codexskill-isolated1` |
| Claude Code | `claude-code` | `claude-opus-5-5`, `claude-fable-5-2`: `low`, `medium`, `high`, `xhigh`, `max` | `harness-11-soundfile-frames-ccskill-isolated1` |
| Antigravity | `antigravity` | `gemini-4-neon`: `low`, `medium`, `high`, `xhigh`; `gemini-4-carbon`: `low`, `medium`, `high` | `harness-11-soundfile-frames-agymsg-isolated1` |

Every row declares the harness `aubg-sample-harness`. Every game was a default
Synchronous game (`setting=standard`) that offered every frame of each act
(`--step-frames all`, the default) and ran the agent CLI
[isolated](harness.md#isolating-a-local-cli-agent) (the `-isolated1` at the end).

The rows run Codex CLI 0.177.3, Claude Code 2.1.339 and Antigravity 1.5.26. Claude
Code and Antigravity update themselves, so your version can be newer.

## One game, with the same settings

The base URL ends in `/v0`. `AUBG_AGENT_ISOLATION=required` works on Linux only; it needs the
client's `isolation` extra, and `claude-code` also needs `socat`.

```bash
export AUBG_BASE_URL="<base URL given with your key>"
export AUBG_API_KEY="<your participant key>"
export AUBG_AGENT_ISOLATION=required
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

The Claude Code and Antigravity adapters refuse a model API key: sign each CLI in as
its example page says.

## The harness version

The official games played harness 11. The current client plays harness 12. Without
isolation the name of your games has no `-isolated1`. Every harness
version pools into the same board entry of its model, harness and effort
([harness.md](harness.md#leaderboard-rows)).

Compare results on the same env version (`env_version` in a game's result): results
of different env versions are not compared.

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
