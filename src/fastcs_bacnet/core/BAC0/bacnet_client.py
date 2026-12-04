import asyncio
import time

from BAC0 import lite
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


class BacnetClient:
    """
    Creates and stores DeviceSubscription s for given SubscriptionIDs

    Does NOT handle them
    """

    _devices: dict[IPv4SocketAddress, DeviceSubscription]

    def __init__(
        self,
        bacnet_client: lite,
        initial_subscriptions: list[SubscriptionID] | None = None,
        subscription_lifetime: int = 3600,
        initial_update_timeout: float = 30.0,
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
        """
        self._subscription_lifetime = subscription_lifetime
        self._initial_update_timeout = initial_update_timeout

        self._bacnet_client = bacnet_client

        self._devices = {}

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

        if subscription_id.socket_address not in self._devices:
            self._devices[subscription_id.socket_address] = DeviceSubscription(
                self._bacnet_client,
                subscription_id.socket_address,
                initial_update_timeout=self._initial_update_timeout,
            )

        self._devices[subscription_id.socket_address].add_subscription(
            subscription_id.object_id,
            self._subscription_lifetime,
            callback=callback,
        )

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
        return self._devices[subscription_id.socket_address].get_subscription(
            subscription_id.object_id
        )

    def get_subscription_ids(self) -> set[SubscriptionID]:
        subscription_ids: set[SubscriptionID] = set()
        for device in self._devices.values():
            subscription_ids = subscription_ids | device.get_subscription_ids()

        return subscription_ids

    def get_devices(self) -> list[DeviceSubscription]:
        return list(self._devices.values())
