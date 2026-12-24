"""Local stdio MCP server for coding agents (Claude Code, Codex, Gemini CLI, ...).

It runs on the participant's machine and calls the AUBG HTTP API with the key
in ``AUBG_API_KEY``. Seven tools: ``start_match``, ``status``, ``observe``,
``act``, ``get_frames``, ``end``, ``result``.

The tool logic is in plain functions (``tool_*``) that take a
:class:`ToolContext`; :func:`build_server` registers them with the MCP SDK,
which is imported only there. Frames go to the model as JPEG (PNG when pillow
is missing); full-size PNGs, sound and layouts stay in the local run directory
and the tools return their paths.

Tool names, descriptions and argument docs enter the model's prompt: keep them
plain and free of anything but the public rules.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from aubg import __version__
from aubg.act import ActValidationError, chunk_json_schema, prepare_act
from aubg.api import AubgClient, AubgError, encode_act, is_waking
from aubg.extra import install_hint
from aubg.media import model_image
from aubg.progress import machine_start_words
from aubg.store import RunStore, check_writable, current_session
from aubg.timing import ActTiming, SessionClock, usage_tokens
from aubg.tool_start import start_from_tool, waking_reply
from aubg.wire.models import (
    PUBLIC_NAME_NOTICE,
    ActPending,
    ActReply,
    ActRequest,
    AgentInfo,
    Observation,
    ObservationEnded,
    ReasoningBudget,
    Rules,
    SessionState,
    StepInput,
    Track,
    Usage,
)

MAX_OBSERVE_WAIT_S = 50.0
POLL_WAIT_S = 25.0
MAX_STEP_IMAGES = 16

SERVER_INSTRUCTIONS = (
    "Play one match of a battle-royale shooter through these tools. Call "
    "start_match once, then repeat: observe (look at the frame), think, act "
    "(with your reasoning when you have one). The game is paused between acts. Call result "
    "when observe reports the match ended. Keep your own notes in a file; that is "
    "your memory between decisions."
)

TOOL_DESCRIPTIONS: dict[str, str] = {
    "start_match": (
        "Start a match (or rejoin the one this key already has open). Returns "
        "session_id, state, queue_position and optional machine_start progress. "
        "Starts queue immediately; poll status or observe on that session until "
        "the first frame. queue_position is its place in the queue, which can be long "
        "while every machine is busy; a machine's own cold start can take about "
        "12 minutes. Pass the "
        "same client_token again to get the same session back."
    ),
    "status": (
        "Your key's quota and a session's state: state, queue_position, paused "
        "(why a queued game waits, in words), step, "
        "acts_used, wall_s, decision_seconds_left, setting, region, latency "
        "(realtime), and the rules (keys, caps, step length, "
        "steps per act, decision time) with a JSON Schema for act's chunk."
    ),
    "observe": (
        "Wait up to max_wait_s (at most 50) for the frame that needs your "
        "decision. Returns obs_id, step and decision_seconds_left with the frame "
        "as an image, or 'not yet' (call again), or that the match ended."
    ),
    "act": (
        "Send your action for the frame obs_id: chunk and, if you have one, your reasoning, "
        "a list of {keys, buttons, dx, dy, scroll, repeat} steps, each "
        "rules.step_nominal_s of game time (status gives the rules). "
        "Returns accepted, or the refusal code and detail at once. The next frame "
        "comes from observe."
    ),
    "get_frames": (
        "Frames of the chunk you last played: 'sheet' (a contact sheet), 'last' "
        "(the last frame) or 'steps' (chosen per-step frames, when the server "
        "provides them). Returns images and local file paths."
    ),
    "end": "End the match now. Returns the session state.",
    "result": "The final result of an ended match.",
}


@dataclass
class ToolImage:
    data: bytes
    mime: str


@dataclass
class ToolOutput:
    text: str
    images: list[ToolImage] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


def _thread_spawn(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="aubg-act").start()


class ToolContext:
    """State shared by the tools of one MCP server process."""

    def __init__(
        self,
        client: AubgClient,
        *,
        runs_root: str | Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        spawn: Callable[[Callable[[], None]], None] = _thread_spawn,
        act_wait_s: float = 5.0,
        background_wait_s: float = 25.0,
    ) -> None:
        self.client = client
        self.runs_root = runs_root
        self.clock = clock
        self.spawn = spawn
        self.act_wait_s = act_wait_s
        self.background_wait_s = background_wait_s
        self._lock = threading.Lock()
        self._rules: dict[str, Rules] = {}
        self.last_reply: dict[str, ActReply] = {}
        self.late: dict[str, list[str]] = {}
        self._clocks: dict[str, SessionClock] = {}
        # session -> (obs_id, step, when observe handed that frame to the agent)
        self._seen: dict[str, tuple[str, int, float]] = {}

    def store(self, session_id: str) -> RunStore:
        return RunStore(session_id, self.runs_root)

    def rules(self, session_id: str) -> Rules:
        if session_id not in self._rules:
            self._rules[session_id] = self.client.session(session_id).rules
        return self._rules[session_id]

    def session_clock(self, session_id: str) -> SessionClock:
        """The clock the session's act stamps are on (anchor in ``timing.json``)."""
        with self._lock:
            if session_id not in self._clocks:
                self._clocks[session_id] = SessionClock.for_run(
                    self.store(session_id), self.clock
                )
            return self._clocks[session_id]

    def note_seen(self, session_id: str, obs: Observation) -> None:
        with self._lock:
            self._seen[session_id] = (obs.obs_id, obs.step, self.clock())

    def seen(self, session_id: str, obs_id: str) -> tuple[int | None, float | None]:
        """``(step, time handed over)`` of ``obs_id`` if observe gave it out."""
        with self._lock:
            held = self._seen.get(session_id)
        if held is None or held[0] != obs_id:
            return None, None
        return held[1], held[2]

    def note_late(self, session_id: str, message: str) -> None:
        with self._lock:
            self.late.setdefault(session_id, []).append(message)

    def take_late(self, session_id: str) -> list[str]:
        with self._lock:
            return self.late.pop(session_id, [])

    def set_reply(self, session_id: str, reply: ActReply) -> None:
        with self._lock:
            self.last_reply[session_id] = reply
        self.store(session_id).save_last_reply(reply)

    def get_reply(self, session_id: str) -> ActReply | None:
        with self._lock:
            reply = self.last_reply.get(session_id)
        return reply if reply is not None else self.store(session_id).load_last_reply()


