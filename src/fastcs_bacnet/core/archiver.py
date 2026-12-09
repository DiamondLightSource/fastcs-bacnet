import os
from collections.abc import Iterable
from pathlib import Path

from fastcs_bacnet.core.FastCS.archived_attribute import archived_attributes
from fastcs_bacnet.core.FastCS.bacnet_subcontroller import create_object_attribute
from fastcs_bacnet.core.FastCS.statistics_controller import (
    DEVICE_STATISTICS_NAME,
    STATISTICS_NAME,
    DeviceStatisticsController,
    StatisticsController,
)
from fastcs_bacnet.core.pv_mapping import PvMappingEntry, object_key


def archive_period(entry: PvMappingEntry) -> float:
    """
    The archiving period of an object's PV, that of the attribute serving it

    Raises InvalidObjectTypeError if the object is not analog or binary
    """
    return create_object_attribute(entry.subscription_id).archive_period


def statistics_pvs(
    ioc_name: str, device_instances: Iterable[int]
) -> list[tuple[str, float]]:
    """
    The statistics PVs archived for an IOC serving these devices, as (PV name,
    archive period)

    These are the attributes of StatisticsController and of each device's
    DeviceStatisticsController marked as archived (ArchivedAttrR), named as the
    IOC serves them: the IOC's first, then each device's, in order of device
    instance
    """
    prefix = f"{ioc_name}:{STATISTICS_NAME}"
    pvs = [
        (f"{prefix}:{name}", period)
        for name, period in archived_attributes(StatisticsController)
    ]
    device_attributes = archived_attributes(DeviceStatisticsController)
    for device_instance in sorted(set(device_instances)):
        device_prefix = f"{prefix}:{DEVICE_STATISTICS_NAME}:{device_instance}"
        pvs.extend(
            (f"{device_prefix}:{name}", period) for name, period in device_attributes
        )
    return pvs


def write_archiver_group(
    entries: Iterable[PvMappingEntry], file_path: str | Path, ioc_name: str
) -> int:
    """
    Write the EPICS Archiver group file, archiving the PV of every object and
    the IOC's statistics PVs

    Each line is "<PV name> <period> Monitor". The objects' PVs come first, in
    the order of the mapping file (see write_pv_mapping), then the statistics
    PVs (see statistics_pvs) for every device the objects are on. Any
    missing parent directories are created. The file is written under a
    temporary name and then renamed, so a reader never sees a partially written
    file.

    entries: the objects whose PVs are archived
    file_path: destination, e.g. BMS.grp
    ioc_name: the name of the IOC serving them, which prefixes its statistics
        PVs

    Returns the number of PVs archived
    """
    path = Path(file_path)
    entries = sorted(entries, key=object_key)
    lines = [
        f"{entry.pv_name} {archive_period(entry):g} Monitor\n" for entry in entries
    ]
    device_instances = (
        entry.subscription_id.socket_address.device_instance for entry in entries
    )
    lines.extend(
        f"{pv_name} {period:g} Monitor\n"
        for pv_name, period in statistics_pvs(ioc_name, device_instances)
    )

    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    try:
        temp_path.write_text("".join(lines))
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
    return len(lines)
