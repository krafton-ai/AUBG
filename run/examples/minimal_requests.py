"""A minimal AUBG player using plain HTTP calls (httpx only, no aubg package).

It walks forward until the match ends. Replace ``decide`` with your model and
``AGENT`` with its name and your harness's.

    AUBG_BASE_URL="<base URL given with your key>" AUBG_API_KEY=... python minimal_requests.py

Use the base URL exactly as given, path included; it ends in ``/v0``.
"""

from __future__ import annotations

import ipaddress
import json
import os
import time
import uuid
from urllib.parse import urljoin

import httpx

BASE = os.environ["AUBG_BASE_URL"].rstrip("/")
API_KEY = os.environ["AUBG_API_KEY"]
if (
    not API_KEY
    or not API_KEY.isascii()
    or any(ord(c) <= 32 or ord(c) == 127 for c in API_KEY)
):
    raise SystemExit(
        "AUBG_API_KEY must be nonempty ASCII without whitespace or control characters"
    )
HEADERS = {
    "Authorization": f"Bearer {API_KEY}",
    "User-Agent": "minimal-example/1",
}
RETRY = {429, 500, 502, 503, 504}


def check_base(base: str) -> None:
    """An http(s) base with a host and a nonzero port, not a scoped IPv6 address."""
    try:
        u = httpx.URL(base)
    except httpx.InvalidURL:
        u = None
    if (
        u is None
        or u.scheme not in ("http", "https")
        or not u.raw_host
        or b"%" in u.raw_host
        or u.port == 0
    ):
        raise SystemExit(
            "AUBG_BASE_URL must be the base URL given with your key, path included"
        )


check_base(BASE)


def origin(url: str) -> tuple[str, bytes, int | None]:
    """Scheme, host and port, with the scheme's default port filled in."""
    u = httpx.URL(url)
    default = {"http": 80, "https": 443}.get(u.scheme)
    host = u.raw_host.lower()
    try:
        host = ipaddress.ip_address(host.decode("ascii")).compressed.encode("ascii")
    except ValueError:
        pass
    return u.scheme, host, u.port if u.port is not None else default


def same_origin(url: str) -> bool:
    """The key goes only to the API's own scheme, host and port."""
    return origin(BASE) == origin(url)


def call(
    method: str, path: str, *, body: bytes | None = None, **params
) -> httpx.Response:
    """One API call with the wire's retry rule (transport errors, 429/5xx). A 503
    ``maintenance`` is not retried: no game opens until it ends.

    ``path`` is an API path or a file reference from a reply; one that resolves
    outside the API's origin is refused, so the key never leaves the API's host."""
    try:
        url = urljoin(BASE + "/", path)
        allowed = same_origin(url)
    except (httpx.InvalidURL, ValueError):
        allowed = False
    if not allowed:
        raise RuntimeError(
            "refused reference: the key goes only to the API's origin"
        ) from None
    for attempt in range(5):
        try:
            r = httpx.request(
                method,
                url,
                params=params or None,
                content=body,
                headers={**HEADERS, "Content-Type": "application/json"},
                timeout=360,
                follow_redirects=False,  # never carry the key to a redirect
            )
        except httpx.TransportError:
            time.sleep(2**attempt)
            continue
        if r.status_code == 503 and code_of(r) == "maintenance":
            raise SystemExit(f"maintenance: {scrub(r.json().get('detail'))}")
        if r.status_code in RETRY:
            time.sleep(float(r.headers.get("Retry-After", 2**attempt)))
            continue
        return r
    raise RuntimeError("API request kept failing")


def code_of(r: httpx.Response) -> str | None:
    """The error code of an answer, or None when it has none."""
    try:
        body = r.json()
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


# The public server refuses a start that names no model and harness (422).
AGENT = {"model": "example", "harness": "minimal"}


def decide(png: bytes, rules: dict) -> tuple[str, list[dict]]:
    """Your model goes here. Return (reasoning, chunk)."""
    return "walk forward", [{"keys": ["w"], "repeat": 20}]


def main() -> None:
    token = f"example-{uuid.uuid4().hex}"
    r = call(
        "POST",
        "sessions",
        body=json.dumps(
            {"label": "example + minimal", "client_token": token, "agent": AGENT}
        ).encode(),
    )
    sid = r.json()["session_id"]  # 202 new, 200 same token, 409 the open session
    rules = call("GET", f"sessions/{sid}").json()["rules"]
    print("session", scrub(sid))

    while True:
        obs = call("GET", f"sessions/{sid}/observation", wait=60).json()
        if obs.get("done"):
            break
        if not obs.get("obs_id"):
            continue  # still queued or starting
        png = call("GET", obs["image"]).content
        reasoning, chunk = decide(png, rules)
        body = json.dumps(
            {"obs_id": obs["obs_id"], "reasoning": reasoning, "chunk": chunk}
        ).encode()
        while True:
            r = call("POST", f"sessions/{sid}/act", body=body)
            if r.status_code != 202:
                break  # 202: still playing; resend the identical body
        if r.status_code == 200:
            if r.json().get("done"):
                break
        else:
            print("refused:", r.status_code, scrub(r.json().get("detail")))

    print(scrub(json.dumps(call("GET", f"sessions/{sid}/result").json(), indent=2)))


def scrub(value: object) -> str:
    """Never print the participant credential if a response reflects it."""
    text = str(value)
    return text.replace(API_KEY, "[key omitted]") if API_KEY else text


if __name__ == "__main__":
    main()