def _out(data: dict[str, Any], text: str | None = None) -> ToolOutput:
    body = json.dumps(data, ensure_ascii=False, default=str)
    return ToolOutput(text=f"{text}\n{body}" if text else body, data=data)


def _err(err: AubgError) -> ToolOutput:
    return _out(err.public())


# ------------------------------------------------------------------------ tools


def tool_start_match(
    ctx: ToolContext,
    label: str,
    client_token: str | None = None,
    track: str = "t1",
    model: str | None = None,
    harness: str | None = None,
    harness_version: str | None = None,
    reasoning_budget: str | None = None,
) -> ToolOutput:
    agent = None
    if model or harness:
        agent = AgentInfo(
            model=model or "unspecified",
            harness=harness or "unspecified",
            harness_version=(harness_version or "").strip() or None,
            reasoning_budget=ReasoningBudget(reasoning_budget)
            if reasoning_budget
            else None,
        )
    try:
        check_writable(ctx.runs_root)
    except OSError as err:
        return _err(AubgError(0, "runs_dir_not_writable", str(err)))
    try:
        created = start_from_tool(
            ctx.client,
            label,
            client_token=client_token,
            runs_root=ctx.runs_root,
            track=Track(track),
            agent=agent,
        )
        view = ctx.client.session(created.session_id)
    except AubgError as err:
        if is_waking(err):
            return _out(waking_reply(err, label, ctx.runs_root))
        return _err(err)
    ctx.store(created.session_id).mark_current()
    data = {
        "session_id": created.session_id,
        "state": view.state,
        "queue_position": view.queue_position,
        "machine_start": (
            view.machine_start.model_dump(mode="json") if view.machine_start else None
        ),
    }
    if agent is None and view.state != SessionState.failed:
        data["warning"] = (
            "Model and harness were not declared in this start request. "
            "Pass model and harness when starting a match to distinguish "
            "leaderboard rows; a label alone does not declare them."
        )
    return _out(data)


