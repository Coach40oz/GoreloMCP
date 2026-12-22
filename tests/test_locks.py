"""tools/_locks.py: one lock per Gorelo record (the helper of the tools that read a record and write from the read)."""

import asyncio
import gc
import weakref

import pytest

import tools._locks as _locks
from tools._locks import record_lock

A = "0000000a-AAAA-4bbb-8ccc-000000000000"


@pytest.fixture(autouse=True)
def table_is_empty_before_and_after():
    gc.collect()
    assert len(_locks._LOCKS) == 0
    yield
    gc.collect()
    assert len(_locks._LOCKS) == 0, "a lock was left behind"


async def _spin(n=5):
    for _ in range(n):
        await asyncio.sleep(0)


async def _worker(log, name, kind="document", record=A, steps=3):
    async with record_lock(kind, record):
        log.append(f"{name}+")
        await _spin(steps)
        log.append(f"{name}-")


def test_two_calls_on_one_record_run_one_after_the_other_first_come_first_served():
    async def main():
        log = []
        await asyncio.gather(*(_worker(log, n) for n in "abcd"))
        assert log == ["a+", "a-", "b+", "b-", "c+", "c-", "d+", "d-"]
    asyncio.run(main())


def test_the_case_of_a_guid_does_not_matter_and_an_int_id_equals_its_text():
    async def main():
        log = []
        await asyncio.gather(_worker(log, "a", record=A.upper()), _worker(log, "b", record=A.lower()))
        await asyncio.gather(_worker(log, "c", record=7), _worker(log, "d", record="7"))
        assert log == ["a+", "a-", "b+", "b-", "c+", "c-", "d+", "d-"]
    asyncio.run(main())


@pytest.mark.parametrize("other", [("document", "2"), ("invoice", "1")])
def test_another_record_or_another_kind_does_not_wait(other):
    async def main():
        log = []
        await asyncio.gather(_worker(log, "a", "document", "1"), _worker(log, "b", *other))
        assert log == ["a+", "b+", "a-", "b-"]
    asyncio.run(main())


def test_an_error_frees_the_lock_and_reaches_the_caller():
    async def main():
        async def fails():
            async with record_lock("document", A):
                await _spin()
                raise ValueError("refused")
        log = []
        one, two = await asyncio.gather(fails(), _worker(log, "b"), return_exceptions=True)
        assert isinstance(one, ValueError) and two is None and log == ["b+", "b-"]
    asyncio.run(main())


def test_a_cancelled_holder_frees_the_lock_for_a_call_that_arrives_later():
    async def main():
        log = []
        holder = asyncio.create_task(_worker(log, "a", steps=10_000))
        await _spin()
        assert log == ["a+"]
        holder.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder
        await asyncio.wait_for(_worker(log, "b"), 1)
        assert log == ["a+", "b+", "b-"]
    asyncio.run(main())


