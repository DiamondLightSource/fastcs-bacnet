# Tests for CovCallbackHolder
import asyncio

import pytest

from fastcs_bacnet.core.BAC0.callback_holder import CovCallbackHolder, NotCallableError
from tests.conftest import PRESENT_VALUE

# Far longer than running these callbacks takes, so a callback left waiting
# fails the test rather than hanging it
RUN_TIMEOUT = 5.0


class CallbackError(Exception):
    pass


async def test_failing_callbacks_do_not_affect_the_others(loguru_caplog):
    holder = CovCallbackHolder()
    calls: list[str] = []

    def failing_sync(*_):
        raise CallbackError("sync")

    def working_sync(identifier, value):
        calls.append(f"sync {identifier} {value}")

    async def failing_async(*_):
        raise CallbackError("async")

    async def slow_async(identifier, value):
        # Still running when failing_async raises, so would be cancelled if a
        # failure stopped the others
        await asyncio.sleep(0.1)
        calls.append(f"async {identifier} {value}")

    for callback in [failing_sync, working_sync, failing_async, slow_async]:
        holder.add(callback)

    await asyncio.wait_for(holder.run_callbacks(PRESENT_VALUE, 1.5), RUN_TIMEOUT)

    assert sorted(calls) == ["async present-value 1.5", "sync present-value 1.5"]
    assert "Error raised in CoV sync callback" in loguru_caplog.text
    assert "Error raised in CoV async callback" in loguru_caplog.text


async def test_async_callbacks_run_concurrently():
    holder = CovCallbackHolder()
    started = asyncio.Event()

    async def waits_for_the_other(*_):
        await asyncio.wait_for(started.wait(), 1)

    async def starts(*_):
        started.set()

    # Run in turn, the first would time out waiting for the second
    holder.add(waits_for_the_other)
    holder.add(starts)

    await asyncio.wait_for(holder.run_callbacks(PRESENT_VALUE, 1.0), RUN_TIMEOUT)


async def test_cancelling_run_callbacks_cancels_the_callbacks():
    holder = CovCallbackHolder()
    cancelled = asyncio.Event()

    async def never_finishes(*_):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    holder.add(never_finishes)
    task = asyncio.create_task(holder.run_callbacks(PRESENT_VALUE, 1.0))
    await asyncio.sleep(0.05)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(RUN_TIMEOUT):
            await task
    assert cancelled.is_set()


class FatalError(BaseException):
    """Not an Exception, like KeyboardInterrupt and SystemExit"""


async def test_errors_that_are_not_exceptions_are_not_caught():
    holder = CovCallbackHolder()

    def fatal(*_):
        raise FatalError()

    holder.add(fatal)

    with pytest.raises(FatalError):
        await asyncio.wait_for(holder.run_callbacks(PRESENT_VALUE, 1.0), RUN_TIMEOUT)


def test_adding_something_not_callable_is_refused():
    holder = CovCallbackHolder()

    with pytest.raises(NotCallableError):
        holder.add(42)  # type: ignore[arg-type]
