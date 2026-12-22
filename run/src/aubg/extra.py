"""How a message tells a participant to install one of the client's extras.

The client is on no package index yet: a package named ``aubg`` there is not this
client. So no message suggests installing ``aubg`` by name; each one names the
extra and installs it from the client's own directory, as the README does.
"""

from __future__ import annotations


def install_hint(extra: str) -> str:
    """Words for installing the client's *extra*, for an error message."""
    return (
        f"install the client's {extra!r} extra the way you installed the client, "
        f"for example pip install -e 'run[{extra}]' beside README.md"
    )
