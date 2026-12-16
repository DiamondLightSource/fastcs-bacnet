# Tests of what happens to a subscription when making or renewing it fails,
# against dummy BACnet devices on the local machine, with no mocks between
# BacnetClient and BACpypes3.
#
# Renewals are made to fail in two ways:
# - the device goes away, so the renewal gets no response
# - the renewal reaches the device, which extends the subscription, but the client
#   sees it fail, as if the acknowledgement was lost
#
# Dummy devices do not send an I-Am when they start (BAC0 #584), so the restart an
# I-Am would trigger is done by calling _start_subscriptions_from_state directly,
# or the test makes the device send one.
import asyncio
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason
from bacpypes3.pdu import Address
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
    bac0_client,
    create_bacnet_server,
)
from tests.dummy_device import DummyDevice

OBJECT_NAME = "OBJ"
DEVICE_ID = 600
# Renewals are sent 2 s before a subscription expires, so this renews every 3 s
LIFETIME = 5
# Long enough that a subscription is not renewed during a test
LONG_LIFETIME = 3600
# The port BAC0 gives the client by default
CLIENT_PORT = 47808
# How long the client waits for an object's first update when subscribing
INITIAL_UPDATE_TIMEOUT = 5
# Longer than (re)starting the subscription can take, so a test fails rather
# than hangs
START_TIMEOUT = 3 * INITIAL_UPDATE_TIMEOUT


@dataclass
class Setup:
    """A client subscribed to one object on a dummy device"""

    port: int
    server: DummyDevice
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
        return self.client._bac0.this_application.app._cov_contexts  # type: ignore[attr-defined]


def make_server(port: int) -> DummyDevice:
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
    setup.server.set_value(OBJECT_NAME, value)
    await asyncio.sleep(wait)
    return setup.deliveries.count(value)


async def restart_as_on_iam(setup: Setup):
    await asyncio.wait_for(
        setup.device._start_subscriptions_from_state(SubscriptionStatus.INACTIVE),
        START_TIMEOUT,
    )
    await wait_until(
        lambda: setup.subscription.get_status() == SubscriptionStatus.ACTIVE,
        5,
        "the subscription to restart",
    )


def send_iam(setup: Setup):
    """Make the device send an I-Am to the client, as a device does when it starts"""
    setup.server.bac0.this_application.app.i_am(  # type: ignore[attr-defined]
        Address(f"{BACNET_SERVER_IP}:{CLIENT_PORT}")
    )


@pytest.fixture
def lifetime() -> int:
    """The subscription's lifetime, which a test can parametrize to change"""
    return LIFETIME


