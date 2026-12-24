"""AUBG client: wire models, HTTP client, sample harness and local MCP server."""

__version__ = "0.1.3"

from aubg.api import AubgClient, AubgError  # noqa: E402
from aubg.wire.version import ACTION_SPACE, WIRE_VERSION  # noqa: E402

__all__ = ["ACTION_SPACE", "WIRE_VERSION", "AubgClient", "AubgError", "__version__"]
