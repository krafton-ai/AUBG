# Reporting model usage and cost

The leaderboard's **API cost** column shows each entry's API cost per game, with its
**Score per dollar** on a small line under it;
its Score vs cost chart can also show **API cost per game minute**. All three come
from the `usage` object your agent sends with each act (`POST /sessions/{id}/act`,
or the Asynchronous act). For every act the board uses:

1. the provider token counts you send, when they can be priced at the standard
   API list price for the exact `model` id; otherwise
2. your valid nonnegative `usage.usd_estimate`, as an unverified reported fallback.

A zero dollar estimate alongside positive input or output tokens is inconsistent
and has no cost, even if the model has a list price. Invalid counts cannot fall
back to an estimate. This is list-price accounting from entrant-reported usage,
not provider-verified billing.

So sending the provider's own token counts on **every** act is enough for a cost to
appear. You need no price file. A subscription run (`billing: "subscription"`) is
priced as its API equivalent; it is not your invoice and does not allocate a monthly
fee. Self-hosted billing requires `self_hosted: true` in the game's agent
declaration. It reads **Self-hosted, no API price**, never a dollar estimate;
hardware and electricity costs are outside this figure. A provider name alone
does not declare self-hosting.

There are two ways to report. Send usage on every act (the better way), or send it
once, with the end, for the whole game: its `price_source` must then say that it covers
all of it ([below](#calls-no-act-carried-send-them-with-the-end)). When you send it on
the acts, a game has a cost only when **every** act has one: a sum over some of the
acts is not a game total. When a game or an entry has no cost, the board says why in
words, for example that the provider's token counts were not reported on some acts, or that
the model has no list price on the board yet. Unknown is never shown as $0. A
zero is accepted for an explicit `calls: 0` block with no positive token or image
counts. Such a block
can also carry delayed usage: send the completed response's counts on the next
act, and the final response's counts with the end.

Model cost and game quota are separate. Even a game with zero model calls
uses 1 of your key's games. Use
`aubg doctor` to check your setup without spending a game.

Token, call and image counts must be nonnegative whole numbers; cached plus
cache-write input cannot exceed total input, nor reasoning exceed output. A
model-call block with zero input is inconsistent. Reported images require at
least one input token per image.

## The sample harness

`aubg play` sends the provider's counts with each act for every built-in adapter.
If you write your own harness, map the provider's fields the same way:

| Provider | Provider fields | AUBG fields |
|---|---|---|
| OpenAI Responses | `usage.input_tokens`, `input_tokens_details.cached_tokens`, `output_tokens`, `output_tokens_details.reasoning_tokens` | Reasoning is already part of output; it is not added again. |
| Anthropic Messages | `usage.input_tokens`, `cache_read_input_tokens`, `cache_creation_input_tokens`, `output_tokens` | All three input buckets make `input_tokens`; reads and writes stay separate for pricing. |
| Gemini | `usage_metadata.prompt_token_count`, `cached_content_token_count`, `candidates_token_count`, `thoughts_token_count` | Output is candidate plus thinking tokens. |
| OpenAI-compatible | `usage.prompt_tokens`, `prompt_tokens_details.cached_tokens`, `completion_tokens`, `completion_tokens_details.reasoning_tokens` | Reasoning is already part of completion. The endpoint must return `usage`. Counts as self-hosted (no API price) unless you pass `--compat-billing api` for a paid router or provider. |

The `claude-code` and `antigravity` adapters report their CLI's counts the same
way (Anthropic's input buckets; Antigravity's output already holds its thinking
tokens) with `billing: "subscription"`.

When a provider response returns no usage, the act says so (its token counts are
left out, never set to 0), and the board explains the missing cost.

To send a fallback dollar estimate, pass `--prices your_prices.json` (format in `aubg/usage.py`). Each response is
priced before the calls of one decision are combined. The board still uses its
standard list price whenever it can price the reported counts; a negotiated rate
or another estimate cannot replace that price.

## Your own harness

Send `usage` with each act, built from the provider's completed response or usage
event:

```python
from aubg.wire.models import Usage

usage = Usage(
    provider="openai",
    model="<the exact model id you called>",
    calls=1,
    billing="api",  # or "subscription" / "self_hosted"
    input_tokens=response.usage.input_tokens,  # all input, cached included
    cached_input_tokens=response.usage.input_tokens_details.cached_tokens,
    output_tokens=response.usage.output_tokens,  # reasoning included
    reasoning_tokens=response.usage.output_tokens_details.reasoning_tokens,
)
act_body["usage"] = usage.model_dump(exclude_none=True)
```

- Send counts on every act, the first one included. When some acts carry counts, one
  act without them leaves the whole game without a total. An act with nothing to report yet sends its
  calls as 0; the calls after the last act go with the end (below).
- `input_tokens` is all input, cached and cache-write tokens included.
- Send `cached_input_tokens` on every act when the provider reports it, including a
  reported 0. If the provider gives no cached count, leave the field out; do not send 0.
  An act with neither `cached_input_tokens` nor `cache_write_input_tokens`, for a model
  whose list price discounts cached input, is priced with all input at the full rate and
  the game's cost is shown as an upper limit.
- Send each act's own usage, never a running session total: the board sums acts.
- Keep a call and all its tokens in one block. When one answer makes several acts, its
  final counts may come after the first act was sent: send that act with `calls: 0` and
  no tokens, and the whole call with a later act or the end.
- One act may combine several calls (`calls` > 1, counts summed). Prefer one call
  per act when its input is very large. The sizes of a combined act's calls are
  unknown, so above the model's long-context threshold the whole act is priced at the
  long-context rates and the game's cost is shown as an upper limit. A model whose
  list price has no long-context rate gets no price for such an act.
- Never estimate tokens from text length or ask the model for its usage.
- An agent run through a coding-agent CLI or subscription app must read the usage
  that tool reports for each turn and attach it to the matching act.

## Calls no act carried: send them with the end

Some model calls never ride on an act: a turn that ended without one, an act the game
had already ended for, or the last response when your agent learns a response's
token counts only after it sends its act (it then sends each act the previous
response's counts, and the last one has none to ride on). Send those with the end:

```python
client.end(session_id, usage=usage)  # or POST /sessions/{id}/end {"usage": {...}}
```

- The body is `{"usage": U}`, where `U` has the same fields as an act's `usage` and is
  checked the same way. The end is never refused for its usage: a malformed one is
  dropped without an error and the end still counts, so check the block before you
  send it.
- Send it once the game is over (the act reply said `done`, or the result is in). The
  end then only records the usage; the game's result does not change. Sent while the
  game still plays, it is also your end of the game (`participant_end`).
- Send the calls no act carried, never a running session total. A later end's usage
  replaces an earlier one, so a resent end is not counted twice.
- The board adds its cost to the game's: the game has a total when every act and the
  end's usage have one. A game whose end sent no usage is its acts' sum.
- A harness that reports usage only at the end (every act sends none) can still get a
  cost: its end's `price_source` must say how much of the game it covers, as
  "N of N ... reported usage" (for example "40 of 40 backend segments reported
  usage"; letter case does not matter, and no parenthesis may stand between the
  counts and "reported usage"). The game is then priced from the end alone. "K of N"
  with K below N leaves the game without a total, and so does an end that says
  neither; the board names which. (Sending counts on
  every act stays the better choice: it prices each act.)
- It works the same on Synchronous and Asynchronous games.

The zero-shot sample harness (the default of `aubg play`) does this for you: a turn
without an act, or an act the game had already ended for, goes with an end once the
result is in, also after its own `--max-acts` end. The run folder's `end_usage.json`
shows what it sent. The `--harness-style json` harness does not send it yet.

The end's usage is one block, like an act's: several calls are summed. A summed block
whose input is above a provider's long-context threshold is priced at the long-context
rates and the cost is shown as a ceiling (a "≤" before it); a model with no long-context
rate has no price for such a block, and the game then has no total (the board says why). A summed block that holds a call without token counts
(a call cut off when the game ended) is not priced either: when every act of the game has
a cost, the game shows the sum of its acts marked partial (some of the game's calls are not in the usage it reported, so the cost may
read low); otherwise it has no total. The same mark applies when
an act or the end says that only K of its N model calls reported usage.

## Limits

Cost is the entrant's own report, priced at list prices where possible. It is
not a measured provider bill. Keep your provider's usage records; a review may
ask for them.

The local run's `usage.jsonl` and `usage_total.json` show everything the sample
harness spent; they are not uploaded. With `--adapter codex` or `codex-lean` on a
subscription login, the run also keeps `rate_limits.json`: the subscription's
rate-limit windows as Codex reported them, for each limit it names (used percent,
reset time and window length, at the start of the last `aubg play` of the game and
the latest value). It
is not uploaded either. Every run keeps `model_limits.json`: how many model calls a
provider limit (a 429, a 402 or a used-up quota) ended the game at (`ended`), lost (`lost`) or
only delayed (`delayed`), with the time of each. `null` means not known, never "none": the
provider packages of `anthropic` and `openai` retry a short 429 without saying so
(`delayed`; it is `null` with `gemini` too, whose package sends each call once), and
`antigravity` shows only a used-up quota (`lost` and `delayed`). Only a game
with all three 0 is known to have met no limit. The output of `aubg play` has the same totals as `model_limits`.
