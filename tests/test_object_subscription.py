# Tests for ObjectSubscription, without a BACnet network.
#
# BACpypes3's change_of_value() is replaced by a fake that either fails or opens a
# fake subscription, recording which subscriptions are open.
import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason
from bacpypes3.primitivedata import PropertyIdentifier

from fastcs_bacnet.core.BAC0.object_subscription import (
    ObjectSubscription,
    SubscriptionStatus,
)
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)

SUBSCRIPTION_ID = SubscriptionID(
    IPv4SocketAddress("10.0.0.1", 47808, 1), ObjectIdentifier("analog-input", 0)
)

# Taken from the method itself, so renaming it breaks this module rather than
# leaving run_tasks() matching nothing
RUN_CODE = ObjectSubscription._run.__code__


class FakeContext:
    """Stands in for BACpypes3's SubscriptionContextManager"""

    def __init__(self) -> None:
        # Raised by renewing the subscription, if set
        self.refresh_error: BaseException | None = None
        self.values: asyncio.Queue = asyncio.Queue()

    async def refresh_subscription(self):
        if self.refresh_error is not None:
            raise self.refresh_error

    async def get_value(self):
        # An exception put in the queue is raised, as a failure to get a value
        value = await self.values.get()
        if isinstance(value, BaseException):
            raise value
        return value


class FakeApp:
    """Stands in for the BACpypes3 application's change_of_value()"""

    def __init__(self) -> None:
        # Raised by making the subscription, if set
        self.start_error: BaseException | None = None
        self.open: list[FakeContext] = []

    @asynccontextmanager
    async def change_of_value(self, *args, **kwargs) -> AsyncGenerator[FakeContext]:
        if self.start_error is not None:
            raise self.start_error
        context = FakeContext()
        self.open.append(context)
        try:
            yield context
        finally:
            self.open.remove(context)


def make_subscription(app: FakeApp, failed_callback=None) -> ObjectSubscription:
    """An ObjectSubscription on app, calling failed_callback (with whether it was
    the first attempt) when it fails"""
    bacnet_client = SimpleNamespace(this_application=SimpleNamespace(app=app))
    subscription = ObjectSubscription(
        bacnet_client,  # type: ignore[arg-type]
        SUBSCRIPTION_ID,
    )

    if failed_callback is not None:
        on_failed_subscription = subscription._on_failed_subscription

        def report_failure(first_attempt: bool, error: BaseException | None = None):
            on_failed_subscription(first_attempt, error)
            failed_callback(first_attempt)

        subscription._on_failed_subscription = report_failure  # type: ignore[method-assign]

    return subscription


def run_tasks() -> list[asyncio.Task]:
    """Tasks holding a subscription open, or trying to"""
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "cr_code", None) is RUN_CODE
    ]


async def settle():
    """Let tasks that are ready run to their next wait"""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_failed_subscriptions_leave_no_tasks():
    app = FakeApp()
    app.start_error = AbortPDU(reason=AbortReason.noResponse)
    failed_callback = MagicMock()
    subscription = make_subscription(app, failed_callback)

    # The first attempt, then retries e.g. after I-Ams
    for state in [SubscriptionStatus.NOT_STARTED] + [SubscriptionStatus.INACTIVE] * 4:
        assert subscription.start_subscription_with_state(state)
        # Shows run_tasks() finds them, so the check below means something
        assert run_tasks()
        await settle()

    assert subscription.get_status() == SubscriptionStatus.INACTIVE
    assert failed_callback.call_args_list == [((True,),)] * 5
    assert run_tasks() == []


async def test_updates_run_the_callbacks():
    app = FakeApp()
    subscription = make_subscription(app)
    received = []
    subscription.cov_callback_holder.add(lambda *update: received.append(update))
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.values.put_nowait((PropertyIdentifier.presentValue, 1.5))
    await settle()

    assert received == [(PropertyIdentifier.presentValue, 1.5)]
    assert subscription.get_status() == SubscriptionStatus.ACTIVE


async def test_updates_are_handled_in_order():
    app = FakeApp()
    subscription = make_subscription(app)
    handled = []

    async def slow_for_first_value(identifier, value):
        # Handling the first update takes longer than the second
        await asyncio.sleep(0.1 if value == 1 else 0)
        handled.append(value)

    subscription.cov_callback_holder.add(slow_for_first_value)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.values.put_nowait((PropertyIdentifier.presentValue, 1))
    context.values.put_nowait((PropertyIdentifier.presentValue, 2))
    await asyncio.sleep(0.3)

    # The older value is not handled after the newer one
    assert handled == [1, 2]

    for task in run_tasks():
        task.cancel()
    await settle()


async def test_failed_renewal_closes_the_subscription():
    app = FakeApp()
    failed_callback = MagicMock()
    subscription = make_subscription(app, failed_callback)
    received = []
    subscription.cov_callback_holder.add(lambda *update: received.append(update))
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    # BACpypes3 calls refresh_subscription to renew the subscription
    (context,) = app.open
    context.refresh_error = AbortPDU(reason=AbortReason.noResponse)
    await context.refresh_subscription()
    await settle()

    assert subscription.get_status() == SubscriptionStatus.INACTIVE
    failed_callback.assert_called_once_with(False)
    # Closed, so a late update can neither be delivered nor make it active again
    assert app.open == []
    assert run_tasks() == []
    context.values.put_nowait((PropertyIdentifier.presentValue, 2.5))
    await settle()
    assert received == []
    assert subscription.get_status() == SubscriptionStatus.INACTIVE

    # It can be started again
    app.start_error = None
    assert subscription.start_subscription_with_state(SubscriptionStatus.INACTIVE)
    await settle()
    assert len(app.open) == 1

    for task in run_tasks():
        task.cancel()
    await settle()


