# Tests for ObjectSubscription, without a BACnet network.
#
# BACpypes3's change_of_value() is replaced by a fake that either fails or opens a
# fake subscription, recording which subscriptions are open.
import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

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
        self.refresh_fails = False
        self.values: asyncio.Queue = asyncio.Queue()

    async def refresh_subscription(self):
        if self.refresh_fails:
            raise AbortPDU(reason=AbortReason.noResponse)

    async def get_value(self):
        return await self.values.get()


class FakeApp:
    """Stands in for the BACpypes3 application's change_of_value()"""

    def __init__(self) -> None:
        self.device_accepts = True
        self.open: list[FakeContext] = []

    @asynccontextmanager
    async def change_of_value(self, *args, **kwargs) -> AsyncGenerator[FakeContext]:
        if not self.device_accepts:
            raise AbortPDU(reason=AbortReason.noResponse)
        context = FakeContext()
        self.open.append(context)
        try:
            yield context
        finally:
            self.open.remove(context)


def make_subscription(app: FakeApp, failed_callback=None) -> ObjectSubscription:
    bacnet_client = SimpleNamespace(this_application=SimpleNamespace(app=app))
    return ObjectSubscription(
        bacnet_client,  # type: ignore[arg-type]
        SUBSCRIPTION_ID,
        failed_subscription_callback=failed_callback,
    )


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
    app.device_accepts = False
    failed_callback = MagicMock()
    subscription = make_subscription(app, failed_callback)

    # The first attempt, then retries e.g. after IAms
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
    context.refresh_fails = True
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
    app.device_accepts = True
    assert subscription.start_subscription_with_state(SubscriptionStatus.INACTIVE)
    await settle()
    assert len(app.open) == 1

    for task in run_tasks():
        task.cancel()
    await settle()
