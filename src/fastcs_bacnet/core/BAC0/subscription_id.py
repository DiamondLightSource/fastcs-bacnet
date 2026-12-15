"""Identifying BACnet devices and objects"""

from dataclasses import astuple, dataclass


@dataclass(frozen=True)
class IPv4SocketAddress:
    """
    The address of a BACnet device, with the device's instance

    ip_address: its IPv4 address, e.g. "192.168.0.1"
    port: its UDP port, by convention 47808
    device_instance: the BACnet device instance of the device at the address
    """

    ip_address: str
    port: int
    device_instance: int

    def __str__(self):
        return f"{self.ip_address}:{self.port}"


@dataclass(frozen=True)
class ObjectIdentifier:
    """
    A BACnet object on a device: its type and instance

    object_type: its type as BACpypes3 names it, e.g. "analog-output"
    object_instance: its instance number on the device
    """

    object_type: str
    object_instance: int

    def to_tuple(self):
        return astuple(self)


@dataclass(frozen=True)
class SubscriptionID:
    """
    A BACnet object on a device, which the IOC subscribes to

    socket_address: the device's address
    object_id: the object on the device
    """

    socket_address: IPv4SocketAddress
    object_id: ObjectIdentifier

    def __str__(self):
        return (
            f"{self.object_id.object_type},{self.object_id.object_instance} on "
            f"device {self.socket_address.device_instance} at {self.socket_address}"
        )
