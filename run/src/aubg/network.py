"""The way out of this machine: the proxy, the certificates and the clock.

The API's HTTPS requests (httpx) and an Asynchronous game's stream (websockets) read
the same settings of the network, but not alike: ``ALL_PROXY`` reaches only the first,
and an address that httpx repairs ends the second. This module reads them once for
both, so that what works for ``aubg doctor`` works for the game too, and says in one
sentence what to change when a setting cannot be used.

A proxy setting may hold a password. No text made here repeats a setting's value: it
names the variable. :func:`hide_proxy_passwords` takes the password out of texts that
other programs wrote.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import ssl
import sys
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx

if TYPE_CHECKING:
    from aubg.api import AubgClient


def env_setting(name: str, environ: Mapping[str, str] | None = None) -> str:
    """The setting *name* from *environ* (None: this process's environment), "" when it
    is not set, without a pair of quotes around it: ``set NAME="value"`` in the Windows
    command prompt keeps them, and ``set NAME=value & aubg ...`` the blank before the
    ``&``."""
    value = (os.environ if environ is None else environ).get(name, "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1].strip()
    return value


# --------------------------------------------------------------------- proxy

#: Where a stream looks for its proxy, first match first: the order of the websockets
#: package, then ``all``, which httpx reads too and websockets does not.
_STREAM_PROXIES = {
    "wss": ("wss", "socks", "https", "all"),
    "ws": ("ws", "socks", "https", "http", "all"),
}
#: The settings httpx reads for the API's requests.
_HTTP_PROXIES = ("http", "https", "all")
#: Each scheme of a proxy address, with the port of an address that names none.
_PROXY_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}


def is_loopback_host(host: str) -> bool:
    """Whether *host* is this machine: ``localhost`` or a loopback address (all of
    127.0.0.0/8, or ``::1``)."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def direct_mounts(url: str | None) -> dict[str, httpx.BaseTransport | None]:
    """The ``mounts`` that keep httpx's requests to this machine away from a proxy,
    which would look for the address on its own machine. httpx has no pattern for all of
    127.0.0.0/8, so the host of *url*, where the requests go, is added when it is one."""
    hosts = {"localhost", "127.0.0.1", "::1"}
    try:
        host = httpx.URL(url or "").host
    except httpx.InvalidURL:  # the caller says what is wrong with it
        host = ""
    if is_loopback_host(host):
        hosts.add(host)
    return {f"all://[{h}]" if ":" in h else f"all://{h}": None for h in sorted(hosts)}


def _proxy_address(name: str, value: str) -> str:
    """The proxy address in *value* as both packages take it. A :class:`ValueError`
    names the variable, never its value, which may hold a password."""
    said = f"the proxy address in {name.upper()}_PROXY cannot be used"
    if "://" not in value:  # httpx adds it as well
        value = f"http://{value}"
    if name == "socks" and value.startswith("http://"):  # how macOS gives it
        value = "socks5h://" + value.removeprefix("http://")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        host = port = None
    # An "@" after the host: the password holds a "/", "?" or "#" of its own, and
    # what reads as the host is the user name.
    if not host or "@" in parts.path + parts.query + parts.fragment:
        raise ValueError(
            f"{said}: write it as http://host:port or http://user:password@host:port, "
            "with every special character of the password percent-encoded ('/' is "
            "%2F, '@' is %40, '#' is %23)"
        ) from None
    if parts.scheme not in _PROXY_PORTS:
        raise ValueError(
            f"{said}: it must start with http://, https://, socks5:// or socks5h://"
        )
    login = ""
    if parts.username is not None:
        user, password = (
            quote(unquote(part or ""), safe="")
            for part in (parts.username, parts.password)
        )
        login = f"{user}:{password}@"
    netloc = f"[{host}]" if ":" in host else host
    address = f"{parts.scheme}://{login}{netloc}:{port or _PROXY_PORTS[parts.scheme]}"
    try:
        httpx.URL(address)
    except httpx.InvalidURL:
        raise ValueError(f"{said}: its host is not a valid name") from None
    return address


def check_proxies() -> None:
    """Raise :class:`ValueError` when a proxy setting that the API's requests read
    cannot be used: httpx would stop with an error that repeats part of it."""
    proxies = getproxies()
    for name in _HTTP_PROXIES:
        if proxies.get(name):
            _proxy_address(name, proxies[name])


def stream_proxy(url: str) -> str | None:
    """The proxy for the WebSocket at *url*, or None for a direct connection, which
    an address on this machine always gets."""
    parts = urlsplit(url)
    if is_loopback_host(parts.hostname or ""):
        return None
    port = parts.port or (443 if parts.scheme == "wss" else 80)
    if proxy_bypass(f"{parts.hostname}:{port}"):
        return None
    proxies = getproxies()
    for name in _STREAM_PROXIES[parts.scheme]:
        if proxies.get(name):
            return _proxy_address(name, proxies[name])
    return None


def proxy_secrets(environ: Mapping[str, str] = os.environ) -> frozenset[str]:
    """What no trace, log or error may hold of the proxy settings in *environ*:
    ``user:password@``, and the password alone from 8 characters up (a shorter one
    is in ordinary text too). Each as written, percent-decoded, and encoded again as
    :func:`_proxy_address` hands it to the packages."""
    found: set[str] = set()
    for name, value in environ.items():
        if not name.lower().endswith("_proxy") or name.lower() == "no_proxy":
            continue
        login, at, _host = value.rpartition("://")[2].rpartition("@")
        written, colon, password = login.partition(":")
        if not (at and colon and password):
            continue
        encoded = quote(unquote(password), safe="")
        for text in (password, unquote(password), encoded):
            if len(text) >= 8:
                found.add(text)
        user = quote(unquote(written), safe="")
        found |= {f"{login}@", f"{unquote(login)}@", f"{user}:{encoded}@"}
    return frozenset(found)


def hide_proxy_passwords(text: str) -> str:
    """*text* without the logins of this process's proxy settings."""
    for secret in sorted(proxy_secrets(), key=len, reverse=True):
        text = text.replace(secret, "[hidden]")
    return text


# -------------------------------------------------------------- certificates


def tls_context() -> ssl.SSLContext:
    """httpx's certificate settings. A certificate file that cannot be read is a
    :class:`ValueError` that names the variable."""
    try:
        return httpx.create_ssl_context()
    except OSError as err:  # ssl.SSLError is one
        name = next(
            (n for n in ("SSL_CERT_FILE", "SSL_CERT_DIR") if os.environ.get(n)), None
        )
        if name is None:
            raise
        why = "it is not a file of PEM certificates"
        if not isinstance(err, ssl.SSLError) and err.strerror:
            why = err.strerror
        raise ValueError(
            f"{name} names {os.environ[name]}, which cannot be used ({why}). Unset it, "
            "or, if your network replaces certificates, set SSL_CERT_FILE to a PEM "
            "file with the public root certificates and your company's: "
            f"{_CERTIFICATE_STEPS}"
        ) from None


_CERTIFICATE_STEPS = (
    "copy the file that `python -m certifi` names and add your company's to the copy."
)
#: Printed when no try got past a certificate check: usually a company network that
#: puts its own certificate in place of the server's.
CERTIFICATE_HINT = (
    "The server's certificate could not be checked. If your network replaces "
    "certificates (many company networks do), set SSL_CERT_FILE to a PEM file "
    f"with the public root certificates and your company's: {_CERTIFICATE_STEPS}"
)
#: OpenSSL's words when a certificate breaks a rule that Python checks by default
#: only since 3.13 (``ssl.VERIFY_X509_STRICT``).
_STRICT = re.compile(
    "Key Identifier|not marked critical|does not include key usage|name empty"
    "|Path length|keyCertSign|Subject Alt|at least X509v3"
)


def certificate_hint(detail: str) -> str:
    """What to do about a refused certificate, from the reason in *detail*."""
    if "has expired" in detail or "not yet valid" in detail:
        return (
            "By this computer's clock the certificate has expired or is not valid yet. "
            "Check this computer's date, time and time zone first. If they are right, "
            "the certificate needs a renewal: tell your network's administrator if "
            "your network replaces certificates (many company networks do)."
        )
    if sys.version_info >= (3, 13) and _STRICT.search(detail):
        return (
            "Python 3.13 and later refuse a certificate of this older form, and an "
            "older company certificate often has it. Run aubg with Python 3.11 or "
            "3.12, or ask your network's administrator for a renewed company "
            "certificate that has the missing part."
        )
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        if path := os.environ.get(name):
            return (
                f"The server's certificate could not be checked with the certificates "
                f"that {name} names ({path}): the one that signed it is not among "
                "them. Ask your network's administrator for the company's root "
                "certificate in PEM form and add it there."
            )
    return CERTIFICATE_HINT


# --------------------------------------------------------------------- clock

#: From this many seconds on, ``aubg doctor`` remarks on the clock.
CLOCK_SKEW_S = 300.0


def clock_remark(skew_s: float) -> str | None:
    """What to say about a clock *skew_s* seconds ahead of the server's (behind it
    when negative), or None for one that is close enough."""
    if abs(skew_s) < CLOCK_SKEW_S:
        return None
    side = "ahead of" if skew_s > 0 else "behind"
    return (
        f"This computer's clock is {round(abs(skew_s) / 60)} minutes {side} the "
        "server's. Set its date, time and time zone right: a wrong clock makes valid "
        "certificates fail."
    )


# -------------------------------------------------------------------- stream

SOCKS_HINT = (
    "your proxy setting (such as ALL_PROXY) names a SOCKS proxy, which needs one more "
    'package: pip install "httpx[socks]" (for an Asynchronous game also '
    '"python-socks[asyncio]")'
)

#: The ``StreamError`` code of an answer that did not come from the AUBG server.
BLOCKED = "websocket_blocked"

#: The game :func:`check_stream` names. There is none, so the server refuses it in its
#: own words, which only a network that lets a WebSocket through delivers.
CHECK_SESSION = "network-check"
CHECK_TIMEOUT_S = 10.0
#: The pause before the second try when the first was refused at once.
CHECK_PAUSE_S = 3.0


#: The error code of a proxy that refuses this computer's user and password. It says no
#: to every try, and many of them can lock the user's account.
PROXY_LOGIN = "proxy_407"
PROXY_LOGIN_HINT = (
    "your proxy asks for a user and a password that it knows: write them in the proxy "
    "address (such as HTTPS_PROXY), as http://user:password@host:port"
)


def login_refused(exc: BaseException | None) -> bool:
    """Whether *exc* is httpx's error for a proxy that refused the user and password: an
    HTTP proxy's 407, or a SOCKS proxy's own no."""
    return isinstance(exc, httpx.ProxyError) and str(exc).startswith(
        ("407", "Invalid username/password")
    )


def login_pause(refusals: int) -> float:
    """The pause after so many refusals in a row, in a game that waits meanwhile: a
    short fault is over soon, and half an hour holds seven tries. Accounts are often
    locked after ten."""
    return min(10.0 * 4 ** min(refusals - 1, 5), 480.0)


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


def blocked_words(host: str, how: str) -> str:
    """The sentence for a network that does not let the stream through. Whether it lets
    the other calls through is not known here: a proxy may refuse the host itself."""
    return (
        f"your network did not let a WebSocket through to {host} ({how}). An "
        "Asynchronous game needs one: ask your network's administrator to allow "
        f"connections to {host}, WebSocket (wss) ones too, or play from another "
        "network. A Synchronous game needs no WebSocket: it works from here if "
        "aubg me does."
    )


def doubtful_words(host: str, how: str) -> str:
    """The sentence for a passing fault that did not come in the server's own form."""
    return (
        f"the try of the game's stream got {how}, and not in the server's own form: "
        "the server may be restarting, or something in your network answers in its "
        "place. If it stays so, ask your network's administrator to allow WebSocket "
        f"(wss) connections to {host}, or play a Synchronous game, which needs none."
    )


async def check_stream(client: AubgClient) -> str | None:
    """Try the stream's own way out, before a game is asked for. Raises
    :class:`aubg.realtime.RealtimeUnavailable` with one sentence when a WebSocket does
    not get out: no connection, a refused certificate, the proxy's own refusal, and
    (:class:`aubg.realtime.StreamNotOurs`) a page or a refusal that is not the
    server's. Any answer of the server's own, a busy one too, passes (None). A busy
    answer that may be another's gives a sentence and no error: it passes by itself."""
    from aubg.realtime import (
        RealtimeUnavailable,
        StreamBusy,
        StreamError,
        StreamNotOurs,
    )

    stream = client.stream(CHECK_SESSION)
    host = urlsplit(stream.url).hostname or ""
    how = ""
    refused = False
    for _ in range(2):  # one lost packet or a restart is not a blocked network
        if refused:
            await _pause(CHECK_PAUSE_S)
        try:
            ws = await asyncio.wait_for(stream.handshake(), CHECK_TIMEOUT_S)
        except StreamBusy as err:
            return None if err.ours else doubtful_words(host, err.how)
        except StreamError as err:
            if err.code == BLOCKED:
                raise StreamNotOurs(err.detail) from None
            if err.code == "handshake_failed":
                raise StreamNotOurs(blocked_words(host, err.detail)) from None
            if err.code == PROXY_LOGIN:
                raise RealtimeUnavailable(err.detail) from None
            if err.code.startswith("proxy_"):
                raise RealtimeUnavailable(blocked_words(host, err.detail)) from None
            return None
        except ssl.SSLCertVerificationError as err:
            raise RealtimeUnavailable(certificate_hint(str(err))) from None
        except TimeoutError:
            how = "no answer in time"
        except OSError as err:
            how = (err.strerror or str(err)).removesuffix("; retrying")
            refused = True
        else:
            await ws.close()
            return None
    raise RealtimeUnavailable(blocked_words(host, hide_proxy_passwords(how)))


def stream_report(client: AubgClient) -> dict[str, Any]:
    """:func:`check_stream` for ``aubg doctor``."""
    from aubg.realtime import RealtimeUnavailable

    try:
        doubt = asyncio.run(check_stream(client))
    except RealtimeUnavailable as err:
        doubt = str(err)
    return {"ok": False, "detail": doubt} if doubt else {"ok": True}
