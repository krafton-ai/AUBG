"""A minimal AUBG player using plain HTTP calls (httpx only, no aubg package).

It plays one whole Synchronous game, which uses one of your key's ten games, and walks
forward until the match ends. Replace ``check_model`` and ``decide`` with your model and
``AGENT`` with its name and your harness's.

    AUBG_BASE_URL="<base URL given with your key>" AUBG_API_KEY=... python minimal_requests.py

Use the base URL exactly as given, path included; it ends in ``/v0``.

Before you build on it:

- Call your model once before you ask for a game (``check_model``). A wrong model key
  then costs no game.
- When your program fails in a game, do not end the game (``POST /end``): it would count
  as played. Start the program again within about 25 minutes: the server answers the
  start with the open game, and the program goes on in it. This holds for a Synchronous
  game. An Asynchronous game does not wait.
- When you play your games in a loop, stop it after a game without an act, and find the
  cause first. This program ends with an error then.
- Never send a system shortcut: Alt with Tab, Escape, Space or F4, Control with Escape,
  or a Windows or menu key. The server refuses the first one. The second one in the same
  game ends the game and revokes your key, and your other games are lost with it.
  ``system_shortcut`` finds them, so that they are not sent.
"""

from __future__ import annotations

import ipaddress
import json
import os
import time
import uuid
from pathlib import Path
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
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    keep_s: float = 0.0,
    **params,
) -> httpx.Response:
    """One API call with the wire's retry rule (transport errors, 429/5xx): five tries.
    A 503 ``maintenance`` is not retried: no game opens until it ends.

    ``keep_s`` is how long the server holds a running Synchronous game for you. A call
    of that game is sent again for as long while no answer of AUBG comes; only a 500
    keeps the five tries.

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
    since, attempt, faults = time.monotonic(), 0, 0
    while attempt < 5 or time.monotonic() - since < keep_s:
        pause = min(2**attempt, 10 if keep_s else 16)
        attempt += 1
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
            time.sleep(pause)
            continue
        if r.status_code == 503 and field(r, "code") == "maintenance":
            raise SystemExit(f"maintenance: {scrub(r.json().get('detail'))}")
        faults += r.status_code == 500
        if faults == 5:
            break
        # An act may be refused for its text: send_act sends it without.
        if r.status_code in RETRY or (keep_s and not body and not_ours(r)):
            time.sleep(max(1.0, float(r.headers.get("Retry-After", pause))))
            continue
        r.extensions["again"] = attempt > 1  # an earlier try may have arrived
        return r
    raise RuntimeError("API request kept failing")


def not_ours(r: httpx.Response) -> bool:
    """A 403 without a ``code`` is not the game server's: a firewall or the network
    refused the call, perhaps for a text in it, or for too many calls within minutes."""
    return r.status_code == 403 and not field(r, "code")


def field(r: httpx.Response, name: str) -> object:
    """One field of an answer's JSON object, or None when it has none."""
    try:
        body = r.json()
    except ValueError:
        return None
    return body.get(name) if isinstance(body, dict) else None


def reason(r: httpx.Response) -> str:
    """The status, code and words of a refusal, without the key."""
    if not_ours(r):
        return "403 from a firewall or the network, not from the game server"
    return f"{r.status_code} {scrub(field(r, 'code'))}: {scrub(field(r, 'detail'))}"


def accepted(r: httpx.Response) -> httpx.Response:
    """The answer, or the end of the program with the server's reason: a refused
    read (a revoked key, say) is refused again however often it is sent."""
    if r.status_code >= 400:
        raise SystemExit(f"refused: {reason(r)}")
    return r


# The public server refuses a start that names no model and harness (422). Add
# "reasoning_budget" (such as "high") when your model has an effort setting.
AGENT = {"model": "example", "harness": "minimal"}

# For the cost of your games (docs/costs.md): the exact model that you call and who bills
# it, such as {"provider": "openai", "model": "...", "billing": "api"}. When this is
# filled in, each act takes along the token counts of the calls before it. ``decide`` adds
# one entry to CALLS for each call, such as {"input_tokens": 9000, "output_tokens": 700},
# or {} when the call gave no counts. Never estimate them.
BILLED: dict = {}
CALLS: list[dict] = []


