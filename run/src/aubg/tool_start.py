"""A start made from an agent's tool call: ``start_match`` (MCP) and ``aubg start``.

A tool call has a time limit of its own (often 60 to 120 s), and a start on a stopped
game machine takes minutes: waiting that long inside the call would time it out with
no session id, and the game it created would never be played. Here a start waits
:data:`TOOL_START_WAIT_S` at most, then raises the ``waking`` 503 for the agent to
call again. Its client token is kept in the runs directory, so the next start sends
the same one: the server keeps the waking machine for that token, and a game it
already created comes back.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from aubg.api import AubgClient, AubgError, is_waking, new_client_token
from aubg.store import (
    clear_pending_start,
    note_declared,
    pending_start_token,
    save_pending_start,
)
from aubg.wire.models import SessionCreated

#: The most one tool-call start waits for a waking game machine: under common tool
#: limits with the call's other requests (the MCP ``observe`` waits 50 s at most).
TOOL_START_WAIT_S = 45.0
#: What the agent is told when its game machine is still starting.
WAKING_NEXT = (
    "Nothing was created yet. Call the same start again in about 20 s: the same "
    "client_token is kept for you. A stopped game machine takes about 12 min to "
    "start; the game can wait in the queue after that."
)


def start_from_tool(
    client: AubgClient,
    label: str,
    *,
    client_token: str | None = None,
    runs_root: str | Path | None = None,
    **start: Any,
) -> SessionCreated:
    """The game of :func:`start_or_join`."""
    return start_or_join(
        client, label, client_token=client_token, runs_root=runs_root, **start
    )[0]


def start_or_join(
    client: AubgClient,
    label: str,
    *,
    client_token: str | None = None,
    runs_root: str | Path | None = None,
    **start: Any,
) -> tuple[SessionCreated, bool]:
    """Start, waiting at most :data:`TOOL_START_WAIT_S` for a waking machine. The
    game, and whether it is one that the key had open already.

    Raises :class:`AubgError` as :meth:`AubgClient.start` does; a ``waking`` one
    (:func:`is_waking`) means call again, and its token is kept for that call.
    """
    token = client_token or pending_start_token(label, runs_root) or new_client_token()
    start = {"client_token": token, "waking_wait_s": TOOL_START_WAIT_S, **start}
    came_back = False
    try:
        try:
            created = client.start(label, attach_existing=False, **start)
        except AubgError as err:
            open_id = err.body.get("session_id")
            if err.status != 409 or not open_id:
                raise
            created = client.start(label, **start)
            # Another id: the open game ended meanwhile, and this one is new.
            came_back = created.session_id == open_id
    except AubgError as err:
        if is_waking(err):
            save_pending_start(label, token, runs_root)
        raise
    with contextlib.suppress(OSError):  # the game has started: its id comes first
        clear_pending_start(runs_root)
    # An open game keeps the names of its own start, which may be others than these.
    if (agent := start.get("agent")) is not None and not came_back:
        note_declared(
            created.session_id,
            agent.model,
            runs_root,
            harness=agent.harness,
            reasoning_budget=agent.reasoning_budget,
        )
    return created, came_back


def waking_reply(
    err: AubgError, label: str, runs_root: str | Path | None
) -> dict[str, Any]:
    """The JSON an agent gets for a start whose game machine is still starting."""
    return {
        "ok": False,
        "status": err.status,
        "code": err.code,
        "waking": True,
        "retry_after_s": 20,
        "client_token": pending_start_token(label, runs_root),
        "detail": f"{err.detail}. {WAKING_NEXT}",
    }
