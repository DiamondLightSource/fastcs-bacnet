import asyncio
import time
from collections import Counter
from dataclasses import dataclass

import numpy
from fastcs.attributes import AttributeIO, AttributeIORef, AttrR
from fastcs.controllers import Controller, ControllerVector
from fastcs.datatypes import Float, Int, String, Waveform
from fastcs.logging import logger
from fastcs.methods import scan

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.device_subscription import DeviceSubscription
from fastcs_bacnet.core.BAC0.object_subscription import (
    SubscriptionStatus,
)

# Longest the list of objects not responding on a device may be
MAX_NOT_RESPONDING_LENGTH = 200


def summarise_not_responding(
    descriptions: list[str], max_length: int = MAX_NOT_RESPONDING_LENGTH
) -> str:
    """
    Join descriptions of the objects not responding, keeping within max_length

    If they do not all fit, as many whole descriptions as fit are kept, followed
    by "; and N more". If not even one fits, the text is cut short with "...".
    """
    text = "; ".join(descriptions)
    if len(text) <= max_length:
        return text

    # One pass, as with the network down every object on every device is listed
    shown = 0
    length = 0
    for description in descriptions:
        new_length = length + (2 if shown else 0) + len(description)
        more = f"; and {len(descriptions) - shown - 1} more"
        if new_length + len(more) > max_length:
            break
        shown += 1
        length = new_length

    if shown == 0:
        return text[: max_length - 3] + "..."
    return "; ".join(descriptions[:shown]) + f"; and {len(descriptions) - shown} more"


@dataclass
class RunningTasksIORef(AttributeIORef):
    update_period: float | None = 1


class RunningTasksIO(AttributeIO[int, RunningTasksIORef]):
    async def update(self, attr: AttrR[int, RunningTasksIORef]):
        running_tasks = len(asyncio.all_tasks())
        await attr.update(running_tasks)


class DeviceStatisticsController(Controller):
    """
    A FastCS controller for statistics about one device
    """

    # When the device was last heard from (a CoV update or an IAm), in local time
    last_contact = AttrR(String())
    # Seconds since the device was last heard from. If it never has been, the
    # seconds since the IOC started, so an alarm on it still works.
    seconds_since_contact = AttrR(Float(units="s", prec=0))
    # Objects on the device updates are not being received from, and why
    count_not_responding = AttrR(Int(min=0))
    not_responding = AttrR(String(length=MAX_NOT_RESPONDING_LENGTH))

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

    running_tasks = AttrR(Int(min=0))

    total_subscriptions = AttrR(Int(min=0))
    # Count of subscriptions in the Active state
    active_subscriptions = AttrR(Int(min=0))
    # Count of subscriptions in the Inactive state
    inactive_subscriptions = AttrR(Int(min=0))

    total_devices = AttrR(Int(min=0))
    # An Active device has one or more active subscriptions
    count_active_devices = AttrR(Int(min=0))
    active_devices: AttrR[numpy.ndarray]
    # An Inactive device has zero active subscriptions
    count_inactive_devices = AttrR(Int(min=0))
    inactive_devices: AttrR[numpy.ndarray]

    def __init__(self, bacnet_client: BacnetClient):

        self._bacnet_client = bacnet_client

        # TODO: Understand this and how to add the other ones
        super().__init__(ios=[RunningTasksIO()])

        # A dict, not the ControllerVector itself, as assigning a controller to an
        # attribute registers it as a sub-controller under the attribute's name
        self._device_statistics = {
            device.get_device_instance(): DeviceStatisticsController(device)
            for device in bacnet_client.get_devices()
        }
        self.add_sub_controller(
            "Device",
            ControllerVector(
                self._device_statistics,
                description="Statistics for each device, by device instance",
            ),
        )

    async def initialise(self):
        device_count = len(self._bacnet_client.get_devices())
        self.add_attribute(
            "active_devices", AttrR(Waveform(numpy.int32, shape=(device_count,)))
        )
        self.add_attribute(
            "inactive_devices", AttrR(Waveform(numpy.int32, shape=(device_count,)))
        )

    @scan(period=5.0)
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

        # This is probably overkill, could just await each in turn
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self.running_tasks.update(running_tasks))
            tg.create_task(self.total_subscriptions.update(total_subscriptions))
            tg.create_task(self.active_subscriptions.update(active_subscriptions))
            tg.create_task(self.inactive_subscriptions.update(inactive_subscriptions))
            tg.create_task(self.total_devices.update(device_count))
            tg.create_task(self.count_active_devices.update(count_active_devices))
            tg.create_task(self.active_devices.update(active_devices))
            tg.create_task(self.count_inactive_devices.update(count_inactive_devices))
            tg.create_task(self.inactive_devices.update(inactive_devices))

        now = time.time()
        for device_statistics in self._device_statistics.values():
            await device_statistics.update(now)
