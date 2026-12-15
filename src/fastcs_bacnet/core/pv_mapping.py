"""Reading and writing the mapping file, of every object served and its PV
name"""

import csv
import math
import os
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import pandas
from bacpypes3.primitivedata import ObjectType

from fastcs_bacnet.core.BAC0.subscription_id import (
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.ip_mapping import MappedDevice, check_devices_mapped

# Column headings of the BMS to EPICS mapping file supplied to IFM
MAPPING_COLUMNS = [
    "Device",
    "Device description",
    "Type",
    "Instance",
    "Object BACnet name",
    "Object description",
    "EPICS name",
]
MAPPING_SHEET_NAME = "epics-bars-output"
MAPPING_FILE_SUFFIXES = (".csv", ".xlsx")
# Most problems listed in an error message about a mapping file
MAX_PROBLEMS_LISTED = 10
# Only the analog and binary input, output and value object types are supported
MAX_OBJECT_TYPE = 5

# Identifies an object: its device instance, object type and object instance
type ObjectKey = tuple[int, int, int]


class PvMappingFileError(ValueError):
    """Raised when a mapping file of existing PV names is invalid"""


@dataclass(frozen=True)
class PvMappingEntry:
    """
    Everything known about one BACnet object and the EPICS PV it is served as

    subscription_id: identifies the device and object
    object_type: BACnet object type code, as given in the EDE file (e.g. 0 for
        analog-input)
    object_name: BACnet object name, from the mapping file or the EDE file
    object_description: its description, from the same file, empty if there is
        none
    pv_name: full name of the EPICS PV
    device_description: description of the device, from the mapping file, or for
        a device new to it the Device to IP mapping file; empty if there is none
    """

    subscription_id: SubscriptionID
    object_type: int
    object_name: str
    object_description: str
    pv_name: str
    device_description: str = ""


def object_type_as_string(object_type: int) -> str:
    """
    Maps integer object type to its string representation
    """

    object_type_enum = ObjectType(object_type)

    return object_type_enum.asn1


def pv_names_dict(entries: Iterable[PvMappingEntry]) -> dict[SubscriptionID, str]:
    """Map each subscription to the name of its EPICS PV"""
    return {entry.subscription_id: entry.pv_name for entry in entries}


def object_key(entry: PvMappingEntry) -> ObjectKey:
    """
    Identify an entry's object by its device, object type and object instance

    Sorting by this puts entries in the order of the mapping file.
    """
    return (
        entry.subscription_id.socket_address.device_instance,
        entry.object_type,
        entry.subscription_id.object_id.object_instance,
    )


def check_mapping_file_path(file_path: str | Path) -> Path:
    """
    Check that a mapping file can be written in the format implied by its suffix

    Raises ValueError if the suffix is not one of MAPPING_FILE_SUFFIXES
    """
    path = Path(file_path)
    if path.suffix.lower() not in MAPPING_FILE_SUFFIXES:
        raise ValueError(
            f"PV mapping file {path} must have one of the suffixes "
            f"{list(MAPPING_FILE_SUFFIXES)}"
        )
    return path


def write_pv_mapping(entries: Iterable[PvMappingEntry], file_path: str | Path) -> None:
    """
    Write the BMS to EPICS mapping file, as CSV or Excel depending on its suffix

    Rows are sorted by device, object type and object instance. Any missing parent
    directories are created. The file is written under a temporary name and then
    renamed, so a reader never sees a partially written file.

    entries: the objects to write, one row each
    file_path: destination, ending in .csv or .xlsx
    """
    path = check_mapping_file_path(file_path)

    rows = [
        (
            entry.subscription_id.socket_address.device_instance,
            entry.device_description,
            entry.object_type,
            entry.subscription_id.object_id.object_instance,
            entry.object_name,
            entry.object_description,
            entry.pv_name,
        )
        for entry in sorted(entries, key=object_key)
    ]
    data = pandas.DataFrame(rows, columns=MAPPING_COLUMNS)

    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the real suffix so pandas still recognises the format
    temp_path = path.with_name(f".{path.stem}.tmp{path.suffix}")
    try:
        if path.suffix.lower() == ".csv":
            data.to_csv(temp_path, index=False)
        else:
            data.to_excel(
                temp_path, sheet_name=MAPPING_SHEET_NAME, index=False, engine="openpyxl"
            )
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _cell_text(value: object) -> str:
    """Convert a cell to text, dropping the ".0" Excel may store whole numbers with"""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _read_rows(path: Path) -> list[list[str]]:
    """Read every row of a CSV file, or of the first sheet of an Excel file"""
    if path.suffix.lower() == ".csv":
        with path.open(newline="", encoding="utf-8-sig") as file:
            return [[cell.strip() for cell in row] for row in csv.reader(file)]
    data = pandas.read_excel(path, sheet_name=0, header=None, dtype=object)
    return [[_cell_text(value) for value in row] for row in data.values.tolist()]


def _repeated(
    description: str, rows_by_value: dict[str, list[int]], path: Path
) -> str | None:
    """Describe the values more than one row has, or return None if there are none"""
    repeated = [
        f"{value} (rows {', '.join(str(row) for row in rows)})"
        for value, rows in rows_by_value.items()
        if len(rows) > 1
    ]
    if not repeated:
        return None
    unlisted = len(repeated) - MAX_PROBLEMS_LISTED
    more = f"; and {unlisted} more" if unlisted > 0 else ""
    return (
        f"{len(repeated)} {description}(s) appear more than once in {path}: "
        f"{'; '.join(repeated[:MAX_PROBLEMS_LISTED])}{more}"
    )


def read_pv_mapping(
    file_path: str | Path, ip_mapping: Mapping[int, MappedDevice]
) -> list[PvMappingEntry]:
    """
    Read every object, and the PV it is served as, from a mapping file

    The file has the columns of MAPPING_COLUMNS, in that order, as written by
    write_pv_mapping or supplied by IFM, as CSV or Excel depending on its suffix.
    The columns are read by position, so the spelling of the headings does not
    matter, and a file with no heading row is read too.

    ip_mapping: the address of each device, which every device in the file must
        have (see parse_ip_mapping_file)

    Raises ValueError if the suffix is not one of MAPPING_FILE_SUFFIXES,
    PvMappingFileError if a row is invalid, or an object or a PV name appears
    more than once, and IpMappingError if a device has no address.
    """
    path = check_mapping_file_path(file_path)
    rows = _read_rows(path)

    # A first row whose device is not a number is a row of headings
    first_row = 1
    if rows and not rows[0][0].isdigit():
        first_row = 2

    rows_read: list[tuple[ObjectKey, list[str]]] = []
    rows_by_object: dict[str, list[int]] = defaultdict(list)
    rows_by_name: dict[str, list[int]] = defaultdict(list)
    for row_number, row in enumerate(rows[first_row - 1 :], start=first_row):
        if not any(row):
            continue
        location = f"{path} row {row_number}"
        if len(row) != len(MAPPING_COLUMNS):
            raise PvMappingFileError(
                f"{location}: expected {len(MAPPING_COLUMNS)} columns, found "
                f"{len(row)} (an unquoted comma?)"
            )

        device, _, object_type, instance, _, _, pv_name = row
        numbers = []
        for heading, text in (
            ("Device", device),
            ("Type", object_type),
            ("Instance", instance),
        ):
            if not text.isdigit():
                raise PvMappingFileError(f"{location}: invalid {heading} {text!r}")
            numbers.append(int(text))
        if numbers[1] > MAX_OBJECT_TYPE:
            raise PvMappingFileError(f"{location}: unsupported Type {numbers[1]}")
        if not pv_name:
            raise PvMappingFileError(f"{location}: missing EPICS name")

        key: ObjectKey = (numbers[0], numbers[1], numbers[2])
        rows_read.append((key, row))
        rows_by_object[f"device {key[0]} type {key[1]} instance {key[2]}"].append(
            row_number
        )
        rows_by_name[pv_name].append(row_number)

    for description, rows_by_value in (
        ("object", rows_by_object),
        ("PV name", rows_by_name),
    ):
        repeated = _repeated(description, rows_by_value, path)
        if repeated:
            raise PvMappingFileError(repeated)

    check_devices_mapped(
        (device for (device, _, _), _ in rows_read), ip_mapping, f"mapping file {path}"
    )

    return [
        PvMappingEntry(
            subscription_id=SubscriptionID(
                ip_mapping[device].socket_address,
                ObjectIdentifier(object_type_as_string(object_type), instance),
            ),
            object_type=object_type,
            object_name=row[4],
            object_description=row[5],
            pv_name=row[6],
            device_description=row[1],
        )
        for (device, object_type, instance), row in rows_read
    ]