def tool_status(ctx: ToolContext, session_id: str | None = None) -> ToolOutput:
    try:
        me = ctx.client.me()
        sid = session_id or (me.session.session_id if me.session else None)
        sid = sid or current_session(ctx.runs_root)
        data: dict[str, Any] = {
            "name": me.name,
            "quota": me.quota.model_dump(mode="json"),
            "session": None,
        }
        if sid:
            view = ctx.client.session(sid)
            ctx._rules[sid] = view.rules
            data["session"] = view.model_dump(
                mode="json",
                include={
                    "session_id",
                    "state",
                    "reason",
                    "queue_position",
                    "machine_start",
                    "paused",
                    "step",
                    "acts_used",
                    "wall_s",
                    "wall_cap_s",
                    "decision_seconds_left",
                    "setting",
                    "region",
                    "latency",
                },
            )
            data["rules"] = view.rules.model_dump(mode="json")
            data["chunk_schema"] = chunk_json_schema(view.rules)
    except AubgError as err:
        return _err(err)
    return _out(data)


def _save_observation(
    ctx: ToolContext, session_id: str, obs: Observation
) -> tuple[dict[str, str], ToolImage]:
    store = ctx.store(session_id)
    png = ctx.client.file(obs.image)
    paths = {"image": str(store.save_bytes("obs", obs.image, png))}
    for key, ref in (("audio", obs.audio), ("audio_layout", obs.audio_layout)):
        if ref:
            paths[key] = str(store.save_bytes("obs", ref, ctx.client.file(ref)))
    data, mime = model_image(png)
    return paths, ToolImage(data, mime)


def tool_observe(
    ctx: ToolContext, session_id: str, max_wait_s: float = MAX_OBSERVE_WAIT_S
) -> ToolOutput:
    bound = min(max(0.0, float(max_wait_s)), MAX_OBSERVE_WAIT_S)
    late = ctx.take_late(session_id)
    note = ("Earlier act problem: " + "; ".join(late)) if late else None
    start = ctx.clock()
    try:
        for _ in range(64):
            remaining = bound - (ctx.clock() - start)
            wait = max(0.0, min(remaining, POLL_WAIT_S))
            o = ctx.client.observe(session_id, wait_s=round(wait))
            if isinstance(o, ObservationEnded):
                return _out(
                    {"done": True, "state": o.state, "reason": o.reason},
                    "The match has ended. Call result.",
                )
            if isinstance(o, Observation):
                paths, image = _save_observation(ctx, session_id, o)
                ctx.note_seen(session_id, o)
                out = _out(
                    {
                        "obs_id": o.obs_id,
                        "step": o.step,
                        "decision_seconds_left": o.decision_seconds_left,
                        "files": paths,
                    },
                    note,
                )
                out.images.append(image)
                return out
            if o.state in ("done", "failed"):
                return _out({"done": True, "state": o.state}, "Call result.")
            if o.machine_start is not None:
                return _out(
                    {
                        "waiting": True,
                        "machine_start": o.machine_start.model_dump(mode="json"),
                    },
                    (note + "\n" if note else "")
                    + (machine_start_words(o.machine_start) or "")
                    + " Keep this session; call observe again.",
                )
            if ctx.clock() - start >= bound or wait < 1:
                break
    except AubgError as err:
        return _err(err)
    return _out(
        {"waiting": True}, (note + "\n" if note else "") + "not yet; call again"
    )


