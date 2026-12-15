# Tests for how subscriptions are started, without a BACnet network.
#
# Each subscription's network calls are replaced by a scripted behaviour, so these
# tests check the ordering and timeout logic in DeviceSubscription, BacnetClient and
# ObjectSubscription.
import asyncio
import time
from collections.abc import Callable, Iterator
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from bacpypes3.apdu import (
    AbortPDU,
    AbortReason,
    IAmRequest,
    RejectPDU,
    RejectReason,
)
from bacpypes3.pdu import Address

from fastcs_bacnet.core.BAC0 import device_subscription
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
from fastcs_bacnet.core.FastCS.statistics_controller import (
    MAX_NOT_RESPONDING_LENGTH,
    StatisticsController,
    summarise_not_responding,
)
from tests.conftest import PRESENT_VALUE

# Long enough that a responsive subscription never hits it, short enough to keep
# the tests quick
TIMEOUT = 0.2
# Far longer than starting the subscriptions takes in these tests, so only a
# hang reaches it, failing the test rather than leaving it waiting
START_TIMEOUT = 5.0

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
                # Updates arrive in a task of their own (ObjectSubscription._run)
                asyncio.get_running_loop().create_task(
                    subscription.cov_callback_holder.run_callbacks(PRESENT_VALUE, 1.0)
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
    starts = ScriptedStarts()
    with (
        patch.object(
            ObjectSubscription,
            "_start_run_task",
            lambda subscription: starts(subscription),
        ),
    ):
        yield starts


def make_client(
    starts: ScriptedStarts, behaviours: dict[SubscriptionID, str]
) -> BacnetClient:
    starts.behaviours.update(behaviours)
    bac0 = MagicMock()
    bac0.this_application.app = FakeApp()
    return BacnetClient(
        bac0,
        initial_subscriptions=list(behaviours),
        ip_mapping={},
        initial_update_timeout=TIMEOUT,
    )


def subscriptions(client: BacnetClient) -> list[ObjectSubscription]:
    """Every subscription, on every device"""
    return [
        subscription
        for device in client.get_devices()
        for subscription in device.get_subscriptions()
    ]


def statuses(client: BacnetClient) -> dict[SubscriptionID, SubscriptionStatus]:
    return {
        subscription.get_subscription_id(): subscription.get_status()
        for subscription in subscriptions(client)
    }


async def test_two_devices_at_one_address_are_an_error(scripted_starts):
    """Only one device can be reached at an address, which the Device to IP
    mapping file checks"""
    other_device = IPv4SocketAddress(DEVICE_A.ip_address, DEVICE_A.port, 99)

    with pytest.raises(
        ValueError,
        match=rf"Devices {DEVICE_A.device_instance} and 99 are both at address "
        rf"{DEVICE_A}",
    ):
        make_client(
            scripted_starts,
            {
                subscription_id(DEVICE_A, 0): RESPONDS,
                subscription_id(other_device, 0): RESPONDS,
            },
        )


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
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

    await update_from(client, silent)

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
    # All are inactive, so they are started when the device sends an I-Am
    assert set(statuses(client).values()) == {SubscriptionStatus.INACTIVE}
    assert "leaving 3 more subscription(s)" in loguru_caplog.text


async def test_unreachable_device_is_retried_in_full(scripted_starts):
    first = subscription_id(DEVICE_A, 0)
    others = [subscription_id(DEVICE_A, i) for i in range(1, 4)]
    client = make_client(
        scripted_starts, {first: NO_RESPONSE} | dict.fromkeys(others, RESPONDS)
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

    # The device comes back, then sends an I-Am
    scripted_starts.behaviours[first] = RESPONDS
    (device,) = client.get_devices()
    await asyncio.wait_for(
        device._start_subscriptions_from_state(SubscriptionStatus.INACTIVE),
        START_TIMEOUT,
    )

    assert scripted_starts.started == [first, first, *others]
    assert set(statuses(client).values()) == {SubscriptionStatus.ACTIVE}


async def test_rejected_object_does_not_skip_the_device(scripted_starts):
    rejected = subscription_id(DEVICE_A, 0)
    responsive = subscription_id(DEVICE_A, 1)
    client = make_client(scripted_starts, {rejected: REJECTED, responsive: RESPONDS})

    await asyncio.wait_for(client.start_subscriptions(), TIMEOUT)
    await asyncio.sleep(TIMEOUT)

    # The update from the responsive object does not retry the rejected one, as
    # hearing from the device will not change its answer
    assert scripted_starts.started == [rejected, responsive]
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

    # e.g. an I-Am arriving while the subscriptions are first being started
    await asyncio.wait_for(
        asyncio.gather(
            device.start_subscriptions(),
            device.start_subscriptions(),
        ),
        3 * TIMEOUT,
    )

    # The second pass waited for the first, then found nothing left to start
    assert scripted_starts.started == [silent]


# Retrying inactive subscriptions
#
# Hearing from a device (a CoV update from any of its objects) shows it is
# reachable, so its inactive subscriptions are retried, at most once per
# RETRY_INTERVAL. Subscriptions the device refused are left until
# REFUSED_RETRY_INTERVAL has passed, or the device sends an I-Am.

RETRY_INTERVAL = 0.5
REFUSED_RETRY_INTERVAL = 1.0


@pytest.fixture
def retry_intervals(monkeypatch):
    monkeypatch.setattr(device_subscription, "RETRY_INTERVAL", RETRY_INTERVAL)
    monkeypatch.setattr(
        device_subscription,
        "REFUSED_RETRY_INTERVAL",
        REFUSED_RETRY_INTERVAL,
    )


async def wait_until(condition: Callable[[], bool], timeout: float):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"Timed out after {timeout}s"
        await asyncio.sleep(0.05)


async def update_from(client: BacnetClient, subscription_id: SubscriptionID):
    """A CoV update arriving for a subscription"""
    await asyncio.wait_for(
        client.get_subscription(subscription_id).cov_callback_holder.run_callbacks(
            PRESENT_VALUE, 1.0
        ),
        START_TIMEOUT,
    )


async def test_updates_do_not_wait_for_retries(scripted_starts, retry_intervals):
    responsive = subscription_id(DEVICE_A, 0)
    silent = subscription_id(DEVICE_A, 1)
    client = make_client(scripted_starts, {responsive: RESPONDS, silent: RESPONDS})
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    await asyncio.sleep(RETRY_INTERVAL)

    # Its renewal fails, so it is retried, but the device then sends no update
    client.get_subscription(silent)._on_failed_subscription(False)
    scripted_starts.behaviours[silent] = SILENT

    start = time.monotonic()
    await update_from(client, responsive)

    # Handling the update did not wait for the retry to time out
    assert time.monotonic() - start < TIMEOUT / 2


async def test_unreachable_subscriptions_are_retried_when_device_heard_from(
    scripted_starts, retry_intervals
):
    # Also true of the code before retries were moved out of the callbacks
    responsive = subscription_id(DEVICE_A, 0)
    renewal_fails = subscription_id(DEVICE_A, 1)
    client = make_client(
        scripted_starts, {responsive: RESPONDS, renewal_fails: RESPONDS}
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    client.get_subscription(renewal_fails)._on_failed_subscription(False)

    await update_from(client, responsive)
    await asyncio.sleep(RETRY_INTERVAL + 0.2)

    assert scripted_starts.started.count(renewal_fails) == 2
    assert statuses(client)[renewal_fails] == SubscriptionStatus.ACTIVE


async def test_retries_are_rate_limited(scripted_starts, retry_intervals):
    responsive = subscription_id(DEVICE_A, 0)
    unreachable = subscription_id(DEVICE_A, 1)
    client = make_client(
        scripted_starts, {responsive: RESPONDS, unreachable: NO_RESPONSE}
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    await asyncio.sleep(RETRY_INTERVAL)
    starts_before = scripted_starts.started.count(unreachable)

    # A busy device sends many updates
    for _ in range(10):
        await update_from(client, responsive)
    await asyncio.sleep(0.1)

    # Retried once at once, then the rest are combined into one retry after
    # RETRY_INTERVAL
    assert scripted_starts.started.count(unreachable) - starts_before == 1
    await asyncio.sleep(RETRY_INTERVAL)
    assert scripted_starts.started.count(unreachable) - starts_before == 2


async def test_refused_subscriptions_are_retried_after_backoff(
    scripted_starts, retry_intervals
):
    rejected = subscription_id(DEVICE_A, 0)
    responsive = subscription_id(DEVICE_A, 1)
    client = make_client(scripted_starts, {rejected: REJECTED, responsive: RESPONDS})
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

    # Updates from the device do not retry it
    for _ in range(3):
        await update_from(client, responsive)
    await asyncio.sleep(REFUSED_RETRY_INTERVAL / 2)
    assert scripted_starts.started.count(rejected) == 1

    # Until REFUSED_RETRY_INTERVAL has passed
    await asyncio.sleep(REFUSED_RETRY_INTERVAL)
    assert scripted_starts.started.count(rejected) == 2


async def test_iam_retries_refused_subscriptions(scripted_starts, retry_intervals):
    # Also true of the code before retries were moved out of the callbacks
    rejected = subscription_id(DEVICE_A, 0)
    responsive = subscription_id(DEVICE_A, 1)
    client = make_client(scripted_starts, {rejected: REJECTED, responsive: RESPONDS})
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

    # A restarted device may now have the object
    scripted_starts.behaviours[rejected] = RESPONDS
    (device,) = client.get_devices()
    await asyncio.wait_for(
        device._start_subscriptions_from_state(SubscriptionStatus.INACTIVE),
        START_TIMEOUT,
    )

    assert statuses(client)[rejected] == SubscriptionStatus.ACTIVE


# Statistics about each device


async def test_device_statistics(scripted_starts, retry_intervals):
    # Device A is reachable: one object responds, one is refused, one accepts the
    # subscription but sends no update, and one's renewal fails
    responsive = subscription_id(DEVICE_A, 0)
    rejected = subscription_id(DEVICE_A, 1)
    silent = subscription_id(DEVICE_A, 2)
    renewal_fails = subscription_id(DEVICE_A, 3)
    # Device B does not respond, so its second object is not tried
    unreachable = subscription_id(DEVICE_B, 0)
    not_tried = subscription_id(DEVICE_B, 1)
    client = make_client(
        scripted_starts,
        {
            responsive: RESPONDS,
            rejected: REJECTED,
            silent: SILENT,
            renewal_fails: RESPONDS,
            unreachable: NO_RESPONSE,
            not_tried: RESPONDS,
        },
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    client.get_subscription(renewal_fails)._on_failed_subscription(False)

    reasons = {
        subscription.get_subscription_id(): subscription.not_responding_reason()
        for subscription in subscriptions(client)
    }
    assert reasons == {
        responsive: None,
        rejected: "refused (unrecognized-service)",
        silent: "no update yet",
        renewal_fails: "renewal failed",
        unreachable: "no response",
        not_tried: "not tried, device did not respond",
    }

    statistics = StatisticsController(client)
    await statistics._update_attributes()
    device_a = statistics._device_statistics[DEVICE_A.device_instance]
    device_b = statistics._device_statistics[DEVICE_B.device_instance]

    assert device_a.last_contact.get() != "never"
    assert device_a.seconds_since_contact.get() < 5
    assert device_a.count_not_responding.get() == 3
    assert device_a.not_responding.get() == (
        "analog-input:1 refused (unrecognized-service); "
        "analog-input:2 no update yet; "
        "analog-input:3 renewal failed"
    )

    # Never heard from, so its age is the time since it started being watched
    assert device_b.last_contact.get() == "never"
    assert 0 <= device_b.seconds_since_contact.get() < 5
    assert device_b.count_not_responding.get() == 2
    assert device_b.not_responding.get() == (
        "analog-input:0 no response; analog-input:1 not tried, device did not respond"
    )


async def test_device_statistics_error_does_not_stop_other_devices(
    scripted_starts, retry_intervals, loguru_caplog
):
    client = make_client(
        scripted_starts,
        {
            subscription_id(DEVICE_A, 0): RESPONDS,
            subscription_id(DEVICE_B, 0): RESPONDS,
        },
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    statistics = StatisticsController(client)
    device_a = statistics._device_statistics[DEVICE_A.device_instance]
    device_b = statistics._device_statistics[DEVICE_B.device_instance]

    async def fails(now: float):
        raise RuntimeError("statistics failed")

    # Device A is updated first
    assert list(statistics._device_statistics) == [
        DEVICE_A.device_instance,
        DEVICE_B.device_instance,
    ]
    device_a.update = fails  # type: ignore[method-assign]

    # The scan, as FastCS runs it
    await statistics.update_attributes()

    assert device_b.last_contact.get() != ""
    assert device_b.count_not_responding.get() == 0
    assert (
        f"Exception updating statistics for device {DEVICE_A.device_instance}"
        in loguru_caplog.text
    )
    assert "RuntimeError: statistics failed" in loguru_caplog.text


async def test_statistics_lists_of_devices_hold_every_device(scripted_starts):
    """They exist from construction, with room for every device"""
    client = make_client(
        scripted_starts,
        {
            subscription_id(DEVICE_A, 0): RESPONDS,
            subscription_id(DEVICE_B, 0): RESPONDS,
        },
    )

    statistics = StatisticsController(client)

    assert statistics.active_devices.meta["shape"] == (2,)
    assert statistics.inactive_devices.meta["shape"] == (2,)


STATISTICS_ATTRIBUTES = {
    "total_subscriptions",
    "active_subscriptions",
    "inactive_subscriptions",
    "total_devices",
    "count_active_devices",
    "active_devices",
    "count_inactive_devices",
    "inactive_devices",
    "running_tasks",
    "undecodable_packets",
}
DEVICE_STATISTICS_ATTRIBUTES = {
    "last_contact",
    "seconds_since_contact",
    "count_not_responding",
    "not_responding",
}


async def test_statistics_update_every_attribute(scripted_starts, retry_intervals):
    """A value an attribute refuses would stop it, and those after it, updating
    on every scan. Both devices are active, so the list of inactive devices is
    empty, and device B has an object not responding."""
    client = make_client(
        scripted_starts,
        {
            subscription_id(DEVICE_A, 0): RESPONDS,
            subscription_id(DEVICE_B, 0): RESPONDS,
            subscription_id(DEVICE_B, 1): REJECTED,
        },
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    statistics = StatisticsController(client)

    # Each attribute updated, by its name and the device it is about (None if none)
    updated: set[tuple[int | None, str]] = set()
    controllers = {None: statistics, **statistics._device_statistics}
    for device, controller in controllers.items():
        for name, attribute in controller.attributes.items():

            async def update(value, key=(device, name), original=attribute.update):
                await original(value)
                updated.add(key)

            attribute.update = update  # type: ignore[method-assign]

    await statistics._update_attributes()

    assert updated == {(None, name) for name in STATISTICS_ATTRIBUTES} | {
        (device, name)
        for device in (DEVICE_A.device_instance, DEVICE_B.device_instance)
        for name in DEVICE_STATISTICS_ATTRIBUTES
    }


def test_summarise_not_responding_keeps_short_lists():
    descriptions = ["analog-input:1 no response", "analog-input:2 renewal failed"]

    assert summarise_not_responding(descriptions) == (
        "analog-input:1 no response; analog-input:2 renewal failed"
    )


def test_summarise_not_responding_caps_long_lists():
    descriptions = [f"analog-input:{i} no response" for i in range(50)]

    summary = summarise_not_responding(descriptions)

    assert len(summary) <= MAX_NOT_RESPONDING_LENGTH
    *shown, more = summary.split("; ")
    # Only whole descriptions, in order, then a count of the rest
    assert shown == descriptions[: len(shown)]
    assert more == f"and {len(descriptions) - len(shown)} more"
    # As many as fit: one more would not
    longer = "; ".join(descriptions[: len(shown) + 1])
    assert len(f"{longer}; and {len(descriptions) - len(shown) - 1} more") > (
        MAX_NOT_RESPONDING_LENGTH
    )


def test_summarise_not_responding_cuts_a_description_too_long_to_fit():
    descriptions = ["analog-input:1 failed (" + "x" * 300 + ")", "analog-input:2"]

    summary = summarise_not_responding(descriptions)

    assert len(summary) == MAX_NOT_RESPONDING_LENGTH
    assert summary.startswith("analog-input:1 failed (xxx")
    assert summary.endswith("...")


def utf8_length(text: str) -> int:
    return len(text.encode())


def test_summarise_not_responding_fits_non_ascii_text_in_bytes():
    """The record holds UTF-8 bytes, and an error's message may not be ASCII"""
    descriptions = [f"analog-input:{i} failed (Error: \u00e9chec)" for i in range(10)]

    summary = summarise_not_responding(descriptions)

    assert utf8_length(summary) <= MAX_NOT_RESPONDING_LENGTH
    *shown, more = summary.split("; ")
    assert shown == descriptions[: len(shown)]
    assert more == f"and {len(descriptions) - len(shown)} more"
    # As many as fit: one more would not
    longer = "; ".join(descriptions[: len(shown) + 1])
    assert utf8_length(f"{longer}; and {len(descriptions) - len(shown) - 1} more") > (
        MAX_NOT_RESPONDING_LENGTH
    )


def test_summarise_not_responding_cuts_non_ascii_text_in_bytes():
    descriptions = ["analog-input:1 failed (" + "\u00e9" * 300 + ")", "analog-input:2"]

    summary = summarise_not_responding(descriptions)

    assert utf8_length(summary) <= MAX_NOT_RESPONDING_LENGTH
    # Not cut part way through a character
    assert summary == "analog-input:1 failed (" + "\u00e9" * 87 + "..."


async def test_retries_continue_after_an_error(
    scripted_starts, retry_intervals, loguru_caplog
):
    responsive = subscription_id(DEVICE_A, 0)
    renewal_fails = subscription_id(DEVICE_A, 1)
    client = make_client(
        scripted_starts, {responsive: RESPONDS, renewal_fails: RESPONDS}
    )
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

    # The next retry pass fails unexpectedly
    (device,) = client.get_devices()
    start_from_state = device._start_subscriptions_from_state
    failed_passes = []

    async def fails_once(*args, **kwargs):
        if not failed_passes:
            failed_passes.append(True)
            raise RuntimeError("unexpected")
        await start_from_state(*args, **kwargs)

    device._start_subscriptions_from_state = fails_once  # type: ignore[method-assign]
    client.get_subscription(renewal_fails)._on_failed_subscription(False)
    await update_from(client, responsive)
    await wait_until(lambda: bool(failed_passes), 3 * RETRY_INTERVAL)

    # The device is heard from again, so it is still retried
    await update_from(client, responsive)
    await wait_until(
        lambda: statuses(client)[renewal_fails] == SubscriptionStatus.ACTIVE,
        3 * RETRY_INTERVAL,
    )
    assert "RuntimeError: unexpected" in loguru_caplog.text


# Hearing I-Ams from devices


class FakeServiceAccessPoint:
    """Stands in for the BACpypes3 application's service access point, which
    decodes the packets the application receives"""

    async def confirmation(self, pdu) -> None:
        pass


class FakeApp:
    """Stands in for the BACpypes3 application, recording the I-Ams its own
    processing is given"""

    def __init__(self) -> None:
        self.processed: list[IAmRequest] = []
        self.asap = FakeServiceAccessPoint()

    async def do_IAmRequest(self, apdu: IAmRequest) -> None:  # noqa: N802
        self.processed.append(apdu)


def make_iam(
    device: IPv4SocketAddress, device_instance: int | None = None
) -> IAmRequest:
    """An I-Am from a device, giving its own device instance unless another is
    given"""
    if device_instance is None:
        device_instance = device.device_instance
    # BACpypes3 makes its types with a metaclass pyright does not follow
    apdu = cast(
        IAmRequest,
        IAmRequest(
            iAmDeviceIdentifier=("device", device_instance),
            maxAPDULengthAccepted=1024,
            segmentationSupported="noSegmentation",
            vendorID=999,
        ),
    )
    apdu.pduSource = Address(str(device))
    return apdu


async def deliver_iam(
    client: BacnetClient,
    device: IPv4SocketAddress = DEVICE_A,
    device_instance: int | None = None,
) -> IAmRequest:
    """An I-Am arriving at the application, as BACpypes3 hands it on"""
    apdu = make_iam(device, device_instance)
    await asyncio.wait_for(fake_app(client).do_IAmRequest(apdu), START_TIMEOUT)
    return apdu


def fake_app(client: BacnetClient) -> FakeApp:
    """The FakeApp make_client gave the client"""
    return cast(FakeApp, client._bac0.this_application.app)


async def test_iams_are_still_processed_by_bacpypes3(scripted_starts):
    """BACpypes3's own processing of I-Ams, e.g. for Who-Is requests, still runs,
    including for devices not served here"""
    client = make_client(scripted_starts, {subscription_id(DEVICE_A, 0): RESPONDS})
    unknown = IPv4SocketAddress("10.0.0.9", 47808, 9)

    known_iam = await deliver_iam(client)
    unknown_iam = await deliver_iam(client, unknown)

    assert fake_app(client).processed == [
        known_iam,
        unknown_iam,
    ]


async def test_iam_is_contact_from_the_device(scripted_starts):
    client = make_client(
        scripted_starts,
        {subscription_id(DEVICE_A, 0): SILENT, subscription_id(DEVICE_B, 0): SILENT},
    )
    device_a, device_b = client.get_devices()

    await deliver_iam(client, DEVICE_A)

    last_contact = device_a.get_last_contact()
    assert last_contact is not None
    assert time.time() - last_contact < 5
    # Only the device that sent it
    assert device_b.get_last_contact() is None


async def test_iam_with_the_wrong_device_instance_is_reported(
    scripted_starts, loguru_caplog
):
    """The IP mapping file may give the wrong device instance for an address.
    Subscriptions are sent to the address, so it is still the device's I-Am."""
    client = make_client(scripted_starts, {subscription_id(DEVICE_A, 0): SILENT})
    (device,) = client.get_devices()

    await deliver_iam(client, DEVICE_A, device_instance=77)

    assert (
        f"I-Am from {DEVICE_A.ip_address}:{DEVICE_A.port} is from device 77, but "
        f"device {DEVICE_A.device_instance} is expected at that address"
        in loguru_caplog.text
    )
    assert device.get_last_contact() is not None


async def test_error_handling_an_iam_does_not_stop_its_processing(
    scripted_starts, monkeypatch, loguru_caplog
):
    client = make_client(scripted_starts, {subscription_id(DEVICE_A, 0): RESPONDS})

    def fails(self, device_instance: int):
        raise RuntimeError("handling failed")

    monkeypatch.setattr(DeviceSubscription, "iam_received", fails)

    apdu = await deliver_iam(client)

    assert fake_app(client).processed == [apdu]
    assert "RuntimeError: handling failed" in loguru_caplog.text


async def test_iam_restarts_inactive_subscriptions(scripted_starts, monkeypatch):
    # Long, so the retry task does not restart the subscription: only an I-Am can
    monkeypatch.setattr(device_subscription, "REFUSED_RETRY_INTERVAL", 3600)
    unreachable = subscription_id(DEVICE_A, 0)
    client = make_client(scripted_starts, {unreachable: NO_RESPONSE})
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    assert statuses(client)[unreachable] == SubscriptionStatus.INACTIVE

    # The device has come back, and its I-Am restarts the subscription
    scripted_starts.behaviours[unreachable] = RESPONDS
    await deliver_iam(client)

    await wait_until(
        lambda: statuses(client)[unreachable] == SubscriptionStatus.ACTIVE, 2
    )


class Renewals:
    """Records the subscriptions renewed, in order. Those in no_response get no
    response from the device."""

    def __init__(self) -> None:
        self.renewed: list[SubscriptionID] = []
        self.no_response: set[SubscriptionID] = set()


@pytest.fixture
def renewals(monkeypatch) -> Renewals:
    """Replaces renewing a subscription with recording it, as these tests have no
    BACnet network"""
    renewals = Renewals()

    async def renew(subscription: ObjectSubscription) -> bool:
        subscription_id = subscription.get_subscription_id()
        renewals.renewed.append(subscription_id)
        await asyncio.sleep(0)
        return subscription_id not in renewals.no_response

    monkeypatch.setattr(ObjectSubscription, "renew", renew)
    return renewals


async def test_iam_renews_active_subscriptions(
    scripted_starts, renewals: Renewals, loguru_caplog
):
    """A device that restarts loses its subscriptions without them failing here,
    so its I-Am renews the active ones, which makes them again"""
    active = [subscription_id(DEVICE_A, i) for i in range(3)]
    unreachable = subscription_id(DEVICE_A, 3)
    behaviours = dict.fromkeys(active, RESPONDS) | {unreachable: NO_RESPONSE}
    client = make_client(scripted_starts, behaviours)
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    # Let the retry on hearing from the device during startup pass
    await asyncio.sleep(0.1)
    starts = scripted_starts.started.count(unreachable)

    await deliver_iam(client)

    # Active subscriptions are renewed one at a time, then inactive ones started
    await wait_until(
        lambda: scripted_starts.started.count(unreachable) == starts + 1, 1
    )
    assert renewals.renewed == active
    # Logged at the default level, as it is how a restarted device is recovered,
    # and is at most once per IAM_INTERVAL
    assert [
        record.levelname
        for record in loguru_caplog.records
        if record.getMessage() == f"Handling I-Am from device {DEVICE_A}"
    ] == ["INFO"]


async def test_iam_renewal_stops_if_the_device_does_not_respond(
    scripted_starts, renewals: Renewals
):
    active = [subscription_id(DEVICE_A, i) for i in range(3)]
    unreachable = subscription_id(DEVICE_A, 3)
    behaviours = dict.fromkeys(active, RESPONDS) | {unreachable: NO_RESPONSE}
    client = make_client(scripted_starts, behaviours)
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)
    await asyncio.sleep(0.1)
    starts = scripted_starts.started.count(unreachable)
    renewals.no_response.add(active[1])

    await deliver_iam(client)

    # The rest wait for the next I-Am, rather than each waiting for a timeout
    await wait_until(lambda: len(renewals.renewed) == 2, 1)
    await asyncio.sleep(0.2)
    assert renewals.renewed == active[:2]
    assert scripted_starts.started.count(unreachable) == starts


async def test_iams_handled_at_most_once_per_interval(
    scripted_starts, renewals: Renewals, monkeypatch
):
    """Other clients' Who-Is requests make a device send I-Ams too, so they must
    not each renew every subscription. One arriving too soon is not lost, as it
    may be from a restart."""
    interval = 0.5
    monkeypatch.setattr(device_subscription, "IAM_INTERVAL", interval)
    active = subscription_id(DEVICE_A, 0)
    client = make_client(scripted_starts, {active: RESPONDS})
    await asyncio.wait_for(client.start_subscriptions(), START_TIMEOUT)

    for _ in range(3):
        await deliver_iam(client)
        await asyncio.sleep(0.05)

    # The first is handled at once, the others together once the interval passes
    await asyncio.sleep(0.1)
    assert len(renewals.renewed) == 1
    await asyncio.sleep(interval)
    assert len(renewals.renewed) == 2
    await asyncio.sleep(2 * interval)
    assert len(renewals.renewed) == 2
