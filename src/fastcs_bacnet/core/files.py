"""Reading spreadsheet cells as text, and writing files so a reader never sees a
partially written one"""

import math
import os
from collections.abc import Callable
from pathlib import Path


def cell_text(value: object) -> str:
    """
    Convert a spreadsheet cell to text

    Empty cells become "", whole numbers lose any ".0" a spreadsheet may have
    stored them with, and surrounding spaces are removed.
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def write_atomically(path: Path, write: Callable[[Path], object]) -> None:
    """
    Write a file under a temporary name in the same directory, then rename it to
    path, so a reader sees either the old file whole or the new one, and the old
    one is left as it was if writing fails

    Any missing parent directories are created.

    write: writes the file to the temporary path it is given, which has the same
        suffix as path, so pandas still recognises the format
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.stem}.tmp{path.suffix}")
    try:
        write(temp_path)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)