class FatalError(BaseException):
    """Not an Exception, like KeyboardInterrupt and SystemExit"""


async def test_errors_that_are_not_exceptions_are_not_caught_when_starting():
    app = FakeApp()
    app.start_error = FatalError()
    failed_callback = MagicMock()
    subscription = make_subscription(app, failed_callback)

    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    # It ends the task, rather than being reported as a failed subscription
    assert subscription._run_task is not None
    assert isinstance(subscription._run_task.exception(), FatalError)
    failed_callback.assert_not_called()


async def test_errors_that_are_not_exceptions_are_not_caught_when_renewing():
    app = FakeApp()
    failed_callback = MagicMock()
    subscription = make_subscription(app, failed_callback)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.refresh_error = FatalError()
    with pytest.raises(FatalError):
        await context.refresh_subscription()

    failed_callback.assert_not_called()

    for task in run_tasks():
        task.cancel()
    await settle()


async def test_failure_after_subscribing_is_reported_as_such():
    app = FakeApp()
    failed_callback = MagicMock()
    subscription = make_subscription(app, failed_callback)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.values.put_nowait(ValueError("bad value"))
    await settle()

    assert subscription.get_status() == SubscriptionStatus.INACTIVE
    # Not reported as a renewal failure, as no renewal was involved
    assert subscription.not_responding_reason() == "failed (ValueError: bad value)"
    failed_callback.assert_called_once_with(False)
    assert app.open == []


async def test_failure_after_a_restart_does_not_report_an_earlier_renewal_error(
    loguru_caplog: pytest.LogCaptureFixture,
):
    app = FakeApp()
    subscription = make_subscription(app)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.refresh_error = AbortPDU(reason=AbortReason.noResponse)
    await context.refresh_subscription()
    await settle()

    # Restarted after the failed renewal, it then fails for another reason
    assert subscription.start_subscription_with_state(SubscriptionStatus.INACTIVE)
    await settle()
    (context,) = app.open
    context.values.put_nowait(ValueError("bad value"))
    await settle()

    last_message = loguru_caplog.records[-1].getMessage().splitlines()[0]
    assert "ValueError: bad value" in last_message
    assert "AbortPDU" not in last_message


# How SUBSCRIPTION_ID appears in log messages
SUBSCRIPTION_NAME = "analog-input,0 on device 1 at 10.0.0.1:47808"


async def test_bacnet_error_starting_is_one_warning(
    loguru_caplog: pytest.LogCaptureFixture,
):
    """A device not responding, refusing or aborting is expected, so is reported
    in one line, without a traceback"""
    app = FakeApp()
    app.start_error = AbortPDU(reason=AbortReason.noResponse)
    subscription = make_subscription(app)

    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    messages = [record.getMessage() for record in loguru_caplog.records]
    assert messages == [f"Subscription to {SUBSCRIPTION_NAME} failed: no response"]
    assert "Traceback" not in loguru_caplog.text


async def test_unexpected_exception_starting_is_logged_with_its_traceback(
    loguru_caplog: pytest.LogCaptureFixture,
):
    app = FakeApp()
    app.start_error = ValueError("bad request")
    subscription = make_subscription(app)

    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    # One entry, an error with the traceback after its first line
    (record,) = loguru_caplog.records
    assert record.levelname == "ERROR"
    assert record.getMessage().splitlines()[0] == (
        f"Subscription to {SUBSCRIPTION_NAME} failed: failed (ValueError: bad request)"
    )
    assert "Traceback" in loguru_caplog.text
    assert "ValueError: bad request" in loguru_caplog.text


async def test_bacnet_error_renewing_is_one_warning(
    loguru_caplog: pytest.LogCaptureFixture,
):
    app = FakeApp()
    subscription = make_subscription(app)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.refresh_error = AbortPDU(reason=AbortReason.noResponse)
    await context.refresh_subscription()
    await settle()

    messages = [record.getMessage() for record in loguru_caplog.records]
    assert (
        f"Resubscription to {SUBSCRIPTION_NAME} failed: renewal failed "
        "(AbortPDU: no-response)"
    ) in messages
    assert "Traceback" not in loguru_caplog.text
    assert subscription.get_status() == SubscriptionStatus.INACTIVE


async def test_failure_after_subscribing_is_not_logged_as_a_resubscription(
    loguru_caplog: pytest.LogCaptureFixture,
):
    app = FakeApp()
    subscription = make_subscription(app)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    (context,) = app.open
    context.values.put_nowait(ValueError("bad value"))
    await settle()

    # An error, with the traceback after its first line
    record = loguru_caplog.records[-1]
    assert record.levelname == "ERROR"
    assert record.getMessage().splitlines()[0] == (
        f"Subscription to {SUBSCRIPTION_NAME} ended: failed (ValueError: bad value)"
    )


async def test_failure_after_subscribing_ends_the_wait_for_the_first_update():
    app = FakeApp()
    subscription = make_subscription(app)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    await settle()

    # It fails before sending any update
    (context,) = app.open
    context.values.put_nowait(ValueError("bad value"))

    # Far longer than failing takes, so waiting for it all fails the test
    assert await subscription.wait_for_first_response(timeout=5)
    assert subscription.get_status() == SubscriptionStatus.INACTIVE
