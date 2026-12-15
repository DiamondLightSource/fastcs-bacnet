import math
from pathlib import Path

import pytest

from fastcs_bacnet.core import files
from fastcs_bacnet.core.files import cell_text, write_atomically


@pytest.mark.parametrize(
    "value, text",
    [
        (None, ""),
        (math.nan, ""),
        (3.0, "3"),
        (3.5, "3.5"),
        (12, "12"),
        ("  SV-BM-X-01:TEMP ", "SV-BM-X-01:TEMP"),
    ],
)
def test_cell_text(value: object, text: str):
    assert cell_text(value) == text


def test_write_atomically_writes_the_file_and_its_directories(tmp_path: Path):
    path = tmp_path / "nested" / "out.csv"

    write_atomically(path, lambda temp_path: temp_path.write_text("new"))

    assert path.read_text() == "new"
    # Only the final file is left behind
    assert list(path.parent.iterdir()) == [path]


def test_write_atomically_keeps_the_suffix_for_the_writer(tmp_path: Path):
    """pandas chooses the format to write from the suffix"""
    suffixes = []

    def write(temp_path: Path) -> None:
        suffixes.append(temp_path.suffix)
        temp_path.write_text("new")

    write_atomically(tmp_path / "out.xlsx", write)

    assert suffixes == [".xlsx"]


def test_write_atomically_leaves_the_existing_file_if_writing_fails(tmp_path: Path):
    path = tmp_path / "out.csv"
    path.write_text("old")

    def write(temp_path: Path) -> None:
        temp_path.write_text("partial")
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        write_atomically(path, write)

    assert path.read_text() == "old"
    assert list(tmp_path.iterdir()) == [path]


def test_write_atomically_leaves_the_existing_file_if_renaming_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "out.csv"
    path.write_text("old")

    def fail(*_args: object) -> None:
        raise OSError("cannot rename")

    monkeypatch.setattr(files.os, "replace", fail)

    with pytest.raises(OSError, match="cannot rename"):
        write_atomically(path, lambda temp_path: temp_path.write_text("new"))

    assert path.read_text() == "old"
    assert list(tmp_path.iterdir()) == [path]
