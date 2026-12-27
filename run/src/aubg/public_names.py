"""What a game makes public about its player, and how the client says it.

The model name is shown publicly. A self-hosted model is often named by the folder
it was loaded from, and such a path can hold a person's or a company's name. So
every request that names a model (the start, the acts, the end, the receipt) goes
through :func:`public_model`: a path leaves this computer as its last folder name only."""

from __future__ import annotations

import re

from aubg.wire.models import AgentInfo, Usage

#: A path or an address, not a provider's name such as ``meta-llama/Llama-3``. A
#: folder without a leading ``/``, ``./`` or ``~/`` looks the same as such a name. No
#: provider's name has a backslash, so one anywhere makes a path.
#: Some providers' names begin with ``~`` (``~vendor/model``): behind ``~name/`` only a
#: further folder makes a path.
_PATH_RE = re.compile(
    r"/|~(?:$|[/\\]|[^/\\]+[/\\][^/\\]*[/\\])|\.{1,2}[/\\]|\\|[A-Za-z]:[/\\]|file:"
)
#: An address up to its host, which can hold a login (``https://user:key@host``).
_HOST_RE = re.compile(r"[A-Za-z][\w+.-]*://[^/\\?#]*")

#: What an adapter's provider returns as reasoning, where it is not a summary.
_COMPLETE = "the model's complete reasoning text"
_SENT = {
    "openai-compat": _COMPLETE,
    "codex": f"a summary of the model's reasoning, or {_COMPLETE} when Codex "
    "gives no summary",
    "scripted": "the reasoning in the script",
}
_SENT["codex-lean"] = _SENT["codex"]
_SUMMARY = "a summary of the model's reasoning"

NO_PROVIDER_REASONING = "--no-provider-reasoning"
#: Words put where a name is missing. As a name they make a leaderboard entry of their own.
NO_NAMES = frozenset({"unspecified", "unknown", "undeclared"})


def public_model(name: str) -> str:
    """The model name as the client sends it: the last folder name of a path or an
    address, any other name unchanged. Of an address neither the host nor what
    follows ``?`` or ``#`` is ever sent: both can hold a login."""
    text = name.strip()
    if host := _HOST_RE.match(text):
        text = re.split(r"[?#]", text[host.end() :], maxsplit=1)[0]
    elif "\\" not in text and not _PATH_RE.match(text):
        return name
    parts = [p for p in re.split(r"[/\\]+", text) if p.strip(" .~")]
    last = parts[-1].strip() if parts else ""
    if not last or re.fullmatch(r"[A-Za-z][\w+.-]*:", last):
        return "local-model"
    return last


def public_agent(agent: AgentInfo | None) -> AgentInfo | None:
    """*agent* with :func:`public_model`'s name."""
    if agent is None or (shown := public_model(agent.model)) == agent.model:
        return agent
    return agent.model_copy(update={"model": shown})


def public_usage(usage: Usage | None) -> Usage | None:
    """*usage* with :func:`public_model`'s name."""
    if usage is None or usage.model is None:
        return usage
    if (shown := public_model(usage.model)) == usage.model:
        return usage
    return usage.model_copy(update={"model": shown})


def cut_note(model: str | None, *, declared_only: bool = False) -> str | None:
    """What to say when *model* is a path or an address, else None. *declared_only*:
    the name is only declared, and no model server is called by it."""
    if model is None or (shown := public_model(model)) == model:
        return None
    other = (
        "pass another model name."
        if declared_only
        else "let your model server serve the model under that name."
    )
    return (
        f'The model name is a path or an address, so the client sends only "{shown}". '
        f"To show another name, {other}"
    )


def play_notice(
    adapter: str,
    model: str | None,
    *,
    provider_reasoning: bool,
    resumed: bool = False,
) -> str:
    """What ``aubg play`` says before it asks for a game. *model* None: not known
    yet. A *resumed* game has its name already."""
    name = (
        f'the model name "{public_model(model)}" and '
        if model
        else "the model name and "
    )
    if resumed:
        name = ""
    if not provider_reasoning:
        return (
            f"Shown publicly: {name}the reasoning the model writes with each act. "
            f"The provider's reasoning text is not sent ({NO_PROVIDER_REASONING})."
        )
    return (
        f"Shown publicly: {name}the reasoning of each act, which is "
        f"{_SENT.get(adapter, _SUMMARY)} and what the model writes with the act. To "
        f"leave the first part out, stop and add {NO_PROVIDER_REASONING}. A game that has "
        "started goes on with `aubg play --session` and this option."
    )
