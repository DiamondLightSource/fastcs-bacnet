# Tests of reporting the packets BACpypes3 cannot decode
import asyncio
import gc
import socket
from unittest.mock import MagicMock

import pytest
from bacpypes3.errors import InvalidTag

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.subscription_id import IPv4SocketAddress
from fastcs_bacnet.core.BAC0.undecodable_packets import (
    UndecodablePackets,
    describe_apdu,
)
from fastcs_bacnet.core.ip_mapping import MappedDevice
from tests.conftest import BACNET_SERVER_IP, bac0_client

# An I-Am whose first tag says 4 bytes of object identifier follow, when only 1
# does. BACpypes3 fails to decode it as it fails to decode some BMS devices'
# broadcasts: DecodingError("no more packet data"), then InvalidTag.
BAD_IAM = bytes.fromhex("1000c402")
# How long the IOC's application may take to receive a packet sent to it
RECEIVE_TIMEOUT = 5.0
# How many bad packets the real-socket test sends, all from one sender
PACKETS_SENT = 3


@pytest.mark.parametrize(
    "data, description",
    [
        (BAD_IAM, "unconfirmed-request i-am"),
        (bytes.fromhex("1008"), "unconfirmed-request who-is"),
        # Confirmed request: flags, max segments and APDU, invoke ID, service
        (bytes.fromhex("00050105"), "confirmed-request subscribe-cov"),
        # Segmented, so two more bytes come before the service
        (bytes.fromhex("080501020405"), "confirmed-request subscribe-cov"),
        # Complex ack: flags, invoke ID, service
        (bytes.fromhex("30010c"), "complex-ack read-property"),
        # Simple ack and error: type, invoke ID, service
        (bytes.fromhex("200105"), "simple-ack subscribe-cov"),
        (bytes.fromhex("50010c9102"), "error read-property"),
        # Too short to have its service
        (bytes.fromhex("10"), "unconfirmed-request"),
        (bytes.fromhex("2001"), "simple-ack"),
        (bytes.fromhex("f0"), "type 15"),
        (b"", "empty"),
    ],
)
def test_describe_apdu(data: bytes, description: str):
    assert describe_apdu(data) == description


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def warnings(loguru_caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in loguru_caplog.records
        if record.levelname == "WARNING"
    ]


def test_first_packet_from_each_sender_is_reported_with_its_contents(
    loguru_caplog: pytest.LogCaptureFixture,
):
    packets = UndecodablePackets(clock=FakeClock())

    packets.received("192.168.4.1", BAD_IAM, InvalidTag("invalid tag encoding"))
    packets.received("192.168.4.1", BAD_IAM, InvalidTag("invalid tag encoding"))
    packets.received("192.168.6.2", BAD_IAM, InvalidTag("invalid tag encoding"))

    assert warnings(loguru_caplog) == [
        f"Cannot decode a packet from {sender} (not in the IP mapping), so it is "
        "ignored (reported at most every 3600 s for each sender): "
        "unconfirmed-request i-am, InvalidTag: invalid tag encoding, data 1000c402"
        for sender in ("192.168.4.1", "192.168.6.2")
    ]
    assert packets.get_count() == 3


def test_reports_name_the_devices_in_the_ip_mapping(
    loguru_caplog: pytest.LogCaptureFixture,
):
    client = BacnetClient(
        MagicMock(),
        ip_mapping={
            193: MappedDevice(
                IPv4SocketAddress("192.168.4.128", 47808, 193), "Chiller #1"
            ),
            194: MappedDevice(IPv4SocketAddress("192.168.4.129", 47809, 194)),
        },
    )
    packets = client._undecodable_packets

    # BACpypes3 leaves out the standard port when it gives a sender's address
    for sender in ("192.168.4.128", "192.168.4.129:47809", "192.168.4.130"):
        packets.received(sender, BAD_IAM, InvalidTag("invalid tag encoding"))

    assert [warning.split(", so it")[0] for warning in warnings(loguru_caplog)] == [
        "Cannot decode a packet from device 193 (Chiller #1) at 192.168.4.128",
        "Cannot decode a packet from device 194 at 192.168.4.129:47809",
        "Cannot decode a packet from 192.168.4.130 (not in the IP mapping)",
    ]


