# Tests of what happens to a subscription when renewing it fails, against dummy
# BACnet devices on the local machine, with no mocks between BacnetClient and
# BACpypes3.
#
# Renewals are made to fail in two ways:
# - the device goes away, so the renewal gets no response
# - the renewal reaches the device, which extends the subscription, but the client
#   sees it fail, as if the acknowledgement was lost
#
# Dummy devices do not send an IAm when they start (BAC0 #584), so the restart an
# IAm would trigger is done by calling _start_subscriptions_from_state directly.
import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from BAC0 import start
from bacpypes3.apdu import AbortPDU, AbortReason
from bacpypes3.primitivedata import PropertyIdentifier
from bacpypes3.service.cov import SubscriptionContextManager

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.device_subscription import DeviceSubscription
from fastcs_bacnet.core.BAC0.object_subscription import (
    ObjectSubscription,
    SubscriptionStatus,
)
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from tests.conftest import (
    BACNET_SERVER_IP,
    DeviceData,
    ObjectData,
    create_bacnet_server,
)
from tests.dummy.BAC0.device import Device

OBJECT_NAME = "OBJ"
DEVICE_ID = 600
# Renewals are sent 2 s before a subscription expires, so this renews every 3 s
LIFETIME = 5


@dataclass
class Setup:
    """A client subscribed to one object on a dummy device"""

    port: int
    server: Device
    client: BacnetClient
    subscription: ObjectSubscription
    device: DeviceSubscription
    # Values of the object received by the subscription's callbacks
    deliveries: list[float] = field(default_factory=list)
    # Calls to _on_failed_subscription, True for the first attempt
    failures: list[bool] = field(default_factory=list)

    @property
    def contexts(self) -> dict:
        """Subscriptions BACpypes3 is holding open, by address and process id"""
        return self.client._bacnet_client.this_application.app._cov_contexts  # type: ignore[attr-defined]


def make_server(port: int) -> Device:
    return create_bacnet_server(
        DeviceData(
            "Device",
            BACNET_SERVER_IP,
            port,
            DEVICE_ID,
            [ObjectData("analog-output", 1, 1.0, OBJECT_NAME)],
        )
    )


