import asyncio
from collections.abc import Callable
from enum import Enum
from typing import Any

from BAC0 import lite
from bacpypes3.apdu import AbortPDU, AbortReason, ErrorRejectAbortNack
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier
from bacpypes3.service.cov import PropertyIdentifier, SubscriptionContextManager
from fastcs.logging import logger

from fastcs_bacnet.core.BAC0.callback_holder import CovCallbackHolder
from fastcs_bacnet.core.BAC0.subscription_id import SubscriptionID


class SubscriptionStatus(Enum):
    NOT_STARTED = 0
    STARTING = 1
    ACTIVE = 2
    INACTIVE = 3


class ObjectSubscription:
    """
    Represents a single change of value subscription to a bacnet object

    Each start runs a task holding a BACpypes3 subscription open, which BACpypes3
    renews before it expires. If the subscription cannot be made, or a renewal
    fails, the task ends and the subscription is closed, so it can be started
    again without leaving the old one behind.
    """

    _subscription_status: SubscriptionStatus = SubscriptionStatus.NOT_STARTED
    cov_callback_holder: CovCallbackHolder
    _failed_subscription_callback: Callable[[bool], None] | None
    # The task holding the subscription open, from the latest start
    _run_task: asyncio.Task | None = None
    _present_value: Any = None
    # Set when the first update arrives after starting, or the start fails
    _first_response: asyncio.Event
    # The exception that made the last start fail, if it did
    _start_error: BaseException | None = None
    # Why the subscription is inactive, for reporting
    _inactive_reason: str = ""
    # The exception that ended the subscription after it was made, if one did
    _error_after_subscribing: BaseException | None = None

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
            request and False when renewing the subscription (automatically done by
            BACpypes3)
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
        self._error_after_subscribing = None

        self._make_new_subscription_object()
        return True

    def _make_new_subscription_object(self):
        # Close any subscription from an earlier start before making a new one
        self._stop()
        self._run_task = asyncio.create_task(self._run())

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

    def refused(self) -> bool:
        """
        True if the last start failed because the device refused it, rather than
        not responding. Hearing from the device again will not change that.
        """
        return self._start_error is not None and not self.device_unreachable()

    def mark_inactive(self):
        """
        Marks a subscription that has not been started as inactive without trying
        to start it, so it is started with the other inactive subscriptions when
        the device is next heard from
        """
        if self._subscription_status == SubscriptionStatus.NOT_STARTED:
            self._subscription_status = SubscriptionStatus.INACTIVE
            self._inactive_reason = "not tried, device did not respond"

    def not_responding_reason(self) -> str | None:
        """
        Why updates are not being received from the object, or None if they are
        """
        match self._subscription_status:
            case SubscriptionStatus.ACTIVE:
                return None
            case SubscriptionStatus.NOT_STARTED:
                return "not started"
            case SubscriptionStatus.STARTING:
                return "no update yet"
            case SubscriptionStatus.INACTIVE:
                return self._inactive_reason

    async def _run(self):
        """
        Makes the subscription and holds it open, running the callbacks for each
        CoV update, until the task is cancelled or the subscription fails

        Calls the failed subscription callback if it fails. Leaving the
        change_of_value context closes the subscription in BACpypes3, so updates
        for it are no longer received.
        """
        app = self._bacnet_client.this_application.app
        subscribed = False
        try:
            # BACpypes3 chooses a process identifier not in use for the device
            async with app.change_of_value(
                Address(str(self._subscription_id.socket_address)),
                # BACpypes3 makes its types with a metaclass pyright does not follow
                ObjectIdentifier(self._subscription_id.object_id.to_tuple()),  # type: ignore[arg-type]
                issue_confirmed_notifications=False,
                lifetime=self._lifetime,
            ) as subscription_context:
                subscribed = True
                self._wrap_refresh_subscription(subscription_context)

                while True:
                    identifier, value = await subscription_context.get_value()
                    # Handled one at a time, so updates are handled in order. The
                    # callbacks are typed as taking a str identifier, but have
                    # always been given a PropertyIdentifier.
                    await self.cov_callback_holder.run_callbacks(identifier, value)  # type: ignore[arg-type]
        except asyncio.CancelledError:
            logger.info(f"Subscription closed for {self._subscription_id}")
            raise
        # BACnet errors from BACpypes3 are BaseExceptions, not Exceptions. Others
        # that are not Exceptions, e.g. KeyboardInterrupt, are left to propagate.
        except (ErrorRejectAbortNack, Exception) as e:
            logger.exception(
                f"Exception in {'' if subscribed else 'starting '}subscription for "
                f"object {self._subscription_id.object_id.object_type},"
                f"{self._subscription_id.object_id.object_instance}:"
            )
            if subscribed:
                self._error_after_subscribing = e
            else:
                self._start_error = e
            self._on_failed_subscription(not subscribed)

    def _wrap_refresh_subscription(
        self, subscription_context: SubscriptionContextManager
    ):
        """
        Wraps the subscription's renewal so a failure is reported, and closes the
        subscription

        BACpypes3 renews the subscription in a task of its own, which does not
        schedule another renewal after a failure. So the subscription would expire
        on the device, while staying open here to receive any late updates.
        """
        refresh_subscription = subscription_context.refresh_subscription

        async def report_failed_refresh_subscription():
            try:
                await refresh_subscription()
            except (ErrorRejectAbortNack, Exception):
                logger.exception("Exception in renewing subscription: ")
                self._stop()
                self._on_failed_subscription(False)

        subscription_context.refresh_subscription = report_failed_refresh_subscription

    def _stop(self):
        """Closes the subscription, if it is open"""
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()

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
        self._inactive_reason = self._describe_failure(first_attempt)
        if first_attempt:
            self._first_response.set()
        if self._failed_subscription_callback is not None:
            self._failed_subscription_callback(first_attempt)

    def _describe_failure(self, first_attempt: bool) -> str:
        error = self._error_after_subscribing
        if error is not None:
            return f"failed ({type(error).__name__}: {error})"
        if not first_attempt:
            return "renewal failed"
        if self.device_unreachable():
            return "no response"
        if isinstance(self._start_error, ErrorRejectAbortNack):
            return f"refused ({self._start_error})"
        if self._start_error is not None:
            return f"failed ({type(self._start_error).__name__}: {self._start_error})"
        return "failed"

    def get_subscription_id(self) -> SubscriptionID:
        return self._subscription_id

    def get_status(self) -> SubscriptionStatus:
        return self._subscription_status
