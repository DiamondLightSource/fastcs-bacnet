# Tests for BacnetSubController, and the attribute it serves each object with
from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.FastCS.archived_attribute import ArchivedAttrR
from fastcs_bacnet.core.FastCS.bacnet_subcontroller import (
    BacnetSubController,
    InvalidObjectTypeError,
    create_object_attribute,
    record_description,
)
from fastcs_bacnet.core.served_names import PVNode


@pytest.fixture
def subs_id_factory() -> Callable[[], SubscriptionID]:
    """Fixture to create a generic SubscriptionID with incrementing object instance
    number, suitable for use in the structures we manipulate"""
    ip = "127.0.0.1"
    port = 47808
    device_id = (
        1234  # TODO: Technically all the created subsids will have same number...
    )

    sub_id_counter = 0

    def _subs_id_factory(object_type="test-type"):
        nonlocal sub_id_counter
        sub_id_counter += 1
        return SubscriptionID(
            IPv4SocketAddress(ip, port, device_id),
            ObjectIdentifier(object_type, sub_id_counter),
        )

    return _subs_id_factory


@pytest.mark.parametrize(
    "object_type, attribute_expectation",
    [
        (
            "analog-output",
            (float, 1),
        ),
        (
            "analog-input",
            (float, 1),
        ),
        (
            "analog-value",
            (float, 1),
        ),
        (
            "binary-output",
            (bool, 1000),
        ),
        (
            "binary-input",
            (bool, 1000),
        ),
        (
            "binary-value",
            (bool, 1000),
        ),
    ],
)
def test_bacnet_subcontroller_create_attributes(
    object_type: str,
    attribute_expectation,
    subs_id_factory: Callable[[str], SubscriptionID],
):
    """Test create_object_attribute creates expected read-only attributes, all
    archived: analog objects every second, binary ones every 1000 s"""
    subs_id = subs_id_factory(object_type)

    attr = create_object_attribute(subs_id)

    assert attr.access_mode == "r"
    assert attr.dtype is attribute_expectation[0]
    assert isinstance(attr, ArchivedAttrR)
    assert attr.archive_period == attribute_expectation[1]


# Test a few types we may someday support (multi-state-*), as well as a handful of other
# definitely unsupported types
@pytest.mark.parametrize(
    "object_type",
    [
        "multi-state-input",
        "multi-state-output",
        "multi-state-value",
        "device",
        "loop",
        "large-analog-value",
        "positive-integer-value",
    ],
)
def test_bacnet_subcontroller_invalid_attributes(
    object_type: str,
    subs_id_factory: Callable[[str], SubscriptionID],
):
    """Test create_object_attribute raises exceptions in expected cases"""

    subs_id = subs_id_factory(object_type)

    with pytest.raises(InvalidObjectTypeError):
        create_object_attribute(subs_id)


def test_bacnet_subcontroller_serves_archived_attributes(
    subs_id_factory: Callable[[str], SubscriptionID],
):
    """Each object is served by the attribute create_object_attribute makes, so
    the Archiver group file archives what is served"""
    analog = subs_id_factory("analog-input")
    binary = subs_id_factory("binary-input")
    node = PVNode(suffix={"Temp": analog, "Run": binary})

    controller = BacnetSubController(MagicMock(BacnetClient), node, {})

    for name, subs_id in (("Temp", analog), ("Run", binary)):
        attr = controller.attributes[name]
        assert isinstance(attr, ArchivedAttrR)
        assert attr.dtype is create_object_attribute(subs_id).dtype
        assert attr.archive_period == create_object_attribute(subs_id).archive_period


@pytest.mark.parametrize(
    "object_name, expected",
    [
        ("DEB'MCCP03'AHU3'TR1", "DEB'MCCP03'AHU3'TR1"),
        ("  IO_DspTCdsOut  ", "IO_DspTCdsOut"),
        ("", None),
        ("   ", None),
        ("x" * 39, "x" * 39),
        # Parts are removed from the front until it fits, apostrophe and all
        (
            "Synchrotron'Beamlines'IO6LLab'Ahu'char_lin_1(Out)",
            "Beamlines'IO6LLab'Ahu'char_lin_1(Out)",
        ),
        (
            "DEB'MCCP03'AHU3'VacuumAssembly'TempControl'TR1",
            "AHU3'VacuumAssembly'TempControl'TR1",
        ),
        # Exactly 40 characters loses its first part
        ("A'" + "b" * 38, "b" * 38),
        # With no apostrophe left, characters are removed from the front
        ("Long'" + "y" * 39 + "end", "y" * 36 + "end"),
    ],
)
def test_record_description(object_name: str, expected: str | None):
    """The DESC is the object's BACnet name, as in the legacy BMS IOC: a long one
    shortened from the front to the 39 characters Channel Access clients see,
    and a blank one gives none"""
    assert record_description(object_name) == expected


def test_create_object_attribute_describes_the_object_by_name(
    subs_id_factory: Callable[[str], SubscriptionID],
):
    subs_id = subs_id_factory("analog-input")

    assert (
        create_object_attribute(subs_id, "DEB'AHU3'TR1").description == "DEB'AHU3'TR1"
    )
    assert create_object_attribute(subs_id, "").description is None
    assert create_object_attribute(subs_id).description is None


def test_bacnet_subcontroller_describes_attributes_at_every_level(
    subs_id_factory: Callable[[str], SubscriptionID],
):
    """Object names reach the attributes of sub-controllers too, and an object
    without one has no description"""
    analog = subs_id_factory("analog-input")
    binary = subs_id_factory("binary-input")
    node = PVNode(suffix={"Temp": analog})
    node.children["AHU"].suffix["Run"] = binary

    controller = BacnetSubController(
        MagicMock(BacnetClient), node, {analog: "DEB'AHU3'TR1"}
    )

    assert controller.attributes["Temp"].description == "DEB'AHU3'TR1"
    assert controller.sub_controllers["AHU"].attributes["Run"].description is None
