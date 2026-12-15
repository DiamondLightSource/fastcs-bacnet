"""Choosing the name each object is served as, so FastCS can serve every PV
name, and the tree of PV names FastCS controllers are built from"""

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from fastcs_bacnet.core.BAC0.subscription_id import SubscriptionID

# A part of a PV name after the device name that FastCS serves as it is. Each
# part becomes the name of a sub-controller or attribute, which FastCS renames
# if it is lowercase snake_case and rejects if it is all digits, and the name
# of a group or signal on the generated screens, which pvi requires to be in
# PascalCase.
SERVABLE_PART = re.compile(r"(?:[A-Z][a-z0-9]*)+")

# Most errors listed in a ServedNameError
MAX_ERRORS_LISTED = 10


class ServedNameError(ValueError):
    """Raised when a PV name FastCS cannot serve cannot be given a name to be
    served as instead"""


class IocNameClashError(ValueError):
    """Raised when a PV name is under the IOC's name, which the IOC's
    statistics PVs are served under"""


def check_not_under_ioc_name(pv_names: Iterable[str], ioc_name: str) -> None:
    """
    Check that no PV name is under the IOC's name, i.e. starts "<ioc_name>:"

    Raises IocNameClashError, listing the PV names that are
    """
    clashes = sorted(
        pv_name for pv_name in pv_names if pv_name.split(":")[0] == ioc_name
    )
    if clashes:
        unlisted = len(clashes) - MAX_ERRORS_LISTED
        more = f"; and {unlisted} more" if unlisted > 0 else ""
        raise IocNameClashError(
            f"PV names cannot be under the IOC name {ioc_name}, which is used for "
            f"the IOC's statistics PVs: {'; '.join(clashes[:MAX_ERRORS_LISTED])}" + more
        )


@dataclass(frozen=True)
class ServedNames:
    """
    The names objects are served as, and the aliases of those not served as
    their PV names

    names: The name each object's record is served as
    aliases: The PV name of each record not served as its PV name, by the name
        it is served as
    """

    names: dict[SubscriptionID, str]
    aliases: dict[str, str]


def plan_served_names(
    pv_names: Mapping[SubscriptionID, str], where: str = ""
) -> ServedNames:
    """
    Choose the name each object is served as, so every PV name can be served

    A PV name FastCS cannot serve as it is, as a part after the device name is
    not SERVABLE_PART or it is the start of another PV name, is served as an
    alias of a record named <device name>:<object type initials><object
    instance>, e.g. SV-BM-X-01:AI317 for analog-input 317.

    where: added to an error message, e.g. " in EDE file x.xlsx"

    Raises ValueError if a PV name appears more than once, and ServedNameError
    if a generated name is another PV name, the start of one, or is generated
    for more than one object
    """
    seen: set[str] = set()
    for pv_name in pv_names.values():
        if pv_name in seen:
            raise ValueError(f"Duplicate PV name {pv_name} detected")
        seen.add(pv_name)

    starts_of_others = find_pv_name_clashes(pv_names.values())

    names: dict[SubscriptionID, str] = {}
    aliases: dict[str, str] = {}
    pv_names_by_generated: dict[str, list[str]] = defaultdict(list)
    for subscription_id, pv_name in pv_names.items():
        if pv_name in starts_of_others or not _servable(pv_name):
            served_name = _generated_name(subscription_id, pv_name)
            pv_names_by_generated[served_name].append(pv_name)
            aliases[served_name] = pv_name
        else:
            served_name = pv_name
        names[subscription_id] = served_name

    errors = _generated_name_errors(pv_names_by_generated, names.values(), seen)
    if errors:
        unlisted = len(errors) - MAX_ERRORS_LISTED
        more = f"; and {unlisted} more" if unlisted > 0 else ""
        raise ServedNameError(
            f"{len(errors)} PV name(s) cannot be served{where}: "
            + "; ".join(errors[:MAX_ERRORS_LISTED])
            + more
        )

    return ServedNames(names, aliases)


def _servable(pv_name: str) -> bool:
    return all(SERVABLE_PART.fullmatch(part) for part in pv_name.split(":")[1:])


def _generated_name(subscription_id: SubscriptionID, pv_name: str) -> str:
    object_id = subscription_id.object_id
    initials = "".join(word[0].upper() for word in object_id.object_type.split("-"))
    device_name = pv_name.split(":")[0]
    return f"{device_name}:{initials}{object_id.object_instance}"


def _generated_name_errors(
    pv_names_by_generated: dict[str, list[str]],
    served_names: Iterable[str],
    pv_names: set[str],
) -> list[str]:
    """
    Describe each generated name that cannot be served, by the PV names it was
    generated for

    An alias cannot also be a record's name, or the IOC does not start, and a
    record's name cannot be the start of another's, as with PV names
    """
    starts_of_others = find_pv_name_clashes(served_names)
    errors = []
    for generated, for_pv_names in sorted(pv_names_by_generated.items()):
        if len(for_pv_names) > 1:
            errors.append(
                f"{' and '.join(sorted(for_pv_names))} would both be served as "
                f"{generated}"
            )
        elif generated in pv_names:
            errors.append(
                f"{for_pv_names[0]} would be served as {generated}, which is "
                "already the PV name of another object"
            )
        elif generated in starts_of_others:
            errors.append(
                f"{for_pv_names[0]} would be served as {generated}, which is "
                f"also the start of {starts_of_others[generated][0]}"
            )
    return errors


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
