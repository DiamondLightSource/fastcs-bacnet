import asyncio

from BAC0 import lite
from bacpypes3.pdu import Address
from bacpypes3.service.device import WhoIsFuture
from fastcs.logging import logger

from fastcs_bacnet.core.BAC0.callback_holder import CovCallback
from fastcs_bacnet.core.BAC0.object_subscription import (
    ObjectSubscription,
    SubscriptionStatus,
)
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)


class DeviceSubscription:
    """
    Stores all subscriptions to a specific device

    For recording and handling down subscriptions
    An intermediate between BacnetClient and ObjectSubscription s
    """

    _object_subscriptions: dict[ObjectIdentifier, ObjectSubscription]
    # Held while subscriptions are being started, so only one pass over this
    # device's subscriptions runs at a time
    _start_lock: asyncio.Lock
    _task_pool: set[asyncio.Task]

    def __init__(
        self,
        bacnet_client: lite,
        socket_address: IPv4SocketAddress,
        initial_update_timeout: float = 30.0,
    ):
        """
        Initialises variables and starts Iam listening process

        bacnet_client: BAC0 device object for listening to Bacnet network
        socket_address: Address of the device this object represents
        initial_update_timeout: Longest time (in seconds) to wait for the first
            update from a subscription before starting the next one. It should
            be longer than BAC0 takes to give up on a request (APDU timeout
            times retries), so that an unreachable device is noticed.
        """

        self._bacnet_client = bacnet_client
        self._socket_address = socket_address
        self._initial_update_timeout = initial_update_timeout
        self._object_subscriptions = {}
        self._start_lock = asyncio.Lock()
        self._task_pool = set()

        asyncio.create_task(self._listen_for_iam())

    def add_subscription(
        self,
        object_id: ObjectIdentifier,
        lifetime: int,
        callback: CovCallback | None = None,
    ):
        """
        Creates a subscription to a bacnet device but does not start it
        """

        if object_id in self._object_subscriptions:
            logger.error(
                f"Subscription for object "
                f"{object_id}"
                f" already exists on device "
                f"{self._socket_address}"
            )
            return

        subscription_id = SubscriptionID(self._socket_address, object_id)

        object_subscription = ObjectSubscription(
            self._bacnet_client,
            subscription_id,
            lifetime=lifetime,
        )

        if callback is not None:
            object_subscription.cov_callback_holder.add(callback)

        async def start_inactive_subscriptions_wrapper(*_):
            await self._start_subscriptions_from_state(SubscriptionStatus.INACTIVE)

        object_subscription.cov_callback_holder.add(
            start_inactive_subscriptions_wrapper
        )

        self._object_subscriptions[object_id] = object_subscription

    def remove_subscription(self, object_id: ObjectIdentifier):
        self._object_subscriptions.pop(object_id)

    def get_subscriptions(self) -> list[ObjectSubscription]:
        return list(self._object_subscriptions.values())

    def get_subscription(self, object_id: ObjectIdentifier) -> ObjectSubscription:
        return self._object_subscriptions[object_id]

    def get_subscription_ids(self) -> set[SubscriptionID]:
        return {
            subscription.get_subscription_id()
            for subscription in self._object_subscriptions.values()
        }

    async def _listen_for_iam(self):
        """
        Indefinitely listens for an IAm message from the device this object represents

        When one is recieved, all down subscriptions are restarted
        """
        app = self._bacnet_client.this_application.app

        # This looks stupid but its exactly how they do it in BACpypes3
        # https://github.com/JoelBender/BACpypes3/blob/main/bacpypes3/service/device.py#L184
        if not hasattr(app, "_who_is_futures"):
            app._who_is_futures = []  # noqa: SLF001

        device_found = []
        while len(device_found) == 0:
            who_is_future = WhoIsFuture(
                app, Address(str(self._socket_address)), None, None, 3600
            )
            # In future handling code app needs to remove future from the list
            # An exception will be raised if we dont add it
            app._who_is_futures.append(who_is_future)  # noqa: SLF001

            # This will wait until it hears an IAm from the given IP address
            # OR until it times out (hardcoded to an hour right now)
            # returns a list of IAms that match the IP
            # empty list means nothing was returned
            device_found = await who_is_future.future

        logger.debug(f"Received Iam from device {self._socket_address}")

        await self._start_subscriptions_from_state(SubscriptionStatus.INACTIVE)

        # restarts the listening task
        task = asyncio.create_task(self._listen_for_iam())
        self._task_pool.add(task)
        task.add_done_callback(self._task_pool.discard)

    async def start_subscriptions(self):
        await self._start_subscriptions_from_state(SubscriptionStatus.NOT_STARTED)

    async def _start_subscriptions_from_state(self, state: SubscriptionStatus):
        """
        Starts the subscriptions that are in a specific state, one at a time

        Each subscription is given until its first update arrives, it fails, or
        the initial update timeout passes before the next is started, so the
        device only handles one subscription request at a time.

        If the device does not respond at all, the remaining subscriptions are
        marked inactive rather than each waiting for the request to time out. They
        are started when an IAm is next received from the device.
        """

        async with self._start_lock:
            to_start = [
                subscription
                for subscription in self._object_subscriptions.values()
                if subscription.get_status() == state
            ]

            for index, object_subscription in enumerate(to_start):
                # Skip it if its state changed while waiting for the lock
                if not object_subscription.start_subscription_with_state(state):
                    continue

                responded = await object_subscription.wait_for_first_response(
                    self._initial_update_timeout
                )
                if not responded:
                    logger.warning(
                        f"No update from {object_subscription.get_subscription_id()} "
                        f"within {self._initial_update_timeout}s of subscribing, "
                        "starting the next subscription"
                    )
                elif object_subscription.device_unreachable():
                    skipped = to_start[index + 1 :]
                    for subscription in skipped:
                        subscription.mark_inactive()
                    logger.warning(
                        f"Device {self._socket_address} did not respond, leaving "
                        f"{len(skipped)} more subscription(s) until it sends an IAm"
                    )
                    return
