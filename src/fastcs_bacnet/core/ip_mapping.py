"""Reading the Device to IP mapping file, which gives every device's address"""

import csv
import ipaddress
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum

from fastcs_bacnet.core.BAC0.subscription_id import IPv4SocketAddress

# The default port all BACnet devices use by convention
# 47808 is BAC0 in hex
BACNET_PORT = 47808


class IpMappingError(ValueError):
    """Raised when the Device to IP mapping file is invalid or incomplete"""


class IpMappingColumn(StrEnum):
    """The columns of the Device to IP mapping file, which must all be present"""

    # The device's BACnet device instance
    DEVICE = "device"
    # The device's IPv4 address
    IP = "ip"
    # The device's description, which generate gives the objects of a device new
    # to the mapping file. It may be blank.
    DESCRIPTION = "description"


@dataclass(frozen=True)
class MappedDevice:
    """One device in the Device to IP mapping file"""

    # Its address, with its device instance
    socket_address: IPv4SocketAddress
    # Blank if the file gives none
    description: str = ""

    def __str__(self) -> str:
        """The device's name in messages, e.g. device 193 (Chiller #1)"""
        name = f"device {self.socket_address.device_instance}"

        if self.description:
            name += f" ({self.description})"

        return name


@dataclass(frozen=True)
class _Row:
    """One device's row of the Device to IP mapping file"""

    location: str
    device: int
    ip: str
    description: str


def _read_rows(file_path: str) -> Iterator[_Row]:
    """Read each device's row, skipping blank ones

    Raises IpMappingError if the file is missing a column, or a row has an
    invalid Device ID"""
    # utf-8-sig removes the byte-order mark that Excel adds to UTF-8 CSV exports
    with open(file_path, encoding="utf-8-sig", newline="") as csvfile:
        reader = csv.DictReader(csvfile, skipinitialspace=True)
        fieldnames = [name.strip() for name in reader.fieldnames or []]
        missing_columns = [
            str(column) for column in IpMappingColumn if column not in fieldnames
        ]
        if missing_columns:
            raise IpMappingError(
                f"{file_path} is missing column(s) {missing_columns}, "
                f"found {fieldnames}"
            )
        reader.fieldnames = fieldnames

        for row in reader:
            location = f"{file_path} line {reader.line_num}"
            device_str = (row[IpMappingColumn.DEVICE] or "").strip()
            ip_str = (row[IpMappingColumn.IP] or "").strip()

            # Skip rows that are blank apart from separators, e.g. ","
            if not device_str and not ip_str:
                continue

            try:
                device = int(device_str)
            except ValueError as e:
                raise IpMappingError(
                    f"{location}: invalid Device ID {device_str!r}"
                ) from e

            description = (row[IpMappingColumn.DESCRIPTION] or "").strip()
            yield _Row(location, device, ip_str, description)


def parse_ip_mapping_file(file_path: str) -> dict[int, MappedDevice]:
    """Create a mapping of Device IDs to their IP addresses and descriptions

    file_path: Path to a CSV file with the columns of IpMappingColumn

    Raises IpMappingError if the file is missing a column, has an invalid
    Device ID or IP address, or lists the same Device ID or IP address more
    than once, as only one device can be reached at an IP address.
    """

    result: dict[int, MappedDevice] = {}
    # The device each IP address is given to
    devices_by_ip: dict[str, int] = {}
    for row in _read_rows(file_path):
        device = row.device
        try:
            ip = str(ipaddress.IPv4Address(row.ip))
        except ValueError as e:
            raise IpMappingError(
                f"{row.location}: invalid IPv4 address {row.ip!r} for device {device}"
            ) from e

        if device in result:
            raise IpMappingError(
                f"{row.location}: duplicate Device ID {device} (IP {ip}), already "
                f"mapped to IP {result[device].socket_address.ip_address}"
            )

        if ip in devices_by_ip:
            raise IpMappingError(
                f"{row.location}: IP {ip} of device {device} is already the IP of "
                f"device {devices_by_ip[ip]}"
            )

        devices_by_ip[ip] = device
        result[device] = MappedDevice(
            IPv4SocketAddress(ip, BACNET_PORT, device), row.description
        )

    return result


def check_devices_mapped(
    devices: Iterable[int], ip_mapping: Mapping[int, MappedDevice], where: str
) -> None:
    """
    Check every device has an IP address in the Device to IP mapping

    where: the file the devices are from, e.g. "EDE file x.xlsx"

    Raises IpMappingError listing the devices that do not
    """
    unmapped = sorted(set(devices) - set(ip_mapping))
    if unmapped:
        raise IpMappingError(
            f"Device(s) {unmapped} in {where} have no entry in the Device to IP "
            "mapping file"
        )
