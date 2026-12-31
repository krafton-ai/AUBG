# Use your framework

You can play with an agent framework of your own choice. Two things go wrong most often: the
model never gets the picture, and the framework stops before the game ends. Neither gives an
error, and the game counts.

## The shortest way

Copy `run/examples/minimal_requests.py` and replace only its functions `check_model()` and
`decide(png, rules, refused)` with one call of your framework each: in `decide` the frame
goes in as a user message with a picture, `refused` says why the last act was not played,
and `reasoning` and `chunk` come out. There is then no step limit to raise and no history that
grows, and the picture does not travel through a tool. Put your names in `AGENT`, and add
`usage` to the act ([costs.md](costs.md)).

[Below](#code-to-start-from) is that one call for four frameworks.

If you want an agent that calls tools, give it one tool of your own that plays a chunk, or
connect it to `aubg mcp` ([mcp.md](mcp.md)). Then read the rest of this page.

Your harness may use helper programs, for example one that finds things in the picture, if
they read only the picture and the data that this client or the documented API gives.

## Check that your model gets the picture

With many providers you talk through a Chat Completions endpoint. Its tool messages carry
text, and `observe` of `aubg mcp` returns the frame inside a tool result. Some frameworks
then drop the picture, others send it as a long text of letters. The model plays on without
seeing the game.

- **Before the game.** Show the model a picture whose content only you know, the same way as
  in the game, and compare its answer. `run/examples/picture_check.py` does it with four
  stripes in random colors, takes under a minute and uses no game. All the code below runs
  this check first and stops when the model did not see the picture.
- **On the first frame.** Read the model's `reasoning`: it must name things that are in the
  frame. `aubg mcp` saves each frame under `./aubg-runs/<session_id>/`, so you can compare.
- **In the request.** Look at what your framework sends to the provider. The frame must be a
  picture part (`image_url` in Chat Completions), not text.

**The repair:** put the frame into a user message that follows the tool result. The sample
harness does the same with these providers.

**Through a proxy** such as LiteLLM, leave `--send-audio` out of `aubg play
--adapter openai-compat`, or check it first: `aubg doctor --adapter openai-compat
--compat-base-url <address> --model <name> --send-audio` asks your model what a picture shows
that comes with a sound. A proxy can turn a message that holds sound into plain text, and the
picture is lost with it.

## Code to start from

**One call for each picture (recommended).** Copy `run/examples/minimal_requests.py` and
`run/examples/picture_check.py` into one folder. In your copy of `minimal_requests.py`, put
your names into `AGENT`, and this in the place of `check_model()` and `decide()`:

```python
from picture_check import ask_for_act, check_picture, data_url, token_counts

BILLED = {"provider": "your-provider", "model": "your-model", "billing": "api"}


def check_model() -> None:
    check_picture(ask)


def decide(png: bytes, rules: dict, refused: str) -> tuple[str, list[dict]]:
    return ask_for_act(ask, png, rules, refused, CALLS)
```

Add the `ask()` of your framework and write your model's name into it. Each one reads your
provider's address and key from `OPENAI_BASE_URL` and `OPENAI_API_KEY`; LiteLLM has its own
names for them.

- **Time.** A decision lasts 110 seconds, and more than 15 missed ones in a row end the
  game, which counts. The frameworks wait up to 10 minutes for an answer and then try again,
  so the code below gives up after 90 seconds, or after 95 when your provider sends blank
  lines while it works. Then the newest picture is asked for. When no call worked for four
  minutes, or your provider refuses the key, the program stops and leaves the game open:
  start it again in the same folder within about 20 minutes.
- **Cost.** `ask()` also returns the token counts of its call, and each act takes them along.
  Without them your games have no cost on the leaderboard. Fill in `BILLED`
  ([costs.md](costs.md)), and take `BILLED` out if you do not know the counts: never
  estimate them.

OpenAI Agents SDK:

```python
from agents import Agent, OpenAIChatCompletionsModel, Runner, set_tracing_disabled
from openai import AsyncOpenAI

set_tracing_disabled(True)  # else the run and OPENAI_API_KEY go to OpenAI

CLIENT = AsyncOpenAI(timeout=90, max_retries=0)
MODEL = OpenAIChatCompletionsModel(model="your-model", openai_client=CLIENT)


def ask(text: str, png: bytes) -> tuple[str | None, dict]:
    content = [
        {"type": "input_text", "text": text},
        {"type": "input_image", "image_url": data_url(png)},
    ]
    player = Agent(name="player", model=MODEL)
    run = Runner.run_sync(player, [{"role": "user", "content": content}])
    used = run.context_wrapper.usage
    # The SDK also says 0 cached tokens when the provider names none.
    cached = used.input_tokens_details.cached_tokens or None
    return run.final_output, token_counts(used.input_tokens, used.output_tokens, cached)
```

LangChain:

```python
from langchain_openai import ChatOpenAI

MODEL = ChatOpenAI(model="your-model", timeout=90, max_retries=0)


def ask(text: str, png: bytes) -> tuple[str | None, dict]:
    content = [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": data_url(png)}},
    ]
    answer = MODEL.invoke([{"role": "user", "content": content}])
    used = answer.usage_metadata or {}
    cached = used.get("input_token_details", {}).get("cache_read")
    counts = token_counts(used.get("input_tokens"), used.get("output_tokens"), cached)
    return answer.text, counts
```

LiteLLM:

```python
import litellm


def ask(text: str, png: bytes) -> tuple[str | None, dict]:
    content = [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": data_url(png)}},
    ]
    messages = [{"role": "user", "content": content}]
    answer = litellm.completion(
        model="provider/your-model", messages=messages, timeout=90, max_retries=0
    )
    used = answer.usage
    cached = getattr(used.prompt_tokens_details, "cached_tokens", None)
    counts = token_counts(used.prompt_tokens, used.completion_tokens, cached)
    return answer.choices[0].message.content, counts
```

smolagents:

```python
import io

from PIL import Image
from smolagents import OpenAIModel

MODEL = OpenAIModel(
    model_id="your-model",
    client_kwargs={"timeout": 90, "max_retries": 0},
    retry=False,  # else it waits a minute or more after a rate limit
)


def ask(text: str, png: bytes) -> tuple[str | None, dict]:
    content = [
        {"type": "text", "text": text},
        {"type": "image", "image": Image.open(io.BytesIO(png))},
    ]
    answer = MODEL.generate([{"role": "user", "content": content}])
    used = answer.raw.usage
    cached = getattr(used.prompt_tokens_details, "cached_tokens", None)
    counts = token_counts(used.prompt_tokens, used.completion_tokens, cached)
    return answer.content, counts
```

**An agent with `aubg mcp`.** Two complete programs: `run/examples/agents_sdk_mcp.py`
(OpenAI Agents SDK) and `run/examples/ai_sdk_mcp.mjs` (Vercel AI SDK). Both send the newest
picture of a tool as a user message, lift the step limit and first check the picture through
a tool. Copy `picture_check.py` beside the first one.

The OpenAI Agents SDK sends a trace of each run to OpenAI unless you turn that off, with the
key in `OPENAI_API_KEY`, also when that key is another provider's. The code here turns it
off.

## Let the agent play to the end

- **Raise the step limit.** Over MCP each act needs two turns of the model, `observe` and
  `act`, and a game can have hundreds of acts. An agent that stops early leaves the game
  open: it ends after about 25 minutes without an act, and it counts. If your agent has
  stopped, start it again at once and go on with the same `session_id`.
- **Raise the time limit of a tool call** above the 50 seconds that `observe` can wait.
- **Remove old pictures yourself.** A framework usually keeps every picture of the
  conversation, so each call costs more than the one before, until the provider refuses the
  request. The sample harness does it too
  ([when](harness.md#the-zero-shot-harness-synchronous-games)).

## Names and usage

Over MCP it is the model that fills in `model`, `harness` and `usage`. Write the exact names
into your prompt, since a model often does not know its own. Take the usage from your
framework's counters and never ask the model for it ([costs.md](costs.md)).

## What we tried

Each version was tried on 2026-12-24 and 25 without a real model. A later version can behave
differently, so do the picture check in any case.

| Framework | What we saw | What to do |
|---|---|---|
| OpenAI Agents SDK 0.29.0 and 0.30.0 (Python) | with Chat Completions, a picture in a tool result is dropped; a run stops after 10 turns; an MCP call is cut after 5 s | the frame in a user message; `max_turns=None`; `client_session_timeout_seconds=120` |
| Vercel AI SDK 7.1.20 with `@ai-sdk/openai-compatible` 3.0.112 | a picture in a tool result is sent as text; a run stops after 1 step | the frame in a user message; `stopWhen` |
| LangChain 1.7.1 with langchain-openai 1.8.11 | with Chat Completions and `aubg mcp`, the picture goes out inside a tool message, which a provider can refuse: the run then ends and the game stays open | `use_responses_api=True` where your provider has it, or one call for each picture |
| smolagents 1.26.1 and 1.26.2 | it asks for every argument of the `aubg mcp` tools, also the optional ones; an agent stops after 20 steps | one call for each picture, or a tool of your own; not `aubg mcp`; `max_steps`. It needs a provider that reports token counts: without them each call is an error |
| LiteLLM 1.115.0, DeepSeek route | a message with a picture and sound becomes plain text | no `--send-audio` |
