import asyncio
import time
from collections.abc import Mapping
from typing import cast

from BAC0 import lite
from bacpypes3.apdu import IAmRequest
from bacpypes3.pdu import PDU, Address
from fastcs.logging import logger

from fastcs_bacnet.core.BAC0.callback_holder import CovCallback
from fastcs_bacnet.core.BAC0.device_subscription import DeviceSubscription
from fastcs_bacnet.core.BAC0.object_subscription import (
    ObjectSubscription,
    SubscriptionStatus,
)
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    SubscriptionID,
)
from fastcs_bacnet.core.BAC0.undecodable_packets import (
    DECODING_ERRORS,
    UndecodablePackets,
)
from fastcs_bacnet.core.ip_mapping import MappedDevice


class BacnetClient:
    """
    Creates and stores DeviceSubscription s for given SubscriptionIDs

    Does NOT handle them
    """

    # By the BACpypes3 address of each device, which its I-Ams come from
    _devices: dict[Address, DeviceSubscription]

    def __init__(
        self,
        bacnet_client: lite,
        initial_subscriptions: list[SubscriptionID] | None = None,
        subscription_lifetime: int = 3600,
        initial_update_timeout: float = 30.0,
        ip_mapping: Mapping[int, MappedDevice] | None = None,
    ):
        """
        bacnet_client: BAC0 object used to interact with actual bacnet objects
        initial_subscriptions: The subscriptions that are created on construction
            Subscriptions are NOT automatically started after being created,
            a start_subscriptions() call must be made
        subscription_lifetime: Time that subscriptions last (in seconds)
            This WILL affect the amount of traffic on the network (a message
           must be sent to renew the subscription) and so should be set to 1+ hours
        initial_update_timeout: Longest time (in seconds) to wait for the first
            update from a subscription before starting the next one on the same
            device. See DeviceSubscription.
        ip_mapping: Each device's address and description, by its instance, from
            the Device to IP mapping file, which lists every device served or to
            be served. Packets that cannot be decoded are reported with the
            device that sent them, or as from a device not in it.
        """
        self._subscription_lifetime = subscription_lifetime
        self._initial_update_timeout = initial_update_timeout

        self._bacnet_client = bacnet_client

        self._devices = {}
        self._undecodable_packets = UndecodablePackets(
            {
                str(_address(device.socket_address)): str(device)
                for device in (ip_mapping or {}).values()
            }
        )
        self._hook_iam_processing()
        self._hook_packet_decoding()

        if initial_subscriptions is not None:
            for subscription_id in initial_subscriptions:
                self.add_subscription(subscription_id)

    def add_subscription(
        self,
        subscription_id: SubscriptionID,
        callback: CovCallback | None = None,
    ):
        """
        Creates a subscription to a device on an object

        subscription_id: Identifier used to find the object to subscribe to
        callback: Procedure that is called when a change of value (CoV) update is
            received from the device
            If None no callback function will be used
        """

        socket_address = subscription_id.socket_address
        address = _address(socket_address)
        device = self._devices.get(address)
        if device is None:
            device = DeviceSubscription(
                self._bacnet_client,
                socket_address,
                initial_update_timeout=self._initial_update_timeout,
            )
            self._devices[address] = device
        elif device.get_device_instance() != socket_address.device_instance:
            raise ValueError(
                f"Devices {device.get_device_instance()} and "
                f"{socket_address.device_instance} are both at address "
                f"{socket_address}, but only one device can be reached there"
            )

        device.add_subscription(
            subscription_id.object_id,
            self._subscription_lifetime,
            callback=callback,
        )

    def _hook_iam_processing(self):
        """
        Passes each I-Am the application receives to the device it is from,
        before BACpypes3 processes it as usual

        BACpypes3 hands each I-Am to the application's do_IAmRequest, which is
        meant to be overridden in a subclass. BAC0 makes the application, so it
        is replaced on that one object instead.
        """
        app = self._bacnet_client.this_application.app
        process_iam = app.do_IAmRequest

        async def do_IAmRequest(apdu: IAmRequest) -> None:  # noqa: N802
            # An error here must not stop BACpypes3 processing the I-Am
            try:
                self._iam_received(apdu)
            except Exception:
                logger.exception(f"Exception handling I-Am from {apdu.pduSource}")
            await process_iam(apdu)

        app.do_IAmRequest = do_IAmRequest

    def _hook_packet_decoding(self):
        """
        Reports the packets BACpypes3 cannot decode (see undecodable_packets.py),
        rather than letting the error end the task BACpypes3 receives them in

        The application's service access point decodes each packet the
        application receives, in its confirmation method. Like do_IAmRequest, it
        is replaced on the one object BAC0 makes.
        """
        asap = self._bacnet_client.this_application.app.asap
        process_packet = asap.confirmation

        async def confirmation(pdu: PDU) -> None:
            # Copied first, as decoding consumes it
            data = bytes(pdu.pduData)
            try:
                await process_packet(pdu)
            except DECODING_ERRORS as error:
                self._undecodable_packets.received(str(pdu.pduSource), data, error)

        asap.confirmation = confirmation

    def get_undecodable_packet_count(self) -> int:
        """
        How many packets received could not be decoded, so were ignored, other
        than unconfirmed private transfers which are always ignored.
        """
        return self._undecodable_packets.get_count()

    def _iam_received(self, apdu: IAmRequest):
        """Passes an I-Am to the device it is from, if it is one served here"""
        source = apdu.pduSource
        if source is None or apdu.iAmDeviceIdentifier is None:
            return
        device = self._devices.get(source)
        # I-Ams from other devices, e.g. answering other clients' Who-Is
        # requests, are left to BACpypes3
        if device is None:
            return
        # An ObjectIdentifier is a tuple of object type and instance, but
        # BACpypes3 makes its types with a metaclass pyright does not follow
        _, device_instance = cast(tuple[object, int], apdu.iAmDeviceIdentifier)
        device.iam_received(device_instance)

    async def start_subscriptions(self):
        """
        Starts every subscription, with all devices being started at once

        Returns when every device has finished starting its subscriptions
        """
        start_time = time.monotonic()

        async with asyncio.TaskGroup() as group:
            for device in self._devices.values():
                group.create_task(device.start_subscriptions())

        statuses = [
            subscription.get_status()
            for device in self._devices.values()
            for subscription in device.get_subscriptions()
        ]
        active = statuses.count(SubscriptionStatus.ACTIVE)
        logger.info(
            f"Started subscriptions to {len(self._devices)} device(s) in "
            f"{time.monotonic() - start_time:.1f}s: {active} of {len(statuses)} "
            "active"
        )

    def get_subscription(self, subscription_id: SubscriptionID) -> ObjectSubscription:
        return self._devices[_address(subscription_id.socket_address)].get_subscription(
            subscription_id.object_id
        )

    def get_subscription_ids(self) -> set[SubscriptionID]:
        subscription_ids: set[SubscriptionID] = set()
        for device in self._devices.values():
            subscription_ids = subscription_ids | device.get_subscription_ids()

        return subscription_ids

    def get_devices(self) -> list[DeviceSubscription]:
        return list(self._devices.values())


def _address(socket_address: IPv4SocketAddress) -> Address:
    """
    The BACpypes3 address of a device, as its I-Ams give it. As a string, it
    leaves out the port if it is the standard one, as a packet's sender does.
    """
    return Address(str(socket_address))
