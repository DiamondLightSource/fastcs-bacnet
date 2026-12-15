"""The FastCS controllers serving the IOC's statistics PVs, <IOC name>:STATS:..."""

import asyncio
import time
from collections import Counter

import numpy
from fastcs.attributes import AttrR
from fastcs.controllers import Controller, ControllerVector
from fastcs.datatypes import Array1D, Limits, NumericLimits
from fastcs.logging import logger
from fastcs.methods import scan

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.device_subscription import DeviceSubscription
from fastcs_bacnet.core.BAC0.object_subscription import (
    SubscriptionStatus,
)
from fastcs_bacnet.core.FastCS.archived_attribute import ArchivedAttrR

# The statistics PVs are named <IOC name>:STATS:<attribute>, and each device's
# <IOC name>:STATS:Device:<device instance>:<attribute>
STATISTICS_NAME = "STATS"
DEVICE_STATISTICS_NAME = "Device"

# Seconds between updates of the statistics. The archived ones (ArchivedAttrR)
# are archived no faster than this.
STATISTICS_PERIOD = 5.0

COUNT_LIMITS = NumericLimits(control=Limits(low=0), display=Limits(low=0))

# Longest the list of objects not responding on a device may be, in bytes of
# UTF-8
MAX_NOT_RESPONDING_LENGTH = 200


def _utf8_length(text: str) -> int:
    return len(text.encode())


def summarise_not_responding(
    descriptions: list[str], max_length: int = MAX_NOT_RESPONDING_LENGTH
) -> str:
    """
    Join descriptions of the objects not responding, keeping within max_length
    bytes of UTF-8

    The length is in bytes as the record holds bytes, and refuses a longer
    value, and an error's message in a description may not be ASCII.

    If they do not all fit, as many whole descriptions as fit are kept, followed
    by "; and N more". If not even one fits, the text is cut short with "...".
    """
    text = "; ".join(descriptions)
    if _utf8_length(text) <= max_length:
        return text

    # One pass, as with the network down every object on every device is listed
    shown = 0
    length = 0
    for description in descriptions:
        new_length = length + (2 if shown else 0) + _utf8_length(description)
        more = f"; and {len(descriptions) - shown - 1} more"
        if new_length + len(more) > max_length:
            break
        shown += 1
        length = new_length

    if shown == 0:
        # Not cut part way through a character
        cut = text.encode()[: max_length - 3].decode(errors="ignore")
        return cut + "..."
    return "; ".join(descriptions[:shown]) + f"; and {len(descriptions) - shown} more"


class DeviceStatisticsController(Controller):
    """
    A FastCS controller for statistics about one device
    """

    # Only count_not_responding is archived (ArchivedAttrR): the others change on
    # every update or every scan, or repeat it

    # When the device was last heard from (a CoV update or an I-Am), in local time
    last_contact = AttrR(str)
    # Seconds since the device was last heard from. If it never has been, the
    # seconds since the IOC started, so an alarm on it still works.
    seconds_since_contact = AttrR(float, units="s", precision=0)
    # Objects on the device updates are not being received from, and why.
    # Only the count is archived, as the list repeats it.
    count_not_responding = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    not_responding = AttrR(str, length=MAX_NOT_RESPONDING_LENGTH)

    def __init__(self, device: DeviceSubscription):
        self._device = device
        super().__init__(
            description=f"Statistics for device {device.get_device_instance()}"
        )

    async def update(self, now: float):
        """Update all attributes, as of the time now (from time.time())"""
        last_contact = self._device.get_last_contact()
        if last_contact is None:
            await self.last_contact.update("never")
            await self.seconds_since_contact.update(now - self._device.get_created())
        else:
            await self.last_contact.update(
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_contact))
            )
            await self.seconds_since_contact.update(now - last_contact)

        not_responding = []
        for subscription in self._device.get_subscriptions():
            reason = subscription.not_responding_reason()
            if reason is not None:
                object_id = subscription.get_subscription_id().object_id
                not_responding.append((object_id.to_tuple(), reason))

        not_responding.sort()
        descriptions = [
            f"{object_type}:{object_instance} {reason}"
            for (object_type, object_instance), reason in not_responding
        ]

        await self.count_not_responding.update(len(descriptions))
        await self.not_responding.update(summarise_not_responding(descriptions))


