from collections.abc import Mapping
from typing import Any

from bacpypes3.primitivedata import PropertyIdentifier
from epicscorelibs.ca.dbr import MAX_STRING_SIZE
from fastcs.attributes import AttrR
from fastcs.controllers import Controller
from fastcs.datatypes import CommonMeta

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.object_subscription import ObjectSubscription
from fastcs_bacnet.core.BAC0.subscription_id import PVNode, SubscriptionID
from fastcs_bacnet.core.FastCS.archived_attribute import ArchivedAttrR
from fastcs_bacnet.core.FastCS.bacnet_attributes import (
    AnalogAttributeIO,
    AnalogAttributeIORef,
    BinaryAttributeIO,
    BinaryAttributeIORef,
)

# Seconds between archived samples of each kind of object, as in the existing
# BMS.grp. Binary objects change rarely, so are only sampled every 1000 s, but
# every change is still archived as they are monitored.
ANALOG_ARCHIVE_PERIOD = 1
BINARY_ARCHIVE_PERIOD = 1000
# The most characters of a PV's DESC that Channel Access clients see: a CA string
# is MAX_STRING_SIZE bytes including its terminating NUL. (The field holds one
# more, and softioc refuses a longer one, so the IOC would not start.)
MAX_DESCRIPTION_LENGTH = MAX_STRING_SIZE - 1
# The separator of the parts of a BACnet object name, such as DEB'MCCP03'AHU3'TR1
OBJECT_NAME_SEPARATOR = "'"


class InvalidObjectTypeError(Exception):
    pass


class BacnetSubController(Controller):
    """
    FastCS controller for Bacnet Devices. Each Controller has attributes representing
    PVs at this controller level, and subcontrollers for deeper nested PVs.
    """

    def __init__(
        self,
        bacnet_client: BacnetClient,
        node: PVNode,
        object_names: Mapping[SubscriptionID, str] | None = None,
    ):
        """
        Creates an attribute for each PV at this level of the PV name tree, and a
        sub-controller for each level below it

        Links each attribute to its object's CoV updates, so the attribute is
        updated with the object's present value

        bacnet_client: NOT a BAC0.lite object but a BacnetClient object, holding the
            subscriptions to the objects
        node: the node of the PV name tree (see sort_dict) for this controller. Its
            suffix maps the last part of each PV name here to the object's
            SubscriptionID, and its children are the nodes for the sub-controllers
        object_names: each object's BACnet name, which its PV's DESC is made
            from (see record_description). An object not in it has no DESC.
        """
        super().__init__(
            ios=[
                AnalogAttributeIO(),
                BinaryAttributeIO(),
            ]
        )

        object_names = object_names or {}
        self.add_attributes(bacnet_client, node.suffix, object_names)

        # Create subcontrollers
        for device_name, child_node in node.children.items():
            controller = BacnetSubController(bacnet_client, child_node, object_names)
            self.add_sub_controller(device_name, controller)

    def add_attributes(
        self,
        bacnet_client: BacnetClient,
        pvs: dict[str, SubscriptionID],
        object_names: Mapping[SubscriptionID, str],
    ) -> None:
        """Create the PVs associated with this subcontroller"""
        # Create attribute for each suffix
        for pv, subscription_id in pvs.items():
            object_subscription = bacnet_client.get_subscription(subscription_id)

            attr = create_object_attribute(
                subscription_id, object_names.get(subscription_id, "")
            )

            self.add_attribute(pv, attr)
            set_subscription_callback(object_subscription, attr)


def record_description(object_name: str) -> str | None:
    """
    An object's PV's DESC, made from its BACnet name as the legacy BMS IOC's
    were (BACnetWebAppl's bacnetDb.pl), so the PV can be traced to its BMS point:
    None if the name is blank

    A name longer than the MAX_DESCRIPTION_LENGTH characters Channel Access
    clients see is shortened from the front, which is its most general part,
    such as the building: a whole part at a time, up to and including the next
    OBJECT_NAME_SEPARATOR, or a character at a time if there is none. So
    Synchrotron'Beamlines'IO6LLab'Ahu'Ccl'VlvPos keeps Beamlines'IO6LLab'Ahu'...
    """
    description = object_name.strip()
    while len(description) > MAX_DESCRIPTION_LENGTH:
        # With no separator, find gives -1, so one character is removed
        separator = description.find(OBJECT_NAME_SEPARATOR)
        description = description[max(separator, 0) + 1 :]
    return description or None


def create_object_attribute(
    subscription_id: SubscriptionID,
    object_name: str = "",
) -> (
    ArchivedAttrR[float, AnalogAttributeIORef]
    | ArchivedAttrR[bool, BinaryAttributeIORef]
):
    """
    The attribute serving an object's present value

    Every object's PV is archived, with a period depending on its type. The
    Archiver group file (see archiver.py) takes each object's period from the
    attribute made here, so what is archived follows what is served.

    object_name: the object's BACnet name, which the PV's DESC is made from
        (see record_description)

    Raises InvalidObjectTypeError if the object is not analog or binary
    """
    meta: CommonMeta = {}
    if (desc := record_description(object_name)) is not None:
        meta["description"] = desc

    object_type = subscription_id.object_id.object_type
    if object_type.startswith("analog"):
        return ArchivedAttrR(
            float,
            archive_period=ANALOG_ARCHIVE_PERIOD,
            io_ref=AnalogAttributeIORef(subscription_id=subscription_id),
            **meta,
        )
    if object_type.startswith("binary"):
        return ArchivedAttrR(
            bool,
            archive_period=BINARY_ARCHIVE_PERIOD,
            io_ref=BinaryAttributeIORef(subscription_id=subscription_id),
            **meta,
        )
    raise InvalidObjectTypeError(
        f"Bacnet object type was not recognised by BacnetSubcontroller "
        f"object type: {object_type}"
    )


def set_subscription_callback(object_subscription: ObjectSubscription, attr: AttrR):
    """
    Links an object subscription to a FastCS Attribute

    Adds a CoV callback that updates the FastCS Attribute with its value
    """

    async def update_attribute_callback(
        property_identifier: PropertyIdentifier, property_value: Any
    ):
        if property_identifier == PropertyIdentifier.presentValue:
            await attr.update(property_value)

    object_subscription.cov_callback_holder.add(update_attribute_callback)
