# Tests for finding the IOC's own address on the BACnet network, and making its
# device ID from it
from ipaddress import IPv4Address, IPv4Interface, IPv4Network

import pytest

from fastcs_bacnet.core import bacnet_address
from fastcs_bacnet.core.bacnet_address import (
    BacnetAddressError,
    device_id_from_ip,
    find_bacnet_address,
    local_addresses,
)


@pytest.mark.parametrize(
    "ip, device_id",
    [
        # The Kubernetes nodes' addresses, from IFM
        ("192.168.4.243", 84243),
        ("192.168.4.244", 84244),
        ("192.168.4.245", 84245),
        ("192.168.4.246", 84246),
        ("192.168.7.10", 8710),
        ("192.168.9.243", 89243),
        # Only the last digit of the second octet is used, so this is the same
        # as above
        ("10.38.4.243", 84243),
    ],
)
def test_device_id_from_ip(
    loguru_caplog: pytest.LogCaptureFixture, ip: str, device_id: int
):
    assert device_id_from_ip(IPv4Address(ip)) == device_id
    assert loguru_caplog.text == ""


@pytest.mark.parametrize(
    "ip, device_id",
    # Only the last digit of the third octet is used, so these are the same as
    # 192.168.4.243 and 192.168.0.243
    [("192.168.14.243", 84243), ("192.168.10.243", 80243)],
)
def test_device_id_from_ip_logs_third_octets_over_9(
    loguru_caplog: pytest.LogCaptureFixture, ip: str, device_id: int
):
    """No third octet over 9 has been assigned, so its ID may be another's"""
    # Still made, as it may be unique
    assert device_id_from_ip(IPv4Address(ip)) == device_id
    assert [(record.levelname, record.message) for record in loguru_caplog.records] == [
        (
            "ERROR",
            f"The third octet of {ip} is over 9, but only its last digit is used "
            "in the device ID, which may then be the same as that of another "
            "address",
        )
    ]


def test_local_addresses_include_the_loopback_address():
    assert IPv4Interface("127.0.0.1/8") in local_addresses()


def test_find_bacnet_address():
    """This machine's real addresses, as every machine has a loopback address"""
    assert find_bacnet_address(IPv4Network("127.0.0.0/8")) == IPv4Interface(
        "127.0.0.1/8"
    )


@pytest.fixture
def node_addresses(monkeypatch: pytest.MonkeyPatch) -> list[IPv4Interface]:
    """The addresses of a Kubernetes node, whose default route is on another
    network than BACnet's"""
    addresses = [
        IPv4Interface("127.0.0.1/8"),
        IPv4Interface("172.23.245.103/20"),
        IPv4Interface("192.168.4.243/24"),
    ]
    monkeypatch.setattr(bacnet_address, "local_addresses", lambda: addresses)
    return addresses


@pytest.mark.usefixtures("node_addresses")
def test_find_bacnet_address_keeps_the_netmask():
    assert find_bacnet_address(IPv4Network("192.168.0.0/16")) == IPv4Interface(
        "192.168.4.243/24"
    )


def test_find_bacnet_address_ignores_the_same_address_twice(
    node_addresses: list[IPv4Interface],
):
    node_addresses.append(IPv4Interface("192.168.4.243/24"))

    assert find_bacnet_address(IPv4Network("192.168.0.0/16")) == IPv4Interface(
        "192.168.4.243/24"
    )


@pytest.mark.usefixtures("node_addresses")
def test_find_bacnet_address_needs_an_address_in_the_network():
    with pytest.raises(
        BacnetAddressError, match=r"in the BACnet network 192\.0\.2\.0/24, found none"
    ):
        find_bacnet_address(IPv4Network("192.0.2.0/24"))


def test_find_bacnet_address_needs_only_one_address_in_the_network(
    node_addresses: list[IPv4Interface],
):
    node_addresses.append(IPv4Interface("192.168.5.243/24"))

    with pytest.raises(
        BacnetAddressError,
        match=r"found 192\.168\.4\.243/24, 192\.168\.5\.243/24$",
    ):
        find_bacnet_address(IPv4Network("192.168.0.0/16"))
