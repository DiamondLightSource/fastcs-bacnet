# End-to-End (e2e) tests of fastcs-bacnet
import asyncio
from collections.abc import AsyncGenerator
from ipaddress import IPv4Interface
from pathlib import Path

import aioca
import numpy
import pytest
from bacpypes3.primitivedata import ObjectType

from fastcs_bacnet.core.archiver import statistics_pvs
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.fastcs_bacnet import fastcs_bacnet
from fastcs_bacnet.core.pv_mapping import PvMappingEntry

from .conftest import DeviceData, ObjectData

# The IOC's name by default, which prefixes the statistics PVs
IOC_NAME = "SV-BM-SERV-02"
# The IOC's own BACnet device ID, unlike any of the dummy devices'
IOC_DEVICE_ID = 1234
# The IOC's own address in the BACnet network, the dummy devices' (127.0.0.1),
# not the default route's
IOC_BACNET_ADDRESS = IPv4Interface("127.0.0.1/8")


def mapping_entry(
    subscription_id: SubscriptionID, pv_name: str, object_name: str = ""
) -> PvMappingEntry:
    """The mapping file's entry serving an object as pv_name"""
    return PvMappingEntry(
        subscription_id=subscription_id,
        object_type=int(ObjectType(subscription_id.object_id.object_type)),
        object_name=object_name,
        object_description="",
        pv_name=pv_name,
    )


# How long a caget may wait, so a PV that is not served fails the test rather
# than waiting forever. The first is longer, as the IOC is still starting.
IOC_START_TIMEOUT = 30.0
CAGET_TIMEOUT = 5.0
# How long the IOC may take to stop once cancelled
IOC_STOP_TIMEOUT = 10.0


# PV names FastCS cannot serve as they are, for the first device's first objects,
# with the names they are served as instead
UNSERVABLE_PV_NAMES = {
    # The start of another PV name
    ("analog-output", 0): ("SV-BM-TEST-01:PRES:EVAP", "SV-BM-TEST-01:AO0"),
    # A numeric sub-controller
    ("analog-output", 2): ("SV-BM-TEST-01:02:LV:ENERGY", "SV-BM-TEST-01:AO2"),
    # Screen names pvi rejects
    ("analog-input", 0): ("SV-BM-TEST-01:1F1:AHU2-BAKEOUT", "SV-BM-TEST-01:AI0"),
    ("analog-input", 1): ("SV-BM-TEST-01:GF:DAY-OUT", "SV-BM-TEST-01:AI1"),
}
# Served as it is, with the PV name above that is the start of it
SERVABLE_PV_NAME = ("analog-output", 1), "SV-BM-TEST-01:PRES:EVAP:MAX"


def object_name(device: DeviceData, object: ObjectData) -> str:
    """An object's BACnet name in the mapping file: some are longer than the 39
    characters clients see of a PV's DESC, and some blank"""
    name = f"{device.device_name}'{object.object_type}'{object.object_instance}"
    if object.object_instance == 2:
        return f"Synchrotron'Beamlines'{name}'LongerThanADesc"
    if object.object_instance == 1 and object.object_type.startswith("binary"):
        return ""
    return name


def expected_desc(device: DeviceData, object: ObjectData) -> str:
    """The DESC of an object's PV: its name, without the parts from the front of
    the long ones that take it over 39 characters"""
    name = object_name(device, object)
    if object.object_instance == 2:
        return name.removeprefix("Synchrotron'Beamlines'")
    return name


# Instance 2 of each of the 6 object types on each of the 3 devices
LONG_OBJECT_NAMES = 18


@pytest.fixture
def device_data(device_data: list[DeviceData]) -> list[DeviceData]:
    """The usual devices, with some PV names FastCS cannot serve as they are"""
    for object in device_data[0].object_data:
        key = (object.object_type, object.object_instance)
        if key in UNSERVABLE_PV_NAMES:
            object.pv = UNSERVABLE_PV_NAMES[key][0]
        elif key == SERVABLE_PV_NAME[0]:
            object.pv = SERVABLE_PV_NAME[1]
    return device_data


@pytest.fixture
def screens_dir(tmp_path: Path) -> Path:
    return tmp_path / "screens"


