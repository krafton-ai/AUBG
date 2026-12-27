"""The ``aubg watch`` page: one self-contained HTML document.

Everything the model wrote (reasoning, notes) is untrusted text. The first
paint escapes it with :func:`html.escape`; later updates set ``textContent``
only. The page never builds HTML from data. A strict Content-Security-Policy
with a per-page nonce backs this up.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

_MARKER = re.compile(r"@[A-Z_]+@")

TIPS = {
    "progress": "Where your match is: queued, starting, playing or ended, in "
    "words. The page asks the server every 3 seconds.",
    "frame": "The newest frame this computer received for the match.",
    "key": "Matches your key may still start, and when the key expires.",
    "latency": "Asynchronous only, measured by the server: the network round trip "
    "and the time from the frame your model saw to your input playing.",
    "acts": "Your latest actions, newest first, with the reasoning you sent.",
}

_CSS = """
:root{--bg:#f6f7f9;--fg:#17191c;--muted:#5b6370;--card:#fff;--line:#dde1e6;
--accent:#1f6feb;--bad:#b42318;--ok:#18794e}
@media (prefers-color-scheme:dark){:root{--bg:#111317;--fg:#e8eaed;
--muted:#9aa3ad;--card:#1a1d22;--line:#2c3138;--accent:#5b9dff;--bad:#ff7b72;
--ok:#56d364}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:1100px;margin:0 auto;padding:16px}
h1{font-size:18px;margin:0 0 12px}
h2{font-size:14px;margin:0 0 8px;color:var(--muted);text-transform:uppercase;
letter-spacing:.04em}
.grid{display:grid;gap:12px;grid-template-columns:minmax(0,2fr) minmax(0,1fr)}
@media (max-width:720px){.grid{grid-template-columns:minmax(0,1fr)}}
.card{background:var(--card);border:1px solid var(--line);border-radius:8px;
padding:12px;min-width:0}
#frame{width:100%;height:auto;display:block;border-radius:4px;background:#000;
aspect-ratio:16/9;object-fit:contain}
#progress{font-size:17px;font-weight:600}
.muted{color:var(--muted)}
dl{margin:0;display:grid;grid-template-columns:auto 1fr;gap:4px 12px}
dt{color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}
ol{list-style:none;margin:0;padding:0}
li{border-top:1px solid var(--line);padding:8px 0}
li:first-child{border-top:0}
.reason{white-space:pre-wrap;overflow-wrap:anywhere}
.action{font:12px/1.4 ui-monospace,Menlo,monospace;color:var(--muted);
overflow-wrap:anywhere}
.side{display:grid;gap:12px;align-content:start}.wide{margin-top:12px}
.status-refused{color:var(--bad)}.status-played{color:var(--ok)}
button{font:inherit;padding:8px 14px;border-radius:6px;border:1px solid var(--bad);
background:transparent;color:var(--bad);cursor:pointer;min-height:40px}
button:disabled{opacity:.5;cursor:default}
.tip{display:inline-block;width:18px;height:18px;margin-left:6px;
border-radius:50%;border:1px solid var(--line);text-align:center;font-size:12px;
line-height:16px;color:var(--muted);cursor:help;position:relative;
text-transform:none;letter-spacing:0}
.tip:hover::after,.tip:focus::after{content:attr(data-tip);position:absolute;
left:0;top:22px;z-index:2;width:min(260px,70vw);padding:8px;border-radius:6px;
background:var(--card);color:var(--fg);border:1px solid var(--line);
font-weight:400;text-align:left;white-space:normal}
"""

_JS = r"""
const TOKEN = document.body.dataset.token;
const $ = (id) => document.getElementById(id);
let frameVersion = null;
let ended = false;
let queued = false;

function text(el, value) { el.textContent = value == null ? "" : String(value); }
function ms(v) { return v == null ? "not measured" : Math.round(v) + " ms"; }
function hours(s) { return s == null ? "?" : (s / 3600).toFixed(1) + "\u00a0h"; }
function when(iso) {
  const d = new Date(iso);
  return isNaN(d) ? iso : d.toLocaleString() + " (your time)";
}

function renderActs(acts) {
  const list = $("acts");
  list.replaceChildren();
  if (!acts.length) {
    const li = document.createElement("li");
    li.className = "muted";
    text(li, "No actions sent yet.");
    list.append(li);
    return;
  }
  for (const a of acts) {
    const li = document.createElement("li");
    const status = document.createElement("div");
    status.className = "status-" + a.status;
    let s = a.status;
    if (a.delay_ms != null) s += ", frame to input " + ms(a.delay_ms);
    if (a.detail) s += ": " + a.detail;
    text(status, s);
    const reason = document.createElement("div");
    reason.className = "reason";
    text(reason, a.reasoning);
    const action = document.createElement("div");
    action.className = "action";
    text(action, a.action);
    li.append(status, reason, action);
    list.append(li);
  }
}

function renderLatency(lat) {
  const card = $("latency-card");
  if (!lat) { card.hidden = true; return; }
  card.hidden = false;
  if (!lat.measured) { text($("latency"), "Not measured yet."); return; }
  text($("latency"),
    "Region " + (lat.region || "unknown") +
    ". Round trip p50 " + ms(lat.rtt_ms_p50) + ", p95 " + ms(lat.rtt_ms_p95) +
    ". Frame to input p50 " + ms(lat.act_delay_ms_p50) +
    ", p95 " + ms(lat.act_delay_ms_p95) + ".");
}

function render(s) {
  const p = s.progress;
  ended = !!p.ended;
  queued = p.state === "queued";
  text($("progress"), p.words);
  let meta = [];
  if (p.setting) meta.push(p.setting === "realtime" ? "Asynchronous" : "Synchronous");
  if (p.region) meta.push("region " + p.region);
  if (p.wall_s != null) meta.push(hours(p.wall_s) + " of " + hours(p.wall_cap_s) + " wall time");
  text($("meta"), meta.join(" · "));
  text($("again"), ended ? "This match is over. See its result with: aubg result " + s.session_id + ". Start a new one with aubg play or aubg start; it joins the back of the queue." : "");
  const k = s.key;
  text($("games-left"), k ? (k.games_left == null ? "no limit" : k.games_left) : "unknown");
  text($("expires"), k ? (k.expires_at ? when(k.expires_at) : "no expiry") : "unknown");
  renderLatency(s.latency);
  renderActs(s.acts);
  if (s.frame && s.frame.version !== frameVersion) {
    frameVersion = s.frame.version;
    $("frame").src = "frame?k=" + encodeURIComponent(TOKEN) + "&v=" + frameVersion;
    $("frame").hidden = false;
    $("no-frame").hidden = true;
  }
  $("stop").disabled = ended || s.stop_requested;
  if (ended) text($("stop-result"), "");
}

async function poll() {
  try {
    const r = await fetch("api/state", { headers: { "X-Aubg-Watch": TOKEN } });
    if (r.ok) render(await r.json());
    else text($("progress"), "This page lost its connection to aubg watch.");
  } catch (e) {
    text($("progress"), "aubg watch is not running.");
  }
}

$("stop").addEventListener("click", async () => {
  // Asked as a queued match, it is ended only if it is still queued.
  const leave = queued;
  if (!confirm(leave
    ? "Leave the queue now? This uses none of your key's games."
    : "Stop this match now? It ends as stopped by you and still counts. You can start a new match afterwards.")) return;
  $("stop").disabled = true;
  try {
    const r = await fetch("api/stop" + (leave ? "?only_if=queued" : ""), { method: "POST", headers: { "X-Aubg-Watch": TOKEN } });
    const body = await r.json();
    text($("stop-result"), body.ok ? (leave ? "The match has left the queue." : "Stop sent; the match is ending.")
      : body.code === "not_queued" ? "Not stopped: the match has left the queue and goes on. If you stop it now, it counts."
      : "The server refused: " + body.detail);
    if (!body.ok) $("stop").disabled = false;
  } catch (e) {
    text($("stop-result"), "Could not reach aubg watch.");
    $("stop").disabled = false;
  }
  poll();
});

poll();
setInterval(poll, 3000);
"""

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AUBG watch</title>
<style nonce="@NONCE@">@CSS@</style></head>
<body data-token="@TOKEN@"><main>
<h1>Your match <span class="muted">@SID@</span></h1>
<div class="grid">
<section class="card"><h2>Screen@TIP_FRAME@</h2>
<img id="frame" alt="Latest frame of your match" @FRAME_ATTR@>
<p id="no-frame" class="muted" @NOFRAME_ATTR@>No frame saved yet. If your game is already playing: this page reads the run folder, so give <code>aubg watch</code> the <code>--runs-dir</code> that you gave <code>aubg play</code>.</p></section>
<div class="side">
<section class="card"><h2>Progress@TIP_PROGRESS@</h2>
<div id="progress">@PROGRESS@</div><div id="meta" class="muted"></div>
<p id="again" class="muted"></p>
<button id="stop" type="button">Stop match</button>
<p id="stop-result" class="muted" aria-live="polite"></p></section>
<section class="card"><h2>Key@TIP_KEY@</h2>
<dl><dt>Matches left</dt><dd id="games-left">@GAMES@</dd>
<dt>Key expires</dt><dd id="expires">@EXPIRES@</dd></dl></section>
<section class="card" id="latency-card" @LAT_ATTR@><h2>Latency@TIP_LATENCY@</h2>
<div id="latency">Not measured yet.</div></section>
</div></div>
<section class="card wide"><h2>Your actions@TIP_ACTS@</h2>
<ol id="acts">@ACTS@</ol></section>
</main><script nonce="@NONCE@">@JS@</script></body></html>
"""


def _tip(key: str) -> str:
    t = html.escape(TIPS[key], quote=True)
    return f'<span class="tip" tabindex="0" data-tip="{t}" aria-label="{t}">?</span>'


def _acts_html(acts: list[dict[str, Any]]) -> str:
    if not acts:
        return '<li class="muted">No actions sent yet.</li>'
    rows = []
    for a in acts:
        status = html.escape(str(a.get("status") or ""))
        detail = a.get("detail")
        line = status + (": " + html.escape(str(detail)) if detail else "")
        rows.append(
            f'<li><div class="status-{status}">{line}</div>'
            f'<div class="reason">{html.escape(str(a.get("reasoning") or ""))}</div>'
            f'<div class="action">{html.escape(str(a.get("action") or ""))}</div></li>'
        )
    return "".join(rows)


def render_page(state: dict[str, Any], *, token: str, nonce: str) -> str:
    """The page with ``state`` as its first paint; every value escaped."""
    key = state.get("key") or {}
    games = key.get("games_left")
    replacements = {
        "@CSS@": _CSS,
        "@JS@": _JS,
        "@NONCE@": html.escape(nonce, quote=True),
        "@TOKEN@": html.escape(token, quote=True),
        "@SID@": html.escape(str(state.get("session_id", ""))),
        "@PROGRESS@": html.escape(str(state["progress"]["words"])),
        "@GAMES@": html.escape("no limit" if games is None else str(games))
        if key
        else "unknown",
        "@EXPIRES@": html.escape(str(key.get("expires_at") or "no expiry"))
        if key
        else "unknown",
        "@ACTS@": _acts_html(state.get("acts") or []),
        "@FRAME_ATTR@": "" if state.get("frame") else "hidden",
        "@NOFRAME_ATTR@": "hidden" if state.get("frame") else "",
        "@LAT_ATTR@": "" if state.get("latency") else "hidden",
        "@TIP_FRAME@": _tip("frame"),
        "@TIP_PROGRESS@": _tip("progress"),
        "@TIP_KEY@": _tip("key"),
        "@TIP_LATENCY@": _tip("latency"),
        "@TIP_ACTS@": _tip("acts"),
    }
    # One pass: text inserted for one marker is never scanned for another.
    return _MARKER.sub(lambda m: replacements.get(m.group(0), m.group(0)), _PAGE)


def state_json(state: dict[str, Any]) -> bytes:
    return json.dumps(state, ensure_ascii=False, default=str).encode("utf-8")
