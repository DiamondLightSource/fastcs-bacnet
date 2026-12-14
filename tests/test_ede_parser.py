import dataclasses
import re
from pathlib import Path
from typing import Any

import openpyxl
import pytest

from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.ede_parser import (
    DuplicatePvNameError,
    EdeFormatError,
    EdeObject,
    KnownObjectError,
    parse_ede,
    read_ede,
)
from fastcs_bacnet.core.ip_mapping import (
    BACNET_PORT,
    IpMappingError,
    MappedDevice,
    parse_ip_mapping_file,
)
from fastcs_bacnet.core.pv_mapping import PvMappingEntry
from fastcs_bacnet.core.served_names import ServedNameError

REPO_ROOT = Path(__file__).parent.parent
EXAMPLES_DIR = REPO_ROOT / "src" / "fastcs_bacnet" / "data" / "examples"
EDE_FILE = EXAMPLES_DIR / "gizmo_EDE.xlsx"
EXAMPLE_DEVICE = 2098177


def write_csv(tmp_path: Path, content: str, encoding: str = "utf-8") -> str:
    path = tmp_path / "mapping.csv"
    path.write_text(content, encoding=encoding)
    return str(path)


def test_parse_ip_mapping_file_example():
    mapping = parse_ip_mapping_file(str(EXAMPLES_DIR / "device_ip_mapping.csv"))

    # The example device's description is blank
    assert mapping == {
        EXAMPLE_DEVICE: MappedDevice(
            IPv4SocketAddress("172.23.240.101", BACNET_PORT, EXAMPLE_DEVICE)
        )
    }


def test_parse_ip_mapping_file_tolerates_formatting(tmp_path: Path):
    """Excel byte-order mark, padding around values and blank-looking rows"""
    path = write_csv(
        tmp_path,
        "device, ip ,description\r\n 1 , 10.0.0.1 ,\r\n,,\r\n\r\n2,10.0.0.2,\r\n",
        encoding="utf-8-sig",
    )

    assert parse_ip_mapping_file(path) == {
        1: MappedDevice(IPv4SocketAddress("10.0.0.1", BACNET_PORT, 1)),
        2: MappedDevice(IPv4SocketAddress("10.0.0.2", BACNET_PORT, 2)),
    }


@pytest.mark.parametrize(
    "content, error",
    [
        (
            "device,address,description\n1,10.0.0.1,\n",
            r"missing column\(s\) \['ip'\]",
        ),
        # A device's description may be blank, but the column must be there
        ("device,ip\n1,10.0.0.1\n", r"missing column\(s\) \['description'\]"),
        (
            "device,ip,description\n1,10.0.0.1,\n1,10.0.0.2,\n",
            "line 3: duplicate Device ID 1",
        ),
        # Only one device can be reached at an IP address
        (
            "device,ip,description\n1,10.0.0.1,\n2,10.0.0.2,\n3,10.0.0.1,\n",
            "line 4: IP 10.0.0.1 of device 3 is already the IP of device 1",
        ),
        ("device,ip,description\nabc,10.0.0.1,\n", "line 2: invalid Device ID 'abc'"),
        (
            "device,ip,description\n1,10.0.0.1011,\n",
            "line 2: invalid IPv4 address '10.0.0.1011'",
        ),
        ("device,ip,description\n1,,\n", "line 2: invalid IPv4 address ''"),
    ],
)
def test_parse_ip_mapping_file_errors(tmp_path: Path, content: str, error: str):
    path = write_csv(tmp_path, content)

    with pytest.raises(IpMappingError, match=error):
        parse_ip_mapping_file(path)


def test_parse_ip_mapping_file_descriptions(tmp_path: Path):
    path = write_csv(
        tmp_path,
        "device,ip, description\n1,10.0.0.1, Chiller #1 \n2,10.0.0.2,\n,\n",
    )

    assert {
        device: mapped.description
        for device, mapped in parse_ip_mapping_file(path).items()
    } == {1: "Chiller #1", 2: ""}


