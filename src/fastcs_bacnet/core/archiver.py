import os
from collections.abc import Iterable
from pathlib import Path

from fastcs_bacnet.core.ede_parser import object_type_as_string
from fastcs_bacnet.core.pv_mapping import PvMappingEntry, object_key

# Seconds between archived samples of each kind of object, as in the existing
# BMS.grp. Binary objects change rarely, so are only sampled every 1000 s, but
# every change is still archived as they are monitored.
ANALOG_PERIOD = 1
BINARY_PERIOD = 1000


def archive_period(entry: PvMappingEntry) -> int:
    """The archiving period of an object's PV, which depends on its type"""
    object_type = object_type_as_string(entry.object_type)
    if object_type.startswith("analog"):
        return ANALOG_PERIOD
    if object_type.startswith("binary"):
        return BINARY_PERIOD
    raise ValueError(f"No archiving period for object type {object_type}")


def write_archiver_group(
    entries: Iterable[PvMappingEntry], file_path: str | Path
) -> None:
    """
    Write the EPICS Archiver group file, archiving the PV of every object

    Each line is "<PV name> <period> Monitor", in the order of the mapping file
    (see write_pv_mapping). Any missing parent directories are created. The file
    is written under a temporary name and then renamed, so a reader never sees a
    partially written file.

    entries: the objects whose PVs are archived
    file_path: destination, e.g. BMS.grp
    """
    path = Path(file_path)
    lines = [
        f"{entry.pv_name} {archive_period(entry)} Monitor\n"
        for entry in sorted(entries, key=object_key)
    ]

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    try:
        temp_path.write_text("".join(lines))
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
