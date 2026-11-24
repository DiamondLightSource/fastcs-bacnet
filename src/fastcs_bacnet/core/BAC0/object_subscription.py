import asyncio
from collections.abc import Callable
from enum import Enum
from typing import Any

from BAC0 import lite
from BAC0.core.functions.CoV import COVSubscription
from bacpypes3.apdu import AbortPDU, AbortReason
from bacpypes3.service.cov import PropertyIdentifier, SubscriptionContextManager
from fastcs.logging import logger

from fastcs_bacnet.core.BAC0.callback_holder import CovCallbackHolder
from fastcs_bacnet.core.BAC0.subscription_id import SubscriptionID


class SubscriptionStatus(Enum):
    NOT_STARTED = 0
    STARTING = 1
    ACTIVE = 2
    INACTIVE = 3


class SusbcriptionObjectNotIntialisedError(Exception):
    pass


class ObjectSubscription:
    """
    Represents a single change of value subscription to a bacnet object
    """

    _subscription_object: COVSubscription | None = None
    _subscription_status: SubscriptionStatus = SubscriptionStatus.NOT_STARTED
    cov_callback_holder: CovCallbackHolder
    _failed_subscription_callback: Callable[[bool], None] | None
    _decorate_subscription_task: asyncio.Task | None
    _present_value: Any = None
    # Set when the first update arrives after starting, or the start fails
    _first_response: asyncio.Event
    # The exception that made the last start fail, if it did
    _start_error: BaseException | None = None

    def __init__(
        self,
        bacnet_client: lite,
        subscription_id: SubscriptionID,
        lifetime: int = 3600,
        failed_subscription_callback: Callable[[bool], None] | None = None,
    ):
        """
        Initialises variables and starts a subscription to a bacnet object

        bacnet_client: BAC0 bacnet device that can interact with bacnet objects
        subscription_id: dataclass used to identify an object on a bacnet device
        lifetime: length of subscription (in seconds)
        failed_subscription_callback: procedure that runs when a cov request is sent out
            and fails
            The boolean parameter argument is True when it is the initial subscription
            request and False when refreshing the subscription (automatically done by
            BAC0)
        """
        self._bacnet_client = bacnet_client
        self._subscription_id = subscription_id
        self._lifetime = lifetime
        self.cov_callback_holder = CovCallbackHolder()
        self._first_response = asyncio.Event()

        # If we recieve a CoV update we know the subscription is active
        def set_active(*_):
            self._subscription_status = SubscriptionStatus.ACTIVE
            self._first_response.set()

        # Keep a local copy of the present value. This is mostly for testing.
        def set_value(property_identifier: str, property_value: Any):
            if property_identifier == PropertyIdentifier.presentValue:
                self._present_value = property_value

        self.cov_callback_holder.add(set_active)
        self.cov_callback_holder.add(set_value)

        self._failed_subscription_callback = failed_subscription_callback

    def start_subscription_with_state(self, state: SubscriptionStatus) -> bool:
        """
        Starts the subscription to the bacnet object if it matches the input state

        Returns False if the subscription is not in the state
        """
        if self._subscription_status != state:
            return False
        self._subscription_status = SubscriptionStatus.STARTING
        self._first_response.clear()
        self._start_error = None

        self._make_new_subscription_object()
        return True

    def _make_new_subscription_object(self):
        # This is EXACTLY how address is assigned in lite.cov()
        # using a string in place of the complicated Address metaclass
        # using a BAC0.lite in place of BAC0Application
        # https://github.com/ChristianTremblay/BAC0/blob/main/BAC0/scripts/Lite.py#L516
        self._subscription_object = COVSubscription(
            address=str(self._subscription_id.socket_address),  # type: ignore
            objectID=self._subscription_id.object_id.to_tuple(),
            lifetime=self._lifetime,
            confirmed=False,
            callback=self.cov_callback_holder.run_callbacks,
            BAC0App=self._bacnet_client,  # type: ignore
        )
        run_task = asyncio.create_task(self._run())
        self._subscription_object.task = run_task

        self._decorate_subscription_task = asyncio.create_task(
            self._decorate_resubscribe(self._subscription_object, run_task)
        )

        return True

    async def wait_for_first_response(self, timeout: float) -> bool:
        """
        Waits until the first CoV update arrives after starting, or starting fails

        timeout: longest time to wait (in seconds)

        Returns False if neither happened within the timeout. The subscription is
        left as it is, so a late update still makes it active.
        """
        try:
            await asyncio.wait_for(self._first_response.wait(), timeout)
        except TimeoutError:
            return False
        return True

    def device_unreachable(self) -> bool:
        """
        True if the last start failed because the device did not respond at all,
        rather than rejecting the request for this object
        """
        return (
            isinstance(self._start_error, AbortPDU)
            and self._start_error.apduAbortRejectReason == AbortReason.noResponse
        )

    def mark_inactive(self):
        """
        Marks a subscription that has not been started as inactive without trying
        to start it, so it is started with the other inactive subscriptions when
        the device is next heard from
        """
        if self._subscription_status == SubscriptionStatus.NOT_STARTED:
            self._subscription_status = SubscriptionStatus.INACTIVE

    async def _run(self):
        """
        Starts the subscription

        Calls failed subscription callback if an error occurs
        """

        if self._subscription_object is None:
            raise SusbcriptionObjectNotIntialisedError(
                f"Subscription {self._subscription_id} started before "
                f"its COVSubscription has been created"
            )
        try:
            await self._subscription_object.run()
        except asyncio.CancelledError:
            logger.info(f"Subscription cancelled for {self._subscription_id}")
        except BaseException as e:
            logger.exception(
                f"Exception in starting subscription for object "
                f"{self._subscription_id.object_id.object_type},"
                f"{self._subscription_id.object_id.object_instance}:"
            )
            self._start_error = e
            self._on_failed_subscription(True)

    async def _decorate_resubscribe(
        self, subscription_object: COVSubscription, run_task: asyncio.Task
    ):
        """
        Decorates resubscription method so that failed subscription
        callback is called if an error occurs

        subscription_object: the subscription to decorate
        run_task: the task running subscription_object. If it finishes before the
            subscription is made, the subscription failed and there is nothing to
            decorate.
        """

        # scm: subscription context manager
        scm_key = (
            subscription_object.address,
            subscription_object.process_identifier,
        )

        # BACpypes3 only adds the scm to the app's cov dictionary once the device
        # has accepted the subscription, so poll until then, or until the
        # subscription has failed and never will be
        while scm_key not in self._bacnet_client.this_application.app._cov_contexts:  # noqa: SLF001
            if run_task.done():
                return
            await asyncio.sleep(0.1)

        # To add a callback on resubscription we need to go down to the BacPyPes3 layer
        # Specifically, we need to get the SubscriptionContextManager as this is what
        # handles the resubscription
        # Accessing the _cov_contexts private dictionary is the only way to get it
        subscription_context_manager: SubscriptionContextManager = (
            self._bacnet_client.this_application.app._cov_contexts[scm_key]  # noqa: SLF001
        )

        # manual decoration funciton
        def decorate_refresh_subscription(refresh_subscription):

            # then tries to refresh subscription
            # and calls _on_failed_subscription if it doesnt work
            async def decorated_refresh_subscription(*args):

                try:
                    await refresh_subscription(*args)
                except BaseException:
                    logger.exception("Exception in refreshing subscription: ")
                    self._on_failed_subscription(False)

            return decorated_refresh_subscription

        # replace refresh_subscription with its decorated version
        subscription_context_manager.refresh_subscription = (
            decorate_refresh_subscription(
                subscription_context_manager.refresh_subscription
            )
        )

    def _on_failed_subscription(self, first_attempt: bool):
        """
        Called when subscription or resubscription fails

        first_attempt: True on subscription and False on resubscription
        """
        logger.warning(
            f"{'Subscription' if first_attempt else 'Resubscription'} failed: "
            f"{self._subscription_id}"
        )
        self._subscription_status = SubscriptionStatus.INACTIVE
        if first_attempt:
            self._first_response.set()
        if self._failed_subscription_callback is not None:
            self._failed_subscription_callback(first_attempt)

    def get_subscription_id(self) -> SubscriptionID:
        return self._subscription_id

    def get_status(self) -> SubscriptionStatus:
        return self._subscription_status