class StatisticsController(Controller):
    """
    A FastCS controller for statistics about the running system

    Has a sub-controller Device, with a DeviceStatisticsController for each device
    indexed by its device instance
    """

    _bacnet_client: BacnetClient

    # The counts are archived (ArchivedAttrR); the lists of devices are not, as
    # they repeat what the counts show. The Archiver group file lists them in this
    # order.
    total_subscriptions = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    # Count of subscriptions in the Active state
    active_subscriptions = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    # Count of subscriptions in the Inactive state
    inactive_subscriptions = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )

    total_devices = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    # An Active device has one or more active subscriptions
    count_active_devices = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    active_devices: AttrR[numpy.ndarray]
    # An Inactive device has zero active subscriptions
    count_inactive_devices = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    inactive_devices: AttrR[numpy.ndarray]

    running_tasks = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )
    # Count of the packets received that could not be decoded, so were ignored,
    # since the IOC started, other than private transfers (see
    # undecodable_packets.py)
    undecodable_packets = ArchivedAttrR(
        int, limits=COUNT_LIMITS, archive_period=STATISTICS_PERIOD
    )

    def __init__(self, bacnet_client: BacnetClient):

        self._bacnet_client = bacnet_client

        super().__init__()

        # A dict, not the ControllerVector itself, as assigning a controller to an
        # attribute registers it as a sub-controller under the attribute's name
        self._device_statistics = {
            device.get_device_instance(): DeviceStatisticsController(device)
            for device in bacnet_client.get_devices()
        }
        self.add_sub_controller(
            DEVICE_STATISTICS_NAME,
            ControllerVector(
                self._device_statistics,
                description="Statistics for each device, by device instance",
            ),
        )

    async def initialise(self):
        device_count = len(self._bacnet_client.get_devices())
        self.add_attribute(
            "active_devices", AttrR(Array1D[numpy.int32], shape=(device_count,))
        )
        self.add_attribute(
            "inactive_devices", AttrR(Array1D[numpy.int32], shape=(device_count,))
        )

    @scan(period=STATISTICS_PERIOD)
    async def update_attributes(self):
        try:
            await self._update_attributes()
        except Exception:
            # FastCS would normally halt all scan tasks on a Controller if an exception
            # is seen. However we are only introspecting other Controllers, so don't
            # need FastCS to stop us doing that.
            logger.exception("Exception in statistics controller scan")

    async def _update_attributes(self):
        """Update all attributes on this controller"""
        devices = self._bacnet_client.get_devices()
        device_count = len(devices)

        total_subscriptions = 0
        active_subscriptions = 0
        inactive_subscriptions = 0

        count_active_devices = 0
        active_devices = []
        count_inactive_devices = 0
        inactive_devices = []

        for device in devices:
            subs_counter = Counter(
                subs.get_status() for subs in device.get_subscriptions()
            )

            total_subscriptions += subs_counter.total()
            active_subscriptions += subs_counter[SubscriptionStatus.ACTIVE]
            inactive_subscriptions += subs_counter[SubscriptionStatus.INACTIVE]

            device_id = device.get_device_instance()
            if subs_counter[SubscriptionStatus.ACTIVE] > 0:
                count_active_devices += 1
                active_devices.append(device_id)
            else:
                count_inactive_devices += 1
                inactive_devices.append(device_id)

        running_tasks = len(asyncio.all_tasks())
        undecodable_packets = self._bacnet_client.get_undecodable_packet_count()

        # This is probably overkill, could just await each in turn
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.running_tasks.update(running_tasks))
            tg.create_task(self.undecodable_packets.update(undecodable_packets))
            tg.create_task(self.total_subscriptions.update(total_subscriptions))
            tg.create_task(self.active_subscriptions.update(active_subscriptions))
            tg.create_task(self.inactive_subscriptions.update(inactive_subscriptions))
            tg.create_task(self.total_devices.update(device_count))
            tg.create_task(self.count_active_devices.update(count_active_devices))
            # Arrays of the attributes' dtype, as an empty list would be float64,
            # which FastCS will not cast to int32
            tg.create_task(
                self.active_devices.update(numpy.array(active_devices, numpy.int32))
            )
            tg.create_task(self.count_inactive_devices.update(count_inactive_devices))
            tg.create_task(
                self.inactive_devices.update(numpy.array(inactive_devices, numpy.int32))
            )

        now = time.time()
        for device_instance, device_statistics in self._device_statistics.items():
            # An error with one device must not stop the later ones updating
            try:
                await device_statistics.update(now)
            except Exception:
                logger.exception(
                    f"Exception updating statistics for device {device_instance}"
                )
