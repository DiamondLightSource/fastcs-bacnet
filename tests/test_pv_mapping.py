# Tests for reading and writing a mapping file, which lists every object the IOC
# serves and the PV name it is served as
from pathlib import Path

import openpyxl
import pandas
import pytest

from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.ip_mapping import BACNET_PORT, IpMappingError, MappedDevice
from fastcs_bacnet.core.pv_mapping import (
    MAPPING_COLUMNS,
    MAPPING_SHEET_NAME,
    PvMappingEntry,
    PvMappingFileError,
    object_key,
    pv_names_dict,
    read_pv_mapping,
    write_pv_mapping,
)


def make_entry(
    device: int,
    object_type: int,
    instance: int,
    description: str = "",
    device_description: str = "",
) -> PvMappingEntry:
    type_names = {0: "analog-input", 3: "binary-input"}
    return PvMappingEntry(
        subscription_id=SubscriptionID(
            IPv4SocketAddress("10.0.0.1", 47808, device),
            ObjectIdentifier(type_names[object_type], instance),
        ),
        object_type=object_type,
        object_name=f"OBJ{device}_{object_type}_{instance}",
        object_description=description,
        pv_name=f"PV:{device}:{object_type}:{instance}",
        device_description=device_description,
    )


def read_mapping(path: Path) -> pandas.DataFrame:
    """Read a mapping file back, keeping empty cells as empty strings"""
    if path.suffix == ".csv":
        return pandas.read_csv(path, keep_default_na=False)
    return pandas.read_excel(path, sheet_name=MAPPING_SHEET_NAME, keep_default_na=False)


# write_pv_mapping


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_write_pv_mapping_sorts_rows(tmp_path: Path, suffix: str):
    path = tmp_path / "nested" / f"mapping{suffix}"
    entries = [
        make_entry(20, 0, 1, device_description="Chiller #1"),
        make_entry(3, 3, 7, "Pump, running"),
        make_entry(3, 0, 9),
        make_entry(3, 0, 10),
    ]

    write_pv_mapping(entries, path)

    data = read_mapping(path)
    assert list(data.columns) == MAPPING_COLUMNS
    assert data.values.tolist() == [
        [3, "", 0, 9, "OBJ3_0_9", "", "PV:3:0:9"],
        [3, "", 0, 10, "OBJ3_0_10", "", "PV:3:0:10"],
        [3, "", 3, 7, "OBJ3_3_7", "Pump, running", "PV:3:3:7"],
        [20, "Chiller #1", 0, 1, "OBJ20_0_1", "", "PV:20:0:1"],
    ]
    # Only the final file is left behind
    assert list(path.parent.iterdir()) == [path]


def test_write_pv_mapping_replaces_existing_file(tmp_path: Path):
    path = tmp_path / "mapping.csv"
    write_pv_mapping([make_entry(1, 0, 1), make_entry(1, 0, 2)], path)

    write_pv_mapping([make_entry(2, 0, 1)], path)

    assert read_mapping(path)["EPICS name"].tolist() == ["PV:2:0:1"]


def test_write_pv_mapping_rejects_unknown_suffix(tmp_path: Path):
    with pytest.raises(ValueError, match="must have one of the suffixes"):
        write_pv_mapping([make_entry(1, 0, 1)], tmp_path / "mapping.txt")


# read_pv_mapping

IFM_HEADINGS = (
    "Device,Device description ,  type , inst ,Object BACnet name ,"
    "Object description,EPICS name\n"
)


def ip_mapping(*devices: int) -> dict[int, MappedDevice]:
    return {
        device: MappedDevice(IPv4SocketAddress("10.0.0.1", BACNET_PORT, device))
        for device in devices
    }


def names(entries: list[PvMappingEntry]) -> dict[tuple[int, int, int], str]:
    return {object_key(entry): entry.pv_name for entry in entries}


