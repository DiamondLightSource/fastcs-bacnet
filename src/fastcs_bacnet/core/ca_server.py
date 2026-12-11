"""Keeping the IOC's Channel Access server to one network.

By default the EPICS CA server (rsrv) listens on every interface, and sends its
beacons to the broadcast address of every one. On a Kubernetes node, with host
networking, that includes the BMS network, which must carry nothing but BACnet.
These EPICS environment variables keep it to the node's address in one network:

- EPICS_CAS_INTF_ADDR_LIST: listen only on that address. rsrv then also listens
  on the network's broadcast address, so clients can still find PVs by
  broadcasting searches;
- EPICS_CAS_AUTO_BEACON_ADDR_LIST=NO and EPICS_CAS_BEACON_ADDR_LIST: send
  beacons only to that network's broadcast address.

rsrv reads them when the IOC starts (iocInit), so they are set before then.
"""

import os
from ipaddress import IPv4Interface

from fastcs.logging import logger


def ca_server_environment(address: IPv4Interface) -> dict[str, str]:
    """The EPICS environment variables keeping the CA server to address, this
    machine's address with its netmask"""
    return {
        "EPICS_CAS_INTF_ADDR_LIST": str(address.ip),
        "EPICS_CAS_AUTO_BEACON_ADDR_LIST": "NO",
        "EPICS_CAS_BEACON_ADDR_LIST": str(address.network.broadcast_address),
    }


def restrict_ca_server(address: IPv4Interface) -> None:
    """Keep the CA server to address, by setting the EPICS environment variables
    for it. Must be called before the IOC starts. Any already set differently
    are replaced, with a warning, as they would let it use other networks."""
    for name, value in ca_server_environment(address).items():
        existing = os.environ.get(name)
        if existing is not None and existing != value:
            logger.warning(f"Replacing {name}={existing} with {value}")
        os.environ[name] = value
    logger.info(
        f"Serving Channel Access only on {address.ip}, with beacons to "
        f"{address.network.broadcast_address}"
    )
