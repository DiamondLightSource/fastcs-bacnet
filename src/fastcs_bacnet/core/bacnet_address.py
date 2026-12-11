"""Device IDs made from the IOC's own address on the BACnet network"""

from ipaddress import IPv4Address

from fastcs.logging import logger

# Every third octet IFM have assigned on the BACnet network is less than this,
# so device_id_from_ip's use of only its last digit cannot make two IDs the same
MAX_THIRD_OCTET = 9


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
