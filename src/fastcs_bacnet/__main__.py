"""Interface for ``python -m fastcs_bacnet``."""

import asyncio
from argparse import ArgumentParser
from collections.abc import Sequence
from pathlib import Path

from fastcs.logging import configure_logging, logger

from fastcs_bacnet.core.archiver import write_archiver_group
from fastcs_bacnet.core.ede_parser import parse_ede, parse_ip_mapping_file
from fastcs_bacnet.core.fastcs_bacnet import (
    DEFAULT_IOC_NAME,
    DEFAULT_SCREENS_DIR,
    fastcs_bacnet,
)
from fastcs_bacnet.core.pv_mapping import (
    check_mapping_file_path,
    object_key,
    pv_names_dict,
    read_pv_mapping,
    write_pv_mapping,
)

from . import __version__

__all__ = ["main"]


def main(args: Sequence[str] | None = None) -> None:
    configure_logging()

    description = (
        "Start a FastCS IOC with PVs and Bacnet object subscriptions defined "
        + "from an EDE file and a BMS config file"
    )

    parser = ArgumentParser(description=description)
    parser.add_argument(
        "ede_file_path",
        type=str,
        help="Filepath to the EDE file",
    )

    parser.add_argument(
        "config_dir", type=str, help="Filepath to the directory with the bms.ini file"
    )

    parser.add_argument(
        "ip_mapping", type=str, help="Filepath to the Device to IP mapping file"
    )

    parser.add_argument(
        "--pv-mapping-in",
        type=str,
        default=None,
        metavar="PATH",
        help="Keep the PV names already given to objects in this mapping file "
        + "(.csv or .xlsx, as written by --pv-mapping-out or supplied by IFM). "
        + "Only objects not in it are given new names from the BMS config file",
    )

    parser.add_argument(
        "--pv-mapping-out",
        type=str,
        default=None,
        metavar="PATH",
        help="Write the mapping of BACnet objects to EPICS PV names to this file "
        + "before starting the IOC. The format (.csv or .xlsx) is taken from the "
        + "suffix",
    )

    parser.add_argument(
        "--archiver-out",
        type=Path,
        default=None,
        metavar="PATH",
        help="Write the EPICS Archiver group file (e.g. BMS.grp), specifying archiving "
        "configuration for every BMS PV, to this file before starting the IOC",
    )

    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Write the files given by --pv-mapping-out and --archiver-out and exit "
        + "without starting the IOC",
    )

    parser.add_argument(
        "--screens-dir",
        type=Path,
        default=DEFAULT_SCREENS_DIR,
        metavar="DIR",
        help="Write the generated Phoebus screens to this directory "
        + "(default: %(default)s)",
    )

    parser.add_argument(
        "--ioc-name",
        type=str,
        default=DEFAULT_IOC_NAME,
        metavar="NAME",
        help="The IOC's name, which prefixes its statistics PVs as NAME:STATS:... "
        + "(default: %(default)s)",
    )

    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=__version__,
    )

    args_namespace = parser.parse_args(args)

    mapping_in = args_namespace.pv_mapping_in
    mapping_out = args_namespace.pv_mapping_out
    archiver_out = args_namespace.archiver_out
    if args_namespace.export_only and mapping_out is None and archiver_out is None:
        parser.error("--export-only requires --pv-mapping-out or --archiver-out")
    # Fail before the slow EDE parsing if a file could not be read or written
    for path in (mapping_in, mapping_out):
        if path is not None:
            try:
                check_mapping_file_path(path)
            except ValueError as e:
                parser.error(str(e))

    ip_mapping = parse_ip_mapping_file(args_namespace.ip_mapping)

    existing_pv_names = {} if mapping_in is None else read_pv_mapping(mapping_in)

    entries = parse_ede(
        args_namespace.ede_file_path,
        args_namespace.config_dir,
        ip_mapping,
        existing_pv_names,
    )
    if mapping_in is not None:
        kept = sum(object_key(entry) in existing_pv_names for entry in entries)
        logger.info(
            f"Kept the existing PV names of {kept} objects from {mapping_in}, "
            f"gave new names to {len(entries) - kept}"
        )

    if mapping_out is not None:
        write_pv_mapping(entries, mapping_out)
        logger.info(f"Wrote mapping of {len(entries)} PVs to {mapping_out}")
    if archiver_out is not None:
        write_archiver_group(entries, archiver_out)
        logger.info(f"Wrote Archiver group of {len(entries)} PVs to {archiver_out}")
    if args_namespace.export_only:
        return

    asyncio.run(
        fastcs_bacnet(
            pv_names_dict(entries),
            screens_dir=args_namespace.screens_dir,
            ioc_name=args_namespace.ioc_name,
        )
    )


if __name__ == "__main__":
    main()
