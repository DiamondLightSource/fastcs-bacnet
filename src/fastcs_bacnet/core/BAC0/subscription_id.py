from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import astuple, dataclass, field


@dataclass(frozen=True)
class IPv4SocketAddress:
    """
    Dataclass for storing IPv4 socket addresses for a Bacnet device

    This is the combination of a 4 byte IP address
    and the port it uses. Also stores the device instance number of
    the device the address correlates to

    ip_address: Address given as a string
        (e.g. "198.162.0.1")
        No support for addresses as ints
    port: Just port number as an int
    device_instance: instance number for the device this IP represents
    """

    ip_address: str
    port: int
    device_instance: int

    def __str__(self):
        return f"{self.ip_address}:{self.port}"


@dataclass(frozen=True)
class ObjectIdentifier:
    """
    Dataclass for referencing a bacnet object on a specific device

    This is the combination of the object's type and instance number

    object_type: self explanatory
        (e.g. "analog-output")
    object_instance: Instance number for that object
    """

    object_type: str
    object_instance: int

    def to_tuple(self):
        return astuple(self)


@dataclass(frozen=True)
class SubscriptionID:
    """
    Dataclass for identifying a specific bacnet object on a specific device

    This is a combination of an IPv4SocketAddress to identify the device and an
    ObjectIdentifier to identify the object on that device

    socket_address: IPv4SocketAddress dataclass object
        IP of device in combination with the port it is using for
        bacnet communication (usually 47808)
    object_id: To identify the object of the device you want to
        subscribe to
    """

    socket_address: IPv4SocketAddress
    object_id: ObjectIdentifier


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


def pv_name_clashes_message(
    clashes: dict[str, list[str]],
    where: str = "",
    describe: Callable[[str], str] = str,
) -> str:
    """
    Describe PV name clashes found by find_pv_name_clashes

    where: added after the count, e.g. " in EDE file x.xlsx"
    describe: how to show each PV name, e.g. with the row it comes from
    """
    listed = []
    for name, longer in list(clashes.items())[:MAX_CLASHES_LISTED]:
        others = f" and {len(longer) - 1} other PV name(s)" if len(longer) > 1 else ""
        listed.append(
            f"{describe(name)} is also the start of {describe(longer[0])}{others}"
        )
    unlisted = len(clashes) - MAX_CLASHES_LISTED
    more = f"; and {unlisted} more" if unlisted > 0 else ""
    return (
        f"{len(clashes)} PV name(s) are also the start of other PV names{where}, "
        f"which cannot both be served: {'; '.join(listed)}{more}"
    )


def sort_dict(pv_names_dict: dict[SubscriptionID, str]) -> dict[str, "PVNode"]:
    """Sort the input structure into a tree, where each layer of the tree is a layer of
    the EPICS PV naming convention. Each layer represents a colon delimiter.

    Raises ValueError if a PV name appears more than once, and PvNameClashError if
    a PV name is the start of another"""
    # Invert dictionary as we want to group info by PV name, not by subscription ID
    inverted_dict: dict[str, SubscriptionID] = {}

    for subs_id, pv in pv_names_dict.items():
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
