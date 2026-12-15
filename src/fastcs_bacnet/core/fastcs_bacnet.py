"""Running the IOC: BAC0, the subscriptions to every object, and FastCS
serving them as PVs"""

from collections.abc import Mapping, Sequence
from ipaddress import IPv4Interface
from pathlib import Path
from typing import cast

from BAC0 import start
from bacpypes3.pdu import IPv4Address
from fastcs.controllers import Controller
from fastcs.launch import FastCS
from fastcs.logging import logger
from fastcs.transports.epics import EpicsGUIOptions
from fastcs.transports.epics.ca import EpicsCATransport
from fastcs.transports.epics.options import EpicsCAOptions

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.subscription_id import pv_name_tree
from fastcs_bacnet.core.FastCS.bacnet_subcontroller import (
    MAX_DESCRIPTION_LENGTH,
    BacnetSubController,
)
from fastcs_bacnet.core.FastCS.statistics_controller import (
    STATISTICS_NAME,
    StatisticsController,
)
from fastcs_bacnet.core.ip_mapping import MappedDevice
from fastcs_bacnet.core.pv_mapping import PvMappingEntry, pv_names_dict
from fastcs_bacnet.core.served_names import (
    check_not_under_ioc_name,
    plan_served_names,
)

DEFAULT_SCREENS_DIR = Path("./screens")
# The IOC's name, which prefixes its statistics PVs. The existing BMS IOC is
# SV-BM-SERV-01.
DEFAULT_IOC_NAME = "SV-BM-SERV-02"
# The highest BACnet device instance: 4194303 means "any device". 0 is valid in
# BACnet, but BAC0 takes it as no device ID given, and picks a random one
MIN_DEVICE_ID = 1
MAX_DEVICE_ID = 4194302


def check_device_id(device_id: int | None) -> None:
    """Raise ValueError if device_id cannot be the IOC's BACnet device ID. None
    means BAC0 picks a random one."""
    if device_id is not None and not MIN_DEVICE_ID <= device_id <= MAX_DEVICE_ID:
        raise ValueError(
            f"BACnet device ID {device_id} is not between {MIN_DEVICE_ID} and "
            f"{MAX_DEVICE_ID}"
        )


async def fastcs_bacnet(
    entries: Sequence[PvMappingEntry],
    *,
    device_id: int | None,
    bacnet_address: IPv4Interface | None = None,
    screens_dir: Path = DEFAULT_SCREENS_DIR,
    ioc_name: str = DEFAULT_IOC_NAME,
    ip_mapping: Mapping[int, MappedDevice],
):
    """
    Runs the IOC: subscribes to every object in entries, and serves each as its
    PV with FastCS over Channel Access, with the IOC's statistics PVs

    entries: The objects to serve, as read from the mapping file: each one's
        PV name, and its BACnet name, which the PV's DESC is made from (see
        record_description)
    device_id: The IOC's own BACnet device ID, or None for BAC0 to pick a random
        one, which changes every time the IOC starts. Required, so production
        never runs with a random one by mistake
    bacnet_address: The address, with its netmask, of this machine's interface
        on the BACnet network, which BACnet is sent and received on. None for
        BAC0's choice, the address of the default route
    screens_dir: The directory the generated Phoebus screens are written to
    ioc_name: The IOC's name, a device name in the DLS naming convention. Its
        statistics PVs are served as <ioc_name>:STATS:..., so no PV in
        entries may start with <ioc_name>:
    ip_mapping: Each device's address and description, by its instance, from the
        Device to IP mapping file, which lists every device served or to be
        served. They name the device that sent each packet that cannot be
        decoded, in the log.

    A PV name FastCS cannot serve is served as an alias of a record with a
    generated name (see plan_served_names), which is the name the screens show.

    Raises ValueError, before starting anything, if the PV names cannot all be
    served, including IocNameClashError if any is under ioc_name, or if
    device_id is not a valid BACnet device ID
    """

    check_device_id(device_id)
    pv_names = pv_names_dict(entries)
    check_not_under_ioc_name(pv_names.values(), ioc_name)
    served_names = plan_served_names(pv_names)
    pv_tree = pv_name_tree(served_names.names)

    if served_names.aliases:
        logger.info(
            f"Serving {len(served_names.aliases)} PV(s) FastCS cannot serve as "
            "they are as aliases of records with generated names"
        )
        for served_name, pv_name in served_names.aliases.items():
            logger.debug(f"Serving {pv_name} as an alias of {served_name}")

    object_names = {entry.subscription_id: entry.object_name for entry in entries}
    shortened = sum(
        1
        for name in object_names.values()
        if len(name.strip()) > MAX_DESCRIPTION_LENGTH
    )
    if shortened:
        logger.info(
            f"{shortened} BACnet object name(s) are longer than the "
            f"{MAX_DESCRIPTION_LENGTH} characters clients see of a PV's DESC, so are "
            "shortened from the front"
        )

    subscriptions = list(pv_names.keys())

    # BAC0 takes the address as <ip>/<prefix length>
    ip = None if bacnet_address is None else bacnet_address.with_prefixlen
    async with start(ip=ip, deviceId=device_id) as bac0:
        # BAC0 runs on an IPv4 address, which bacpypes3's Address metaclass makes
        # an IPv4Address that pyright cannot follow
        host, port = cast(IPv4Address, bac0.localIPAddr).addrTuple
        logger.info(
            f"BACnet device ID {bac0.Boid}"
            + (" (random)" if device_id is None else "")
            + f" at {host}:{port}"
        )
        bacnet_client = BacnetClient(
            bac0,
            initial_subscriptions=subscriptions,
            ip_mapping=ip_mapping,
        )
        gui_options = EpicsGUIOptions(output_dir=screens_dir, title="BMS GUIs")
        epics_ca = EpicsCATransport(
            epicsca=EpicsCAOptions(aliases=dict(served_names.aliases)),
            gui=gui_options,
        )

        controllers: list[Controller] = []

        # Create each top level Controller
        for device_name, node in pv_tree.items():
            controller = BacnetSubController(bacnet_client, node, object_names)
            controller.set_path([device_name])
            controllers.append(controller)

        statistics_controller = StatisticsController(bacnet_client)
        statistics_controller.set_path([ioc_name, STATISTICS_NAME])
        controllers.append(statistics_controller)

        # Note that this would more properly be some kind of one-time initialisation in
        # FastCS, but no such hook exists. Fortunately it's safe to start updating
        # attributes before FastCS has started, so this is not a problem.
        await bacnet_client.start_subscriptions()

        fastcs = FastCS(controllers, [epics_ca])

        await fastcs.serve(interactive=True)
