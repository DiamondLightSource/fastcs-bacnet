"""
Reporting BACnet packets that BACpypes3 cannot decode

Devices on the BMS network broadcast messages (such as I-Ams) to every client,
and some of those cannot be decoded by BACpypes3. It drops each one, but the
error ends the task BACpypes3 started for the packet, so asyncio prints its
whole traceback ("Task exception was never retrieved"), without saying which
device sent it. They are reported here instead: in one line, with the sender,
the kind of message and its bytes, at most once an hour for each sender.

The exception is an unconfirmed private transfer. Its parameters are defined by
its vendor, which need not encode them as BACnet does: the Siemens PXC
controllers each broadcast one regularly (an "identification" record) that
BACpypes3 cannot decode. They are never meant for the IOC, so failing to decode
one is not a problem: they are only logged at debug level, and not counted.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from bacpypes3.apdu import (
    AbortPDU,
    ComplexAckPDU,
    ConfirmedRequestPDU,
    ConfirmedServiceChoice,
    ErrorPDU,
    RejectPDU,
    SegmentAckPDU,
    SimpleAckPDU,
    UnconfirmedRequestPDU,
    UnconfirmedServiceChoice,
)
from bacpypes3.errors import DecodingError, RejectException
from fastcs.logging import logger

# The errors BACpypes3 raises for a packet it cannot decode. InvalidTag, for one
# whose tags are malformed, is a RejectException.
DECODING_ERRORS = (DecodingError, RejectException)

# Seconds between reports of the packets from one sender that cannot be decoded
REPORT_INTERVAL = 3600.0

# The name of each APDU type, by its number (the class's pduType), which is the
# high 4 bits of an APDU's first byte. bacpypes3 only names them by class (e.g.
# UnconfirmedRequestPDU), so these are our own short names, after the BACnetPDU
# choices in clause 21 of the BACnet standard (e.g. unconfirmed-request-PDU)
# without the "-PDU", and hyphenated like bacpypes3's service names.
_APDU_TYPE_NAMES = {
    ConfirmedRequestPDU.pduType: "confirmed-request",
    UnconfirmedRequestPDU.pduType: "unconfirmed-request",
    SimpleAckPDU.pduType: "simple-ack",
    ComplexAckPDU.pduType: "complex-ack",
    SegmentAckPDU.pduType: "segment-ack",
    ErrorPDU.pduType: "error",
    RejectPDU.pduType: "reject",
    AbortPDU.pduType: "abort",
}
# Set in the first byte of a confirmed request or complex ack if it is segmented,
# which adds two bytes before the service choice
_SEGMENTED = 0x08


def is_private_transfer(data: bytes) -> bool:
    """Whether an APDU is an unconfirmed private transfer, from its first bytes"""
    return (
        len(data) > 1
        and data[0] >> 4 == UnconfirmedRequestPDU.pduType
        and data[1] == UnconfirmedServiceChoice.unconfirmedPrivateTransfer
    )


def describe_apdu(data: bytes) -> str:
    """
    The kind of message an APDU is, from its first few bytes, which are still
    readable when the rest is not: its type, and its service if it has one,
    such as "unconfirmed-request i-am"
    """
    if not data:
        return "empty"

    apdu_type = data[0] >> 4
    name = _APDU_TYPE_NAMES.get(apdu_type, f"type {apdu_type}")
    segmented = bool(data[0] & _SEGMENTED)
    service_index: int | None = None
    service_names: Callable[[int], object] = int

    match apdu_type:
        case ConfirmedRequestPDU.pduType:
            service_index = 5 if segmented else 3
            service_names = ConfirmedServiceChoice
        case UnconfirmedRequestPDU.pduType:
            service_index = 1
            service_names = UnconfirmedServiceChoice
        case ComplexAckPDU.pduType:
            service_index = 4 if segmented else 2
            service_names = ConfirmedServiceChoice
        case SimpleAckPDU.pduType | ErrorPDU.pduType:
            service_index = 2
            service_names = ConfirmedServiceChoice

    if service_index is None or len(data) <= service_index:
        return name
    return f"{name} {service_names(data[service_index])}"


@dataclass
class _Sender:
    """What is known of the undecodable packets from one sender"""

    # When the last report of them was made, from the reporter's clock
    last_report: float
    # How many have arrived in all, and how many of those since the last report
    count: int = 0
    unreported: int = 0


class UndecodablePackets:
    """
    Counts and reports the packets that cannot be decoded

    The first from each sender is logged as a warning, with its contents; after
    that, at most one warning every report_interval seconds, with the count since
    the last. Unconfirmed private transfers are only logged at debug level, and
    not counted (see the module's docstring).
    """

    def __init__(
        self,
        sender_names: Mapping[str, str] | None = None,
        report_interval: float = REPORT_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ):
        """
        sender_names: The name of each device in the IP mapping, such as
            "device 193 (Chiller #1)", by its address as received() is given it.
            Senders not in it are reported as not in the IP mapping, so as
            devices that are not served.
        report_interval: The fewest seconds between reports from one sender
        clock: Gives the time in seconds, for the reports' intervals
        """
        self._sender_names = sender_names or {}
        self._report_interval = report_interval
        self._clock = clock
        self._senders: dict[str, _Sender] = {}

    def get_count(self) -> int:
        """How many packets could not be decoded, from every sender"""
        return sum(known.count for known in self._senders.values())

    def _describe(self, sender: str) -> str:
        """The device at the address sender, or that it is not a known one"""
        name = self._sender_names.get(sender)

        if name is None:
            return f"{sender} (not in the IP mapping)"

        return f"{name} at {sender}"

    def received(self, sender: str, data: bytes, error: BaseException) -> None:
        """
        Record a packet that could not be decoded

        sender: the address of the device that sent it
        data: the packet's APDU, as received
        error: why it could not be decoded
        """
        if is_private_transfer(data):
            logger.debug(
                f"Cannot decode an unconfirmed private transfer from "
                f"{self._describe(sender)}, so it is ignored: "
                f"{type(error).__name__}: {error}, data {data.hex()}"
            )
            return

        now = self._clock()
        known = self._senders.setdefault(sender, _Sender(last_report=now))
        known.count += 1

        if known.count == 1:
            logger.warning(
                f"Cannot decode a packet from {self._describe(sender)}, so it is "
                f"ignored (reported at most every {self._report_interval:.0f} s for "
                f"each sender): {describe_apdu(data)}, {type(error).__name__}: "
                f"{error}, data {data.hex()}"
            )
            return

        known.unreported += 1

        if now - known.last_report < self._report_interval:
            return

        logger.warning(
            f"Cannot decode {known.unreported} more packet(s) from "
            f"{self._describe(sender)} in the last {now - known.last_report:.0f} s, "
            "so they are ignored. The last: "
            f"{describe_apdu(data)}, {type(error).__name__}: {error}, "
            f"data {data.hex()}"
        )
        known.last_report = now
        known.unreported = 0
