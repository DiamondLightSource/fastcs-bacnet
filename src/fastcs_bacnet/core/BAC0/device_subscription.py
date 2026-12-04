import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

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

# Shortest time (in seconds) between retries of a device's inactive subscriptions
# when it is heard from, so a busy device does not cause a retry on every update
RETRY_INTERVAL = 60.0
# Time (in seconds) between retries of subscriptions the device refused, as
# hearing from the device will not change its answer. An I-Am from the device
# retries them at once, as it may have restarted with different objects.
REFUSED_RETRY_INTERVAL = 3600.0
# Shortest time (in seconds) between handling I-Ams from a device. Handling one
# renews every active subscription to the device, and a device also sends I-Ams
# in reply to other clients' Who-Is requests, so this limits the extra traffic.
# An I-Am arriving sooner is handled once the time has passed, as it may be from
# a restart.
IAM_INTERVAL = 60.0

# One subscription's part of a pass over a device's subscriptions (see
# DeviceSubscription._for_each_subscription), returning False if the device did
# not respond
type SubscriptionStep = Callable[[ObjectSubscription], Awaitable[bool]]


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
    # Set when a CoV update arrives from the device, showing it is reachable
    _heard_from: asyncio.Event
    # Set when an I-Am arrives from the device, until it is handled
    _iam_received: asyncio.Event
    _retry_task: asyncio.Task
    _iam_task: asyncio.Task
    _iam_handling_task: asyncio.Task
    # When (time.time()) this object was made, and when the device was last
    # heard from (a CoV update or an I-Am), if it has been
    _created: float
    _last_contact: float | None = None

    def __init__(
        self,
        bacnet_client: lite,
        socket_address: IPv4SocketAddress,
        initial_update_timeout: float = 30.0,
    ):
        """
        Initialises variables and starts the I-Am listening and handling, and
        retry processes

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
        self._heard_from = asyncio.Event()
        self._iam_received = asyncio.Event()
        self._created = time.time()

        # References are kept to the tasks, so they are not garbage collected
        self._iam_task = asyncio.create_task(self._listen_for_iam())
        self._iam_handling_task = asyncio.create_task(self._handle_iams())
        self._retry_task = asyncio.create_task(self._retry_inactive_subscriptions())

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

        # Only signal the retry task, so handling the update does not wait for
        # any retries
        def heard_from_device(*_):
            self._last_contact = time.time()
            self._heard_from.set()

        object_subscription.cov_callback_holder.add(heard_from_device)

        self._object_subscriptions[object_id] = object_subscription

    def get_subscriptions(self) -> list[ObjectSubscription]:
        return list(self._object_subscriptions.values())

    def get_subscription(self, object_id: ObjectIdentifier) -> ObjectSubscription:
        return self._object_subscriptions[object_id]

    def get_device_instance(self) -> int:
        return self._socket_address.device_instance

    def get_last_contact(self) -> float | None:
        """When (time.time()) the device was last heard from, or None if never"""
        return self._last_contact

    def get_created(self) -> float:
        """When (time.time()) this started tracking the device"""
        return self._created

    def get_subscription_ids(self) -> set[SubscriptionID]:
        return {
            subscription.get_subscription_id()
            for subscription in self._object_subscriptions.values()
        }

    async def _listen_for_iam(self):
        """
        Indefinitely listens for an I-Am message from the device this object represents

        Each one is left for _handle_iams, so listening carries on while it is
        handled. An error is logged, and listening starts again after
        RETRY_INTERVAL.
        """
        while True:
            try:
                await self._wait_for_iam()

                logger.debug(f"Received I-Am from device {self._socket_address}")
                self._last_contact = time.time()
                self._iam_received.set()
            except Exception:
                logger.exception(
                    f"Exception listening for I-Am from {self._socket_address}"
                )
                await asyncio.sleep(RETRY_INTERVAL)

    async def _handle_iams(self):
        """
        Indefinitely handles I-Ams from the device, at most once per IAM_INTERVAL

        A device that restarts loses its subscriptions, but they still look
        active here, so its I-Am renews the active subscriptions to make them
        again, then restarts the inactive ones. I-Ams arriving within IAM_INTERVAL
        of the last one handled are handled together once it has passed.
        """
        while True:
            await self._iam_received.wait()
            self._iam_received.clear()
            # An error in handling one I-Am must not stop later ones being handled
            try:
                logger.debug(f"Handling I-Am from device {self._socket_address}")
                # One pass after the other, with no retry between them
                async with self._start_lock:
                    if await self._for_each_subscription(
                        SubscriptionStatus.ACTIVE, renew
                    ):
                        await self._for_each_subscription(
                            SubscriptionStatus.INACTIVE,
                            self._start_step(SubscriptionStatus.INACTIVE),
                        )
            except Exception:
                logger.exception(f"Exception handling I-Am from {self._socket_address}")
            await asyncio.sleep(IAM_INTERVAL)

    async def _wait_for_iam(self):
        """Waits until an I-Am is received from the device"""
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
            # An exception will be raised if we don't add it
            app._who_is_futures.append(who_is_future)  # noqa: SLF001

            # This will wait until it hears an I-Am from the given IP address
            # OR until it times out (hardcoded to an hour right now)
            # returns a list of I-Ams that match the IP
            # empty list means nothing was returned
            device_found = await who_is_future.future

    async def start_subscriptions(self):
        await self._start_subscriptions_from_state(SubscriptionStatus.NOT_STARTED)

    async def _retry_inactive_subscriptions(self):
        """
        Indefinitely retries inactive subscriptions when the device is heard from,
        at most once per RETRY_INTERVAL. Subscriptions the device refused are only
        retried once per REFUSED_RETRY_INTERVAL.
        """
        loop = asyncio.get_running_loop()
        next_refused_retry = loop.time() + REFUSED_RETRY_INTERVAL

        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._heard_from.wait(),
                    max(0.0, next_refused_retry - loop.time()),
                )
            # Updates from now on are a reason for the next retry, not this one
            self._heard_from.clear()

            retry_refused = loop.time() >= next_refused_retry
            if retry_refused:
                next_refused_retry = loop.time() + REFUSED_RETRY_INTERVAL

            # An error in one pass must not end the task, or the device's
            # subscriptions would never be retried again
            try:
                await self._start_subscriptions_from_state(
                    SubscriptionStatus.INACTIVE, include_refused=retry_refused
                )
            except Exception:
                logger.exception(
                    f"Exception retrying subscriptions to {self._socket_address}"
                )
            await asyncio.sleep(RETRY_INTERVAL)

    async def _start_subscriptions_from_state(
        self, state: SubscriptionStatus, include_refused: bool = True
    ):
        """
        Starts the subscriptions that are in a specific state, one at a time

        include_refused: False to leave out subscriptions the device refused

        Each subscription is given until its first update arrives, it fails, or
        the initial update timeout passes before the next is started. If the
        device does not respond, the rest are left until it sends an I-Am (see
        _for_each_subscription).
        """
        async with self._start_lock:
            await self._for_each_subscription(
                state, self._start_step(state), include_refused
            )

    async def _for_each_subscription(
        self,
        state: SubscriptionStatus,
        step: SubscriptionStep,
        include_refused: bool = True,
    ) -> bool:
        """
        Takes a step, such as starting or renewing, for each subscription in a
        state, one at a time, so the device only handles one subscription request
        at a time. Must be called holding _start_lock.

        include_refused: False to leave out subscriptions the device refused

        If the device does not respond at all, the rest are left until it sends
        an I-Am rather than each waiting for the request to time out. Those not
        started yet are marked inactive, so they are started then.

        Returns False if the device did not respond
        """
        subscriptions = [
            subscription
            for subscription in self._object_subscriptions.values()
            if subscription.get_status() == state
            and (include_refused or not subscription.refused())
        ]

        for index, subscription in enumerate(subscriptions):
            if not await step(subscription):
                skipped = subscriptions[index + 1 :]
                for later in skipped:
                    later.mark_inactive()
                logger.warning(
                    f"Device {self._socket_address} did not respond, leaving "
                    f"{len(skipped)} more subscription(s) until it sends an I-Am"
                )
                return False
        return True

    def _start_step(self, state: SubscriptionStatus) -> SubscriptionStep:
        """
        Makes the step that starts a subscription in a state, and waits until its
        first update arrives, it fails, or the initial update timeout passes
        """

        async def start(subscription: ObjectSubscription) -> bool:
            # Skip it if its state changed while waiting for the lock
            if not subscription.start_subscription_with_state(state):
                return True

            responded = await subscription.wait_for_first_response(
                self._initial_update_timeout
            )
            if not responded:
                logger.warning(
                    f"No update from {subscription.get_subscription_id()} "
                    f"within {self._initial_update_timeout}s of subscribing, "
                    "starting the next subscription"
                )
                return True
            return not subscription.device_unreachable()

        return start


async def renew(subscription: ObjectSubscription) -> bool:
    """The step that renews a subscription, see ObjectSubscription.renew"""
    return await subscription.renew()