@pytest.mark.parametrize(
    "description, name", [("Chiller #1", "device 1 (Chiller #1)"), ("", "device 1")]
)
def test_mapped_device_name(description: str, name: str):
    address = IPv4SocketAddress("10.0.0.1", BACNET_PORT, 1)

    assert str(MappedDevice(address, description)) == name


def test_parse_ede_uses_ip_mapping():
    address = IPv4SocketAddress("10.0.0.1", BACNET_PORT, EXAMPLE_DEVICE)

    entries = parse_ede(
        str(EDE_FILE),
        {EXAMPLE_DEVICE: MappedDevice(address)},
    )

    assert entries
    assert all(entry.subscription_id.socket_address == address for entry in entries)


EXAMPLE_ADDRESS = IPv4SocketAddress("10.0.0.1", BACNET_PORT, EXAMPLE_DEVICE)
EXAMPLE_MAPPING = {EXAMPLE_DEVICE: MappedDevice(EXAMPLE_ADDRESS)}


def existing_entry(object_type: int, instance: int, pv_name: str) -> PvMappingEntry:
    """An object on the example device already in the mapping file"""
    type_names = {0: "analog-input", 1: "analog-output"}
    return PvMappingEntry(
        subscription_id=SubscriptionID(
            EXAMPLE_ADDRESS, ObjectIdentifier(type_names[object_type], instance)
        ),
        object_type=object_type,
        object_name="IO_X",
        object_description="",
        pv_name=pv_name,
        device_description="Gizmo",
    )


def test_parse_ede_gives_new_objects_their_device_description():
    """The existing objects are not returned, but a new object on a device
    already known is given the device's description"""
    existing = [existing_entry(0, 99, "SV-BM-EHAHU-10:GF:GIZ:TEMP")]

    entries = parse_ede(str(EDE_FILE), EXAMPLE_MAPPING, existing)

    assert sorted((entry.pv_name, entry.device_description) for entry in entries) == [
        ("SV-BM-EHAHU-10:GF:GIZ:AI6", "Gizmo"),
        ("SV-BM-EHAHU-10:GF:GIZ:AO4", "Gizmo"),
        ("SV-BM-EHAHU-10:GF:GIZ:BO3", "Gizmo"),
    ]


def test_parse_ede_gives_new_devices_their_description():
    entries = parse_ede(
        str(EDE_FILE), {EXAMPLE_DEVICE: MappedDevice(EXAMPLE_ADDRESS, "Gizmo")}
    )

    assert {entry.device_description for entry in entries} == {"Gizmo"}


def test_parse_ede_keeps_the_description_of_known_devices():
    """Even an empty one, so every object of the device has the same description"""
    existing = [
        dataclasses.replace(
            existing_entry(0, 99, "SV-BM-EHAHU-10:GF:GIZ:TEMP"), device_description=""
        )
    ]

    entries = parse_ede(
        str(EDE_FILE),
        {EXAMPLE_DEVICE: MappedDevice(EXAMPLE_ADDRESS, "Gizmo")},
        existing,
    )

    assert {entry.device_description for entry in entries} == {""}


def test_parse_ede_rejects_objects_already_known():
    existing = [
        existing_entry(1, 4, "SV-BM-EHAHU-10:GF:GIZ:OUT"),
        existing_entry(0, 6, "SV-BM-EHAHU-10:GF:GIZ:IN"),
    ]

    with pytest.raises(
        KnownObjectError,
        match=r"^2 object\(s\) in EDE file .* are already in the mapping file: "
        + re.escape(
            f"device {EXAMPLE_DEVICE} object 1:4 (row 9); "
            f"device {EXAMPLE_DEVICE} object 0:6 (row 10)"
        )
        + "$",
    ):
        parse_ede(str(EDE_FILE), EXAMPLE_MAPPING, existing)


def test_parse_ede_unmapped_device():
    with pytest.raises(IpMappingError, match=rf"\[{EXAMPLE_DEVICE}\]"):
        parse_ede(
            str(EDE_FILE),
            {1: MappedDevice(IPv4SocketAddress("10.0.0.1", BACNET_PORT, 1))},
        )