async def wait_until(condition: Callable[[], bool], timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"Timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.05)


async def deliveries_of(setup: Setup, value: float, wait: float = 0.5) -> int:
    """Set the object's value on the device, and count how often it is delivered"""
    setup.deliveries.clear()
    setup.server._bac0_device[OBJECT_NAME].presentValue = value  # type: ignore[index]
    await asyncio.sleep(wait)
    return setup.deliveries.count(value)


async def restart_as_on_iam(setup: Setup):
    await setup.device._start_subscriptions_from_state(SubscriptionStatus.INACTIVE)
    await wait_until(
        lambda: setup.subscription.get_status() == SubscriptionStatus.ACTIVE,
        5,
        "the subscription to restart",
    )


@pytest.fixture
async def setup(
    unused_tcp_port_factory, bac0_config_reduce_apdu_retries: Path
) -> AsyncGenerator[Setup]:
    port = unused_tcp_port_factory()
    subscription_id = SubscriptionID(
        IPv4SocketAddress(BACNET_SERVER_IP, port, DEVICE_ID),
        ObjectIdentifier("analog-output", 1),
    )
    server = make_server(port)

    # No APDU retries, so a request to a missing device fails after one timeout
    async with start(
        ip=BACNET_SERVER_IP, json_file=str(bac0_config_reduce_apdu_retries)
    ) as bac0:
        client = BacnetClient(
            bac0,
            initial_subscriptions=[subscription_id],
            subscription_lifetime=LIFETIME,
            initial_update_timeout=5,
        )
        (device,) = client.get_devices()
        setup = Setup(
            port, server, client, client.get_subscription(subscription_id), device
        )

        def record(identifier, value):
            if identifier == PropertyIdentifier.presentValue:
                setup.deliveries.append(float(value))

        setup.subscription.cov_callback_holder.add(record)

        on_failed = setup.subscription._on_failed_subscription

        def record_failure(first_attempt: bool):
            setup.failures.append(first_attempt)
            on_failed(first_attempt)

        setup.subscription._on_failed_subscription = record_failure  # type: ignore[method-assign]

        yield setup

        await setup.server.disconnect()


@pytest.fixture
def lose_renewal_acknowledgement(monkeypatch) -> Callable[[float], None]:
    """Make the next renewal reach the device but appear to fail

    Call the returned function to arm it, with how long the failure takes to be
    reported. BACpypes3 raises before scheduling the next renewal, so this does
    the same."""
    original = SubscriptionContextManager.refresh_subscription
    report_after: list[float] = []

    async def refresh_subscription(self):
        await original(self)
        if report_after:
            delay = report_after.pop()
            if self.refresh_subscription_handle:
                self.refresh_subscription_handle.cancel()
            await asyncio.sleep(delay)
            raise AbortPDU(reason=AbortReason.noResponse)

    monkeypatch.setattr(
        SubscriptionContextManager, "refresh_subscription", refresh_subscription
    )
    return report_after.append


async def start_and_check(setup: Setup):
    await setup.client.start_subscriptions()
    assert setup.subscription.get_status() == SubscriptionStatus.ACTIVE
    assert await deliveries_of(setup, 2.0) == 1


async def wait_for_renewal_failure(setup: Setup):
    await wait_until(
        lambda: False in setup.failures, 3 * LIFETIME, "the renewal to fail"
    )
    setup.failures.clear()


async def test_failed_renewals_do_not_leave_old_subscriptions(setup: Setup):
    await start_and_check(setup)
    tasks_when_started = len(asyncio.all_tasks())

    for _ in range(2):
        # The device goes away, then comes back with no subscriptions
        await setup.server.disconnect()
        await wait_for_renewal_failure(setup)
        setup.server = make_server(setup.port)
        # A device sends its IAm once it is running, which takes a moment
        await asyncio.sleep(1)
        await restart_as_on_iam(setup)

        # Only the new subscription is open
        assert len(setup.contexts) == 1
        assert await deliveries_of(setup, 3.0) == 1

    # No tasks are left behind by the old subscriptions
    await asyncio.sleep(0.5)
    assert len(asyncio.all_tasks()) <= tasks_when_started


async def test_lost_renewal_acknowledgement_does_not_duplicate_updates(
    setup: Setup, lose_renewal_acknowledgement
):
    await start_and_check(setup)

    # A lost acknowledgement is only reported once the request times out
    lose_renewal_acknowledgement(1.0)
    await wait_for_renewal_failure(setup)
    await restart_as_on_iam(setup)

    # The device still holds the old subscription, which it accepted, but only
    # the new one is open, so each update arrives once
    assert len(setup.contexts) == 1
    assert await deliveries_of(setup, 3.0) == 1


async def test_failed_renewal_is_not_hidden_by_later_notifications(
    setup: Setup, lose_renewal_acknowledgement
):
    await start_and_check(setup)

    lose_renewal_acknowledgement(1.0)
    await wait_for_renewal_failure(setup)

    # The device still sends notifications for the subscription it accepted. If
    # they were delivered they would set the status back to active, although
    # nothing will renew it, so the value would silently stop updating once the
    # device lets it expire.
    assert await deliveries_of(setup, 3.0) == 0
    assert setup.subscription.get_status() == SubscriptionStatus.INACTIVE


async def test_unexpected_exception_marks_subscription_failed(
    setup: Setup, monkeypatch
):
    async def refresh_subscription(self):
        raise ValueError("not a BACnet error")

    monkeypatch.setattr(
        SubscriptionContextManager, "refresh_subscription", refresh_subscription
    )

    await setup.client.start_subscriptions()

    assert setup.failures == [True]
    assert setup.subscription.get_status() == SubscriptionStatus.INACTIVE