def tool_act(
    ctx: ToolContext,
    session_id: str,
    obs_id: str,
    reasoning: str,
    chunk: list[dict[str, Any] | StepInput],
    reasoning_kind: str | None = None,
    reasoning_compacted: str | None = None,
    usage: dict[str, Any] | Usage | None = None,
) -> ToolOutput:
    try:
        rules = ctx.rules(session_id)
        req = ActRequest(
            obs_id=obs_id,
            reasoning=reasoning,
            chunk=[e if isinstance(e, StepInput) else StepInput(**e) for e in chunk],
            reasoning_kind=reasoning_kind,
            reasoning_compacted=reasoning_compacted,
            usage=usage,
        )
        req = prepare_act(req, rules)
    except ActValidationError as err:
        return _out({"accepted": False, "code": err.code, "detail": err.detail})
    except ValidationError as err:
        first = err.errors()[0] if err.errors() else {"msg": str(err)}
        loc = ".".join(str(p) for p in first.get("loc", ()))
        detail = f"{loc}: {first.get('msg')}" if loc else str(first.get("msg"))
        return _out({"accepted": False, "code": "bad_chunk", "detail": detail})
    except AubgError as err:
        return _err(err)

    content = encode_act(req)
    sent = _SentAct(ctx, session_id, req)
    try:
        out = ctx.client.send_act(session_id, content, wait_s=ctx.act_wait_s)
    except AubgError as err:
        sent.log_refusal(err)
        return _out({"accepted": False, "code": err.code, "detail": err.detail})
    if isinstance(out, ActReply):
        ctx.set_reply(session_id, out)
        sent.log_reply(out)
        return _out(_reply_summary(out), "Accepted and played. Call observe.")
    ctx.spawn(lambda: _finish_act(ctx, session_id, content, out, sent))
    return _out(
        {"accepted": True, "pending": True, "obs_id": obs_id},
        "Accepted; it is playing. Call observe for the next frame.",
    )


class _SentAct:
    """One act the tool sent, for the run folder's ``acts.jsonl`` and ``usage.jsonl``.

    The line has the fields ``aubg play`` writes (``harness/loop.py``). The MCP server
    cannot see inside the agent, so its ``timing`` has three stamps: the frame was
    handed to the agent (``obs_received_s``), the act tool was called
    (``act_sent_s``) and the act's reply arrived (``reply_s``). The time between the
    first two is the agent's: model, tools and its own harness together.
    """

    def __init__(self, ctx: ToolContext, session_id: str, req: ActRequest) -> None:
        self.ctx = ctx
        self.store = ctx.store(session_id)
        self.clock = ctx.session_clock(session_id)
        self.req = req
        self.step, seen_at = ctx.seen(session_id, req.obs_id)
        self.timing = ActTiming(obs_received=seen_at, act_sent=ctx.clock())

    def _stamps(self) -> dict[str, Any]:
        self.timing.reply = self.ctx.clock()
        return self.timing.record(self.clock)

    def log_refusal(self, err: AubgError) -> None:
        self.store.log_act(
            {
                "obs_id": self.req.obs_id,
                "error": err.code,
                "detail": err.detail,
                "timing": self._stamps(),
            }
        )

    def log_reply(self, reply: ActReply) -> None:
        req, timing = self.req, self._stamps()
        record: dict[str, Any] = {"obs_id": req.obs_id}
        if self.step is not None:
            record["step"] = self.step
        record.update(
            reasoning=req.reasoning,
            reasoning_kind=req.reasoning_kind,
            chunk=[e.model_dump(exclude_defaults=True) for e in req.chunk],
        )
        if self.timing.obs_received is not None and self.timing.reply is not None:
            record["elapsed_s"] = round(self.timing.reply - self.timing.obs_received, 3)
        record.update(
            reply_step=reply.step, done=reply.done, reason=reply.reason, timing=timing
        )
        tokens = usage_tokens(req.usage)
        if tokens:
            record["tokens"] = tokens
        self.store.log_act(record)
        if req.usage is not None:
            self.store.log_usage(
                {"obs_id": req.obs_id, **req.usage.model_dump(exclude_none=True)}
            )


def _finish_act(
    ctx: ToolContext,
    session_id: str,
    content: bytes,
    first: ActPending,
    sent: _SentAct,
) -> None:
    """Resend the identical body until the act has played (background)."""
    try:
        while True:
            out = ctx.client.send_act(session_id, content, wait_s=ctx.background_wait_s)
            if isinstance(out, ActReply):
                ctx.set_reply(session_id, out)
                sent.log_reply(out)
                return
    except AubgError as err:
        sent.log_refusal(err)
        ctx.note_late(session_id, f"act {first.obs_id}: {err.code}: {err.detail}")


