"""Identifying BACnet devices and objects, and the tree of PV names FastCS
controllers are built from"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import astuple, dataclass, field


@dataclass(frozen=True)
class IPv4SocketAddress:
    """
    The address of a BACnet device, with the device's instance

    ip_address: its IPv4 address, e.g. "192.168.0.1"
    port: its UDP port, by convention 47808
    device_instance: the BACnet device instance of the device at the address
    """

    ip_address: str
    port: int
    device_instance: int

    def __str__(self):
        return f"{self.ip_address}:{self.port}"


@dataclass(frozen=True)
class ObjectIdentifier:
    """
    A BACnet object on a device: its type and instance

    object_type: its type as BACpypes3 names it, e.g. "analog-output"
    object_instance: its instance number on the device
    """

    object_type: str
    object_instance: int

    def to_tuple(self):
        return astuple(self)


@dataclass(frozen=True)
class SubscriptionID:
    """
    A BACnet object on a device, which the IOC subscribes to

    socket_address: the device's address
    object_id: the object on the device
    """

    socket_address: IPv4SocketAddress
    object_id: ObjectIdentifier

    def __str__(self):
        return (
            f"{self.object_id.object_type},{self.object_id.object_instance} on "
            f"device {self.socket_address.device_instance} at {self.socket_address}"
        )


@dataclass
class PVNode:
    """A node of a tree structure, describing any immediate children (each of which is a
    PV) and any sub-nodes"""

    suffix: dict[str, SubscriptionID] = field(default_factory=dict)
    children: dict[str, "PVNode"] = field(default_factory=lambda: defaultdict(PVNode))


# Most PV name clashes listed in an error message
MAX_CLASHES_LISTED = 10


class PvNameClashError(ValueError):
    """Raised when a PV name is the start of another PV name, e.g. A:B and A:B:C

    FastCS cannot serve both: B would be both an attribute and a sub-controller"""


def find_pv_name_clashes(pv_names: Iterable[str]) -> dict[str, list[str]]:
    """
    Find the PV names that are the start of other PV names, up to a colon

    Returns each such PV name, in order, with the sorted PV names it starts
    """
    names = set(pv_names)
    clashes: dict[str, list[str]] = defaultdict(list)
    for name in sorted(names):
        parts = name.split(":")
        for end in range(1, len(parts)):
            start = ":".join(parts[:end])
            if start in names:
                clashes[start].append(name)
    return dict(sorted(clashes.items()))


def pv_name_clashes_message(clashes: dict[str, list[str]]) -> str:
    """Describe PV name clashes found by find_pv_name_clashes"""
    listed = []
    for name, longer in list(clashes.items())[:MAX_CLASHES_LISTED]:
        others = f" and {len(longer) - 1} other PV name(s)" if len(longer) > 1 else ""
        listed.append(f"{name} is also the start of {longer[0]}{others}")
    unlisted = len(clashes) - MAX_CLASHES_LISTED
    more = f"; and {unlisted} more" if unlisted > 0 else ""
    return (
        f"{len(clashes)} PV name(s) are also the start of other PV names, "
        f"which cannot both be served: {'; '.join(listed)}{more}"
    )


def pv_name_tree(pv_names: dict[SubscriptionID, str]) -> dict[str, "PVNode"]:
    """Arrange each object's PV name in a tree by its colon-separated parts, as
    FastCS builds controllers from them: returns the node for each device name,
    whose suffix maps the last part of each PV name that ends there to its
    object, and whose children are the nodes one part further on.

    Raises ValueError if a PV name appears more than once, and PvNameClashError if
    a PV name is the start of another. Names chosen by plan_served_names are
    neither."""
    # Invert dictionary as we want to group info by PV name, not by subscription ID
    inverted_dict: dict[str, SubscriptionID] = {}

    for subs_id, pv in pv_names.items():
        if pv in inverted_dict:
            raise ValueError(f"Duplicate PV name {pv} detected")
        inverted_dict[pv] = subs_id

    clashes = find_pv_name_clashes(inverted_dict)
    if clashes:
        raise PvNameClashError(pv_name_clashes_message(clashes))

    root_node = PVNode()

    for k, v in inverted_dict.items():
        parts = k.split(":")

        node = root_node

        # The last element is the PV name
        for part in parts[:-1]:
            node = node.children[part]

        # In theory this will never be hit, due to the checks done when inverting the
        # dictionary above, but this protects us if we ever change the input data
        # structure
        assert parts[-1] not in node.suffix
        node.suffix[parts[-1]] = v

    return root_node.children
