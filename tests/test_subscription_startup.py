# Tests for how subscriptions are started, without a BACnet network.
#
# Each subscription's network calls are replaced by a scripted behaviour, so these
# tests check the ordering and timeout logic in DeviceSubscription, BacnetClient and
# ObjectSubscription.
import asyncio
from collections.abc import Iterator
from unittest.mock import MagicMock, patch

import pytest
from bacpypes3.apdu import AbortPDU, AbortReason, RejectPDU, RejectReason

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

# Long enough that a responsive subscription never hits it, short enough to keep
# the tests quick
TIMEOUT = 0.2

DEVICE_A = IPv4SocketAddress("10.0.0.1", 47808, 1)
DEVICE_B = IPv4SocketAddress("10.0.0.2", 47808, 2)

# Behaviours a scripted subscription can have when started
RESPONDS = "responds"  # The device sends the first CoV update
SILENT = "silent"  # The device accepts the subscription but sends no update
NO_RESPONSE = "no-response"  # The device does not answer at all
REJECTED = "rejected"  # The device answers, refusing this object


def subscription_id(device: IPv4SocketAddress, instance: int) -> SubscriptionID:
    return SubscriptionID(device, ObjectIdentifier("analog-input", instance))


class ScriptedStarts:
    """Replaces the network side of starting a subscription with a behaviour

    Records the order in which subscriptions are started."""

    def __init__(self) -> None:
        self.behaviours: dict[SubscriptionID, str] = {}
        self.started: list[SubscriptionID] = []

    def __call__(self, subscription: ObjectSubscription) -> None:
        subscription_id = subscription.get_subscription_id()
        self.started.append(subscription_id)

        match self.behaviours[subscription_id]:
            case "responds":
                # BAC0 runs the callbacks in a task when an update arrives
                asyncio.get_running_loop().create_task(
                    subscription.cov_callback_holder.run_callbacks("present-value", 1.0)
                )
            case "silent":
                pass
            case "no-response":
                subscription._start_error = AbortPDU(reason=AbortReason.noResponse)
                subscription._on_failed_subscription(True)
            case "rejected":
                subscription._start_error = RejectPDU(
                    reason=RejectReason.unrecognizedService
                )
                subscription._on_failed_subscription(True)


@pytest.fixture
def scripted_starts() -> Iterator[ScriptedStarts]:
    async def no_listening(self: DeviceSubscription) -> None:
        pass

    starts = ScriptedStarts()
    with (
        patch.object(
            ObjectSubscription,
            "_make_new_subscription_object",
            lambda subscription: starts(subscription),
        ),
        patch.object(DeviceSubscription, "_listen_for_iam", no_listening),
    ):
        yield starts


def make_client(
    starts: ScriptedStarts, behaviours: dict[SubscriptionID, str]
) -> BacnetClient:
    starts.behaviours.update(behaviours)
    return BacnetClient(
        MagicMock(),
        initial_subscriptions=list(behaviours),
        initial_update_timeout=TIMEOUT,
    )


def statuses(client: BacnetClient) -> dict[SubscriptionID, SubscriptionStatus]:
    return {
        subscription_id: client.get_subscription(subscription_id).get_status()
        for subscription_id in client.get_subscription_ids()
    }


async def test_responsive_subscriptions_become_active(scripted_starts):
    behaviours = {subscription_id(DEVICE_A, i): RESPONDS for i in range(3)}
    client = make_client(scripted_starts, behaviours)

    await asyncio.wait_for(client.start_subscriptions(), TIMEOUT)

    assert scripted_starts.started == list(behaviours)
    assert set(statuses(client).values()) == {SubscriptionStatus.ACTIVE}


async def test_silent_subscription_does_not_block_the_device(
    scripted_starts, loguru_caplog
):
    silent = subscription_id(DEVICE_A, 0)
    responsive = subscription_id(DEVICE_A, 1)
    client = make_client(scripted_starts, {silent: SILENT, responsive: RESPONDS})

    await asyncio.wait_for(client.start_subscriptions(), 3 * TIMEOUT)

    assert scripted_starts.started == [silent, responsive]
    assert statuses(client) == {
        # Still subscribed, so a late update can make it active
        silent: SubscriptionStatus.STARTING,
        responsive: SubscriptionStatus.ACTIVE,
    }
    assert f"No update from {silent}" in loguru_caplog.text