def _reply_summary(r: ActReply) -> dict[str, Any]:
    af = r.act_frames
    return {
        "accepted": True,
        "done": r.done,
        "reason": r.reason,
        "frames_played": af.count if af else None,
        "next_obs_id": r.obs_id,
        "decision_seconds_left": r.decision_seconds_left,
    }


def tool_get_frames(
    ctx: ToolContext,
    session_id: str,
    which: str = "sheet",
    steps: list[int] | None = None,
) -> ToolOutput:
    reply = ctx.get_reply(session_id)
    af = reply.act_frames if reply is not None else None
    if af is None:
        return _out({"frames": []}, "No played chunk yet.")
    refs: list[tuple[str, str]] = []
    if which == "sheet" and af.sheet:
        refs.append(("sheet", af.sheet))
    elif which == "last" and af.last:
        refs.append(("last", af.last))
    elif which == "steps":
        if not af.frames:
            return _out(
                {"frames": [], "sheet_steps": af.sheet_steps},
                "This server sends only the sheet and last frames; use those.",
            )
        wanted = set(steps or [])
        for f in af.frames:
            if not wanted or f.step in wanted:
                refs.append((f"step {f.step}", f.url))
        refs = refs[:MAX_STEP_IMAGES]
    if not refs:
        return _out({"frames": []}, f"No {which} frame for the last chunk.")
    store = ctx.store(session_id)
    out = _out({"frames": []})
    listed = []
    try:
        for label, ref in refs:
            png = ctx.client.file(ref)
            path = store.save_bytes("frames", ref, png)
            data, mime = model_image(png)
            out.images.append(ToolImage(data, mime))
            listed.append({"label": label, "path": str(path)})
    except AubgError as err:
        return _err(err)
    out.data = {"frames": listed, "steps": af.steps, "sheet_steps": af.sheet_steps}
    out.text = json.dumps(out.data, default=str)
    return out


def tool_end(
    ctx: ToolContext, session_id: str, usage: dict[str, Any] | Usage | None = None
) -> ToolOutput:
    """*usage*: the model calls no act carried (``docs/costs.md``); on a match
    that has already ended, the end only reports it."""
    try:
        given = usage if usage is None or isinstance(usage, Usage) else Usage(**usage)
    except ValidationError as err:
        first = err.errors()[0] if err.errors() else {"msg": str(err)}
        return _out({"accepted": False, "code": "bad_request", "detail": first["msg"]})
    try:
        r = ctx.client.end(session_id, usage=given)
    except AubgError as err:
        return _err(err)
    return _out(r.model_dump(mode="json"))


def tool_result(ctx: ToolContext, session_id: str) -> ToolOutput:
    try:
        r = ctx.client.result(session_id)
    except AubgError as err:
        return _err(err)
    data = r.model_dump(mode="json")
    ctx.store(session_id).write_json("result.json", data)
    return _out(data)


TOOLS: dict[str, Callable[..., ToolOutput]] = {
    "start_match": tool_start_match,
    "status": tool_status,
    "observe": tool_observe,
    "act": tool_act,
    "get_frames": tool_get_frames,
    "end": tool_end,
    "result": tool_result,
}


# ------------------------------------------------------------------ SDK binding


def _sdk() -> tuple[Any, Any]:
    """The MCP SDK's server class and image helper (2.x first, then 1.x)."""
    try:
        from mcp.server.mcpserver import Image, MCPServer

        return MCPServer, Image
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP, Image  # verify against the SDK docs

        return FastMCP, Image
    except ImportError as exc:
        raise RuntimeError(
            f"the MCP server needs the mcp package: {install_hint('mcp')}"
        ) from exc


def _content(out: ToolOutput, image_cls: Any) -> list[Any]:
    items: list[Any] = [out.text]
    for img in out.images:
        fmt = "jpeg" if img.mime == "image/jpeg" else "png"
        items.append(image_cls(data=img.data, format=fmt))
    return items


