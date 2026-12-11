import asyncio
import copy
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import BAC0
import pytest
from BAC0.scripts.Lite import Lite
from bacpypes3.primitivedata import PropertyIdentifier
from fastcs.logging import LogLevel, configure_logging, intercept_std_logger, logger

from tests.dummy.BAC0.bacnet_object import (
    AnalogInputObject,
    AnalogOutputObject,
    AnalogValueObject,
    BinaryInputObject,
    BinaryOutputObject,
    BinaryValueObject,
)
from tests.dummy.BAC0.device import Device
from tests.dummy.generic.device_variables.constant_variable import (
    ConstantVariable,
)

BACNET_SERVER_IP = "127.0.0.1"

# As BACpypes3 gives it in a CoV update (PropertyIdentifier.presentValue is an int).
# Cast, as pyright does not follow BACpypes3's metaclass to the type it makes.
PRESENT_VALUE = cast(PropertyIdentifier, PropertyIdentifier("present-value"))


@pytest.fixture(autouse=True)
def _logging():
    """Configure logging to redirect everything to loguru"""
    # TODO: Do we actually want to do this for our main application?
    BAC0.log_level(level="critical", log_this=False)
    configure_logging(LogLevel.CRITICAL)
    intercept_std_logger("BAC0_Root.BAC0.core.app.asyncApp.BAC0Application")
    intercept_std_logger("BAC0_Root.BAC0.scripts.Lite.Lite")
    intercept_std_logger("BAC0_Root.BAC0.tasks.RecurringTask.RecurringTask")
    intercept_std_logger("BAC0_Root.BAC0.core.devices.local.factory.ObjectFactory")
    intercept_std_logger("BAC0_Root.BAC0.tasks.TaskManager.Task")


@pytest.fixture
def loguru_caplog(caplog):
    """Make loguru's logging accessible to Pytest's caplog"""
    handler_id = logger.add(caplog.handler, format="{message}", level="DEBUG")
    yield caplog
    logger.remove(handler_id)


# The variables serve --ca-network sets for this process
CA_SERVER_VARIABLES = [
    "EPICS_CAS_INTF_ADDR_LIST",
    "EPICS_CAS_AUTO_BEACON_ADDR_LIST",
    "EPICS_CAS_BEACON_ADDR_LIST",
]


@pytest.fixture
def ca_server_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with the CA server's variables unset, and put them back afterwards.

    Set each before deleting it: monkeypatch.delenv records nothing to undo for
    a variable that is not set, so one the test then set would be left set, and
    would restrict the IOC of a later test in this process"""
    for name in CA_SERVER_VARIABLES:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


# How long BAC0 may take to start or stop: both wait, without a limit, for its
# application to change state
BAC0_TIMEOUT = 10.0


@asynccontextmanager
async def bac0_client(**kwargs: Any) -> AsyncGenerator[Lite]:
    """BAC0.start(**kwargs) as a context manager, failing rather than hanging
    if starting or stopping it takes longer than BAC0_TIMEOUT"""
    bac0 = BAC0.start(**kwargs)
    async with asyncio.timeout(BAC0_TIMEOUT):
        await bac0.__aenter__()
    try:
        yield bac0
    except BaseException as e:
        async with asyncio.timeout(BAC0_TIMEOUT):
            await bac0.__aexit__(type(e), e, e.__traceback__)
        raise
    async with asyncio.timeout(BAC0_TIMEOUT):
        await bac0.__aexit__(None, None, None)


@pytest.fixture
def bac0_config_reduce_apdu_retries(tmp_path: Path) -> Path:
    """Create BAC0 config file with reduced number of APDU retries"""

    bac0_path = Path(BAC0.__file__).parent
    default_file = bac0_path / "core/app/device.json"

    with open(default_file) as f:
        default_cfg = json.load(f)

    default_cfg["application"][0]["number-of-apdu-retries"] = 0

    file = tmp_path / "reduce_apdu.json"

    file.write_text(json.dumps(default_cfg))

    return file


@dataclass
class ObjectData:
    """Describes a single Bacnet Object"""

    object_type: str
    object_instance: int
    expected_value: bool | float
    pv: str = ""


@dataclass
class DeviceData:
    """Describes a Bacnet Device"""

    device_name: str
    device_ip: str
    device_port: int
    device_id: int
    object_data: list[ObjectData]


# A list of objects to add to each Bacnet server
bacnet_objects = [
    ObjectData("analog-output", 0, 1.23),
    ObjectData("analog-output", 1, 2.34),
    ObjectData("analog-output", 2, 3.45),
    ObjectData("analog-input", 0, 4.56),
    ObjectData("analog-input", 1, 5.67),
    ObjectData("analog-input", 2, 6.78),
    ObjectData("analog-value", 0, 7.89),
    ObjectData("analog-value", 1, 8.91),
    ObjectData("analog-value", 2, 9.10),
    # Use "True" for all binary objects as the default is 0 aka False.
    ObjectData("binary-output", 0, True),
    ObjectData("binary-output", 1, True),
    ObjectData("binary-output", 2, True),
    ObjectData("binary-input", 0, True),
    ObjectData("binary-input", 1, True),
    ObjectData("binary-input", 2, True),
    ObjectData("binary-value", 0, True),
    ObjectData("binary-value", 1, True),
    ObjectData("binary-value", 2, True),
]


@pytest.fixture
def device_data(unused_tcp_port_factory) -> list[DeviceData]:
    device_1 = DeviceData(
        "Device1",
        BACNET_SERVER_IP,
        unused_tcp_port_factory(),
        5555,
        copy.deepcopy(bacnet_objects),
    )
    device_2 = DeviceData(
        "Device2",
        BACNET_SERVER_IP,
        unused_tcp_port_factory(),
        5678,
        copy.deepcopy(bacnet_objects),
    )
    device_3 = DeviceData(
        "Device3",
        BACNET_SERVER_IP,
        unused_tcp_port_factory(),
        8765,
        copy.deepcopy(bacnet_objects),
    )

    devices = [device_1, device_2, device_3]

    # Create PV name for each bacnet object
    for i, device in enumerate(devices):
        for object in device.object_data:
            object.pv = f"{i}:{object.object_type}-{object.object_instance}"

    return devices


def create_bacnet_server(data: DeviceData):
    device = Device(data.device_ip, data.device_port, data.device_id)

    for object in data.object_data:
        match object.object_type:
            case "analog-output":
                creation_func = AnalogOutputObject
            case "analog-input":
                creation_func = AnalogInputObject
            case "analog-value":
                creation_func = AnalogValueObject
            case "binary-output":
                creation_func = BinaryOutputObject
            case "binary-input":
                creation_func = BinaryInputObject
            case "binary-value":
                creation_func = BinaryValueObject
            case _:
                pytest.fail(f"Unrecognised object_type: {object.object_type}")

        device.create_object(
            object.pv,
            "Placeholder Description",
            object.object_instance,
            ConstantVariable(object.pv, object.expected_value),
            creation_func,
        )

    return device


@pytest.fixture
async def bacnet_servers(device_data: list[DeviceData]):
    """Create and start bacnet servers"""

    devices = []

    for data in device_data:
        device = create_bacnet_server(data)
        devices.append(device)

    yield

    await asyncio.gather(*[device.disconnect() for device in devices])
