"""The IOC's own address on the BACnet network, and device IDs made from it.

A Kubernetes node's default route is not on the BMS network, so BAC0's own
choice of address (that of the default route) would be wrong there. Instead,
the IOC is given the BMS network, and uses this machine's address in it. In a
pod with host networking, that is the node's address.
"""

import socket
from ipaddress import IPv4Address, IPv4Interface, IPv4Network

import psutil
from fastcs.logging import logger

# Every third octet IFM have assigned on the BACnet network is less than this,
# so device_id_from_ip's use of only its last digit cannot make two IDs the same
MAX_THIRD_OCTET = 9


class BacnetAddressError(ValueError):
    """This machine does not have exactly one address in the BACnet network"""


def local_addresses() -> list[IPv4Interface]:
    """Every IPv4 address of this machine's network interfaces, with its netmask"""
    return [
        IPv4Interface(f"{address.address}/{address.netmask}")
        for interface_addresses in psutil.net_if_addrs().values()
        for address in interface_addresses
        if address.family == socket.AF_INET and address.netmask is not None
    ]


def find_bacnet_address(network: IPv4Network) -> IPv4Interface:
    """This machine's address in the BACnet network, with its netmask.

    Raises BacnetAddressError if it has none there, or more than one, as then it
    is not known which to use"""
    addresses = sorted(
        {address for address in local_addresses() if address.ip in network}
    )
    if len(addresses) != 1:
        found = ", ".join(str(address) for address in addresses) or "none"
        raise BacnetAddressError(
            f"Need exactly one address of this machine in the BACnet network "
            f"{network}, found {found}"
        )
    return addresses[0]


def device_id_from_ip(ip: IPv4Address) -> int:
    """The device ID IFM allocate to an IOC from its IP address: the last digit
    of the second and third octets, then all of the fourth, so 192.168.4.243 is
    84243.

    Different addresses can give the same ID (192.168.14.243 is also 84243), so
    this relies on IFM only giving IOCs addresses whose IDs are unique. The third
    octets they have assigned are all at most MAX_THIRD_OCTET, so a higher one is
    logged as an error, as its ID may be another address's, but still used."""
    _, second, third, fourth = ip.packed
    if third > MAX_THIRD_OCTET:
        logger.error(
            f"The third octet of {ip} is over {MAX_THIRD_OCTET}, but only its last "
            "digit is used in the device ID, which may then be the same as that "
            "of another address"
        )
    return int(f"{second % 10}{third % 10}{fourth}")
