# Tests for the FastCS side of the application
import re
from collections import defaultdict
from collections.abc import Callable
from unittest.mock import MagicMock

import pytest

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    PvNameClashError,
    PVNode,
    SubscriptionID,
    sort_dict,
)
from fastcs_bacnet.core.FastCS.archived_attribute import ArchivedAttrR
from fastcs_bacnet.core.FastCS.bacnet_attributes import (
    AnalogAttributeIORef,
    BinaryAttributeIORef,
)
from fastcs_bacnet.core.FastCS.bacnet_subcontroller import (
    BacnetSubController,
    InvalidObjectTypeError,
    create_object_attribute,
)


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


def test_sort_dict_creates_expected_structure(subs_id_factory):
    """Test that the sort_dict function sorts data as expected"""

    sub_1 = subs_id_factory()
    sub_2 = subs_id_factory()
    sub_3 = subs_id_factory()
    sub_4 = subs_id_factory()
    sub_5 = subs_id_factory()
    sub_6 = subs_id_factory()
    sub_7 = subs_id_factory()

    test_data = {
        sub_1: "ABC:DEF:JKL",
        sub_2: "ABC:DEF:123",
        sub_3: "ABC:DEF:GHI",
        sub_4: "ABC:DEF:XYZ:LLL",
        sub_5: "ABC:456",
        sub_6: "ABC:789",
        sub_7: "ZZZ:AAA",
    }

    dict_under_test = sort_dict(test_data)

    # Create expected test data
    expected_dict = defaultdict(PVNode)
    expected_dict["ABC"].children["DEF"].suffix["JKL"] = sub_1
    expected_dict["ABC"].children["DEF"].suffix["123"] = sub_2
    expected_dict["ABC"].children["DEF"].suffix["GHI"] = sub_3
    expected_dict["ABC"].children["DEF"].children["XYZ"].suffix["LLL"] = sub_4
    expected_dict["ABC"].suffix["456"] = sub_5
    expected_dict["ABC"].suffix["789"] = sub_6
    expected_dict["ZZZ"].suffix["AAA"] = sub_7

    assert dict_under_test == expected_dict


def test_sort_dict_rejects_duplicate_pvs(subs_id_factory: Callable[[], SubscriptionID]):
    """Test we cannot create duplicate PVs"""
    sub_1 = subs_id_factory()
    sub_2 = subs_id_factory()

    test_data = {sub_1: "ABC:DEF:123", sub_2: "ABC:DEF:123"}

    with pytest.raises(ValueError):
        sort_dict(test_data)


@pytest.mark.parametrize(
    "pv_names",
    [
        ["A:B", "A:B:C"],
        ["A:B:C", "A:B"],
        ["A:B", "A:B:C:D"],
        ["A", "A:B"],
    ],
)
def test_sort_dict_rejects_pv_names_that_start_other_pv_names(
    subs_id_factory: Callable[[], SubscriptionID], pv_names: list[str]
):
    """FastCS cannot serve both: the end of the shorter name would be both an
    attribute and a sub-controller"""
    shorter, longer = sorted(pv_names, key=len)
    test_data = {subs_id_factory(): pv_name for pv_name in pv_names}

    with pytest.raises(
        PvNameClashError,
        match=f"^1 PV name.*: {re.escape(f'{shorter} is also the start of {longer}')}$",
    ):
        sort_dict(test_data)


def test_sort_dict_lists_each_pv_name_that_starts_others(
    subs_id_factory: Callable[[], SubscriptionID],
):
    pv_names = ["A:B", "A:B:C", "A:B:D", "X:Y", "X:Y:Z", "OK:1"]
    test_data = {subs_id_factory(): pv_name for pv_name in pv_names}

    with pytest.raises(PvNameClashError) as error:
        sort_dict(test_data)

    assert str(error.value).endswith(
        ": A:B is also the start of A:B:C and 1 other PV name(s); "
        "X:Y is also the start of X:Y:Z"
    )


@pytest.mark.parametrize(
    "object_type, attribute_expectation",
    [
        (
            "analog-output",
            (float, AnalogAttributeIORef, 1),
        ),
        (
            "analog-input",
            (float, AnalogAttributeIORef, 1),
        ),
        (
            "analog-value",
            (float, AnalogAttributeIORef, 1),
        ),
        (
            "binary-output",
            (bool, BinaryAttributeIORef, 1000),
        ),
        (
            "binary-input",
            (bool, BinaryAttributeIORef, 1000),
        ),
        (
            "binary-value",
            (bool, BinaryAttributeIORef, 1000),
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
    assert attr.io_ref == attribute_expectation[1](subs_id)
    assert isinstance(attr, ArchivedAttrR)
    assert attr.archive_period == attribute_expectation[2]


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

    controller = BacnetSubController(MagicMock(BacnetClient), node)

    for name, subs_id in (("Temp", analog), ("Run", binary)):
        attr = controller.attributes[name]
        assert isinstance(attr, ArchivedAttrR)
        assert attr.io_ref == create_object_attribute(subs_id).io_ref
        assert attr.archive_period == create_object_attribute(subs_id).archive_period
