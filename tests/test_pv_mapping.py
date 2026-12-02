from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas
import pytest

from fastcs_bacnet.__main__ import main
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from fastcs_bacnet.core.ede_parser import DuplicatePvNameError
from fastcs_bacnet.core.fastcs_bacnet import DEFAULT_SCREENS_DIR
from fastcs_bacnet.core.pv_mapping import (
    MAPPING_COLUMNS,
    MAPPING_SHEET_NAME,
    PvMappingEntry,
    pv_names_dict,
    write_pv_mapping,
)
from tests.test_ede_parser import (
    BMS_CONFIG_DIR,
    EDE_FILE,
    EXAMPLE_DEVICE,
    write_duplicate_pv_ede,
)

IP_MAPPING_FILE = EDE_FILE.parent / "device_ip_mapping.csv"

# The rows the example EDE file should produce, in sorted order
EXAMPLE_ROWS = [
    [2098177, "", 0, 6, "DH'GF'Giz'AI6", "", "SV-BM-EHAHU-10:GF:GIZ:AI6"],
    [2098177, "", 1, 4, "DH'GF'Giz'AO4", "", "SV-BM-EHAHU-10:GF:GIZ:AO4"],
    [2098177, "", 4, 3, "DH'GF'Giz'BO3", "", "SV-BM-EHAHU-10:GF:GIZ:BO3"],
]


def make_entry(
    device: int, object_type: int, instance: int, description: str = ""
) -> PvMappingEntry:
    type_names = {0: "analog-input", 3: "binary-input"}
    return PvMappingEntry(
        subscription_id=SubscriptionID(
            IPv4SocketAddress("10.0.0.1", 47808, device),
            ObjectIdentifier(type_names[object_type], instance),
        ),
        object_type=object_type,
        object_name=f"OBJ{device}_{object_type}_{instance}",
        object_description=description,
        pv_name=f"PV:{device}:{object_type}:{instance}",
    )


def read_mapping(path: Path) -> pandas.DataFrame:
    """Read a mapping file back, keeping empty cells as empty strings"""
    if path.suffix == ".csv":
        return pandas.read_csv(path, keep_default_na=False)
    return pandas.read_excel(path, sheet_name=MAPPING_SHEET_NAME, keep_default_na=False)


def run_main(*extra_args: str) -> None:
    main(
        [
            str(EDE_FILE),
            BMS_CONFIG_DIR,
            str(IP_MAPPING_FILE),
            *extra_args,
        ]
    )


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_write_pv_mapping_sorts_rows(tmp_path: Path, suffix: str):
    path = tmp_path / "nested" / f"mapping{suffix}"
    entries = [
        make_entry(20, 0, 1),
        make_entry(3, 3, 7, "Pump, running"),
        make_entry(3, 0, 9),
        make_entry(3, 0, 10),
    ]

    write_pv_mapping(entries, path)

    data = read_mapping(path)
    assert list(data.columns) == MAPPING_COLUMNS
    assert data.values.tolist() == [
        [3, "", 0, 9, "OBJ3_0_9", "", "PV:3:0:9"],
        [3, "", 0, 10, "OBJ3_0_10", "", "PV:3:0:10"],
        [3, "", 3, 7, "OBJ3_3_7", "Pump, running", "PV:3:3:7"],
        [20, "", 0, 1, "OBJ20_0_1", "", "PV:20:0:1"],
    ]
    # Only the final file is left behind
    assert list(path.parent.iterdir()) == [path]


def test_write_pv_mapping_replaces_existing_file(tmp_path: Path):
    path = tmp_path / "mapping.csv"
    write_pv_mapping([make_entry(1, 0, 1), make_entry(1, 0, 2)], path)

    write_pv_mapping([make_entry(2, 0, 1)], path)

    assert read_mapping(path)["EPICS name"].tolist() == ["PV:2:0:1"]


def test_write_pv_mapping_rejects_unknown_suffix(tmp_path: Path):
    with pytest.raises(ValueError, match="must have one of the suffixes"):
        write_pv_mapping([make_entry(1, 0, 1)], tmp_path / "mapping.txt")


def test_pv_names_dict():
    entry = make_entry(1, 0, 1)

    assert pv_names_dict([entry]) == {entry.subscription_id: entry.pv_name}


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_cli_export_only(tmp_path: Path, suffix: str):
    path = tmp_path / f"mapping{suffix}"

    with patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc:
        run_main("--pv-mapping-out", str(path), "--export-only")

    ioc.assert_not_called()
    assert read_mapping(path).values.tolist() == EXAMPLE_ROWS