@pytest.fixture
async def setup(
    unused_tcp_port_factory, bac0_config_reduce_apdu_retries: Path, lifetime: int
) -> AsyncGenerator[Setup]:
    port = unused_tcp_port_factory()
    subscription_id = SubscriptionID(
        IPv4SocketAddress(BACNET_SERVER_IP, port, DEVICE_ID),
        ObjectIdentifier("analog-output", 1),
    )
    server = make_server(port)

    # No APDU retries, so a request to a missing device fails after one timeout
    async with bac0_client(
        ip=BACNET_SERVER_IP, json_file=str(bac0_config_reduce_apdu_retries)
    ) as bac0:
        client = BacnetClient(
            bac0,
            initial_subscriptions=[subscription_id],
            ip_mapping={},
            subscription_lifetime=lifetime,
            initial_update_timeout=INITIAL_UPDATE_TIMEOUT,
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

        def record_failure(first_attempt: bool, error: BaseException | None = None):
            setup.failures.append(first_attempt)
            on_failed(first_attempt, error)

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
    await asyncio.wait_for(setup.client.start_subscriptions(), START_TIMEOUT)
    assert setup.subscription.get_status() == SubscriptionStatus.ACTIVE
    assert await deliveries_of(setup, 2.0) == 1


async def wait_for_renewal_failure(setup: Setup):
    await wait_until(
        lambda: False in setup.failures, 3 * LIFETIME, "the renewal to fail"
    )
    setup.failures.clear()


async def test_subscribing_to_a_missing_device_is_no_response(
    unused_tcp_port_factory,
    bac0_config_reduce_apdu_retries: Path,
    loguru_caplog: pytest.LogCaptureFixture,
):
    """BACpypes3 reports a device that is not there as not responding, which is
    logged in one line, without a traceback, as it is expected"""
    missing = SubscriptionID(
        IPv4SocketAddress(BACNET_SERVER_IP, unused_tcp_port_factory(), DEVICE_ID),
        ObjectIdentifier("analog-output", 1),
    )

    async with bac0_client(
        ip=BACNET_SERVER_IP, json_file=str(bac0_config_reduce_apdu_retries)
    ) as bac0:
        client = BacnetClient(
            bac0,
            initial_subscriptions=[missing],
            ip_mapping={},
            initial_update_timeout=INITIAL_UPDATE_TIMEOUT,
        )
        await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

        assert client.get_subscription(missing).not_responding_reason() == (
            "no response"
        )

    assert f"Subscription to {missing} failed: no response" in loguru_caplog.text
    assert "Traceback" not in loguru_caplog.text


async def test_failed_renewals_do_not_leave_old_subscriptions(setup: Setup):
    await start_and_check(setup)
    tasks_when_started = len(asyncio.all_tasks())

    for _ in range(2):
        # The device goes away, then comes back with no subscriptions
        await setup.server.disconnect()
        await wait_for_renewal_failure(setup)
        setup.server = make_server(setup.port)
        # A device sends its I-Am once it is running, which takes a moment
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

    await asyncio.wait_for(setup.client.start_subscriptions(), START_TIMEOUT)

    assert setup.failures == [True]
    assert setup.subscription.get_status() == SubscriptionStatus.INACTIVE


@pytest.mark.parametrize("lifetime", [LONG_LIFETIME])
async def test_iam_from_restarted_device_renews_active_subscriptions(
    setup: Setup, loguru_caplog: pytest.LogCaptureFixture
):
    await start_and_check(setup)

    # The device restarts between renewals, losing its subscriptions. Nothing is
    # sent to it, so the subscription still looks active.
    await setup.server.disconnect()
    setup.server = make_server(setup.port)
    await asyncio.sleep(1)
    assert await deliveries_of(setup, 3.0) == 0
    assert setup.subscription.get_status() == SubscriptionStatus.ACTIVE

    # Its I-Am renews the subscription, so the device has it again and sends the
    # current value
    setup.deliveries.clear()
    send_iam(setup)
    await wait_until(lambda: 3.0 in setup.deliveries, 5, "the current value")
    assert len(setup.contexts) == 1
    assert await deliveries_of(setup, 4.0) == 1
    assert (
        f"Received I-Am from device {BACNET_SERVER_IP}:{setup.port}"
        in loguru_caplog.text
    )


async def test_iam_renewal_keeps_one_renewal_schedule(setup: Setup):
    """Renewing on an I-Am reschedules the next renewal, rather than adding a
    second chain of renewals, from a device that kept its subscriptions"""
    renewals: list[float] = []
    await start_and_check(setup)
    (context,) = setup.contexts.values()
    wrapped = context.refresh_subscription

    async def counting_refresh_subscription():
        renewals.append(time.monotonic())
        return await wrapped()

    context.refresh_subscription = counting_refresh_subscription

    # About 1.5 s after subscribing, so half way to the first scheduled renewal
    await asyncio.sleep(1)
    send_iam(setup)
    await wait_until(lambda: len(renewals) == 1, 1, "the renewal on the I-Am")

    # Renewals continue every 3 s from the one on the I-Am: at 3 s and 6 s. The
    # one that was scheduled is not also sent, so does not start a second chain.
    await asyncio.sleep(7)
    assert len(renewals) == 3
    assert len(setup.contexts) == 1
    assert await deliveries_of(setup, 3.0) == 1
