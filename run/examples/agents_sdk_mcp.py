"""One AUBG game with the OpenAI Agents SDK, a Chat Completions provider and `aubg mcp`.

Without ``picture_to_user`` this SDK drops the picture of a tool result with such a
provider. The program first shows the model a test picture over the same path, which uses
no game, and stops when the model did not see it. See ``docs/frameworks.md``.

    pip install openai-agents
    AUBG_BASE_URL=... AUBG_API_KEY=... OPENAI_BASE_URL=... OPENAI_API_KEY=... \
        python agents_sdk_mcp.py
"""

import asyncio
import os
from asyncio import wait_for
from contextlib import suppress

from agents import (
    Agent,
    OpenAIChatCompletionsModel,
    RunConfig,
    Runner,
    ToolOutputImage,
    function_tool,
)
from agents.mcp import MCPServerStdio
from openai import AsyncOpenAI
from picture_check import compare, data_url, test_picture

NAME = "your-model"
CLIENT = AsyncOpenAI(timeout=90)


class Model(OpenAIChatCompletionsModel):
    """Gives a call 90 seconds in all, three times. The client's own limit starts again
    with each piece of an answer, also with a blank line."""

    async def get_response(self, *args, **kwargs):
        for _ in range(2):
            with suppress(TimeoutError):
                return await wait_for(super().get_response(*args, **kwargs), 90)
        return await wait_for(super().get_response(*args, **kwargs), 90)


MODEL = Model(model=NAME, openai_client=CLIENT)
TASK = (
    "Play one AUBG match to its end. Start it with exactly these names: "
    f"model {NAME}, harness my-agent."
)


def picture_to_user(data):
    """Send the newest picture of a tool result again, as a user message."""
    items = list(data.model_data.input)
    pictures = [
        part
        for item in items
        if isinstance(item.get("output"), list)
        for part in item["output"]
        if part["type"] == "input_image"
    ]
    if pictures:
        text = {"type": "input_text", "text": "The newest picture of a tool:"}
        items.append({"role": "user", "content": [text, pictures[-1]]})
    data.model_data.input = items
    return data.model_data


async def main() -> None:
    # Tracing is on by default: it sends the run and OPENAI_API_KEY to OpenAI, also when
    # that is the key of another provider.
    config = RunConfig(call_model_input_filter=picture_to_user, tracing_disabled=True)
    png, names = test_picture()

    @function_tool(name_override="test_picture")
    def show() -> ToolOutputImage:
        """Returns a picture of four stripes."""
        return ToolOutputImage(image_url=data_url(png))

    checker = Agent(name="checker", model=MODEL, tools=[show])
    question = "Call test_picture. Name the colors of its stripes from left to right."
    said = await Runner.run(checker, question, run_config=config)
    compare(said.final_output, names)

    server = MCPServerStdio(
        {"command": "aubg", "args": ["mcp"], "env": dict(os.environ)},
        client_session_timeout_seconds=120,
    )
    async with server:
        player = Agent(name="player", model=MODEL, mcp_servers=[server])
        done = await Runner.run(player, TASK, max_turns=None, run_config=config)
        print(done.final_output)


asyncio.run(main())
