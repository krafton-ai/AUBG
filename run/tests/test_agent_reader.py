"""A turn never waits for a reader thread that is gone."""

from __future__ import annotations

import queue
import threading
from collections.abc import Iterator
from types import SimpleNamespace

import pytest

from aubg.adapters.antigravity import AntigravityAdapter
from aubg.adapters.claude_code import ClaudeCodeAdapter
from aubg.adapters.codex import CodexAdapter


def _broken_output() -> Iterator[bytes]:
    raise OSError("the output cannot be read")
    yield b""


@pytest.mark.parametrize("cls", [AntigravityAdapter, ClaudeCodeAdapter, CodexAdapter])
def test_a_reader_that_fails_still_says_the_output_ended(cls):
    adapter = cls.__new__(cls)
    adapter._inbox = queue.Queue()
    adapter._proc = SimpleNamespace(stdout=_broken_output())
    args = ()
    if cls is AntigravityAdapter:
        adapter._gen, adapter._gen_lock = 1, threading.Lock()
        args = (1, adapter._proc.stdout)
    with pytest.raises(OSError):
        adapter._read(*args)
    assert adapter._inbox.get_nowait() is None
