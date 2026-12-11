import asyncio

import BAC0

from tests.dummy.BAC0.bacnet_object import AnalogOutputObject, BacnetObject
from tests.dummy.generic.device_variables.constant_variable import (
    ConstantVariable,
)
from tests.dummy.generic.device_variables.device_variable import DeviceVariable
from tests.dummy.generic.device_variables.oscillating_variable import (
    OscillatingVariable,
)
from tests.dummy.generic.device_variables.puppet_variable.puppet_controller import (  # noqa: E501
    PuppetController,
)
from tests.dummy.generic.device_variables.puppet_variable.puppet_variable import (  # noqa: E501
    PuppetVariable,
)
from tests.dummy.generic.device_variables.random_variable import RandomVariable

# How long stopping a device may take, so a test fails rather than hangs
DISCONNECT_TIMEOUT = 10.0


class Device:
    """
    A dummy bacnet device a bacnet client can talk to
    """

    def __init__(
        self,
        ip_address: str,
        port: int,
        device_id: int,
        number_of_constant_fields: int = 0,
        number_of_oscillating_fields: int = 0,
        number_of_random_fields: int = 0,
        number_of_puppet_fields: int = 0,
        puppet_controller: PuppetController | None = None,
        **kwargs,
    ):
        """
        Creates a new bacnet device instance (BAC0.lite)
        And adds objects to it according to parameters
        """

        self._ip_address = ip_address
        self._port = port
        self._bac0_device = BAC0.start(ip=ip_address, port=port, deviceId=device_id)

        self._device_objects: dict[str, AnalogOutputObject] = {}

        # Tracks the number of analog outputs that have been made for this object
        # so object ids dont clash
        # TODO: Change this to be a dictionary so it can track all object types
        self._current_analog_output_index: int = 0

        if puppet_controller is not None:
            self.puppet_controller = puppet_controller

        for i in range(number_of_constant_fields):
            self.add_object(ConstantVariable, i, **kwargs)
        for i in range(number_of_oscillating_fields):
            self.add_object(OscillatingVariable, i, **kwargs)
        for i in range(number_of_random_fields):
            self.add_object(RandomVariable, i, **kwargs)
        for i in range(number_of_puppet_fields):
            self.add_object(PuppetVariable, i, **kwargs)

    def add_object(self, variable_class: type[DeviceVariable], index: int, **kwargs):
        """
        variable_class: type of a device variable
            intentionally not an instance
            otherwise one variable could belong to 2 devices
        index: index of the variable type on this object
            doesnt have to be consecutive, just for naming purposes
        Adds an object of a given type to the bacnet device
        """

        variable_string: str = ""

        # TODO: change to a switch statement
        # this could also potentially be automated in other ways
        if variable_class == ConstantVariable:
            variable_string = "constant"
            constant_kwargs = {
                k: kwargs[k] for k in kwargs.keys() if k in {"update_callback"}
            }
            object_variable = ConstantVariable(
                variable_string, index, **constant_kwargs
            )
        elif variable_class == OscillatingVariable:
            variable_string = "oscillating"
            oscillating_kwargs = {
                k: kwargs[k]
                for k in kwargs.keys()
                if k
                in {
                    "amplitude",
                    "offset",
                    "frequency",
                    "value_refresh_period",
                    "update_callback",
                }
            }
            object_variable = OscillatingVariable(variable_string, **oscillating_kwargs)
        elif variable_class == RandomVariable:
            variable_string = "random"
            random_kwargs = {
                k: kwargs[k]
                for k in kwargs.keys()
                if k
                in {
                    "min_change_time",
                    "max_change_time",
                    "min_value",
                    "max_value",
                    "update_callback",
                }
            }
            object_variable = RandomVariable(variable_string, **random_kwargs)
        elif variable_class == PuppetVariable:
            variable_string = "puppet"
            puppet_kwargs = {
                k: kwargs[k] for k in kwargs.keys() if k in {"update_callback"}
            }
            object_variable = PuppetVariable(variable_string, **puppet_kwargs)
            self.puppet_controller.add_puppet_variable(object_variable)
        else:
            raise ValueError(f"Unexpected variable_class '{variable_class}'")

        object_name = f"{variable_string}_object_{index}"
        object_description = (
            f"{variable_string} object of device {self._ip_address}:{self._port}"
        )

        self.create_analog_output_object(
            object_name,
            object_description,
            self._current_analog_output_index,
            object_variable,
        )

        self._current_analog_output_index += 1

    def create_analog_output_object(
        self,
        object_name: str,
        object_description: str,
        object_instance: int,
        object_variable: DeviceVariable,
    ):
        self.create_object(
            object_name,
            object_description,
            object_instance,
            object_variable,
            AnalogOutputObject,
        )

    def create_object(
        self,
        object_name: str,
        object_description: str,
        object_instance: int,
        object_variable: DeviceVariable,
        object_func: type[BacnetObject],
    ) -> BacnetObject:
        return object_func(
            self._bac0_device,
            object_name,
            object_description,
            object_instance,
            object_variable,
        )

    async def disconnect(self):
        async with asyncio.timeout(DISCONNECT_TIMEOUT):
            await self._bac0_device.disconnect()

    # TODO: add methods to get necessary class properties
    # remember to copy lists and thier objects so they cant be manipulated
