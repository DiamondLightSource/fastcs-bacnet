"""Interface for ``python -m fastcs_bacnet``.

The system runs in two phases:

generate: run by hand when IFM supply an EDE file of new devices and objects,
    adding them to the mapping file with new PV names, so a person can check
    them before they are served
serve: runs the IOC from the mapping file and the Device to IP mapping file
    alone, e.g. in Kubernetes
"""

import asyncio
from argparse import ArgumentParser, ArgumentTypeError, Namespace
from collections.abc import Sequence
from enum import StrEnum
from ipaddress import IPv4Network
from pathlib import Path

from fastcs.logging import LogLevel, configure_logging, logger

from fastcs_bacnet.core.archiver import write_archiver_group
from fastcs_bacnet.core.bacnet_address import device_id_from_ip
from fastcs_bacnet.core.ca_server import restrict_ca_server
from fastcs_bacnet.core.fastcs_bacnet import (
    DEFAULT_IOC_NAME,
    DEFAULT_SCREENS_DIR,
    MAX_DEVICE_ID,
    MIN_DEVICE_ID,
    check_device_id,
    fastcs_bacnet,
)
from fastcs_bacnet.core.ip_mapping import (
    parse_device_descriptions,
    parse_ip_mapping_file,
)
from fastcs_bacnet.core.local_address import find_local_address
from fastcs_bacnet.core.pv_mapping import (
    PvMappingEntry,
    check_mapping_file_path,
    object_key,
    read_pv_mapping,
    write_pv_mapping,
)
from fastcs_bacnet.core.served_names import check_not_under_ioc_name

from . import __version__

__all__ = ["main"]


class DeviceIdSource(StrEnum):
    """The values of device_id that say where the device ID comes from, rather
    than giving it"""

    FROM_IP = "from-ip"
    """Made from the IOC's address in --bacnet-network, by IFM's rule (see
    device_id_from_ip)"""

    RANDOM = "random"
    """Picked at random by BAC0, so it changes every time the IOC starts. For
    testing only"""


def main(args: Sequence[str] | None = None) -> None:
    parser = ArgumentParser(
        description="Serve BACnet objects from the BMS as EPICS PVs with FastCS"
    )
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=__version__,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    generate_parser = commands.add_parser(
        "generate",
        help="Add the new objects in an EDE file from IFM to the mapping file",
        description="Add the new devices and objects in an EDE file from IFM to "
        "the mapping file, naming their PVs from the BMS config file (bms.ini in "
        "the dls_bms submodule), and report them. Run by hand, so the new PV "
        "names can be checked before they are served. Nothing is written if any "
        "check fails.",
    )
    _add_common_arguments(generate_parser)
    generate_parser.add_argument(
        "ede_file_path",
        type=str,
        help="Filepath to the EDE file of new objects. None may already be in "
        "the mapping file",
    )
    generate_parser.add_argument(
        "--archiver-out",
        type=Path,
        default=None,
        metavar="PATH",
        help="Also write the EPICS Archiver group file (e.g. BMS.grp), archiving "
        "every PV in the mapping file and the IOC's statistics PVs",
    )

    serve_parser = commands.add_parser(
        "serve",
        help="Run the IOC, serving every object in the mapping file",
        description="Run the IOC, serving every object in the mapping file as "
        "the PV named there",
    )
    _add_common_arguments(serve_parser)
    serve_parser.add_argument(
        "device_id",
        type=_device_id,
        help=f"The IOC's own BACnet device ID: from {MIN_DEVICE_ID} to "
        f"{MAX_DEVICE_ID}; '{DeviceIdSource.FROM_IP}' to make it from the IOC's "
        "address in --bacnet-network by IFM's rule (the last digit of the second "
        "and third octets, then all of the fourth, so 192.168.4.243 is 84243); "
        f"or '{DeviceIdSource.RANDOM}' for a random one that changes every time "
        "the IOC starts (for testing only). Required, so it is never left at a "
        "default",
    )
    serve_parser.add_argument(
        "--bacnet-network",
        type=_network,
        metavar="NETWORK",
        help="The BACnet network, e.g. 192.168.0.0/16: BACnet is sent and "
        "received on this machine's address in it, which must be its only one "
        "there (default: the address of the default route)",
    )
    serve_parser.add_argument(
        "--ca-network",
        type=_network,
        metavar="NETWORK",
        help="The network to serve Channel Access on, e.g. 172.23.240.0/20: the "
        "IOC only listens on this machine's address in it, which must be its only "
        "one there, and only sends beacons to its broadcast address, so sends "
        "nothing on any other network (default: every network)",
    )
    serve_parser.add_argument(
        "--screens-dir",
        type=Path,
        default=DEFAULT_SCREENS_DIR,
        metavar="DIR",
        help="Write the generated Phoebus screens to this directory "
        "(default: %(default)s)",
    )

    arguments = parser.parse_args(args)
    if (
        arguments.command == "serve"
        and arguments.device_id == DeviceIdSource.FROM_IP
        and arguments.bacnet_network is None
    ):
        serve_parser.error(
            f"device_id '{DeviceIdSource.FROM_IP}' needs --bacnet-network"
        )
    configure_logging(arguments.log_level)

    # Fail before reading anything if the mapping file's format is unknown
    try:
        check_mapping_file_path(arguments.mapping)
    except ValueError as e:
        parser.error(str(e))

    if arguments.command == "generate":
        _generate(arguments)
    else:
        _serve(arguments)


