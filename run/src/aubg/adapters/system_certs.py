"""Whether a provider's package finds certificates on this Linux.

The newer packages of the model providers read the system's certificates. AUBG brings
its own, so on a system without any, AUBG's calls work and every model call fails,
with ``openai`` as "Connection error." only. This looks where those packages look, and
calls nobody.
"""

from __future__ import annotations

import os
import re
import ssl
import sys
from importlib.metadata import PackageNotFoundError, requires
from pathlib import Path

#: Each adapter with a provider's package, and the name it is installed under.
PACKAGES = {"openai": "openai", "anthropic": "anthropic", "gemini": "google-genai"}
#: Where the package ``truststore`` looks when OpenSSL's own places hold nothing.
BUNDLES = (
    "/etc/ssl/cert.pem",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/pki/tls/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/ca-bundle.pem",
)


def _reads_the_system(package: str) -> bool:
    """Whether *package* calls through ``httpx2``, which reads the system's
    certificates. Older versions use ``httpx``, which brings its own."""
    try:
        needs = requires(package) or []
    except PackageNotFoundError:
        return False
    return any(re.match(r"httpx2(?![\w.-])", n) and "extra ==" not in n for n in needs)


def _found() -> bool:
    paths = ssl.get_default_verify_paths()
    if os.path.isfile(paths.openssl_cafile):
        return True
    folder = Path(paths.openssl_capath)
    if folder.is_dir() and any(
        re.fullmatch(r"[0-9a-fA-F]{8}\.\d", p.name) for p in folder.iterdir()
    ):
        return True
    return any(os.path.isfile(b) for b in BUNDLES)


def missing(adapter: str) -> str | None:
    """What to do when *adapter*'s package finds no certificates here, else None."""
    package = PACKAGES.get(adapter)
    if package is None or not sys.platform.startswith("linux"):
        return None
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return None
    try:
        if not _reads_the_system(package) or _found():
            return None
    except OSError:  # a folder that cannot be read: nothing is known
        return None
    return (
        f"This system has no certificates that the {package} package can use, so its "
        "calls to the provider fail, even though AUBG's own calls work. Install your "
        "system's ca-certificates package, or set SSL_CERT_FILE to a certificate file: "
        "python -m certifi prints the path of one."
    )
