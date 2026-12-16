"""A dummy BACnet device on this machine, made with BAC0, serving a few analog
and binary objects for the tests, or to run fastcs-bacnet against during
development: python -m tests.dummy_device (see "Running the IOC against a dummy
device" in README.md)"""

import asyncio
import contextlib
from collections.abc import Callable
from typing import Any

import BAC0
from BAC0.core.devices.local.factory import (
    analog_input,
    analog_output,
    analog_value,
    binary_input,
    binary_output,
    binary_value,
)

# The address the device run by hand has: an address on this machine other than
# 127.0.0.1, so fastcs-bacnet can use 127.0.0.1, as both need BACnet's port 47808
DEVELOPMENT_ADDRESS = "127.0.0.2"

# How long stopping a device may take, so a test fails rather than hangs
DISCONNECT_TIMEOUT = 10.0

# The BAC0 function making each object type, by its BACpypes3 name
OBJECT_FACTORIES: dict[str, Callable[..., Any]] = {
    "analog-input": analog_input,
    "analog-output": analog_output,
    "analog-value": analog_value,
    "binary-input": binary_input,
    "binary-output": binary_output,
    "binary-value": binary_value,
}


class DummyDevice:
    """
    A BACnet device serving objects, each with a value that changes only when
    set, or every change_period seconds if that is given, so CoV subscriptions
    to it get updates
    """

    def __init__(
        self,
        ip_address: str,
        port: int,
        device_id: int,
        change_period: float | None = None,
    ):
        """
        Starts the device. It must be stopped with disconnect.

        change_period: if given, every analog object's value goes up by 1, and
            every binary object's is inverted, this often (in seconds)
        """
        self.bac0 = BAC0.start(ip=ip_address, port=port, deviceId=device_id)
        # The current value of each object, by its name
        self._values: dict[str, float | bool] = {}
        self._changing: asyncio.Task | None = None
        if change_period is not None:
            self._changing = asyncio.create_task(self._change_values(change_period))

    def add_object(
        self,
        object_type: str,
        instance: int,
        name: str,
        value: float | bool,
        description: str = "",
    ):
        """
        Add an object to the device

        object_type: one of OBJECT_FACTORIES, e.g. "analog-input"
        name: the object's name, unique on the device
        """
        factory = OBJECT_FACTORIES[object_type]
        objects = factory(name=name, description=description, instance=instance)
        objects.add_objects_to_application(self.bac0)
        # The factory keeps every object made, to add them all at once
        objects.clear_objects()
        self.set_value(name, value)

    def set_value(self, name: str, value: float | bool):
        """Set an object's present value, sending a CoV update to subscribers"""
        self._values[name] = value
        # BAC0 does not type indexing the application by object name
        self.bac0[name].presentValue = value  # type: ignore[index]

    async def _change_values(self, period: float):
        while True:
            await asyncio.sleep(period)
            for name, value in self._values.items():
                self.set_value(
                    name, not value if isinstance(value, bool) else value + 1
                )

    async def disconnect(self):
        """Stop the device"""
        if self._changing is not None:
            self._changing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._changing
        async with asyncio.timeout(DISCONNECT_TIMEOUT):
            await self.bac0.disconnect()


async def _serve_forever():
    device = DummyDevice(DEVELOPMENT_ADDRESS, 47808, 456, change_period=5.0)
    device.add_object("analog-input", 0, "Temperature", 20.0)
    device.add_object("analog-value", 1, "Setpoint", 21.5)
    device.add_object("binary-input", 2, "Running", True)
    try:
        await asyncio.Event().wait()
    finally:
        await device.disconnect()


if __name__ == "__main__":
    asyncio.run(_serve_forever())