def _add_common_arguments(parser: ArgumentParser) -> None:
    """Add the arguments for the files of data the IOC is served from, the IOC's
    name and the log level, which generate and serve share"""
    parser.add_argument(
        "mapping",
        type=Path,
        help="Filepath to the mapping file (.csv or .xlsx) of every object and "
        "the PV it is served as, in the format supplied to IFM",
    )
    parser.add_argument(
        "ip_mapping",
        type=str,
        help="Filepath to the Device to IP mapping file, which must list every device",
    )
    parser.add_argument(
        "--ioc-name",
        type=str,
        default=DEFAULT_IOC_NAME,
        metavar="NAME",
        help="The IOC's name, which prefixes its statistics PVs as NAME:STATS:..., "
        "so no PV in the mapping file may start NAME:. Give generate and serve "
        "the same name (default: %(default)s)",
    )
    parser.add_argument(
        "--log-level",
        type=lambda level: LogLevel(level.upper()),
        choices=list(LogLevel),
        default=LogLevel.INFO,
        metavar="LEVEL",
        help=f"Log messages at this level and above: one of "
        f"{', '.join(LogLevel)} (default: %(default)s)",
    )


def _device_id(value: str) -> int | DeviceIdSource:
    """Parse device_id: a BACnet device ID, or a DeviceIdSource saying where it
    comes from"""
    if value.lower() in list(DeviceIdSource):
        return DeviceIdSource(value.lower())
    try:
        device_id = int(value)
        check_device_id(device_id)
    except ValueError as e:
        sources = " or ".join(f"'{source}'" for source in DeviceIdSource)
        raise ArgumentTypeError(
            f"must be a BACnet device ID from {MIN_DEVICE_ID} to {MAX_DEVICE_ID}, "
            f"{sources}, not {value!r}"
        ) from e
    return device_id


def _network(value: str) -> IPv4Network:
    """Parse a network argument: an IPv4 network, such as 192.168.0.0/16"""
    try:
        return IPv4Network(value)
    except ValueError as e:
        raise ArgumentTypeError(
            f"must be an IPv4 network such as 192.168.0.0/16, not {value!r}: {e}"
        ) from e


def _generate(arguments: Namespace) -> None:
    """Add the new objects in the EDE file to the mapping file, and report them"""
    # Imported here, so serve does not import dls_bms, which only generate needs.
    # dls_bms runs git to find its own version when imported, and the IOC's image
    # has no git, so it would log a FileNotFoundError as the IOC starts.
    from fastcs_bacnet.core.ede_parser import parse_ede

    mapping: Path = arguments.mapping
    ip_mapping = parse_ip_mapping_file(arguments.ip_mapping)

    existing: list[PvMappingEntry] = []
    if mapping.exists():
        existing = read_pv_mapping(mapping, ip_mapping)
    else:
        logger.warning(f"Mapping file {mapping} does not exist, so starting a new one")

    new = parse_ede(
        arguments.ede_file_path,
        ip_mapping,
        existing,
        parse_device_descriptions(arguments.ip_mapping),
    )
    entries = [*existing, *new]
    # serve would refuse to start, so stop before writing anything
    check_not_under_ioc_name((entry.pv_name for entry in entries), arguments.ioc_name)

    write_pv_mapping(entries, mapping)
    if arguments.archiver_out is not None:
        archived = write_archiver_group(
            entries, arguments.archiver_out, arguments.ioc_name
        )
        logger.info(
            f"Wrote Archiver group of {archived} PVs to {arguments.archiver_out}"
        )
    _report_new_objects(mapping, existing, new)


def _report_new_objects(
    mapping: Path, existing: list[PvMappingEntry], new: list[PvMappingEntry]
) -> None:
    """Log the objects added to the mapping file, so their PV names can be
    checked"""

    def device(entry: PvMappingEntry) -> int:
        return entry.subscription_id.socket_address.device_instance

    known_devices = {device(entry) for entry in existing}
    new_devices = sorted({device(entry) for entry in new} - known_devices)
    logger.info(
        f"Added {len(new)} new object(s) to {mapping}, which had {len(existing)}, "
        f"including {len(new_devices)} new device(s): "
        f"{', '.join(str(new_device) for new_device in new_devices)}"
    )
    for entry in sorted(new, key=object_key):
        logger.info(
            f"New PV {entry.pv_name} for device {device(entry)} object "
            f"{entry.object_type}:{entry.subscription_id.object_id.object_instance} "
            f"({entry.object_name})"
        )


def _serve(arguments: Namespace) -> None:
    """Run the IOC from the mapping file"""
    ip_mapping = parse_ip_mapping_file(arguments.ip_mapping)
    entries = read_pv_mapping(arguments.mapping, ip_mapping)
    logger.info(f"Serving {len(entries)} PVs from {arguments.mapping}")

    # Find both addresses before starting anything, so a missing one stops it
    bacnet_address = None
    if arguments.bacnet_network is not None:
        bacnet_address = find_local_address(arguments.bacnet_network, "BACnet network")
        logger.info(
            f"Using BACnet address {bacnet_address} in {arguments.bacnet_network}"
        )
    if arguments.ca_network is not None:
        restrict_ca_server(
            find_local_address(arguments.ca_network, "Channel Access network")
        )

    given: int | DeviceIdSource = arguments.device_id
    device_id: int | None
    match given:
        case DeviceIdSource.RANDOM:
            device_id = None
        case DeviceIdSource.FROM_IP:
            # Checked when the arguments were parsed
            assert bacnet_address is not None
            device_id = device_id_from_ip(bacnet_address.ip)
        case int():
            device_id = given

    asyncio.run(
        fastcs_bacnet(
            entries,
            device_id=device_id,
            bacnet_address=bacnet_address,
            screens_dir=arguments.screens_dir,
            ioc_name=arguments.ioc_name,
        )
    )


if __name__ == "__main__":
    main()