@pytest.fixture
async def fastcs_application(
    bacnet_servers: None,
    device_data: list[DeviceData],
    screens_dir: Path,
) -> AsyncGenerator[None]:
    """The main application under test.

    Runs in a background task"""

    entries: list[PvMappingEntry] = []

    for device in device_data:
        addr = IPv4SocketAddress(device.device_ip, device.device_port, device.device_id)
        for object in device.object_data:
            obj_id = ObjectIdentifier(object.object_type, object.object_instance)
            entries.append(
                mapping_entry(
                    SubscriptionID(addr, obj_id),
                    object.pv,
                    object_name(device, object),
                )
            )

    task = asyncio.create_task(
        fastcs_bacnet(
            entries,
            device_id=IOC_DEVICE_ID,
            bacnet_address=IOC_BACNET_ADDRESS,
            screens_dir=screens_dir,
            ip_mapping={},
        )
    )
    yield
    task.cancel()
    async with asyncio.timeout(IOC_STOP_TIMEOUT):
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
    loguru_caplog: pytest.LogCaptureFixture,
    device_data: list[DeviceData],
    fastcs_application: None,
    screens_dir: Path,
):
    """Check that the FastCS application can retrieve all expected PVs from all
    configured Devices

    Only one IOC can be run in a process, so this is the only test that runs one"""

    for device in device_data:
        for object in device.object_data:
            val = await aioca.caget(object.pv, timeout=IOC_START_TIMEOUT)
            assert val == object.expected_value, (
                f"Did not find expected value for device {device.device_name} "
                f"object {object}"
            )

    # Each PV's DESC is its object's BACnet name, shortened from the front to
    # the 39 characters Channel Access clients see, including PVs served as
    # aliases of records with other names
    for device in device_data:
        for object in device.object_data:
            desc = await aioca.caget(f"{object.pv}.DESC", timeout=CAGET_TIMEOUT)
            assert desc == expected_desc(device, object), object.pv
    # Logged as the IOC starts, which is while the fixtures are set up
    messages = [
        record.getMessage()
        for phase in ("setup", "call")
        for record in loguru_caplog.get_records(phase)
    ]
    assert any(
        message.startswith(
            f"{LONG_OBJECT_NAMES} BACnet object name(s) are longer than the 39 "
            "characters clients see of a PV's DESC"
        )
        for message in messages
    )

    # BAC0 runs as the device ID given, not a random one, at the address given,
    # not the default route's
    assert (
        f"BACnet device ID {IOC_DEVICE_ID} at {IOC_BACNET_ADDRESS.ip}:47808\n"
        in loguru_caplog.text
    )

    # PV names FastCS cannot serve as they are are aliases of records with other
    # names, which give the same values and are shown on the device's screen
    objects = {
        (object.object_type, object.object_instance): object
        for object in device_data[0].object_data
    }
    screen = (screens_dir / "SV-BM-TEST-01.bob").read_text()
    for key, (_, served_name) in UNSERVABLE_PV_NAMES.items():
        assert (
            await aioca.caget(served_name, timeout=CAGET_TIMEOUT)
            == objects[key].expected_value
        )
        assert f"<pv_name>{served_name}</pv_name>" in screen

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
        (f"{IOC_NAME}:STATS:UndecodablePackets", 0),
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
            f"{prefix}:NotResponding",
            datatype=aioca.DBR_CHAR_STR,
            timeout=CAGET_TIMEOUT,
        )
        assert not_responding == ""
        last_contact = await aioca.caget(
            f"{prefix}:LastContact",
            datatype=aioca.DBR_CHAR_STR,
            timeout=CAGET_TIMEOUT,
        )
        assert last_contact not in ("", "never")
        seconds_since_contact = await aioca.caget(
            f"{prefix}:SecondsSinceContact", timeout=CAGET_TIMEOUT
        )
        assert isinstance(seconds_since_contact, float)
        assert seconds_since_contact < 30

    # Every statistics PV archived is served, so the Archiver group file names
    # them as the IOC does
    for pv_name, _ in statistics_pvs(
        IOC_NAME, [device.device_id for device in device_data]
    ):
        await aioca.caget(pv_name, timeout=CAGET_TIMEOUT)


async def test_pv_names_under_the_ioc_name_are_rejected():
    """The statistics PVs are under the IOC's name, so BMS PVs cannot be"""
    subscription_id = SubscriptionID(
        IPv4SocketAddress("127.0.0.1", 47808, 1), ObjectIdentifier("analog-input", 1)
    )

    # Rejected before anything is started, so this does not wait for long
    with pytest.raises(ValueError, match=f"under the IOC name {IOC_NAME}"):
        async with asyncio.timeout(5):
            await fastcs_bacnet(
                [mapping_entry(subscription_id, f"{IOC_NAME}:GF:AI1")],
                device_id=IOC_DEVICE_ID,
                ip_mapping={},
            )


@pytest.mark.parametrize("device_id", [0, 4194303])
async def test_invalid_device_ids_are_rejected(device_id: int):
    """0 would be taken by BAC0 as none given, and 4194303 means any device"""
    subscription_id = SubscriptionID(
        IPv4SocketAddress("127.0.0.1", 47808, 1), ObjectIdentifier("analog-input", 1)
    )

    # Rejected before anything is started, so this does not wait for long
    with pytest.raises(ValueError, match=f"device ID {device_id} is not between"):
        async with asyncio.timeout(5):
            await fastcs_bacnet(
                [mapping_entry(subscription_id, "SV-BM-TEST-01:GF:AI1")],
                device_id=device_id,
                ip_mapping={},
            )
