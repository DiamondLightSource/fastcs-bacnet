# Tests for making the IOC's device ID from its address on the BACnet network
from ipaddress import IPv4Address

import pytest

from fastcs_bacnet.core.bacnet_address import device_id_from_ip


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
