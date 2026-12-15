"""Reading the new objects in an EDE file from IFM, and naming their PVs from
bms.ini with dls_bms. Only generate uses it, so serve never imports dls_bms."""

import math
import re
from collections import defaultdict
from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas
from dls_bms.bms import (
    checkFile,
    checkPvNameLength,
    createPvName,
    getBMSConfig,
)

from fastcs_bacnet.core.BAC0.subscription_id import (
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.ip_mapping import MappedDevice, check_devices_mapped
from fastcs_bacnet.core.pv_mapping import (
    MAX_OBJECT_TYPE,
    ObjectKey,
    PvMappingEntry,
    object_key,
    object_type_as_string,
)
from fastcs_bacnet.core.served_names import plan_served_names

# The BMS config file new PV names are made from: a link to the one in the
# dls_bms git submodule, packaged with fastcs_bacnet. To change it, move the
# submodule to a commit with the new version.
BMS_INI_FILE = Path(__file__).parent.parent / "data" / "bms.ini"

EDE_SHEET_NAME = "EDE"

# The first cell of the row of column headings in an EDE file. Rows above it
# are a title and project details, which vary between files.
EDE_HEADING_MARKER = "# keyname"

# Headings of the columns read from an EDE file. They are matched ignoring case,
# spaces and punctuation, so "device-obj-instance" also matches the
# "device obj.-instance" found in some files.
DEVICE_INSTANCE_HEADING = "device-obj-instance"
OBJECT_NAME_HEADING = "object-name"
OBJECT_TYPE_HEADING = "object-type"
OBJECT_INSTANCE_HEADING = "object-instance"
DESCRIPTION_HEADING = "description"
REQUIRED_HEADINGS = (
    DEVICE_INSTANCE_HEADING,
    OBJECT_NAME_HEADING,
    OBJECT_TYPE_HEADING,
    OBJECT_INSTANCE_HEADING,
)

# Most duplicates listed in an error message, so a badly broken file does not
# give an unreadable one
MAX_DUPLICATES_LISTED = 10


class EdeFormatError(ValueError):
    """Raised when an EDE file does not have the expected headings or values"""


class DuplicatePvNameError(ValueError):
    """Raised when more than one object is given the same PV name"""


class KnownObjectError(ValueError):
    """Raised when an object in an EDE file is already in the mapping file

    IFM's EDE files list only new objects, so one already known is a mistake,
    fixed by editing the mapping file by hand"""


def _limited_list(items: list[str]) -> str:
    """Join items for an error message, listing at most MAX_DUPLICATES_LISTED"""
    unlisted = len(items) - MAX_DUPLICATES_LISTED
    more = f"; and {unlisted} more" if unlisted > 0 else ""
    return "; ".join(items[:MAX_DUPLICATES_LISTED]) + more


def _duplicates_message(
    description: str, rows_by_key: dict[str, list[int]], file_path: str
) -> str | None:
    """
    Describe the keys that more than one row of an EDE file has, or return None
    if there are none

    description: what the keys are, e.g. "PV name"
    rows_by_key: the rows (numbered from 1) that have each key
    """
    duplicates = [
        f"{key} (rows {', '.join(str(row) for row in rows)})"
        for key, rows in rows_by_key.items()
        if len(rows) > 1
    ]
    if not duplicates:
        return None

    return (
        f"{len(duplicates)} {description}(s) appear more than once in EDE file "
        f"{file_path}: {_limited_list(duplicates)}"
    )


def _rows_by_key(keyed_rows: list[tuple[Hashable, int]]) -> dict[str, list[int]]:
    """Group rows by key, with each key as a string for error messages"""
    rows_by_key: dict[str, list[int]] = defaultdict(list)
    for key, row in keyed_rows:
        rows_by_key[str(key)].append(row)
    return rows_by_key


@dataclass(frozen=True)
class EdeObject:
    """
    One BACnet object read from an EDE file

    row: row number in the spreadsheet, counting from 1, for error messages
    """

    row: int
    device_instance: int
    object_name: str
    object_type: int
    object_instance: int
    description: str


def _normalise_heading(heading: str) -> str:
    """Reduce a column heading to lower case letters and digits"""
    return re.sub(r"[^a-z0-9]", "", heading.lower())


def _cell_text(value: Any) -> str:
    """
    Convert a spreadsheet cell to text

    Empty cells become "", and whole numbers lose any ".0" a spreadsheet may
    have stored them with.
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _find_columns(
    rows: list[list[str]], file_path: str
) -> tuple[int, dict[str, int | None]]:
    """
    Find the row of column headings and the column of each heading read

    Returns the index of the heading row, and a map of each heading to its column
    index. The description column is optional, and maps to None if missing.
    """
    marker = _normalise_heading(EDE_HEADING_MARKER)
    heading_rows = [
        index
        for index, row in enumerate(rows)
        if row and _normalise_heading(row[0]) == marker
    ]
    if len(heading_rows) != 1:
        raise EdeFormatError(
            f"{file_path} must have one row of column headings starting with "
            f"{EDE_HEADING_MARKER!r}, found {len(heading_rows)}"
        )
    heading_row = heading_rows[0]

    columns: dict[str, list[int]] = {}
    for column, heading in enumerate(rows[heading_row]):
        columns.setdefault(_normalise_heading(heading), []).append(column)

    found: dict[str, int | None] = {}
    for heading in (*REQUIRED_HEADINGS, DESCRIPTION_HEADING):
        matches = columns.get(_normalise_heading(heading), [])
        if len(matches) > 1:
            raise EdeFormatError(
                f"{file_path} row {heading_row + 1}: column heading {heading!r} "
                "appears more than once"
            )
        if not matches and heading in REQUIRED_HEADINGS:
            raise EdeFormatError(
                f"{file_path} row {heading_row + 1}: missing column heading {heading!r}"
            )
        found[heading] = matches[0] if matches else None

    return heading_row, found


def read_ede(file_path: str) -> list[EdeObject]:
    """
    Read the BACnet objects from the "EDE" sheet of an EDE Excel file

    The row of column headings is found by its first cell, "# keyname", and
    columns are found by their headings. So rows may be added above the headings,
    and columns added or reordered, without changing this code. Blank rows, and
    rows starting with "#" (comments in the EDE format), are skipped.

    Raises EdeFormatError if the headings are missing, a value is invalid, or an
    object (the same device, object type and object instance) appears more than
    once.
    """
    data = pandas.read_excel(
        file_path,
        sheet_name=EDE_SHEET_NAME,
        header=None,
        dtype=object,
        keep_default_na=False,
    )
    rows = [[_cell_text(value) for value in row] for row in data.itertuples(False)]

    heading_row, columns = _find_columns(rows, file_path)

    def cell(row: list[str], heading: str) -> str:
        column = columns[heading]
        return row[column] if column is not None and column < len(row) else ""

    objects: list[EdeObject] = []
    for index in range(heading_row + 1, len(rows)):
        row = rows[index]
        if not any(row) or row[0].startswith("#"):
            continue

        location = f"{file_path} row {index + 1}"
        values: dict[str, int] = {}
        for heading in (
            DEVICE_INSTANCE_HEADING,
            OBJECT_TYPE_HEADING,
            OBJECT_INSTANCE_HEADING,
        ):
            try:
                values[heading] = int(cell(row, heading))
            except ValueError as e:
                raise EdeFormatError(
                    f"{location}: invalid {heading} {cell(row, heading)!r}"
                ) from e

        object_type = values[OBJECT_TYPE_HEADING]
        if not 0 <= object_type <= MAX_OBJECT_TYPE:
            raise EdeFormatError(f"{location}: unsupported object-type {object_type}")

        object_name = cell(row, OBJECT_NAME_HEADING)
        if not object_name:
            raise EdeFormatError(f"{location}: missing object-name")

        objects.append(
            EdeObject(
                row=index + 1,
                device_instance=values[DEVICE_INSTANCE_HEADING],
                object_name=object_name,
                object_type=object_type,
                object_instance=values[OBJECT_INSTANCE_HEADING],
                description=cell(row, DESCRIPTION_HEADING),
            )
        )

    duplicates = _duplicates_message(
        "object (device, object-type, object-instance)",
        _rows_by_key(
            [
                (
                    (obj.device_instance, obj.object_type, obj.object_instance),
                    obj.row,
                )
                for obj in objects
            ]
        ),
        file_path,
    )
    if duplicates:
        raise EdeFormatError(duplicates)

    return objects


def parse_ede(
    file_path: str,
    ip_mapping: Mapping[int, MappedDevice],
    existing: Sequence[PvMappingEntry] = (),
) -> list[PvMappingEntry]:
    """
    Creates a PvMappingEntry for each new object in an EDE file, naming its PV
    from BMS_INI_FILE

    IFM's EDE files list only new objects, so they are added to the objects
    already in the mapping file, and must not be any of them.

    file_path: Path to the EDE file as a string, see read_ede for its format
    ip_mapping: Each device's address and description, by its Device ID (see
        parse_ip_mapping_file). Every device in the EDE file must be present.
        The new objects of a device not in existing are given its description.
    existing: The objects already in the mapping file (see read_pv_mapping). A
        new object on one of their devices is given the device's description
        from there instead, so every object of a device has the same one.

    Raises EdeFormatError if the EDE file is invalid, IpMappingError if any
    device in the EDE file is not in ip_mapping, KnownObjectError if an object
    is already in existing, DuplicatePvNameError if more than one object is
    given the same PV name, and ServedNameError if the PV names cannot all be
    served (see plan_served_names)
    """
    ede_objects = read_ede(file_path)
    check_devices_mapped(
        (ede_object.device_instance for ede_object in ede_objects),
        ip_mapping,
        f"EDE file {file_path}",
    )

    existing_keys = {object_key(entry) for entry in existing}
    known = [
        f"device {ede_object.device_instance} object {ede_object.object_type}:"
        f"{ede_object.object_instance} (row {ede_object.row})"
        for ede_object in ede_objects
        if _key(ede_object) in existing_keys
    ]
    if known:
        raise KnownObjectError(
            f"{len(known)} object(s) in EDE file {file_path} are already in the "
            f"mapping file: {_limited_list(known)}"
        )

    # A known device keeps its description, even an empty one
    descriptions = {device: mapped.description for device, mapped in ip_mapping.items()}
    descriptions.update(
        (entry.subscription_id.socket_address.device_instance, entry.device_description)
        for entry in existing
    )
    checkFile(str(BMS_INI_FILE), type="INI file")
    config_file = getBMSConfig(str(BMS_INI_FILE))
    entries: list[PvMappingEntry] = []
    pv_name_rows: list[tuple[Hashable, int]] = []
    for ede_object in ede_objects:
        device_id = ede_object.device_instance
        # dls_bms looks devices up in bms.ini by their instance as a string
        pv_name = createPvName(
            str(ede_object.object_instance),
            ede_object.object_name,
            config_file,
            str(device_id),
        )
        checkPvNameLength(pv_name)
        pv_name_rows.append((pv_name, ede_object.row))

        entries.append(
            PvMappingEntry(
                subscription_id=SubscriptionID(
                    ip_mapping[device_id].socket_address,
                    ObjectIdentifier(
                        object_type_as_string(ede_object.object_type),
                        ede_object.object_instance,
                    ),
                ),
                object_type=ede_object.object_type,
                object_name=ede_object.object_name,
                object_description=ede_object.description,
                pv_name=pv_name,
                device_description=descriptions.get(device_id, ""),
            )
        )

    duplicates = _duplicates_message("PV name", _rows_by_key(pv_name_rows), file_path)
    if duplicates:
        raise DuplicatePvNameError(duplicates)

    existing_pv_names = {entry.pv_name for entry in existing}
    taken = [
        f"{pv_name} (row {row})"
        for pv_name, row in pv_name_rows
        if pv_name in existing_pv_names
    ]
    if taken:
        raise DuplicatePvNameError(
            f"{len(taken)} new PV name(s) from EDE file {file_path} are already in "
            f"the mapping file: {_limited_list(taken)}"
        )

    # Checked here as well as when serving them, so it is found before the
    # mapping file is written
    plan_served_names(
        {entry.subscription_id: entry.pv_name for entry in [*existing, *entries]},
        where=f" with the new objects from EDE file {file_path}",
    )

    return entries


def _key(ede_object: EdeObject) -> ObjectKey:
    return (
        ede_object.device_instance,
        ede_object.object_type,
        ede_object.object_instance,
    )
