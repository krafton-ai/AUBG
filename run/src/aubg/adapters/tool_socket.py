"""Before a game is asked for: can the agent's program reach the game tools here?

``claude-code`` and ``antigravity`` hand the game tools to their program through a Unix
socket in the game's folder (:class:`aubg.adapters.agent_cli.McpBridge`). A system takes
only a short path for one, so under a long home folder the socket cannot be opened: the
agent would never start, and the game would be used up. Windows has a port in its place.
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Any

from aubg.adapters.agent_cli import GAMES_SETTING, McpBridge
from aubg.adapters.base import AdapterError

#: The longest path of a Unix socket, in bytes, without its end mark.
LONGEST = 107 if sys.platform.startswith("linux") else 103


def check_tool_socket(adapter: Any) -> None:
    """Open the socket of this adapter's game once, at its own path, and take it away
    again. Raises :class:`AdapterError` when that fails; an adapter without such a
    socket passes."""
    bridge = getattr(adapter, "_bridge", None)
    if sys.platform == "win32" or not isinstance(bridge, McpBridge):
        return
    path = bridge.socket_path
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as trial:
        try:
            trial.bind(str(path))
        except OSError as err:
            raise AdapterError(_words(adapter, path, err)) from err
    path.unlink()


def _words(adapter: Any, path: Path, err: OSError) -> str:
    size = len(os.fsencode(path))
    if size <= LONGEST:
        return (
            f"the socket of the game tools cannot be opened in {path.parent}: {err}. "
            f"The agent could not play, so no game is asked for. Set {GAMES_SETTING} to a "
            "folder of your own on a disk of this computer"
        )
    most = LONGEST - size + len(os.fsencode(adapter._games_dir))
    return (
        "the path of the folder for this agent's games is too long. The agent reaches "
        f"the game tools through the socket {path}, whose path has {size} bytes, and "
        f"this system takes at most {LONGEST}. The agent could not play, so no game is "
        f"asked for. Set {GAMES_SETTING} to a new folder of your own whose path has at "
        f"most {most} bytes, for example /var/tmp/aubg-{os.getuid()}"
    )