def test_later_packets_are_reported_at_most_once_an_interval(
    loguru_caplog: pytest.LogCaptureFixture,
):
    clock = FakeClock()
    packets = UndecodablePackets(
        {"192.168.4.128": "device 193 (Chiller #1)"}, report_interval=60, clock=clock
    )
    sender = "192.168.4.128"
    error = InvalidTag("invalid tag encoding")

    packets.received(sender, BAD_IAM, error)
    for _ in range(4):
        clock.now += 10
        packets.received(sender, BAD_IAM, error)
    assert len(warnings(loguru_caplog)) == 1

    # The interval has passed, so this one is reported, with those before it
    clock.now += 20
    packets.received(sender, BAD_IAM, error)
    assert warnings(loguru_caplog)[1] == (
        "Cannot decode 5 more packet(s) from device 193 (Chiller #1) at "
        "192.168.4.128 in the last 60 s, so they are ignored. The last: "
        "unconfirmed-request i-am, InvalidTag: invalid tag encoding, data 1000c402"
    )

    # The count starts again from that report
    clock.now += 59
    packets.received(sender, BAD_IAM, error)
    assert len(warnings(loguru_caplog)) == 2
    assert packets.get_count() == 7


class FakeServiceAccessPoint:
    """Stands in for the BACpypes3 application's service access point, raising
    error when it decodes a packet"""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def confirmation(self, pdu) -> None:
        # Decoding consumes the packet's data, as BACpypes3's does
        pdu.pduData = b""
        raise self.error


def client_raising(error: BaseException) -> BacnetClient:
    bac0 = MagicMock()
    bac0.this_application.app.asap = FakeServiceAccessPoint(error)
    return BacnetClient(bac0)


async def test_decoding_errors_are_reported_not_raised(
    loguru_caplog: pytest.LogCaptureFixture,
):
    client = client_raising(InvalidTag("invalid tag encoding"))
    pdu = MagicMock(pduSource="192.168.4.1", pduData=bytearray(BAD_IAM))

    await client._bacnet_client.this_application.app.asap.confirmation(pdu)

    assert client.get_undecodable_packet_count() == 1
    # The data as received, not what decoding left of it
    assert warnings(loguru_caplog)[0].endswith("data 1000c402")


async def test_other_errors_are_not_caught():
    """Only failures to decode a packet are expected; others are bugs"""
    client = client_raising(RuntimeError("bug"))
    pdu = MagicMock(pduSource="192.168.4.1", pduData=bytearray(BAD_IAM))

    with pytest.raises(RuntimeError, match="bug"):
        await client._bacnet_client.this_application.app.asap.confirmation(pdu)
    assert client.get_undecodable_packet_count() == 0


async def test_packet_bacpypes3_cannot_decode_is_reported(
    loguru_caplog: pytest.LogCaptureFixture, unused_udp_port: int
):
    """Real packets BACpypes3 cannot decode, sent to a real BAC0 application, are
    each counted, but reported once for their sender, and do not end their tasks
    in an exception no one retrieves (which asyncio would log when the task is
    collected)"""
    async with bac0_client(ip=f"{BACNET_SERVER_IP}/8", port=unused_udp_port) as bac0:
        client = BacnetClient(bac0)

        # BVLL Original-Unicast-NPDU, then an NPDU with no options
        npdu = bytes.fromhex("0100") + BAD_IAM
        packet = bytes.fromhex("810a") + (4 + len(npdu)).to_bytes(2, "big") + npdu
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            for _ in range(PACKETS_SENT):
                sender.sendto(packet, (BACNET_SERVER_IP, unused_udp_port))

        async with asyncio.timeout(RECEIVE_TIMEOUT):
            while client.get_undecodable_packet_count() < PACKETS_SENT:
                await asyncio.sleep(0.05)
        gc.collect()
        await asyncio.sleep(0)

    (warning,) = warnings(loguru_caplog)
    assert warning.startswith(f"Cannot decode a packet from {BACNET_SERVER_IP}:")
    assert "unconfirmed-request i-am, InvalidTag: invalid tag encoding" in warning
    assert "never retrieved" not in loguru_caplog.text