async def test_late_update_makes_silent_subscription_active(scripted_starts):
    silent = subscription_id(DEVICE_A, 0)
    client = make_client(scripted_starts, {silent: SILENT})
    await client.start_subscriptions()

    await client.get_subscription(silent).cov_callback_holder.run_callbacks(
        "present-value", 1.0
    )

    assert statuses(client) == {silent: SubscriptionStatus.ACTIVE}


async def test_unreachable_device_skips_its_other_subscriptions(
    scripted_starts, loguru_caplog
):
    first = subscription_id(DEVICE_A, 0)
    others = [subscription_id(DEVICE_A, i) for i in range(1, 4)]
    client = make_client(
        scripted_starts, {first: NO_RESPONSE} | dict.fromkeys(others, RESPONDS)
    )

    await asyncio.wait_for(client.start_subscriptions(), TIMEOUT)

    # Only one request was sent to the device
    assert scripted_starts.started == [first]
    # All are inactive, so they are started when the device sends an IAm
    assert set(statuses(client).values()) == {SubscriptionStatus.INACTIVE}
    assert "leaving 3 more subscription(s)" in loguru_caplog.text


async def test_unreachable_device_is_retried_in_full(scripted_starts):
    first = subscription_id(DEVICE_A, 0)
    others = [subscription_id(DEVICE_A, i) for i in range(1, 4)]
    client = make_client(
        scripted_starts, {first: NO_RESPONSE} | dict.fromkeys(others, RESPONDS)
    )
    await client.start_subscriptions()

    # The device comes back, then sends an IAm
    scripted_starts.behaviours[first] = RESPONDS
    (device,) = client.get_devices()
    await device._start_subscriptions_from_state(SubscriptionStatus.INACTIVE)

    assert scripted_starts.started == [first, first, *others]
    assert set(statuses(client).values()) == {SubscriptionStatus.ACTIVE}


async def test_rejected_object_does_not_skip_the_device(scripted_starts):
    rejected = subscription_id(DEVICE_A, 0)
    responsive = subscription_id(DEVICE_A, 1)
    client = make_client(scripted_starts, {rejected: REJECTED, responsive: RESPONDS})

    await asyncio.wait_for(client.start_subscriptions(), TIMEOUT)

    # Every CoV update from a device also retries its inactive subscriptions, so
    # the update from the responsive object makes the rejected one start again
    assert scripted_starts.started == [rejected, responsive, rejected]
    assert statuses(client) == {
        rejected: SubscriptionStatus.INACTIVE,
        responsive: SubscriptionStatus.ACTIVE,
    }


async def test_devices_start_concurrently(scripted_starts):
    slow_a = subscription_id(DEVICE_A, 0)
    next_a = subscription_id(DEVICE_A, 1)
    only_b = subscription_id(DEVICE_B, 0)
    client = make_client(
        scripted_starts, {slow_a: SILENT, next_a: RESPONDS, only_b: RESPONDS}
    )

    await asyncio.wait_for(client.start_subscriptions(), 3 * TIMEOUT)

    # Device B did not wait for device A's slow subscription
    assert scripted_starts.started == [slow_a, only_b, next_a]


async def test_start_passes_do_not_overlap(scripted_starts):
    silent = subscription_id(DEVICE_A, 0)
    client = make_client(scripted_starts, {silent: SILENT})
    (device,) = client.get_devices()

    # e.g. an IAm arriving while the subscriptions are first being started
    await asyncio.wait_for(
        asyncio.gather(
            device.start_subscriptions(),
            device.start_subscriptions(),
        ),
        3 * TIMEOUT,
    )

    # The second pass waited for the first, then found nothing left to start
    assert scripted_starts.started == [silent]