def write_text(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "mapping.csv"
    path.write_text(content)
    return path


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_reads_what_write_pv_mapping_writes(tmp_path: Path, suffix: str):
    path = tmp_path / f"mapping{suffix}"
    entries = [
        make_entry(3, 0, 9, "Pump, running", "Chiller #1"),
        make_entry(20, 3, 1),
    ]
    write_pv_mapping(entries, path)

    assert read_pv_mapping(path, ip_mapping(3, 20)) == entries


def test_reads_ifm_headings(tmp_path: Path):
    """As in the spreadsheet IFM supply, with differently spelled headings"""
    path = write_text(
        tmp_path,
        IFM_HEADINGS
        + "193,Chiller #1,0,2538,IO_DspTCdsOut,Dsp.TCdsOut,SV-BM-CH1-01:A\n",
    )

    assert read_pv_mapping(path, ip_mapping(193)) == [
        PvMappingEntry(
            subscription_id=SubscriptionID(
                IPv4SocketAddress("10.0.0.1", BACNET_PORT, 193),
                ObjectIdentifier("analog-input", 2538),
            ),
            object_type=0,
            object_name="IO_DspTCdsOut",
            object_description="Dsp.TCdsOut",
            pv_name="SV-BM-CH1-01:A",
            device_description="Chiller #1",
        )
    ]


def test_reads_file_without_headings(tmp_path: Path):
    """As in dls_bms's master.csv, whose first row is an object"""
    path = write_text(tmp_path, "193,Chiller #1,0,2538,IO_A,A,SV-BM-CH1-01:A\n")

    assert names(read_pv_mapping(path, ip_mapping(193))) == {
        (193, 0, 2538): "SV-BM-CH1-01:A"
    }


def test_reads_numbers_stored_as_decimals(tmp_path: Path):
    path = tmp_path / "mapping.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(["Device", "", "Type", "Instance", "", "", "EPICS name"])
    sheet.append([193.0, None, 0.0, 2538.0, None, None, " SV-BM-CH1-01:A "])
    workbook.save(path)

    assert names(read_pv_mapping(path, ip_mapping(193))) == {
        (193, 0, 2538): "SV-BM-CH1-01:A"
    }


@pytest.mark.parametrize(
    "rows, error",
    [
        (
            "1,Dev,0,5,OBJ,Pump, running,SV-BM-DEV-01:A\n",
            r"row 2: expected 7 columns, found 8 \(an unquoted comma\?\)",
        ),
        ("1,Dev,x,5,OBJ,,SV-BM-DEV-01:A\n", "row 2: invalid Type 'x'"),
        ("1,Dev,8,5,OBJ,,SV-BM-DEV-01:A\n", "row 2: unsupported Type 8"),
        ("1,Dev,0,5,OBJ,,\n", "row 2: missing EPICS name"),
        (
            "1,Dev,0,5,OBJ,,SV-BM-DEV-01:A\n1,Dev,0,5,OBJ,,SV-BM-DEV-01:B\n",
            r"1 object\(s\) appear more than once .*: "
            r"device 1 type 0 instance 5 \(rows 2, 3\)$",
        ),
        (
            "1,Dev,0,5,OBJ,,SV-BM-DEV-01:A\n1,Dev,0,6,OBJ,,SV-BM-DEV-01:A\n",
            r"1 PV name\(s\) appear more than once .*: "
            r"SV-BM-DEV-01:A \(rows 2, 3\)$",
        ),
    ],
)
def test_read_pv_mapping_errors(tmp_path: Path, rows: str, error: str):
    path = write_text(tmp_path, IFM_HEADINGS + rows)

    with pytest.raises(PvMappingFileError, match=error):
        read_pv_mapping(path, ip_mapping(1))


def test_rejects_devices_without_an_ip_address(tmp_path: Path):
    path = write_text(
        tmp_path,
        IFM_HEADINGS + "1,Dev,0,5,OBJ,,SV-BM-DEV-01:A\n2,Dev,0,5,OBJ,,SV-BM-DEV-02:A\n",
    )

    with pytest.raises(
        IpMappingError,
        match=r"Device\(s\) \[2\] in mapping file .* have no entry in the Device to "
        "IP mapping file",
    ):
        read_pv_mapping(path, ip_mapping(1))


def test_read_pv_mapping_rejects_unknown_suffix(tmp_path: Path):
    with pytest.raises(ValueError, match="must have one of the suffixes"):
        read_pv_mapping(tmp_path / "mapping.txt", {})


def test_pv_names_dict():
    entry = make_entry(1, 0, 1)

    assert pv_names_dict([entry]) == {entry.subscription_id: entry.pv_name}