def build_server(ctx: ToolContext) -> Any:
    server_cls, image_cls = _sdk()
    try:
        server = server_cls(
            "aubg", instructions=SERVER_INSTRUCTIONS, version=__version__
        )
    except TypeError:  # older SDKs take fewer constructor arguments
        server = server_cls("aubg", instructions=SERVER_INSTRUCTIONS)

    def start_match(
        label: Annotated[
            str,
            Field(
                description="model + harness, shown with results; never a "
                f"person's name. {PUBLIC_NAME_NOTICE}"
            ),
        ],
        client_token: Annotated[
            str | None, Field(description="8-128 chars; reuse to rejoin")
        ] = None,
        track: Annotated[
            Literal["t1", "t2"],
            Field(
                description="Keep the default. t1 is the Synchronous track here; t2 is the Ladder (not open to participants yet). The Asynchronous track is not played over MCP: use `aubg play --setting realtime`."
            ),
        ] = "t1",
        model: Annotated[
            str | None,
            Field(
                description=f"the model, as its provider names it. {PUBLIC_NAME_NOTICE}"
            ),
        ] = None,
        harness: Annotated[
            str | None,
            Field(description=f"your harness's name. {PUBLIC_NAME_NOTICE}"),
        ] = None,
        harness_version: Annotated[
            str | None,
            Field(
                max_length=120,
                description="your harness build (a hash or version); a new "
                f"value starts a new leaderboard row. {PUBLIC_NAME_NOTICE}",
            ),
        ] = None,
        reasoning_budget: Literal["low", "medium", "high", "xhigh", "max"]
        | None = None,
    ) -> list[Any]:
        return _content(
            tool_start_match(
                ctx,
                label,
                client_token,
                track,
                model,
                harness,
                harness_version,
                reasoning_budget,
            ),
            image_cls,
        )

    def status(session_id: str | None = None) -> list[Any]:
        return _content(tool_status(ctx, session_id), image_cls)

    def observe(
        session_id: str,
        max_wait_s: Annotated[float, Field(ge=0, le=MAX_OBSERVE_WAIT_S)] = 50.0,
    ) -> list[Any]:
        return _content(tool_observe(ctx, session_id, max_wait_s), image_cls)

    def act(
        session_id: str,
        obs_id: str,
        chunk: list[StepInput],
        reasoning: Annotated[
            str, Field(description="why this action; optional, may be empty")
        ] = "",
        reasoning_kind: Literal["raw", "summary", "self_report"] | None = None,
        reasoning_compacted: str | None = None,
        usage: Usage | None = None,
    ) -> list[Any]:
        return _content(
            tool_act(
                ctx,
                session_id,
                obs_id,
                reasoning,
                list(chunk),
                reasoning_kind,
                reasoning_compacted,
                usage,
            ),
            image_cls,
        )

    def get_frames(
        session_id: str,
        which: Literal["sheet", "last", "steps"] = "sheet",
        steps: list[int] | None = None,
    ) -> list[Any]:
        return _content(tool_get_frames(ctx, session_id, which, steps), image_cls)

    def end(session_id: str, usage: Usage | None = None) -> list[Any]:
        return _content(tool_end(ctx, session_id, usage), image_cls)

    def result(session_id: str) -> list[Any]:
        return _content(tool_result(ctx, session_id), image_cls)

    for fn in (start_match, status, observe, act, get_frames, end, result):
        name = fn.__name__
        try:
            server.add_tool(
                fn,
                name=name,
                description=TOOL_DESCRIPTIONS[name],
                structured_output=False,
            )
        except TypeError:  # SDKs without structured_output
            server.add_tool(fn, name=name, description=TOOL_DESCRIPTIONS[name])
    return server


def main(argv: list[str] | None = None) -> int:
    del argv
    base_url = os.environ.get("AUBG_BASE_URL", "")
    api_key = os.environ.get("AUBG_API_KEY", "")
    if not base_url or not api_key:
        print("aubg mcp: set AUBG_BASE_URL and AUBG_API_KEY", file=sys.stderr)
        return 2
    try:
        client = AubgClient(base_url, api_key)
    except ValueError as exc:  # a base URL the client refuses
        print(f"aubg mcp: {exc}", file=sys.stderr)
        return 2
    try:
        server = build_server(ToolContext(client))
    except RuntimeError as exc:
        print(f"aubg mcp: {exc}", file=sys.stderr)
        return 2
    server.run()  # stdio
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
