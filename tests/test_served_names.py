import pytest

from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.served_names import (
    IocNameClashError,
    ServedNameError,
    ServedNames,
    check_not_under_ioc_name,
    plan_served_names,
)

DEVICE = IPv4SocketAddress("10.0.0.1", 47808, 100)


def object_id(
    object_type: str, instance: int, device: IPv4SocketAddress = DEVICE
) -> SubscriptionID:
    return SubscriptionID(device, ObjectIdentifier(object_type, instance))


def test_servable_names_are_served_as_they_are():
    pv_names = {
        object_id("analog-input", 1): "SV-BM-X-01:GF:Temp:AI1",
        object_id("binary-value", 2): "SV-BM-X-01:Status",
        object_id("analog-value", 3): "SV-BM-X-01:Lv1:Energy2",
    }

    assert plan_served_names(pv_names) == ServedNames(pv_names, {})


@pytest.mark.parametrize(
    "pv_name",
    [
        # A sub-controller FastCS rejects
        "SV-BM-X-01:02:LV:ENERGY",
        # Screen names pvi rejects, in the middle or at the end
        "SV-BM-X-01:1F1:TEMP",
        "SV-BM-X-01:AHU2-BAKEOUT:TEMP",
        "SV-BM-X-01:GF:DAY-OUT",
        "SV-BM-X-01:GF:2",
        # Renamed by FastCS, so not served as the name given
        "SV-BM-X-01:GF:temp",
        "SV-BM-X-01:GF:air_temp",
        # Empty parts
        "SV-BM-X-01::TEMP",
        "SV-BM-X-01:GF:",
    ],
)
def test_unservable_names_are_aliases_of_generated_names(pv_name: str):
    analog = object_id("analog-input", 317)
    binary = object_id("binary-value", 5)

    planned = plan_served_names({analog: pv_name, binary: "SV-BM-X-01:Ok"})

    assert planned == ServedNames(
        {analog: "SV-BM-X-01:AI317", binary: "SV-BM-X-01:Ok"},
        {"SV-BM-X-01:AI317": pv_name},
    )


def test_pv_name_starting_another_is_an_alias():
    """A:B and A:B:C cannot both be served, so A:B is given another name"""
    shorter = object_id("analog-output", 4)
    longer = object_id("analog-value", 6)

    planned = plan_served_names(
        {shorter: "SV-BM-X-01:PRES:EVAP", longer: "SV-BM-X-01:PRES:EVAP:MAX"}
    )

    assert planned == ServedNames(
        {shorter: "SV-BM-X-01:AO4", longer: "SV-BM-X-01:PRES:EVAP:MAX"},
        {"SV-BM-X-01:AO4": "SV-BM-X-01:PRES:EVAP"},
    )


@pytest.mark.parametrize(
    "object_type, generated",
    [
        ("analog-input", "AI"),
        ("analog-output", "AO"),
        ("analog-value", "AV"),
        ("binary-input", "BI"),
        ("binary-output", "BO"),
        ("binary-value", "BV"),
    ],
)
def test_generated_names_use_the_object_type_and_instance(
    object_type: str, generated: str
):
    subscription_id = object_id(object_type, 12)

    planned = plan_served_names({subscription_id: "SV-BM-X-01:02:TEMP"})

    assert planned.names[subscription_id] == f"SV-BM-X-01:{generated}12"


def test_generated_name_that_is_another_pv_name_is_an_error():
    """An alias cannot also be the name of a record, so the IOC would not start"""
    with pytest.raises(
        ServedNameError,
        match=r"SV-BM-X-01:02:TEMP would be served as SV-BM-X-01:AI1, which is "
        r"already the PV name of another object",
    ):
        plan_served_names(
            {
                object_id("analog-input", 1): "SV-BM-X-01:02:TEMP",
                object_id("analog-input", 2): "SV-BM-X-01:AI1",
            }
        )


def test_generated_name_given_to_two_objects_is_an_error():
    """Objects of the same type and instance on two devices with the same name"""
    other_device = IPv4SocketAddress("10.0.0.2", 47808, 200)

    with pytest.raises(
        ServedNameError,
        match=r"SV-BM-X-01:02:TEMP and SV-BM-X-01:03:TEMP would both be served as "
        r"SV-BM-X-01:AI1",
    ):
        plan_served_names(
            {
                object_id("analog-input", 1): "SV-BM-X-01:02:TEMP",
                object_id("analog-input", 1, other_device): "SV-BM-X-01:03:TEMP",
            }
        )


def test_generated_name_starting_another_pv_name_is_an_error():
    with pytest.raises(
        ServedNameError,
        match=r"SV-BM-X-01:02:TEMP would be served as SV-BM-X-01:AI1, which is "
        r"also the start of SV-BM-X-01:AI1:Max",
    ):
        plan_served_names(
            {
                object_id("analog-input", 1): "SV-BM-X-01:02:TEMP",
                object_id("analog-input", 2): "SV-BM-X-01:AI1:Max",
            }
        )


def test_errors_are_listed_together():
    with pytest.raises(ServedNameError, match=r"^2 PV name\(s\) cannot be served"):
        plan_served_names(
            {
                object_id("analog-input", 1): "SV-BM-X-01:02:TEMP",
                object_id("analog-input", 2): "SV-BM-X-01:AI1",
                object_id("analog-input", 3): "SV-BM-X-01:03:TEMP",
                object_id("analog-input", 4): "SV-BM-X-01:AI3",
            }
        )


def test_duplicate_pv_names_are_an_error():
    with pytest.raises(ValueError, match="Duplicate PV name SV-BM-X-01:02:TEMP"):
        plan_served_names(
            {
                object_id("analog-input", 1): "SV-BM-X-01:02:TEMP",
                object_id("analog-input", 2): "SV-BM-X-01:02:TEMP",
            }
        )


def test_pv_names_not_under_the_ioc_name_are_accepted():
    """Only a first part equal to the IOC name clashes, not one it starts"""
    check_not_under_ioc_name(
        ["SV-BM-SERV-021:AI1", "SV-BM-SERV-0:AI1", "SV-BM-X-01:SV-BM-SERV-02"],
        "SV-BM-SERV-02",
    )


def test_pv_names_under_the_ioc_name_are_listed():
    with pytest.raises(
        IocNameClashError,
        match=r"PV names cannot be under the IOC name SV-BM-SERV-02, which is used "
        r"for the IOC's statistics PVs: SV-BM-SERV-02:AI1; SV-BM-SERV-02:GF:BO2$",
    ):
        check_not_under_ioc_name(
            ["SV-BM-SERV-02:GF:BO2", "SV-BM-X-01:AI1", "SV-BM-SERV-02:AI1"],
            "SV-BM-SERV-02",
        )
