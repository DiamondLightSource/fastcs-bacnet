# Tests for ObjectSubscription, without a BACnet network.
#
# BAC0's COVSubscription is replaced by a fake that either fails or makes the
# subscription, adding its context to the app as BACpypes3 does.
import asyncio
import itertools
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason

from fastcs_bacnet.core.BAC0 import object_subscription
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

# Longer than _decorate_resubscribe's polling interval
SETTLE_TIME = 0.5


class FakeContext:
    """Stands in for BACpypes3's SubscriptionContextManager"""

    def __init__(self) -> None:
        self.refresh_fails = False

    async def refresh_subscription(self):
        if self.refresh_fails:
            raise AbortPDU(reason=AbortReason.noResponse)


class FakeCovSubscription:
    """Stands in for BAC0's COVSubscription

    If the device accepts, its context is added to the app until it is cancelled.
    Otherwise run() raises before adding it, as BACpypes3 does."""

    process_identifiers = itertools.count()
    device_accepts = True

    def __init__(self, address, BAC0App, **_):  # noqa: N803 - BAC0's name
        self.address = address
        self.process_identifier = next(self.process_identifiers)
        self.contexts = BAC0App.this_application.app._cov_contexts
        self.task: asyncio.Task | None = None

    async def run(self):
        if not self.device_accepts:
            raise AbortPDU(reason=AbortReason.noResponse)

        key = (self.address, self.process_identifier)
        self.contexts[key] = FakeContext()
        try:
            await asyncio.Event().wait()
        finally:
            del self.contexts[key]


@pytest.fixture
def fake_cov_subscription() -> Iterator[type[FakeCovSubscription]]:
    with patch.object(object_subscription, "COVSubscription", FakeCovSubscription):
        FakeCovSubscription.device_accepts = True
        yield FakeCovSubscription


def make_subscription(failed_callback=None) -> ObjectSubscription:
    bacnet_client = SimpleNamespace(
        this_application=SimpleNamespace(app=SimpleNamespace(_cov_contexts={}))
    )
    return ObjectSubscription(
        bacnet_client,  # type: ignore[arg-type]
        SUBSCRIPTION_ID,
        failed_subscription_callback=failed_callback,
    )


# Taken from the method itself, so renaming it breaks this module rather than
# leaving decorate_tasks() matching nothing
DECORATE_RESUBSCRIBE_CODE = ObjectSubscription._decorate_resubscribe.__code__


def decorate_tasks() -> list[asyncio.Task]:
    """Tasks still waiting to decorate a subscription"""
    return [
        task
        for task in asyncio.all_tasks()
        if getattr(task.get_coro(), "cr_code", None) is DECORATE_RESUBSCRIBE_CODE
    ]


async def test_failed_subscriptions_leave_no_polling_tasks(fake_cov_subscription):
    fake_cov_subscription.device_accepts = False
    subscription = make_subscription()

    # The first attempt, then retries e.g. after IAms
    for state in [SubscriptionStatus.NOT_STARTED] + [SubscriptionStatus.INACTIVE] * 4:
        assert subscription.start_subscription_with_state(state)
        # Shows decorate_tasks() finds them, so the check below means something
        assert decorate_tasks()
        await asyncio.sleep(SETTLE_TIME / 5)

    await asyncio.sleep(SETTLE_TIME)

    assert subscription.get_status() == SubscriptionStatus.INACTIVE
    assert decorate_tasks() == []


async def test_resubscription_failure_is_reported(fake_cov_subscription):
    failed_callback = MagicMock()
    subscription = make_subscription(failed_callback)
    assert subscription.start_subscription_with_state(SubscriptionStatus.NOT_STARTED)
    assert len(decorate_tasks()) == 1
    await asyncio.sleep(SETTLE_TIME)

    # The subscription was made, so its refresh has been decorated
    assert decorate_tasks() == []
    (context,) = subscription._bacnet_client.this_application.app._cov_contexts.values()
    context.refresh_fails = True
    await context.refresh_subscription()

    assert subscription.get_status() == SubscriptionStatus.INACTIVE
    failed_callback.assert_called_once_with(False)

    assert subscription._subscription_object is not None
    run_task = subscription._subscription_object.task
    assert run_task is not None
    run_task.cancel()
    await asyncio.gather(run_task, return_exceptions=True)
