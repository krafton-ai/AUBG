"""``asyncio.to_thread`` for a call that a stopped command must not wait for."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


async def in_daemon(fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """``fn(...)`` in a daemon thread of its own. ``asyncio.run`` joins the threads of
    ``to_thread`` before it returns, so a model call of a minute would hold back a
    Ctrl-C or SIGTERM for that long; it does not join this one."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[T] = loop.create_future()
    context = contextvars.copy_context()

    def settle(ok: bool, value: Any) -> None:
        if fut.done():  # cancelled: nobody waits for the answer
            return
        if ok:
            fut.set_result(value)
        else:
            fut.set_exception(value)

    def work() -> None:
        try:
            value: Any = context.run(fn, *args, **kwargs)
            ok = True
        except BaseException as exc:  # handed to the loop, raised there
            value, ok = exc, False
        try:
            loop.call_soon_threadsafe(settle, ok, value)
        except RuntimeError:  # the loop closed: the command was stopped
            pass

    threading.Thread(target=work, name="aubg-call", daemon=True).start()
    return await fut
