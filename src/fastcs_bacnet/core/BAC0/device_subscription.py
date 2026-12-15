"""The subscriptions to one device's objects: starting them, retrying them,
and renewing them when the device restarts"""

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

from BAC0 import lite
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
    The subscriptions to one device's objects, and when they are started

    Its subscriptions are started one at a time, and if the device does not
    respond, the rest are left until it is heard from again (see
    _for_each_subscription). Inactive subscriptions are retried when it is heard
    from (see _retry_inactive_subscriptions), and its I-Am, as when it restarts,
    renews its active subscriptions and starts its inactive ones (see
    _handle_iams).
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
    _iam_handling_task: asyncio.Task
    # When (time.time()) this object was made, and when the device was last
    # heard from (a CoV update or an I-Am), if it has been
    _created: float
    _last_contact: float | None = None

    def __init__(
        self,
        bac0: lite,
        socket_address: IPv4SocketAddress,
        initial_update_timeout: float = 30.0,
    ):
        """
        Initialises variables and starts the I-Am handling and retry processes.
        BacnetClient passes on the device's I-Ams, see iam_received.

        bac0: The BAC0 application BACnet is sent and received with
        socket_address: Address of the device this object represents
        initial_update_timeout: Longest time (in seconds) to wait for the first
            update from a subscription before starting the next one. It should
            be longer than BAC0 takes to give up on a request (APDU timeout
            times retries), so that an unreachable device is noticed.
        """

        self._bac0 = bac0
        self._socket_address = socket_address
        self._initial_update_timeout = initial_update_timeout
        self._object_subscriptions = {}
        self._start_lock = asyncio.Lock()
        self._heard_from = asyncio.Event()
        self._iam_received = asyncio.Event()
        self._created = time.time()

        # References are kept to the tasks, so they are not garbage collected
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
            self._bac0,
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

    def iam_received(self, device_instance: int):
        """
        Called for each I-Am from the device's address, which is left for
        _handle_iams, so it does not hold up BACpypes3's processing of it

        device_instance: The device instance the I-Am gives, reported if it is
            not the one expected at the address. Subscriptions are sent to the
            address, so the I-Am is handled either way.
        """
        if device_instance != self._socket_address.device_instance:
            logger.warning(
                f"I-Am from {self._socket_address} is from device "
                f"{device_instance}, but device "
                f"{self._socket_address.device_instance} is expected at that address"
            )
        logger.debug(f"Received I-Am from device {self._socket_address}")
        self._last_contact = time.time()
        self._iam_received.set()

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
                logger.info(f"Handling I-Am from device {self._socket_address}")
                # One pass after the other, with no retry between them
                async with self._start_lock:
                    if await self._for_each_subscription(
                        SubscriptionStatus.ACTIVE, ObjectSubscription.renew
                    ):
                        await self._for_each_subscription(
                            SubscriptionStatus.INACTIVE,
                            self._start_step(SubscriptionStatus.INACTIVE),
                        )
            except Exception:
                logger.exception(f"Exception handling I-Am from {self._socket_address}")
            await asyncio.sleep(IAM_INTERVAL)

    async def start_subscriptions(self):
        """
        Starts the subscriptions not started yet, one at a time (see
        _start_subscriptions_from_state)
        """
        await self._start_subscriptions_from_state(SubscriptionStatus.NOT_STARTED)

    async def _retry_inactive_subscriptions(self):
        """
        Indefinitely retries inactive subscriptions when an update arrives from
        the device, at most once per RETRY_INTERVAL, and every
        REFUSED_RETRY_INTERVAL if none does. Subscriptions the device refused are
        only retried once per REFUSED_RETRY_INTERVAL.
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
        device does not respond, the rest are left until it is heard from again
        (see _for_each_subscription).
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

        If the device does not respond at all, the rest are left, rather than
        each waiting for the request to time out. Those not started yet are
        marked inactive, so they are started with the other inactive ones: on the
        device's next I-Am (see _handle_iams), or by the retries (see
        _retry_inactive_subscriptions).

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
                    f"{len(skipped)} more subscription(s) until it is heard from again"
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
