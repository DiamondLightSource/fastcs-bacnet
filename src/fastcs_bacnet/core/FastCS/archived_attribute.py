"""Attributes whose PVs the EPICS Archiver archives, and how often"""

from typing import Unpack

from fastcs.attributes import AttrR
from fastcs.attributes.attribute_io_ref import AttributeIORefT
from fastcs.controllers import Controller
from fastcs.datatypes import DType_T, Meta
from fastcs.util import snake_to_pascal


class ArchivedAttrR(AttrR[DType_T, AttributeIORefT]):
    """
    A read-only attribute whose PV is archived by the EPICS Archiver

    Marking the attribute where it is defined means the Archiver group file
    (see archiver.py) names its PV as the IOC serves it: renaming or removing
    the attribute changes what is archived with it.

    Only attributes declared on the controller class are found by
    archived_attributes, not those added to an instance (add_attribute). The
    objects' attributes are added to instances, so the archiver makes each with
    create_object_attribute (see bacnet_subcontroller.py) for its period.

    archive_period: seconds between archived samples, which should be no less
        than how often the attribute is updated

    The other arguments are those of AttrR, including its metadata (units,
    limits, ...) as keyword arguments.
    """

    def __init__(
        self,
        datatype: type[DType_T],
        *,
        archive_period: float,
        io_ref: AttributeIORefT | None = None,
        initial_value: DType_T | None = None,
        **meta: Unpack[Meta],
    ) -> None:
        # AttrR has an overload per datatype, which a generic subclass cannot
        # match; it checks the metadata against the datatype when called
        super().__init__(  # pyright: ignore[reportAttributeAccessIssue]
            datatype, io_ref, initial_value, **meta
        )
        self.archive_period = archive_period


def archived_attributes(controller_class: type[Controller]) -> list[tuple[str, float]]:
    """
    The archived attributes of a controller class, as (PV name, archive period)

    The PV name is the last part of the attribute's PV, as FastCS names it from
    the attribute name. In the order the attributes are defined, base classes'
    first, as FastCS finds them.
    """
    attributes: dict[str, ArchivedAttrR] = {}
    for base in reversed(controller_class.__mro__):
        for name, value in vars(base).items():
            if name.startswith("_"):
                continue
            if isinstance(value, ArchivedAttrR):
                attributes[name] = value
            else:
                # Overridden by something not archived
                attributes.pop(name, None)
    return [
        (snake_to_pascal(name), attribute.archive_period)
        for name, attribute in attributes.items()
    ]