def keep_calls(sid: str, act: str = "") -> None:
    """Keep the counts that no act took yet in a file, for the case that this program
    stops and is started again in the same folder. ``act`` is the act on its way with
    them: whether the server has it is not known until it answers."""
    kept = Path(f"aubg-calls-{sid}.json")
    try:
        if BILLED and CALLS:
            write_kept(kept, CALLS, act)
        else:
            kept.unlink(missing_ok=True)
    except OSError as err:  # a full disk, say: the game is worth more than its cost
        print(f"the token counts are not kept: {err}")


def write_kept(kept: Path, calls: list[dict], act: str) -> None:
    new = kept.with_suffix(".new")  # a stop while it writes keeps the old one
    new.write_text(json.dumps({"calls": calls, "act": act}), "utf-8")
    new.replace(kept)


def doubt_kept(sid: str) -> None:
    """The act goes out in another form, and the server may have one or the other. If it
    refuses the first one after a restart, its counts must not go out again."""
    kept = Path(f"aubg-calls-{sid}.json")
    try:
        last = json.loads(kept.read_text("utf-8"))
        write_kept(kept, [{} for _ in last["calls"]], last["act"])
    except (OSError, ValueError):
        pass  # nothing is kept, or a full disk (keep_calls says so)


def kept_calls(sid: str, keep_s: float) -> None:
    """Take up the counts of a program that stopped. Its last act goes out again first:
    the server plays the identical body once, and its counts must not count twice."""
    kept = Path(f"aubg-calls-{sid}.json")
    if not BILLED or not kept.is_file():
        return
    try:
        last = json.loads(kept.read_text("utf-8"))
    except (OSError, ValueError):
        CALLS[:] = [{}]  # at least one call is not known: the cost shows as partial
        return
    act = last["act"].encode()
    r = send_act(sid, act, keep_s, again=True) if act else None
    if r is None or r.status_code != 200:
        changed = r is not None and r.extensions.get("changed")
        CALLS[:] = [{} for _ in last["calls"]] if changed else last["calls"]
    keep_calls(sid)


def send_act(
    sid: str, body: bytes, keep_s: float, again: bool = False
) -> httpx.Response:
    """The act's final answer. The server plays an identical body once, but refuses
    another body for the same picture. So a body that it may have (``again``: this
    program may have sent it before) changes only after a minute of refusals on the way,
    and one that it has said to have (202) never does."""
    since = time.monotonic()
    playing, refused_since, first = False, None, body
    while True:
        r = call("POST", f"sessions/{sid}/act", body=body, keep_s=keep_s)
        now = time.monotonic()
        if r.status_code == 202:  # still playing; resend the identical body
            playing = True
            continue
        again = again or r.extensions.get("again", False)
        if not not_ours(r) or now - since >= keep_s:
            # The server may have the act: its first form, or this one.
            r.extensions["changed"] = body != first or not_ours(r)
            return r
        refused_since = now if refused_since is None else refused_since
        if not playing and now - refused_since >= (60 if again else 0):
            # Perhaps for a text in the reasoning: go on without it.
            if body == first:
                doubt_kept(sid)
            body = json.dumps({**json.loads(body), "reasoning": ""}).encode()
        time.sleep(10)


def usage() -> dict:
    """The sum of CALLS. The board shows a cost that lacks a call as partial."""
    counted = [c for c in CALLS if c]
    total = {**BILLED, "calls": len(CALLS)}
    for name in counted[0] if counted else ():
        if all(name in c for c in counted):
            total[name] = sum(c[name] for c in counted)
    if len(counted) < len(CALLS):
        words = f"{len(counted)} of {len(CALLS)} model calls reported usage"
        total["price_source"] = words
    return total


# What the server refuses as system input: these key names in any letter case, and one
# of these modifiers held in the same step as one of these keys.
SYSTEM_KEYS = set(
    "leftmeta rightmeta leftwin rightwin lwin rwin win windows meta super apps".split()
)
SHORTCUTS = [
    ({"LeftAlt", "RightAlt"}, {"Tab", "Escape", "Space", "F4"}),
    ({"LeftControl", "RightControl"}, {"Escape"}),
]


def system_shortcut(chunk: object) -> str:
    """The system key or shortcut that a step of ``chunk`` holds, or ""."""
    for step in chunk if isinstance(chunk, list) else []:
        keys = step.get("keys") if isinstance(step, dict) else None
        held = {k for k in keys if isinstance(k, str)} if isinstance(keys, list) else ()
        for name in held:
            if name.casefold() in SYSTEM_KEYS:
                return name
        for modifiers, others in SHORTCUTS:
            if modifiers.intersection(held) and others.intersection(held):
                return "+".join(sorted((modifiers | others).intersection(held)))
    return ""


