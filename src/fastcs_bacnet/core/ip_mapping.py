import csv
import ipaddress
from collections.abc import Iterable, Mapping

from fastcs_bacnet.core.BAC0.subscription_id import IPv4SocketAddress

# The default port all BACnet devices use by convention
# 47808 is BAC0 in hex
BACNET_PORT = 47808


class IpMappingError(ValueError):
    """Raised when the Device to IP mapping file is invalid or incomplete"""


def parse_ip_mapping_file(file_path: str) -> dict[int, IPv4SocketAddress]:
    """Create a mapping of Device IDs to IP addresses

    file_path: Path to a CSV file with "device" and "ip" columns

    Raises IpMappingError if the file is missing a column, has an invalid
    Device ID or IP address, or lists the same Device ID or IP address more
    than once, as only one device can be reached at an IP address.
    """

    result: dict[int, IPv4SocketAddress] = {}
    # The device each IP address is given to
    devices_by_ip: dict[str, int] = {}
    # utf-8-sig removes the byte-order mark that Excel adds to UTF-8 CSV exports
    with open(file_path, encoding="utf-8-sig", newline="") as csvfile:
        reader = csv.DictReader(csvfile, skipinitialspace=True)
        fieldnames = [name.strip() for name in reader.fieldnames or []]
        missing_columns = {"device", "ip"} - set(fieldnames)
        if missing_columns:
            raise IpMappingError(
                f"{file_path} is missing column(s) {sorted(missing_columns)}, "
                f"found {fieldnames}"
            )
        reader.fieldnames = fieldnames

        for row in reader:
            location = f"{file_path} line {reader.line_num}"
            device_str = (row["device"] or "").strip()
            ip_str = (row["ip"] or "").strip()

            # Skip rows that are blank apart from separators, e.g. ","
            if not device_str and not ip_str:
                continue

            try:
                device = int(device_str)
            except ValueError as e:
                raise IpMappingError(
                    f"{location}: invalid Device ID {device_str!r}"
                ) from e

            try:
                ip = str(ipaddress.IPv4Address(ip_str))
            except ValueError as e:
                raise IpMappingError(
                    f"{location}: invalid IPv4 address {ip_str!r} for device {device}"
                ) from e

            if device in result:
                raise IpMappingError(
                    f"{location}: duplicate Device ID {device} (IP {ip}), already "
                    f"mapped to IP {result[device].ip_address}"
                )

            if ip in devices_by_ip:
                raise IpMappingError(
                    f"{location}: IP {ip} of device {device} is already the IP of "
                    f"device {devices_by_ip[ip]}"
                )

            devices_by_ip[ip] = device
            result[device] = IPv4SocketAddress(ip, BACNET_PORT, device)

    return result


def check_devices_mapped(
    devices: Iterable[int], ip_mapping: Mapping[int, IPv4SocketAddress], where: str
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
