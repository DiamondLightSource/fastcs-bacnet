# Tests for the EPICS Archiver group file, in the format of the existing BMS.grp
from pathlib import Path

import pytest

from fastcs_bacnet.core import archiver
from fastcs_bacnet.core.archiver import (
    ArchivedPv,
    archived_pvs,
    statistics_pvs,
    write_archiver_group,
    write_group_file,
)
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

# The IOC's archived statistics PVs, under <IOC name>:STATS:, in order
IOC_STATISTICS = (
    "TotalSubscriptions",
    "ActiveSubscriptions",
    "InactiveSubscriptions",
    "TotalDevices",
    "CountActiveDevices",
    "CountInactiveDevices",
    "RunningTasks",
    "UndecodablePackets",
)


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


def ioc_statistics(ioc_name: str) -> list[ArchivedPv]:
    return [ArchivedPv(f"{ioc_name}:STATS:{name}", 5) for name in IOC_STATISTICS]


def device_statistics(ioc_name: str, device: int) -> list[ArchivedPv]:
    return [ArchivedPv(f"{ioc_name}:STATS:Device:{device}:CountNotResponding", 5)]


# statistics_pvs: the statistics PVs archived


def test_statistics_pvs_without_devices():
    assert statistics_pvs(IOC_NAME, []) == ioc_statistics(IOC_NAME)


def test_statistics_pvs_list_each_device_once_in_order():
    """There is a device instance for each object, so most are repeated"""
    assert statistics_pvs("SV-BM-SERV-03", [20, 3, 20, 3, 3]) == [
        *ioc_statistics("SV-BM-SERV-03"),
        *device_statistics("SV-BM-SERV-03", 3),
        *device_statistics("SV-BM-SERV-03", 20),
    ]


# archived_pvs: every PV archived, objects' then statistics


@pytest.mark.parametrize(
    "object_type, period", [(0, 1), (1, 1), (2, 1), (3, 1000), (4, 1000), (5, 1000)]
)
def test_object_period_depends_on_object_type(object_type: int, period: int):
    """As in BMS.grp: analog objects every second, binary ones every 1000 s"""
    pvs = archived_pvs([make_entry(1, object_type, 7)], IOC_NAME)

    assert pvs[0] == ArchivedPv(f"SV-BM-DEV-01:T{object_type}:I7", period)


def test_objects_are_in_the_order_of_the_mapping_file():
    """Sorted by device, object type and object instance, as BMS.grp is"""
    entries = [
        make_entry(20, 0, 1),
        make_entry(3, 3, 7),
        make_entry(3, 0, 10),
        make_entry(3, 0, 9),
    ]

    pvs = archived_pvs(entries, IOC_NAME)

    assert pvs[:4] == [
        ArchivedPv("SV-BM-DEV-03:T0:I9", 1),
        ArchivedPv("SV-BM-DEV-03:T0:I10", 1),
        ArchivedPv("SV-BM-DEV-03:T3:I7", 1000),
        ArchivedPv("SV-BM-DEV-20:T0:I1", 1),
    ]


def test_statistics_follow_the_objects():
    """The IOC's statistics PVs, then those of each device the objects are on"""
    entries = [make_entry(20, 0, 1), make_entry(3, 3, 7), make_entry(3, 0, 9)]

    pvs = archived_pvs(entries, "SV-BM-SERV-03")

    assert pvs == [
        ArchivedPv("SV-BM-DEV-03:T0:I9", 1),
        ArchivedPv("SV-BM-DEV-03:T3:I7", 1000),
        ArchivedPv("SV-BM-DEV-20:T0:I1", 1),
        *statistics_pvs("SV-BM-SERV-03", [3, 20]),
    ]


def test_entries_may_be_read_only_once():
    """The entries are read twice, for the objects and for their devices, so a
    generator must give both"""
    entries = [make_entry(3, 0, 9), make_entry(20, 0, 1)]

    pvs = archived_pvs((entry for entry in entries), IOC_NAME)

    assert pvs == archived_pvs(entries, IOC_NAME)
    assert pvs[-1] == device_statistics(IOC_NAME, 20)[0]


def test_without_objects_only_the_ioc_statistics():
    assert archived_pvs([], IOC_NAME) == ioc_statistics(IOC_NAME)


# write_group_file: the file format and how it is written


def test_group_file_has_a_line_per_pv(tmp_path: Path):
    """Periods are written without a needless decimal point, as in BMS.grp"""
    path = tmp_path / "BMS.grp"
    pvs = [
        ArchivedPv("SV-BM-DEV-03:T0:I9", 1),
        ArchivedPv("SV-BM-DEV-03:T3:I7", 1000),
        ArchivedPv("SV-BM-SERV-02:STATS:TotalDevices", 5.0),
        ArchivedPv("SV-BM-DEV-03:T0:I10", 2.5),
    ]

    archived = write_group_file(pvs, path)

    assert path.read_text() == (
        "SV-BM-DEV-03:T0:I9 1 Monitor\n"
        "SV-BM-DEV-03:T3:I7 1000 Monitor\n"
        "SV-BM-SERV-02:STATS:TotalDevices 5 Monitor\n"
        "SV-BM-DEV-03:T0:I10 2.5 Monitor\n"
    )
    assert archived == 4


def test_group_file_without_pvs_is_empty(tmp_path: Path):
    path = tmp_path / "BMS.grp"

    assert write_group_file([], path) == 0
    assert path.read_text() == ""


def test_group_file_directories_are_created(tmp_path: Path):
    path = tmp_path / "nested" / "dirs" / "BMS.grp"

    write_group_file([ArchivedPv("A:B", 1)], path)

    # Only the final file is left behind
    assert list(path.parent.iterdir()) == [path]


def test_group_file_replaces_existing_file(tmp_path: Path):
    path = tmp_path / "BMS.grp"
    write_group_file([ArchivedPv("A:B", 1), ArchivedPv("A:C", 1)], path)

    write_group_file([ArchivedPv("D:E", 1000)], path)

    assert path.read_text() == "D:E 1000 Monitor\n"
    assert list(tmp_path.iterdir()) == [path]


def test_group_file_failing_to_write_leaves_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An Archiver reading the file sees the old one whole, not a partial one"""
    path = tmp_path / "BMS.grp"
    path.write_text("A:B 1 Monitor\n")

    def fail(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(archiver.os, "replace", fail)

    with pytest.raises(OSError, match="disk full"):
        write_group_file([ArchivedPv("D:E", 1000)], path)

    assert path.read_text() == "A:B 1 Monitor\n"
    assert list(tmp_path.iterdir()) == [path]


# write_archiver_group: the two together


def test_archiver_group_writes_the_archived_pvs(tmp_path: Path):
    path = tmp_path / "BMS.grp"
    entries = [make_entry(20, 0, 1), make_entry(3, 3, 7)]

    archived = write_archiver_group(entries, path, "SV-BM-SERV-03")

    expected = tmp_path / "expected.grp"
    assert archived == write_group_file(
        archived_pvs(entries, "SV-BM-SERV-03"), expected
    )
    assert path.read_text() == expected.read_text()
    assert path.read_text().startswith(
        "SV-BM-DEV-03:T3:I7 1000 Monitor\nSV-BM-DEV-20:T0:I1 1 Monitor\n"
        "SV-BM-SERV-03:STATS:TotalSubscriptions 5 Monitor\n"
    )
