"""One lock per Gorelo record, inside this process, for the tools that read a record and then write from what they read.

    async with record_lock("document", document_id):
        ...  # the read, the write and the read-back

Which tools need it: a tool whose result is wrong when a second call changes the same record between its first read and its
last one (it resends a list it read, it lets a check pass twice, or it compares the record after the write with the one
before it). A tool that sends one plain partial PATCH or POST needs no lock.

Rules
* The id is the RESOLVED record id (the GUID, never TCK-1234), so that every way to name a record shares one lock. Case does
  not matter. Take the lock before the first read whose answer decides what is written, and leave it after the read-back.
* One lock at a time. A second record_lock inside the first raises RuntimeError at once, before it waits, also in a task
  started inside the block. So no two calls can wait for each other.
* An error, a refusal or a cancelled call leaves the block, and that frees the lock. A cancelled waiter just leaves the
  queue. Waiters are served first come, first served.
* A holder that leaves with a write that Gorelo did not confirm (an error, or the cause of one, that has write_unconfirmed set:
  the write may still be applied a moment later) makes the calls that are ALREADY waiting for the record fail with one plain
  error, because what they read now could miss that late write. A holder that is cancelled counts the same way: its write may
  already be on its way, and a cancel does not say whether it was sent. A call that arrives later runs normally. A normal error
  or a refusal of the holder does not touch the waiters.
* The wait ends after LOCK_WAIT_SECONDS with a plain error (nothing was written by that call). Only the wait is limited,
  never the work inside the lock.
* Nothing is kept: the table holds locks weakly, so a lock goes away with the last call that holds it or waits for it.
* The running event loop is part of the key, so a lock left behind by a closed loop (tests) cannot block another one.

It covers this process only. The service is one process, so that is every chat, but not a change made in the Gorelo app.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any
from weakref import WeakValueDictionary

from fastmcp.exceptions import ToolError

LOCK_WAIT_SECONDS = 120.0  # how long a call waits for a record that another call holds; tests lower it

UNCONFIRMED_WAITER_TEXT = (
    "An earlier call on this record was not confirmed by Gorelo, so it may still be applied. Nothing was written by this call. "
    "First check the record with a read tool, then do only what is still missing."
)
BUSY_TEXT = "Another call on this record is still running. Nothing was written by this call. Try again later."


class _RecordLock(asyncio.Lock):
    """One record's lock, with the count of holders that left with an unconfirmed write (a waiter compares it with the count
    it saw when it arrived)."""

    def __init__(self) -> None:
        super().__init__()
        self.unconfirmed_exits = 0


_LOCKS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str, str], _RecordLock] = WeakValueDictionary()
_HELD: ContextVar[str | None] = ContextVar("gorelo_record_lock_held", default=None)


def _write_unconfirmed(err: BaseException) -> bool:
    """True when `err`, anything it was raised from or while handling, or a member of an exception group holds
    write_unconfirmed=True (the flag of GoreloAPIError: the write may or may not have been applied)."""
    pending: list[BaseException] = [err]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "write_unconfirmed", False) is True:
            return True
        pending.extend(x for x in (current.__cause__, current.__context__) if x is not None)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
    return False


@asynccontextmanager
async def record_lock(kind: str, record_id: Any) -> AsyncIterator[None]:
    """Hold the one lock of this record while the block runs; wait for it first when another call holds it."""
    held = _HELD.get()
    if held is not None:
        raise RuntimeError(f"record_lock({kind!r}) inside record_lock({held!r}): one record lock at a time")
    key = (asyncio.get_running_loop(), kind, str(record_id).lower())
    lock = _LOCKS.get(key)
    if lock is None:
        lock = _LOCKS[key] = _RecordLock()  # no await between the lookup and here, so two calls cannot make two locks
    arrived = lock.unconfirmed_exits
    try:
        async with asyncio.timeout(LOCK_WAIT_SECONDS):
            await lock.acquire()
    except TimeoutError:
        raise ToolError(BUSY_TEXT) from None
    try:
        if lock.unconfirmed_exits != arrived:
            raise ToolError(UNCONFIRMED_WAITER_TEXT)
        token = _HELD.set(kind)
        try:
            yield
        except Exception as err:
            if _write_unconfirmed(err):
                lock.unconfirmed_exits += 1
            raise
        except asyncio.CancelledError:
            lock.unconfirmed_exits += 1  # a write may already be on its way: the waiters must not read before it lands
            raise
        finally:
            _HELD.reset(token)
    finally:
        lock.release()
