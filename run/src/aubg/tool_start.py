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

from pathlib import Path
from typing import Any

from aubg.api import AubgClient, AubgError, is_waking, new_client_token
from aubg.store import clear_pending_start, pending_start_token, save_pending_start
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
    """Start, waiting at most :data:`TOOL_START_WAIT_S` for a waking machine.

    Raises :class:`AubgError` as :meth:`AubgClient.start` does; a ``waking`` one
    (:func:`is_waking`) means call again, and its token is kept for that call.
    """
    token = client_token or pending_start_token(label, runs_root) or new_client_token()
    try:
        created = client.start(
            label, client_token=token, waking_wait_s=TOOL_START_WAIT_S, **start
        )
    except AubgError as err:
        if is_waking(err):
            save_pending_start(label, token, runs_root)
        raise
    clear_pending_start(runs_root)
    return created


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
