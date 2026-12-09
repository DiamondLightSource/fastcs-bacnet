# Tests for the EPICS Archiver group file, in the format of the existing BMS.grp
from pathlib import Path

import pytest

from fastcs_bacnet.core.archiver import statistics_pvs, write_archiver_group
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.pv_mapping import PvMappingEntry

IOC_NAME = "SV-BM-SERV-02"

TYPE_NAMES = {
    0: "analog-input",
    1: "analog-output",
    2: "analog-value",
    3: "binary-input",
    4: "binary-output",
    5: "binary-value",
}


def make_entry(device: int, object_type: int, instance: int) -> PvMappingEntry:
    return PvMappingEntry(
        subscription_id=SubscriptionID(
            IPv4SocketAddress("10.0.0.1", 47808, device),
            ObjectIdentifier(TYPE_NAMES[object_type], instance),
        ),
        object_type=object_type,
        object_name=f"OBJ{device}_{object_type}_{instance}",
        object_description="",
        pv_name=f"SV-BM-DEV-{device:02}:T{object_type}:I{instance}",
    )


def object_lines(path: Path) -> list[str]:
    """The lines of an Archiver group file for the objects' PVs"""
    return [line for line in path.read_text().splitlines() if ":STATS:" not in line]


@pytest.mark.parametrize(
    "object_type, period", [(0, 1), (1, 1), (2, 1), (3, 1000), (4, 1000), (5, 1000)]
)
def test_period_depends_on_object_type(tmp_path: Path, object_type: int, period: int):
    """As in BMS.grp: analog objects every second, binary ones every 1000 s"""
    path = tmp_path / "BMS.grp"

    write_archiver_group([make_entry(1, object_type, 7)], path, IOC_NAME)

    assert object_lines(path)[0] == f"SV-BM-DEV-01:T{object_type}:I7 {period} Monitor"


def test_lines_are_in_the_order_of_the_mapping_file(tmp_path: Path):
    """Sorted by device, object type and object instance, as BMS.grp is"""
    path = tmp_path / "nested" / "BMS.grp"
    entries = [
        make_entry(20, 0, 1),
        make_entry(3, 3, 7),
        make_entry(3, 0, 10),
        make_entry(3, 0, 9),
    ]

    write_archiver_group(entries, path, IOC_NAME)

    assert object_lines(path) == [
        "SV-BM-DEV-03:T0:I9 1 Monitor",
        "SV-BM-DEV-03:T0:I10 1 Monitor",
        "SV-BM-DEV-03:T3:I7 1000 Monitor",
        "SV-BM-DEV-20:T0:I1 1 Monitor",
    ]
    # Only the final file is left behind
    assert list(path.parent.iterdir()) == [path]


def test_replaces_existing_file(tmp_path: Path):
    path = tmp_path / "BMS.grp"
    write_archiver_group([make_entry(1, 0, 1), make_entry(1, 0, 2)], path, IOC_NAME)

    write_archiver_group([make_entry(2, 3, 1)], path, IOC_NAME)

    lines = path.read_text().splitlines()
    assert lines[0] == "SV-BM-DEV-02:T3:I1 1000 Monitor"
    assert f"{IOC_NAME}:STATS:Device:1:CountNotResponding 5 Monitor" not in lines


def test_statistics_pvs_follow_the_objects(tmp_path: Path):
    """The IOC's statistics PVs, then each device's, sampled no faster than the
    IOC updates them"""
    path = tmp_path / "BMS.grp"
    entries = [make_entry(20, 0, 1), make_entry(3, 3, 7), make_entry(3, 0, 9)]

    archived = write_archiver_group(entries, path, "SV-BM-SERV-03")

    assert path.read_text().splitlines() == [
        "SV-BM-DEV-03:T0:I9 1 Monitor",
        "SV-BM-DEV-03:T3:I7 1000 Monitor",
        "SV-BM-DEV-20:T0:I1 1 Monitor",
        "SV-BM-SERV-03:STATS:TotalSubscriptions 5 Monitor",
        "SV-BM-SERV-03:STATS:ActiveSubscriptions 5 Monitor",
        "SV-BM-SERV-03:STATS:InactiveSubscriptions 5 Monitor",
        "SV-BM-SERV-03:STATS:TotalDevices 5 Monitor",
        "SV-BM-SERV-03:STATS:CountActiveDevices 5 Monitor",
        "SV-BM-SERV-03:STATS:CountInactiveDevices 5 Monitor",
        "SV-BM-SERV-03:STATS:RunningTasks 5 Monitor",
        "SV-BM-SERV-03:STATS:Device:3:CountNotResponding 5 Monitor",
        "SV-BM-SERV-03:STATS:Device:20:CountNotResponding 5 Monitor",
    ]
    assert archived == 12


def test_statistics_pvs_without_devices():
    assert statistics_pvs(IOC_NAME, []) == [
        (f"{IOC_NAME}:STATS:{name}", 5)
        for name in (
            "TotalSubscriptions",
            "ActiveSubscriptions",
            "InactiveSubscriptions",
            "TotalDevices",
            "CountActiveDevices",
            "CountInactiveDevices",
            "RunningTasks",
        )
    ]
