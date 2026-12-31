"""Common trace events at the model boundary and the existing act log boundary."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable

from aubg.adapters.agent_trace import AgentTrace, TraceReader
from aubg.adapters.base import (
    Adapter,
    AssistantTurn,
    ConverseInput,
    DecisionInput,
    ModelTurn,
    ToolResult,
    ToolResultsTurn,
    Turn,
    UserTurn,
)
from aubg.progress import report
from aubg.store import RunStore
from aubg.timing import usage_tokens
from aubg.wire.models import ActRequest, Usage


class HarnessTrace:
    def __init__(self, adapter: Adapter, on: bool | None) -> None:
        reader = getattr(adapter, "agent_trace", None)
        self.from_cli = isinstance(reader, AgentTrace)
        self.writer = (
            reader
            if self.from_cli
            else AgentTrace(
                adapter=getattr(adapter, "name", ""),
                model=getattr(adapter, "model", ""),
                effort=None,
                reader=TraceReader(),
                on=on,
            )
        )
        if on is False:
            self.writer.on = False
        self.ref: dict[str, Any] = {}
        self.system_sent = False
        #: Sound files written for results not yet given to the model, by name.
        self.sounds: dict[str, dict[str, Any]] = {}
        #: The newest turn already traced. A failed call adds no model turn, so
        #: the next call's history still holds the input it was given.
        self.traced_turn: Turn | None = None

    def safely(self, step: Callable[..., None], *args: Any) -> None:
        """Run a trace step only while the trace is on; a step that fails
        turns the trace off and never stops the game (``--no-trace`` too)."""
        if not self.writer.on:
            return
        try:
            step(*args)
        except Exception as exc:  # noqa: BLE001 - tracing cannot stop play
            self.writer.fail(exc)

    def event(self, kind: str, **fields: Any) -> None:
        self.writer.emit("harness", kind, **self.ref, **fields)

    def sent(self, req: ActRequest, timing: dict[str, Any] | None) -> None:
        """The act request exactly as sent on the paused track."""
        stats: dict[str, Any] = {"timing": timing} if timing else {}
        if tokens := usage_tokens(req.usage):
            stats["tokens"] = tokens
        self.writer.emit(
            "model_output",
            "act",
            obs_ref=req.obs_id,
            text=req.reasoning,
            chunk=[step.model_dump(exclude_defaults=True) for step in req.chunk],
            **stats,
        )

    def sound_file(self, data: bytes, name: str) -> None:
        """A sound file written for a result. It is model input only once a
        message given to the model names it; a file never named is never
        traced."""
        self.sounds[name] = {
            "audio_sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }

    def request(self, inp: ConverseInput | DecisionInput, **ref: Any) -> None:
        self.ref = ref
        self.safely(self._request, inp, ref)

    def _request(self, inp: ConverseInput | DecisionInput, ref: dict[str, Any]) -> None:
        emit = self.writer.emit
        if not self.system_sent or isinstance(inp, DecisionInput):
            emit("model_input", "prompt", text=inp.system)
            self.system_sent = True
        messages: list[DecisionInput | UserTurn | ToolResult] = []
        if isinstance(inp, DecisionInput):
            messages.append(inp)
        else:
            # Every turn given since the model's last turn is new input (a call
            # can follow both a tool result and a new user message), except a
            # turn an earlier call, one that failed, was already given.
            new: list[Turn] = []
            for turn in reversed(inp.turns):
                if isinstance(turn, AssistantTurn) or turn is self.traced_turn:
                    break
                new.append(turn)
            if inp.turns:
                self.traced_turn = inp.turns[-1]
            for turn in reversed(new):
                if isinstance(turn, UserTurn):
                    messages.append(turn)
                elif isinstance(turn, ToolResultsTurn):
                    # Never copy the output of a built-in file or shell tool.
                    messages.extend(
                        r for r in turn.results if r.name in ("act", "frames", "sound")
                    )
        for msg in messages:
            emit("model_input", "prompt", text=msg.text, **ref)
            for image in msg.images:
                emit(
                    "model_input",
                    "observation",
                    image_sha256=hashlib.sha256(image.data).hexdigest(),
                    bytes=len(image.data),
                    **ref,
                )
            if msg.audio_wav is not None:
                emit(
                    "model_input",
                    "observation",
                    audio_sha256=hashlib.sha256(msg.audio_wav).hexdigest(),
                    bytes=len(msg.audio_wav),
                    **ref,
                )
            for name in [n for n in self.sounds if n in msg.text]:
                emit("model_input", "observation", **self.sounds.pop(name), **ref)

    def response(self, turn: ModelTurn) -> None:
        self.safely(self._response, turn)

    def _response(self, turn: ModelTurn) -> None:
        emit = self.writer.emit
        if turn.assistant.text and not self.from_cli:
            emit("model_output", "message", text=turn.assistant.text, **self.ref)
        for call in turn.assistant.tool_calls:
            emit(
                "model_output",
                "tool_call",
                tool=call.name,
                arguments=call.arguments,
                **self.ref,
            )


class SessionStore(RunStore):
    """Observe both tracks' log writes without changing the compatibility records.

    A write that fails (a full disk) loses that record, never the game: the server
    counts a game whatever this computer could keep of it."""

    def __init__(self, sid: str, root: str | Path | None, trace: HarnessTrace):
        super().__init__(sid, root)
        self.trace = trace
        self._said_lost = False

    @property
    def notes_path(self) -> Path:
        return self.dir / "notes.txt"

    def _lost(self, err: OSError) -> None:
        if not self._said_lost:
            self._said_lost = True
            report(
                "Cannot write to %s (%s). The game goes on, but its records on this "
                "computer are incomplete.",
                self.dir,
                err.strerror or err,
            )

    def save_bytes(self, subdir: str, ref: str, data: bytes) -> Path:
        try:
            return super().save_bytes(subdir, ref, data)
        except OSError as err:
            self._lost(err)
            return self.dir / subdir

    def write_atomic(self, name: str, data: bytes) -> Path:
        try:
            return super().write_atomic(name, data)
        except OSError as err:
            self._lost(err)
            return self.dir / name

    def append_jsonl(self, name: str, record: dict[str, Any]) -> Path:
        try:
            return super().append_jsonl(name, record)
        except OSError as err:
            self._lost(err)
            return self.dir / name

    def append_bytes(self, name: str, data: bytes) -> int | None:
        try:
            return super().append_bytes(name, data)
        except OSError as err:
            self._lost(err)
            return None

    def mark_current(self) -> None:
        try:
            super().mark_current()
        except OSError as err:
            self._lost(err)

    @staticmethod
    def _references(record: dict[str, Any]) -> dict[str, Any]:
        return {
            dest: record[src]
            for src, dest in (
                ("obs_id", "obs_ref"),
                ("seen_tick", "frame_tick"),
                ("act_id", "act_id"),
            )
            if src in record
        }

    def log_usage(self, record: dict[str, Any]) -> Path:
        path = super().log_usage(record)
        self.trace.safely(self._usage, record)
        return path

    def _usage(self, record: dict[str, Any]) -> None:
        # Aggregated usage includes late calls and calls carried only by the end.
        tokens = usage_tokens(Usage.model_construct(**record))
        self.trace.writer.emit(
            "harness", "usage", tokens=tokens, **self._references(record)
        )

    def log_act(self, record: dict[str, Any]) -> Path:
        path = super().log_act(record)
        self.trace.safely(self._act, record)
        return path

    def _act(self, record: dict[str, Any]) -> None:
        """One trace event per row, for the rows no direct trace call covers.

        Traced where they happen, with no row that maps to them: the paused
        act, ack and server refusal (``_send_paused``); a model harness's
        failed call (``_decide``, both tracks) and the paused track's local
        refusals (the ``local_refusal`` branch and the tool harness's ``_act``;
        their row has ``sent`` false). Traced from their row: the
        paused tool harness's failed call (``model_error``); the miss of both
        paused harnesses (``missed``); every real-time ``type`` row (act, ack, refused, a local
        refusal, and the tool harness's failed_call and no_act)."""
        emit = self.trace.writer.emit
        ref = self._references(record)
        kind = record.get("type")
        if kind == "act":
            stats = {k: record[k] for k in ("timing", "tokens") if k in record}
            emit(
                "model_output",
                "act",
                text=record["reasoning"],
                chunk=record["chunk"],
                **stats,
                **ref,
            )
        elif kind == "refused":  # a server refusal on the real-time stream
            emit("harness", "refusal", text=record.get("detail"), **ref)
        elif kind == "no_act" and "refused" in record:
            # A local refusal on the real-time track. A tool decision stays
            # open; the miss, if any, is its later expired or refused_out row.
            emit("harness", "refusal", text=record["refused"], **ref)
        elif kind in ("no_act", "failed_call", "ack"):
            emit("harness", kind, **ref)
        elif "model_error" in record:
            emit("harness", "failed_call", **ref)
        elif record.get("missed"):
            emit("harness", "no_act", **ref)