def write_ede_xlsx(tmp_path: Path, rows: list[list[Any]]) -> str:
    path = tmp_path / "EDE.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "EDE"
    for row in rows:
        sheet.append(row)
    workbook.save(path)
    return str(path)


HEADINGS = [
    "# keyname",
    "device-obj-instance",
    "object-name",
    "object-type",
    "object-instance",
    "description",
]


def test_read_ede_example():
    assert read_ede(str(EDE_FILE)) == [
        EdeObject(9, EXAMPLE_DEVICE, "DH'GF'Giz'AO4", 1, 4, ""),
        EdeObject(10, EXAMPLE_DEVICE, "DH'GF'Giz'AI6", 0, 6, ""),
        EdeObject(11, EXAMPLE_DEVICE, "DH'GF'Giz'BO3", 4, 3, ""),
    ]


def test_read_ede_independent_of_layout(tmp_path: Path):
    """Headings on any row, columns in any order, spelt in different ways"""
    path = write_ede_xlsx(
        tmp_path,
        [
            ["A different title"],
            ["# PROJECT_NAME", "Somewhere"],
            [],
            ["# mandatory", "mandatory"],
            [
                "# Keyname",
                "Object Instance",
                "new-column",
                "Description",
                "OBJECT_NAME",
                "device obj.-instance",
                "object-type",
            ],
            ["AI1", 7, "x", "Temperature", "AI1", 100, 0],
            [],
            ["# a comment", "not", "an", "object"],
            # Numbers stored as text or as whole-number floats
            ["BV2", "8", None, None, "BV2", 100.0, "5"],
            [None, None, None, None, None, None, None],
        ],
    )

    assert read_ede(path) == [
        EdeObject(6, 100, "AI1", 0, 7, "Temperature"),
        EdeObject(9, 100, "BV2", 5, 8, ""),
    ]


def test_read_ede_description_is_optional(tmp_path: Path):
    path = write_ede_xlsx(tmp_path, [HEADINGS[:5], ["AI1", 100, "AI1", 0, 7]])

    assert read_ede(path) == [EdeObject(2, 100, "AI1", 0, 7, "")]


@pytest.mark.parametrize(
    "rows, error",
    [
        ([["title"], ["AI1", 100, "AI1", 0, 7]], "found 0"),
        ([HEADINGS, HEADINGS], "found 2"),
        ([HEADINGS[:4]], "row 1: missing column heading 'object-instance'"),
        (
            [HEADINGS + ["Object Name"]],
            "row 1: column heading 'object-name' appears more than once",
        ),
        (
            [["title"], HEADINGS, ["AI1", "abc", "AI1", 0, 7]],
            "row 3: invalid device-obj-instance 'abc'",
        ),
        (
            [HEADINGS, ["AI1", 100, "AI1", 0, 7.5]],
            "row 2: invalid object-instance '7.5'",
        ),
        ([HEADINGS, ["AI1", 100, "AI1", "", 7]], "row 2: invalid object-type ''"),
        ([HEADINGS, ["AI1", 100, "AI1", 8, 7]], "row 2: unsupported object-type 8"),
        ([HEADINGS, ["AI1", 100, None, 0, 7]], "row 2: missing object-name"),
        (
            [
                HEADINGS,
                ["AI1", 100, "AI1", 0, 7],
                ["AI2", 100, "AI2", 0, 8],
                ["AI3", 100, "AI3", 0, 7],
            ],
            re.escape(
                "1 object (device, object-type, object-instance)(s) appear more "
                "than once"
            )
            + r".*: \(100, 0, 7\) \(rows 2, 4\)$",
        ),
    ],
)
def test_read_ede_errors(tmp_path: Path, rows: list[list[Any]], error: str):
    path = write_ede_xlsx(tmp_path, rows)

    with pytest.raises(EdeFormatError, match=error):
        read_ede(path)


