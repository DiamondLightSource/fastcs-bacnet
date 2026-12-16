import asyncio

from tests.conftest import BACNET_SERVER_IP
from tests.dummy_device import DummyDevice

CHANGE_PERIOD = 0.5


def present_value(device: DummyDevice, name: str) -> object:
    return device.bac0[name].presentValue  # type: ignore[index]


async def test_dummy_device_values_change_only_when_set(unused_tcp_port: int):
    device = DummyDevice(BACNET_SERVER_IP, unused_tcp_port, 601)
    try:
        device.add_object("analog-value", 0, "Analog", 1.5)
        device.add_object("binary-value", 0, "Binary", True)
        await asyncio.sleep(3 * CHANGE_PERIOD)

        assert present_value(device, "Analog") == 1.5
        assert str(present_value(device, "Binary")) == "active"

        device.set_value("Analog", 2.5)
        device.set_value("Binary", False)

        assert present_value(device, "Analog") == 2.5
        assert str(present_value(device, "Binary")) == "inactive"
    finally:
        await device.disconnect()


async def test_dummy_device_values_change_every_change_period(unused_tcp_port: int):
    device = DummyDevice(
        BACNET_SERVER_IP, unused_tcp_port, 602, change_period=CHANGE_PERIOD
    )
    try:
        device.add_object("analog-input", 0, "Analog", 1.5)
        device.add_object("binary-input", 0, "Binary", True)

        await asyncio.sleep(1.5 * CHANGE_PERIOD)

        assert present_value(device, "Analog") == 2.5
        assert str(present_value(device, "Binary")) == "inactive"

        await asyncio.sleep(CHANGE_PERIOD)

        assert present_value(device, "Analog") == 3.5
        assert str(present_value(device, "Binary")) == "active"
    finally:
        await device.disconnect()