def check_model() -> None:
    """Call your model here once, with a short text, and let the error through when it
    does not answer: no game has been asked for yet."""


def decide(png: bytes, rules: dict, refused: str) -> tuple[str, list[dict]]:
    """Your model goes here. Return (reasoning, chunk). ``refused`` says why the last
    act was not played, or is empty: show it to your model, or it repeats the mistake."""
    return "walk forward", [{"keys": ["w"], "repeat": 20}]


def main() -> None:
    check_model()
    token = f"example-{uuid.uuid4().hex}"
    r = call(
        "POST",
        "sessions",
        body=json.dumps(
            {"label": "example + minimal", "client_token": token, "agent": AGENT}
        ).encode(),
    )
    # 202 a new game, 200 the same token again, 409 the game that is still open: go on
    # in it. Any other answer opened no game.
    sid = field(r, "session_id")
    if not sid:
        raise SystemExit(f"start refused: {reason(r)}")
    began = r.status_code == 202  # not a game that was open already
    rules = accepted(call("GET", f"sessions/{sid}")).json()["rules"]
    print("session", scrub(sid))
    # How long the server holds a Synchronous game for a silent player.
    keep_s = rules.get("max_misses_in_row", 0) * rules.get("decision_budget_s", 0)
    kept_calls(sid, keep_s)

    played = 0  # acts of your model in this run
    idle = 0  # pictures in a row without one
    shown = refused = ""  # the last picture's obs_id, and why the last act was refused
    tries = 0  # refused acts for this picture
    while True:
        obs = accepted(
            call("GET", f"sessions/{sid}/observation", keep_s=keep_s, wait=60)
        ).json()
        if obs.get("done"):
            break
        if not obs.get("obs_id"):
            continue  # still queued or starting
        if obs["obs_id"] != shown:
            shown, tries = obs["obs_id"], 0
        if tries < 3:
            png = call("GET", obs["image"], keep_s=keep_s).content
            try:
                reasoning, chunk = decide(png, rules, refused)
            finally:
                keep_calls(sid)
        elif idle >= rules["max_misses_in_row"]:
            raise SystemExit(f"no act was accepted for {idle + 1} pictures: {refused}")
        else:  # do not ask the model for ever: the shortest act, without input
            reasoning = "three acts were refused; no input"
            chunk = [{"repeat": rules["steps_per_act"][0]}]
        shortcut = system_shortcut(chunk)
        if shortcut:
            tries += 1
            refused = f"{shortcut} is a system key or shortcut: never use it"
            print("not sent:", refused)
            continue
        act = {"obs_id": obs["obs_id"], "reasoning": reasoning, "chunk": chunk}
        if BILLED:  # calls without a count wait for the next act, or for the end
            act["usage"] = usage() if any(CALLS) else {"calls": 0}
        body = json.dumps(act)
        if any(CALLS):
            keep_calls(sid, body)
        r = send_act(sid, body.encode(), keep_s)
        if r.status_code == 200:
            if any(CALLS):  # a refused act does not count, so its calls stay
                CALLS.clear()
                keep_calls(sid)
            if tries < 3:
                played, idle, refused = played + 1, 0, ""
            else:
                idle += 1
            if r.json().get("done"):
                break
            continue
        tries += 1
        if r.extensions.get("changed"):
            # The server may have played the first body and have its counts. Sent again,
            # they could count twice: without them the cost shows as partial.
            CALLS[:] = [{} for _ in CALLS]
        keep_calls(sid)
        # A refused key or a lost game does not come back, and neither does a server
        # that refuses the act without input: stop and say why.
        if r.status_code in (401, 403, 404) or tries > 4:
            accepted(r)
        refused = reason(r)
        print("refused:", refused)

    print(scrub(json.dumps(call("GET", f"sessions/{sid}/result").json(), indent=2)))
    # The calls that no act took along, or that there are none; the game is over already.
    # A run that went on in an open game may not know every call, and claims nothing.
    if BILLED and (CALLS or began):
        call(
            "POST", f"sessions/{sid}/end", body=json.dumps({"usage": usage()}).encode()
        )
        CALLS.clear()
        keep_calls(sid)
    if not played:  # this also ends a loop around main()
        raise SystemExit(
            "no act of your model was played in this run: find the cause before you "
            "start the next game"
        )


def scrub(value: object) -> str:
    """Never print the participant credential if a response reflects it."""
    text = str(value)
    return text.replace(API_KEY, "[key omitted]") if API_KEY else text


if __name__ == "__main__":
    main()
