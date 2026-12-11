"""This machine's own address in a given network.

A Kubernetes node is on several networks: its default route is on the primary
one, and it has another address on the BMS network. With host networking, the
IOC sees the node's addresses, so it is told which network each protocol is on,
and uses its address there: BACnet on the BMS network, and Channel Access only
on the primary network.
"""

import socket
from ipaddress import IPv4Interface, IPv4Network

import psutil


class LocalAddressError(ValueError):
    """This machine does not have exactly one address in a network"""


def local_addresses() -> list[IPv4Interface]:
    """Every IPv4 address of this machine's network interfaces, with its netmask"""
    return [
        IPv4Interface(f"{address.address}/{address.netmask}")
        for interface_addresses in psutil.net_if_addrs().values()
        for address in interface_addresses
        if address.family == socket.AF_INET and address.netmask is not None
    ]


def find_local_address(network: IPv4Network, network_name: str) -> IPv4Interface:
    """This machine's address in network, with its netmask. network_name names
    the network in the error.

    Raises LocalAddressError if it has none there, or more than one, as then it
    is not known which to use"""
    addresses = sorted(
        {address for address in local_addresses() if address.ip in network}
    )
    if len(addresses) != 1:
        found = ", ".join(str(address) for address in addresses) or "none"
        raise LocalAddressError(
            f"Need exactly one address of this machine in the {network_name} "
            f"{network}, found {found}"
        )
    return addresses[0]
