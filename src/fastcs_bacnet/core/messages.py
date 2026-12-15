"""Building error messages that list problems, listing at most MAX_LISTED so a
badly broken file does not give an unreadable message"""

from collections.abc import Mapping, Sequence

# Most problems listed in an error message
MAX_LISTED = 10


def limited_list(items: Sequence[str]) -> str:
    """Join items with "; " for an error message, listing at most MAX_LISTED of
    them and then how many more there are"""
    unlisted = len(items) - MAX_LISTED
    more = f"; and {unlisted} more" if unlisted > 0 else ""
    return "; ".join(items[:MAX_LISTED]) + more


def repeated_message(
    description: str, rows_by_value: Mapping[str, Sequence[int]], where: str
) -> str | None:
    """
    Describe the values that more than one row of a file has, or return None if
    there are none

    description: what the values are, e.g. "PV name"
    rows_by_value: the rows that have each value, numbered as the file's reader
        sees them
    where: the file, e.g. "EDE file x.xlsx"
    """
    repeated = [
        f"{value} (rows {', '.join(str(row) for row in rows)})"
        for value, rows in rows_by_value.items()
        if len(rows) > 1
    ]
    if not repeated:
        return None

    return (
        f"{len(repeated)} {description}(s) appear more than once in {where}: "
        f"{limited_list(repeated)}"
    )