def test_read_ede_ifm_example():
    """An EDE file as supplied by IFM, with text cells and its own headings"""
    objects = read_ede(str(REPO_ROOT / "data" / "examples" / "test_EDE.xlsx"))

    assert objects[0] == EdeObject(
        9, 16864, "DEB'1stFlr'B1.1.01'NatV'B1.1.17'TR", 2, 317, "Room temperature"
    )


def test_read_ede_lists_a_limited_number_of_duplicates(tmp_path: Path):
    path = write_ede_xlsx(
        tmp_path,
        [HEADINGS] + [[f"AI{i}", 100, f"AI{i}", 0, i] for i in range(12)] * 2,
    )

    with pytest.raises(EdeFormatError) as error:
        read_ede(path)

    message = str(error.value)
    assert message.startswith("12 object")
    assert message.count("(rows ") == 10
    assert message.endswith("; and 2 more")


def write_duplicate_pv_ede(tmp_path: Path) -> str:
    """An EDE file whose two objects are given the same PV name

    The PV name is made from the object name, so the same name on two different
    objects gives the same PV name."""
    return write_ede_xlsx(
        tmp_path,
        [
            HEADINGS,
            ["AO4", EXAMPLE_DEVICE, "DH'GF'Giz'AO4", 1, 4],
            ["AI6", EXAMPLE_DEVICE, "DH'GF'Giz'AI6", 0, 6],
            ["AO5", EXAMPLE_DEVICE, "DH'GF'Giz'AO4", 1, 5],
        ],
    )


def test_parse_ede_duplicate_pv_names(tmp_path: Path):
    path = write_duplicate_pv_ede(tmp_path)
    address = IPv4SocketAddress("10.0.0.1", BACNET_PORT, EXAMPLE_DEVICE)

    with pytest.raises(
        DuplicatePvNameError,
        match=r"1 PV name\(s\) appear more than once in EDE file .*: "
        + re.escape("SV-BM-EHAHU-10:GF:GIZ:AO4 (rows 2, 4)")
        + "$",
    ):
        parse_ede(
            path,
            {EXAMPLE_DEVICE: MappedDevice(address)},
        )


def test_parse_ede_pv_name_starting_another(tmp_path: Path):
    """A PV name that is the start of another is served as an alias, so is kept"""
    path = write_ede_xlsx(
        tmp_path,
        [
            HEADINGS,
            ["AO4", EXAMPLE_DEVICE, "DH'GF'Giz'AO4", 1, 4],
            ["AI6", EXAMPLE_DEVICE, "DH'GF'Giz", 0, 6],
        ],
    )
    address = IPv4SocketAddress("10.0.0.1", BACNET_PORT, EXAMPLE_DEVICE)

    entries = parse_ede(path, {EXAMPLE_DEVICE: MappedDevice(address)})

    assert [entry.pv_name for entry in entries] == [
        "SV-BM-EHAHU-10:GF:GIZ:AO4",
        "SV-BM-EHAHU-10:GF:GIZ",
    ]


def test_parse_ede_pv_names_that_cannot_be_served():
    """Reported before the mapping file is written, as the IOC could not start"""
    existing = [
        # The new SV-BM-EHAHU-10:GF:GIZ:AO4 is the start of this, so is served as
        # SV-BM-EHAHU-10:AO4, which is the name of the other
        existing_entry(0, 98, "SV-BM-EHAHU-10:GF:GIZ:AO4:MAX"),
        existing_entry(0, 99, "SV-BM-EHAHU-10:AO4"),
    ]

    with pytest.raises(
        ServedNameError,
        match=r"^1 PV name\(s\) cannot be served with the new objects from EDE "
        r"file .*: "
        + re.escape(
            "SV-BM-EHAHU-10:GF:GIZ:AO4 would be served as SV-BM-EHAHU-10:AO4, "
            "which is already the PV name of another object"
        )
        + "$",
    ):
        parse_ede(str(EDE_FILE), EXAMPLE_MAPPING, existing)