def test_cli_keeps_existing_pv_names(tmp_path: Path):
    existing = tmp_path / "existing.csv"
    existing.write_text(
        "Device,Device description,Type,Instance,Object BACnet name,"
        "Object description,EPICS name\n"
        f"{EXAMPLE_DEVICE},,1,4,,,SV-BM-EHAHU-10:GF:GIZ:EXISTING\n"
    )
    path = tmp_path / "mapping.csv"

    run_main(
        "--pv-mapping-in", str(existing), "--pv-mapping-out", str(path), "--export-only"
    )

    assert read_mapping(path)["EPICS name"].tolist() == [
        "SV-BM-EHAHU-10:GF:GIZ:AI6",
        "SV-BM-EHAHU-10:GF:GIZ:EXISTING",
        "SV-BM-EHAHU-10:GF:GIZ:BO3",
    ]


def test_cli_export_only_archiver_group(tmp_path: Path):
    path = tmp_path / "BMS.grp"

    with patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc:
        run_main("--archiver-out", str(path), "--export-only")

    ioc.assert_not_called()
    assert path.read_text().splitlines() == [
        f"{row[-1]} {1000 if row[2] >= 3 else 1} Monitor" for row in EXAMPLE_ROWS
    ]


def test_cli_writes_both_files_then_starts_ioc(tmp_path: Path):
    mapping = tmp_path / "mapping.csv"
    group = tmp_path / "BMS.grp"

    with (
        patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc,
        patch("fastcs_bacnet.__main__.asyncio.run"),
    ):
        run_main("--pv-mapping-out", str(mapping), "--archiver-out", str(group))

    assert read_mapping(mapping)["EPICS name"].tolist() == [
        row[-1] for row in EXAMPLE_ROWS
    ]
    assert len(group.read_text().splitlines()) == len(EXAMPLE_ROWS)
    ioc.assert_called_once()


def test_cli_writes_mapping_then_starts_ioc(tmp_path: Path):
    path = tmp_path / "mapping.csv"

    # A plain MagicMock, as an AsyncMock would create a coroutine nothing awaits
    with (
        patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc,
        patch("fastcs_bacnet.__main__.asyncio.run"),
    ):
        run_main("--pv-mapping-out", str(path))

    assert read_mapping(path).values.tolist() == EXAMPLE_ROWS
    (pv_names,), kwargs = ioc.call_args
    assert sorted(pv_names.values()) == [row[-1] for row in EXAMPLE_ROWS]
    assert kwargs == {"screens_dir": DEFAULT_SCREENS_DIR, "ioc_name": "SV-BM-SERV-02"}


def test_cli_screens_dir(tmp_path: Path):
    with (
        patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc,
        patch("fastcs_bacnet.__main__.asyncio.run"),
    ):
        run_main("--screens-dir", str(tmp_path))

    assert ioc.call_args.kwargs["screens_dir"] == tmp_path


def test_cli_ioc_name():
    with (
        patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc,
        patch("fastcs_bacnet.__main__.asyncio.run"),
    ):
        run_main("--ioc-name", "SV-BM-SERV-03")

    assert ioc.call_args.kwargs["ioc_name"] == "SV-BM-SERV-03"


@pytest.mark.parametrize(
    "extra_args, error",
    [
        (
            ["--export-only"],
            "--export-only requires --pv-mapping-out or --archiver-out",
        ),
        (["--pv-mapping-out", "mapping.txt"], "must have one of the suffixes"),
        (["--pv-mapping-in", "mapping.txt"], "must have one of the suffixes"),
    ],
)
def test_cli_mapping_argument_errors(capsys, extra_args: list[str], error: str):
    with (
        patch("fastcs_bacnet.__main__.parse_ede") as parse_ede,
        pytest.raises(SystemExit),
    ):
        run_main(*extra_args)

    parse_ede.assert_not_called()
    assert error in capsys.readouterr().err


def test_cli_export_only_refuses_duplicate_pv_names(tmp_path: Path):
    ede = write_duplicate_pv_ede(tmp_path)
    ip_mapping = tmp_path / "ip_map.csv"
    ip_mapping.write_text(f"device,ip\n{EXAMPLE_DEVICE},10.0.0.1\n")
    path = tmp_path / "out" / "mapping.csv"

    with pytest.raises(DuplicatePvNameError):
        main(
            [
                ede,
                BMS_CONFIG_DIR,
                str(ip_mapping),
                "--pv-mapping-out",
                str(path),
                "--export-only",
            ]
        )

    # No mapping file with clashing PV names is written for IFM
    assert not path.exists()
