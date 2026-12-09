# Tests for marking attributes to be archived (ArchivedAttrR)
from unittest.mock import MagicMock

import pytest
from fastcs.attributes import AttrR
from fastcs.controllers import Controller
from fastcs.datatypes import Limits, NumericLimits

from fastcs_bacnet.core.BAC0.device_subscription import DeviceSubscription
from fastcs_bacnet.core.FastCS.archived_attribute import (
    ArchivedAttrR,
    archived_attributes,
)
from fastcs_bacnet.core.FastCS.statistics_controller import (
    DeviceStatisticsController,
)


class Base(Controller):
    first_count = ArchivedAttrR(int, archive_period=5)
    not_archived = AttrR(int)
    overridden = ArchivedAttrR(int, archive_period=5)
    later_archived = AttrR(int)


class Derived(Base):
    overridden = AttrR(int)
    later_archived = ArchivedAttrR(float, archive_period=2.5)
    last_value = ArchivedAttrR(float, archive_period=10)


def test_archived_attributes_are_named_as_fastcs_serves_them():
    """In definition order, base class first, as FastCS finds attributes, and
    overriding an attribute in a subclass decides whether it is archived"""
    assert archived_attributes(Derived) == [
        ("FirstCount", 5),
        ("LaterArchived", 2.5),
        ("LastValue", 10),
    ]


def test_archived_attributes_without_any():
    assert archived_attributes(Controller) == []


def test_archived_attribute_is_bound_to_each_controller():
    """FastCS copies each class attribute to the instance, which must keep it an
    ArchivedAttrR with its period, and serve it as any AttrR"""
    first = Derived()
    second = Derived()

    assert first.last_value is not second.last_value
    assert isinstance(first.last_value, ArchivedAttrR)
    assert first.last_value.archive_period == 10
    assert first.attributes["last_value"] is first.last_value


def test_archived_attribute_metadata_is_that_of_attr_r():
    limits = NumericLimits(display=Limits(low=0.0))

    attribute = ArchivedAttrR(float, archive_period=5, units="s", limits=limits)

    assert attribute.dtype is float
    assert attribute.meta["units"] == "s"
    assert attribute.meta["limits"] == limits


def test_archived_attribute_metadata_must_suit_its_datatype():
    """As AttrR checks, when the attribute is made"""
    with pytest.raises(TypeError, match="'precision' is not valid metadata for str"):
        ArchivedAttrR(str, archive_period=5, precision=3)


async def test_archived_attribute_updates_as_attr_r():
    attribute = ArchivedAttrR(int, archive_period=5, initial_value=3)
    assert attribute.get() == 3

    await attribute.update(4)

    assert attribute.get() == 4


def test_device_statistics_archive_count_not_responding():
    """Each device's statistics controller, built as the IOC builds it"""
    device = MagicMock(DeviceSubscription)

    controller = DeviceStatisticsController(device)

    assert archived_attributes(DeviceStatisticsController) == [
        ("CountNotResponding", 5)
    ]
    assert isinstance(controller.count_not_responding, ArchivedAttrR)
    assert controller.attributes["count_not_responding"] is (
        controller.count_not_responding
    )
