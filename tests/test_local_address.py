# Tests for finding this machine's own address in a network
from ipaddress import IPv4Interface, IPv4Network

import pytest

from fastcs_bacnet.core import local_address
from fastcs_bacnet.core.local_address import (
    LocalAddressError,
    find_local_address,
    local_addresses,
)


def test_local_addresses_include_the_loopback_address():
    assert IPv4Interface("127.0.0.1/8") in local_addresses()


def test_find_local_address():
    """This machine's real addresses, as every machine has a loopback address"""
    assert find_local_address(
        IPv4Network("127.0.0.0/8"), "BACnet network"
    ) == IPv4Interface("127.0.0.1/8")


@pytest.fixture
def node_addresses(monkeypatch: pytest.MonkeyPatch) -> list[IPv4Interface]:
    """The addresses of a Kubernetes node, whose default route is on another
    network than BACnet's"""
    addresses = [
        IPv4Interface("127.0.0.1/8"),
        IPv4Interface("172.23.245.103/20"),
        IPv4Interface("192.168.4.243/24"),
    ]
    monkeypatch.setattr(local_address, "local_addresses", lambda: addresses)
    return addresses


@pytest.mark.usefixtures("node_addresses")
def test_find_local_address_keeps_the_netmask():
    assert find_local_address(
        IPv4Network("192.168.0.0/16"), "BACnet network"
    ) == IPv4Interface("192.168.4.243/24")


def test_find_local_address_ignores_the_same_address_twice(
    node_addresses: list[IPv4Interface],
):
    node_addresses.append(IPv4Interface("192.168.4.243/24"))

    assert find_local_address(
        IPv4Network("192.168.0.0/16"), "BACnet network"
    ) == IPv4Interface("192.168.4.243/24")


@pytest.mark.usefixtures("node_addresses")
def test_find_local_address_needs_an_address_in_the_network():
    with pytest.raises(
        LocalAddressError, match=r"in the BACnet network 192\.0\.2\.0/24, found none"
    ):
        find_local_address(IPv4Network("192.0.2.0/24"), "BACnet network")


def test_find_local_address_needs_only_one_address_in_the_network(
    node_addresses: list[IPv4Interface],
):
    node_addresses.append(IPv4Interface("192.168.5.243/24"))

    with pytest.raises(
        LocalAddressError,
        match=r"found 192\.168\.4\.243/24, 192\.168\.5\.243/24$",
    ):
        find_local_address(IPv4Network("192.168.0.0/16"), "BACnet network")
