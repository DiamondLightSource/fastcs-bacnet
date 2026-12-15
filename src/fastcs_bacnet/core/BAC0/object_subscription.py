"""One CoV subscription to a BACnet object, held open in a task of its own"""

import asyncio
from enum import Enum

from BAC0 import lite
from bacpypes3.apdu import AbortPDU, AbortReason, ErrorRejectAbortNack
from bacpypes3.pdu import Address
from bacpypes3.primitivedata import ObjectIdentifier
from bacpypes3.service.cov import SubscriptionContextManager
from fastcs.logging import logger

from fastcs_bacnet.core.BAC0.callback_holder import CovCallbackHolder
from fastcs_bacnet.core.BAC0.subscription_id import SubscriptionID


class SubscriptionStatus(Enum):
    """The state of an ObjectSubscription"""

    # Not started yet
    NOT_STARTED = 0
    # Started, and waiting for the first update
    STARTING = 1
    # Receiving updates: an update has arrived since it was started
    ACTIVE = 2
    # Failed, or not tried as the device did not respond, so waiting to be
    # started again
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
    # The task holding the subscription open, from the latest start
    _run_task: asyncio.Task | None = None
    # Set when the first update arrives after starting, or the subscription fails
    _first_response: asyncio.Event
    # The exception that made the last start fail, if it did
    _start_error: BaseException | None = None
    # Why the subscription is inactive, for reporting
    _inactive_reason: str = ""
    # The exception that ended the subscription after it was made, if one did
    _error_after_subscribing: BaseException | None = None
    # The open subscription's BACpypes3 context, while there is one
    _subscription_context: SubscriptionContextManager | None = None
    # The exception the last renewal failed with, if it did
    _renewal_error: BaseException | None = None

    def __init__(
        self,
        bac0: lite,
        subscription_id: SubscriptionID,
        lifetime: int = 3600,
    ):
        """
        Does not start the subscription: see start_subscription_with_state

        bac0: The BAC0 application BACnet is sent and received with
        subscription_id: dataclass used to identify an object on a bacnet device
        lifetime: length of subscription (in seconds)
        """
        self._bac0 = bac0
        self._subscription_id = subscription_id
        self._lifetime = lifetime
        self.cov_callback_holder = CovCallbackHolder()
        self._first_response = asyncio.Event()

        # If we receive a CoV update we know the subscription is active
        def set_active(*_):
            self._subscription_status = SubscriptionStatus.ACTIVE
            self._first_response.set()

        self.cov_callback_holder.add(set_active)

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
        self._renewal_error = None

        self._start_run_task()
        return True

    def _start_run_task(self):
        """
        Starts the task that makes the subscription and holds it open (see _run),
        closing the subscription from any earlier start first
        """
        self._stop()
        self._run_task = asyncio.create_task(self._run())

    async def wait_for_first_response(self, timeout: float) -> bool:
        """
        Waits until the first CoV update arrives after starting, or the
        subscription fails, whether or not it was made

        timeout: longest time to wait (in seconds)

        Returns False if neither happened within the timeout. The subscription is
        left as it is, so a late update still makes it active.
        """
        try:
            await asyncio.wait_for(self._first_response.wait(), timeout)
        except TimeoutError:
            return False
        return True

    async def renew(self) -> bool:
        """
        Sends the request for an active subscription again, as its renewal does

        A device that restarts loses its subscriptions, without anything failing
        here, as its notifications are unconfirmed. Renewing makes the
        subscription again on such a device, which then sends the current value.
        A device that kept the subscription just extends it. The next scheduled
        renewal is a lifetime from this one, rather than also being sent.

        Does nothing unless the subscription is active, or while it is already
        being renewed. If renewing fails, the subscription is closed and becomes
        inactive, as when its scheduled renewal fails.

        Returns False if the device did not respond, True otherwise
        """
        context = self._subscription_context
        if self._subscription_status != SubscriptionStatus.ACTIVE or context is None:
            return True
        renewing = context.refresh_subscription_task
        if renewing is not None and not renewing.done():
            return True

        # Replaced by the one refresh_subscription schedules
        if context.refresh_subscription_handle is not None:
            context.refresh_subscription_handle.cancel()
        self._renewal_error = None
        # Wrapped by _wrap_refresh_subscription, so failures are handled
        await context.refresh_subscription()
        return not _is_no_response(self._renewal_error)

    def device_unreachable(self) -> bool:
        """
        True if the last start failed because the device did not respond at all,
        rather than rejecting the request for this object
        """
        return _is_no_response(self._start_error)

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

        A failure is reported (see _on_failed_subscription), and ends the task.
        Leaving the change_of_value context closes the subscription in BACpypes3,
        so updates for it are no longer received.
        """
        app = self._bac0.this_application.app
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
                self._subscription_context = subscription_context
                self._wrap_refresh_subscription(subscription_context)

                while True:
                    identifier, value = await subscription_context.get_value()
                    # Handled one at a time, so updates are handled in order
                    await self.cov_callback_holder.run_callbacks(identifier, value)
        except asyncio.CancelledError:
            logger.info(f"Subscription closed for {self._subscription_id}")
            raise
        # BACnet errors from BACpypes3 are BaseExceptions, not Exceptions. Others
        # that are not Exceptions, e.g. KeyboardInterrupt, are left to propagate.
        except (ErrorRejectAbortNack, Exception) as e:
            if subscribed:
                self._error_after_subscribing = e
            else:
                self._start_error = e
            self._on_failed_subscription(not subscribed, e)
        finally:
            self._subscription_context = None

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
            except (ErrorRejectAbortNack, Exception) as e:
                self._renewal_error = e
                self._stop()
                self._on_failed_subscription(False, e)

        subscription_context.refresh_subscription = report_failed_refresh_subscription

    def _stop(self):
        """Closes the subscription, if it is open"""
        if self._run_task is not None and not self._run_task.done():
            self._run_task.cancel()

    def _on_failed_subscription(
        self, first_attempt: bool, error: BaseException | None = None
    ):
        """
        Called when the subscription fails, and logs it: when it cannot be
        made, when its renewal fails, or when it ends with an error after it
        was made

        first_attempt: True if the subscription could not be made, False if it
            failed after it was made
        error: what it failed with, if anything. A BACnet error from the device
            (an Error, Reject or Abort PDU, such as no response) is expected, so
            is a warning in one line; any other is an error, with its traceback.
        """
        self._subscription_status = SubscriptionStatus.INACTIVE
        self._inactive_reason = self._describe_failure(first_attempt)
        if first_attempt:
            what_happened = f"Subscription to {self._subscription_id} failed"
        elif self._error_after_subscribing is not None:
            what_happened = f"Subscription to {self._subscription_id} ended"
        else:
            what_happened = f"Resubscription to {self._subscription_id} failed"
        message = f"{what_happened}: {self._inactive_reason}"

        if not first_attempt and self._renewal_error is not None:
            renewal_error = self._renewal_error
            message += f" ({type(renewal_error).__name__}: {renewal_error})"

        if error is None or isinstance(error, ErrorRejectAbortNack):
            logger.warning(message)
        else:
            logger.opt(exception=error).error(message)

        # Stop wait_for_first_response waiting, as no update will come now. This
        # matters even when the subscription was made, as it may fail before
        # sending its first update.
        self._first_response.set()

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


def _is_no_response(error: BaseException | None) -> bool:
    """True if a request failed because the device did not respond at all"""
    return (
        isinstance(error, AbortPDU)
        and error.apduAbortRejectReason == AbortReason.noResponse
    )
