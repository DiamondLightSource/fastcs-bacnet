# End-to-End (e2e) tests of fastcs-bacnet
import asyncio
from collections.abc import AsyncGenerator

import aioca
import numpy
import pytest

from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.fastcs_bacnet import fastcs_bacnet

from .conftest import DeviceData

# The IOC's name by default, which prefixes the statistics PVs
IOC_NAME = "SV-BM-SERV-02"


@pytest.fixture
async def fastcs_application(
    bacnet_servers: None,
    device_data: list[DeviceData],
) -> AsyncGenerator[None]:
    """The main application under test.

    Runs in a background task"""

    subscriptions: dict[SubscriptionID, str] = {}

    for device in device_data:
        addr = IPv4SocketAddress(device.device_ip, device.device_port, device.device_id)
        for object in device.object_data:
            obj_id = ObjectIdentifier(object.object_type, object.object_instance)
            subscriptions.update({SubscriptionID(addr, obj_id): object.pv})

    task = asyncio.create_task(fastcs_bacnet(subscriptions))
    yield
    task.cancel()
    await task


async def wait_for_pv_value(
    pv: str, expected_value: int | list[int], timeout: float = 15.0
) -> None:
    """Wait until a PV reports the expected value, failing after timeout.

    The StatisticsController only recalculates its PVs periodically, so a single
    caget may return a stale value. camonitor delivers the current value on
    connection and every update after that, so we wait for a matching one."""
    matched = asyncio.Event()
    last_value = None

    def on_update(value):
        nonlocal last_value
        last_value = value
        if isinstance(value, numpy.ndarray):
            is_match = numpy.array_equal(value, expected_value)
        else:
            is_match = value == expected_value
        if is_match:
            matched.set()

    # FORMAT_TIME is required: libca silently drops monitor updates with a zero
    # byte payload, which is what an empty waveform of a plain DBR type produces.
    # Requesting timestamp metadata makes the payload non-empty.
    subscription = aioca.camonitor(pv, on_update, format=aioca.FORMAT_TIME)
    try:
        await asyncio.wait_for(matched.wait(), timeout)
    except TimeoutError:
        pytest.fail(
            f"Statistics PV {pv} was not {expected_value} after {timeout}s, "
            f"last value was {last_value}"
        )
    finally:
        subscription.close()


async def test_all_object_creation_subscription(
    device_data: list[DeviceData],
    fastcs_application: None,
):
    """Check that the FastCS application can retrieve all expected PVs from all
    configured Devices"""

    for device in device_data:
        for object in device.object_data:
            val = await aioca.caget(object.pv)
            assert val == object.expected_value, (
                f"Did not find expected value for device {device.device_name} "
                f"object {object}"
            )

    # Test the StatisticsController PVs
    data = [
        (f"{IOC_NAME}:STATS:CountActiveDevices", 3),
        (f"{IOC_NAME}:STATS:CountInactiveDevices", 0),
        (f"{IOC_NAME}:STATS:InactiveSubscriptions", 0),
        (f"{IOC_NAME}:STATS:TotalDevices", 3),
        (f"{IOC_NAME}:STATS:TotalSubscriptions", 54),
        (f"{IOC_NAME}:STATS:ActiveDevices", [5555, 5678, 8765]),
        (f"{IOC_NAME}:STATS:InactiveDevices", []),
        (f"{IOC_NAME}:STATS:ActiveSubscriptions", 54),
        # Don't check RunningTasks as it is a rather unstable number
        # (f"{IOC_NAME}:STATS:RunningTasks", 223),
    ]

    for pv, expected_value in data:
        await wait_for_pv_value(pv, expected_value)

    # Test the per-device statistics PVs
    for device in device_data:
        prefix = f"{IOC_NAME}:STATS:Device:{device.device_id}"
        await wait_for_pv_value(f"{prefix}:CountNotResponding", 0)
        # Long strings are character arrays, so ask for them as strings
        not_responding = await aioca.caget(
            f"{prefix}:NotResponding", datatype=aioca.DBR_CHAR_STR
        )
        assert not_responding == ""
        last_contact = await aioca.caget(
            f"{prefix}:LastContact", datatype=aioca.DBR_CHAR_STR
        )
        assert last_contact not in ("", "never")
        seconds_since_contact = await aioca.caget(f"{prefix}:SecondsSinceContact")
        assert isinstance(seconds_since_contact, float)
        assert seconds_since_contact < 30


async def test_pv_names_under_the_ioc_name_are_rejected():
    """The statistics PVs are under the IOC's name, so BMS PVs cannot be"""
    subscription_id = SubscriptionID(
        IPv4SocketAddress("127.0.0.1", 47808, 1), ObjectIdentifier("analog-input", 1)
    )

    # Rejected before anything is started, so this does not wait for long
    with pytest.raises(ValueError, match=f"under the IOC name {IOC_NAME}"):
        async with asyncio.timeout(5):
            await fastcs_bacnet({subscription_id: f"{IOC_NAME}:GF:AI1"})