def test_a_cancelled_waiter_leaves_the_queue_and_never_enters():
    async def main():
        log = []
        holder = asyncio.create_task(_worker(log, "a", steps=20))
        await _spin(2)
        waiter = asyncio.create_task(_worker(log, "b"))
        third = asyncio.create_task(_worker(log, "c"))
        await _spin(2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await asyncio.wait_for(asyncio.gather(holder, third), 1)
        assert log == ["a+", "a-", "c+", "c-"]
    asyncio.run(main())


def test_holder_and_waiter_cancelled_together_leave_the_lock_free():
    async def main():
        log = []
        tasks = [asyncio.create_task(_worker(log, n, steps=10_000)) for n in "ab"]
        await _spin()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.wait_for(_worker(log, "c"), 1)
        assert log == ["a+", "c+", "c-"]
    asyncio.run(main())


@pytest.mark.parametrize("second", [("document", A), ("document", "2"), ("ticket", "1")])
def test_a_lock_inside_a_lock_is_refused_at_once_even_for_the_same_record(second):
    async def main():
        with pytest.raises(RuntimeError, match="one record lock at a time"):
            async with record_lock("document", A):
                async with asyncio.timeout(1):
                    async with record_lock(*second):
                        pytest.fail("entered")
        await asyncio.wait_for(_worker([], "after"), 1)  # and both are usable again
    asyncio.run(main())


def test_a_task_started_inside_the_block_is_refused_too():
    async def main():
        async with record_lock("document", A):
            with pytest.raises(RuntimeError, match="one record lock at a time"):
                await asyncio.wait_for(asyncio.gather(_worker([], "child", record="2")), 1)
    asyncio.run(main())


def test_the_two_calls_that_would_deadlock_with_nested_locks_both_end():
    async def main():
        async def crossed(first, then):
            async with record_lock("document", first):
                await _spin()
                async with record_lock("document", then):
                    pass
        async with asyncio.timeout(1):
            results = await asyncio.gather(crossed("1", "2"), crossed("2", "1"), return_exceptions=True)
        assert [type(r) for r in results] == [RuntimeError, RuntimeError]
    asyncio.run(main())


def test_one_after_the_other_in_the_same_task_is_fine():
    async def main():
        log = []
        await _worker(log, "a")
        await _worker(log, "b", "ticket", "1")
        assert log == ["a+", "a-", "b+", "b-"]
    asyncio.run(main())


def test_unused_locks_do_not_pile_up():
    async def main():
        for n in range(5000):
            async with record_lock("document", n):
                assert len(_locks._LOCKS) == 1
        assert len(_locks._LOCKS) == 0
        await asyncio.gather(*(_worker([], n, record=n) for n in range(500)))
        assert len(_locks._LOCKS) == 0
        await asyncio.gather(*(_worker([], n) for n in range(500)))  # 499 waiters on one record
        assert len(_locks._LOCKS) == 0
    asyncio.run(main())


def test_the_lock_stays_while_somebody_waits_so_a_third_call_joins_the_same_queue():
    async def main():
        log = []
        first = asyncio.create_task(_worker(log, "a", steps=4))
        await _spin(1)
        second = asyncio.create_task(_worker(log, "b", steps=8))
        await first
        gc.collect()
        assert len(_locks._LOCKS) == 1
        await _worker(log, "c")
        await second
        assert log == ["a+", "a-", "b+", "b-", "c+", "c-"]
    asyncio.run(main())


def test_a_lock_still_held_in_a_dead_loop_does_not_block_the_next_loop():
    dead = asyncio.new_event_loop()

    async def never_ends():
        async with record_lock("document", A):
            await asyncio.Event().wait()

    stuck = dead.create_task(never_ends())
    dead.call_soon(dead.stop)
    dead.run_forever()
    assert len(_locks._LOCKS) == 1 and not stuck.done()

    async def main():
        log = []
        await asyncio.wait_for(asyncio.gather(_worker(log, "a"), _worker(log, "b")), 1)
        assert log == ["a+", "a-", "b+", "b-"]
    asyncio.run(main())
    stuck.cancel()
    dead.run_until_complete(asyncio.gather(stuck, return_exceptions=True))
    dead.close()


def test_a_closed_loop_is_not_kept_alive_by_the_table():
    loop = asyncio.new_event_loop()
    seen = weakref.ref(loop)
    loop.run_until_complete(asyncio.wait_for(_worker([], "a"), 1))
    loop.close()
    del loop
    gc.collect()
    assert seen() is None


# --------------------------------------------------------------------------
# A holder that leaves with an unconfirmed write: the calls already waiting do not run
# --------------------------------------------------------------------------

from fastmcp.exceptions import ToolError  # noqa: E402

from gorelo_client import GoreloAPIError  # noqa: E402


def _unconfirmed(**extra):
    return GoreloAPIError("slow", status=None, op_key="POST /v1/time-entries", kind="timeout", write_unconfirmed=True, **extra)


def _plain():
    return GoreloAPIError("no", status=409, op_key="POST /v1/time-entries", kind="http")


async def _holder(log, error=None, name="a", steps=5):
    async with record_lock("document", A):
        log.append(f"{name}+")
        await _spin(steps)
        if error is not None:
            raise error


def _caused_by(err):
    try:
        raise ToolError("stopped") from err
    except ToolError as wrapped:
        return wrapped


def _in_a_group(err):
    return ExceptionGroup("group", [ValueError("x"), err])


@pytest.mark.parametrize(
    "make",
    [_unconfirmed, lambda: _caused_by(_unconfirmed()), lambda: _in_a_group(_unconfirmed())],
    ids=["the error", "its cause", "a member of a group"],
)
def test_the_waiters_of_an_unconfirmed_holder_fail_and_a_later_call_runs(make):
    async def main():
        log = []
        holder = asyncio.create_task(_holder(log, make()))
        await _spin(1)
        waiters = [asyncio.create_task(_worker(log, n)) for n in "bc"]
        await _spin(1)
        results = await asyncio.gather(holder, *waiters, return_exceptions=True)
        assert isinstance(results[0], BaseException) and log == ["a+"]  # neither waiter ran
        for err in results[1:]:
            assert isinstance(err, ToolError)
            assert str(err) == (
                "An earlier call on this record was not confirmed by Gorelo, so it may still be applied. Nothing was written by "
                "this call. First check the record with a read tool, then do only what is still missing."
            )
        await _worker(log, "d")  # a call that arrives later runs normally
        assert log == ["a+", "d+", "d-"]
    asyncio.run(main())


@pytest.mark.parametrize("error", [_plain, lambda: ValueError("refused"), lambda: _caused_by(_plain())], ids=["http", "value", "wrapped"])
def test_a_normal_error_of_the_holder_does_not_touch_the_waiters(error):
    async def main():
        log = []
        holder = asyncio.create_task(_holder(log, error()))
        await _spin(1)
        waiter = asyncio.create_task(_worker(log, "b"))
        results = await asyncio.gather(holder, waiter, return_exceptions=True)
        assert isinstance(results[0], Exception) and results[1] is None and log == ["a+", "b+", "b-"]
    asyncio.run(main())


def test_a_cancelled_holder_stops_the_calls_already_waiting_like_an_unconfirmed_write_and_a_later_call_runs():
    async def main():
        log = []
        holder = asyncio.create_task(_holder(log, steps=10_000))
        await _spin(1)
        waiters = [asyncio.create_task(_worker(log, n)) for n in "bc"]
        await _spin(1)
        holder.cancel()
        results = await asyncio.gather(holder, *waiters, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError) and log == ["a+"]  # neither waiter ran
        for err in results[1:]:
            assert isinstance(err, ToolError) and str(err) == _locks.UNCONFIRMED_WAITER_TEXT
        await asyncio.wait_for(_worker(log, "d"), 1)  # a call that arrives later runs normally
        assert log == ["a+", "d+", "d-"]
    asyncio.run(main())


def test_the_text_for_a_stopped_waiter_does_not_invite_a_repeat_of_the_call():
    text = _locks.UNCONFIRMED_WAITER_TEXT.lower()
    assert "repeat" not in text and "again" not in text and "retry" not in text
    assert text.index("check the record with a read tool") < text.index("do only what is still missing")


def test_an_unconfirmed_holder_with_no_waiter_leaves_nothing_behind_and_the_next_call_runs():
    async def main():
        log = []
        with pytest.raises(GoreloAPIError):
            await _holder(log, _unconfirmed())
        await _worker(log, "b")
        assert log == ["a+", "b+", "b-"]
    asyncio.run(main())


def test_a_waiter_that_fails_because_of_an_unconfirmed_holder_does_not_hold_anything():
    async def main():
        log = []
        holder = asyncio.create_task(_holder(log, _unconfirmed()))
        await _spin(1)
        waiter = asyncio.create_task(_worker(log, "b"))
        await asyncio.gather(holder, waiter, return_exceptions=True)
        assert not any(lock.locked() for lock in _locks._LOCKS.values())
        await asyncio.wait_for(_worker(log, "c"), 1)
    asyncio.run(main())


# --------------------------------------------------------------------------
# The wait for a record ends after LOCK_WAIT_SECONDS; the work inside the lock is never limited
# --------------------------------------------------------------------------


async def _slow_holder(log, release):
    async with record_lock("document", A):
        log.append("a+")
        await release.wait()
        log.append("a-")


def test_the_wait_ends_with_a_plain_error_and_the_holder_is_not_touched(monkeypatch):
    monkeypatch.setattr(_locks, "LOCK_WAIT_SECONDS", 0.05)

    async def main():
        log = []
        release = asyncio.Event()
        holder = asyncio.create_task(_slow_holder(log, release))
        await _spin(1)
        with pytest.raises(ToolError) as caught:
            await _worker(log, "b")
        assert str(caught.value) == (
            "Another call on this record is still running. Nothing was written by this call. Try again later."
        )
        assert log == ["a+"] and not holder.done()  # the holder is still working
        release.set()
        await holder
        assert log == ["a+", "a-"]
    asyncio.run(main())


def test_the_work_inside_the_lock_may_take_longer_than_the_wait_limit(monkeypatch):
    monkeypatch.setattr(_locks, "LOCK_WAIT_SECONDS", 0.05)

    async def main():
        async with record_lock("document", A):
            await asyncio.sleep(0.2)
        await _worker([], "after")
    asyncio.run(main())


def test_the_default_wait_limit_is_120_seconds():
    assert _locks.LOCK_WAIT_SECONDS == 120


def test_a_waiter_that_times_out_frees_its_place_so_the_next_one_still_runs(monkeypatch):
    monkeypatch.setattr(_locks, "LOCK_WAIT_SECONDS", 0.05)

    async def main():
        log = []
        holder = asyncio.create_task(_slow_holder(log, asyncio.Event()))
        await _spin(1)
        late = asyncio.create_task(_worker(log, "b"))
        await asyncio.gather(late, return_exceptions=True)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        await asyncio.wait_for(_worker(log, "c"), 1)
        assert log == ["a+", "c+", "c-"]
    asyncio.run(main())
