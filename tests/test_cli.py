# Tests for the command line: generate, run by hand to add IFM's new objects to
# the mapping file, and serve, which runs the IOC from the mapping file alone
import os
import subprocess
import sys
from ipaddress import IPv4Interface
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas
import pytest
from fastcs.logging import LogLevel

from fastcs_bacnet import __version__
from fastcs_bacnet.__main__ import main
from fastcs_bacnet.core.archiver import statistics_pvs
from fastcs_bacnet.core.ede_parser import DuplicatePvNameError, KnownObjectError
from fastcs_bacnet.core.fastcs_bacnet import DEFAULT_IOC_NAME, DEFAULT_SCREENS_DIR
from fastcs_bacnet.core.ip_mapping import IpMappingError
from fastcs_bacnet.core.local_address import LocalAddressError
from fastcs_bacnet.core.pv_mapping import MAPPING_SHEET_NAME
from fastcs_bacnet.core.served_names import IocNameClashError
from tests.conftest import CA_SERVER_VARIABLES
from tests.test_ede_parser import EDE_FILE, EXAMPLE_DEVICE

IP_MAPPING_FILE = EDE_FILE.parent / "device_ip_mapping.csv"
HEADINGS = (
    "Device,Device description,Type,Instance,Object BACnet name,"
    "Object description,EPICS name\n"
)
# Another device, already in the mapping file
OTHER_DEVICE = 555
# The IOC's own BACnet device ID, which serve requires
IOC_DEVICE_ID = 1234

# The rows the example EDE file adds, in sorted order
EXAMPLE_ROWS = [
    [EXAMPLE_DEVICE, "", 0, 6, "DH'GF'Giz'AI6", "", "SV-BM-EHAHU-10:GF:GIZ:AI6"],
    [EXAMPLE_DEVICE, "", 1, 4, "DH'GF'Giz'AO4", "", "SV-BM-EHAHU-10:GF:GIZ:AO4"],
    [EXAMPLE_DEVICE, "", 4, 3, "DH'GF'Giz'BO3", "", "SV-BM-EHAHU-10:GF:GIZ:BO3"],
]


def read_mapping(path: Path) -> list[list]:
    """Read a mapping file's rows back, keeping empty cells as empty strings"""
    if path.suffix == ".csv":
        data = pandas.read_csv(path, keep_default_na=False)
    else:
        data = pandas.read_excel(
            path, sheet_name=MAPPING_SHEET_NAME, keep_default_na=False
        )
    return data.values.tolist()


def write_ip_mapping(tmp_path: Path, *devices: int) -> Path:
    path = tmp_path / "ip_map.csv"
    path.write_text(
        "device,ip,description\n"
        + "".join(f"{device},10.0.0.{device % 250},\n" for device in devices)
    )
    return path


def write_mapping(tmp_path: Path, rows: str) -> Path:
    path = tmp_path / "mapping.csv"
    path.write_text(HEADINGS + rows)
    return path


def generate(mapping: Path, ip_mapping: Path = IP_MAPPING_FILE, *extra_args: str):
    # configure_logging would remove the handler loguru_caplog adds
    with (
        patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc,
        patch("fastcs_bacnet.__main__.configure_logging"),
    ):
        main(
            [
                "generate",
                str(mapping),
                str(ip_mapping),
                str(EDE_FILE),
                *extra_args,
            ]
        )
    # Generating never starts the IOC
    ioc.assert_not_called()


def serve(
    mapping: Path,
    ip_mapping: Path,
    *extra_args: str,
    device_id: str = str(IOC_DEVICE_ID),
) -> MagicMock:
    # A plain MagicMock, as an AsyncMock would create a coroutine nothing awaits
    with (
        patch("fastcs_bacnet.__main__.fastcs_bacnet", new_callable=MagicMock) as ioc,
        patch("fastcs_bacnet.__main__.asyncio.run"),
    ):
        main(
            [
                "serve",
                str(mapping),
                str(ip_mapping),
                device_id,
                *extra_args,
            ]
        )
    return ioc


def test_cli_version():
    cmd = [sys.executable, "-m", "fastcs_bacnet", "--version"]
    # Longer than importing the package takes, even on a slow machine
    output = subprocess.check_output(cmd, timeout=60)
    assert output.decode().strip() == __version__


def test_serve_does_not_import_dls_bms():
    """dls_bms runs git when imported, which the IOC's image does not have, and
    only generate needs it"""
    code = "import sys, fastcs_bacnet.__main__; print('dls_bms' in sys.modules)"
    output = subprocess.check_output([sys.executable, "-c", code], timeout=60)
    assert output.decode().strip() == "False"


def test_cli_requires_a_command(capsys):
    with pytest.raises(SystemExit):
        main([])

    assert "generate" in capsys.readouterr().err


@pytest.mark.parametrize("suffix", [".csv", ".xlsx"])
def test_generate_starts_a_mapping_file(tmp_path: Path, suffix: str):
    """With no mapping file yet, every object in the EDE file is new"""
    path = tmp_path / f"mapping{suffix}"

    generate(path)

    assert read_mapping(path) == EXAMPLE_ROWS


def test_generate_adds_new_objects_to_the_mapping_file(tmp_path: Path):
    path = write_mapping(
        tmp_path,
        f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
        f"{EXAMPLE_DEVICE},Gizmo,0,99,IO_B,Temp,SV-BM-EHAHU-10:GF:GIZ:TEMP\n",
    )

    generate(path, write_ip_mapping(tmp_path, EXAMPLE_DEVICE, OTHER_DEVICE))

    # The existing objects are kept as they were, and the new ones are on a
    # device already known, so are given its description
    assert read_mapping(path) == [
        [OTHER_DEVICE, "Chiller", 0, 1, "IO_A", "Flow", "SV-BM-CH1-01:FLOW"],
        *[[*row[:1], "Gizmo", *row[2:]] for row in EXAMPLE_ROWS[:1]],
        [EXAMPLE_DEVICE, "Gizmo", 0, 99, "IO_B", "Temp", "SV-BM-EHAHU-10:GF:GIZ:TEMP"],
        *[[*row[:1], "Gizmo", *row[2:]] for row in EXAMPLE_ROWS[1:]],
    ]


def test_generate_gives_new_devices_their_description_from_the_ip_mapping(
    tmp_path: Path,
):
    path = tmp_path / "mapping.csv"
    ip_mapping = tmp_path / "ip_map.csv"
    ip_mapping.write_text(f"device,ip,description\n{EXAMPLE_DEVICE},10.0.0.1,Gizmo\n")

    generate(path, ip_mapping)

    assert read_mapping(path) == [[*row[:1], "Gizmo", *row[2:]] for row in EXAMPLE_ROWS]


def test_generate_reports_the_new_objects(tmp_path: Path, loguru_caplog):
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    )

    generate(path, write_ip_mapping(tmp_path, EXAMPLE_DEVICE, OTHER_DEVICE))

    assert (
        f"Added 3 new object(s) to {path}, which had 1, including 1 new device(s): "
        f"{EXAMPLE_DEVICE}" in loguru_caplog.text
    )
    for row in EXAMPLE_ROWS:
        device, _, object_type, instance, object_name, _, pv_name = row
        assert (
            f"New PV {pv_name} for device {device} object {object_type}:{instance} "
            f"({object_name})" in loguru_caplog.text
        )


def test_generate_writes_the_archiver_group(tmp_path: Path):
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,3,1,IO_A,Run,SV-BM-CH1-01:RUN\n"
    )
    group = tmp_path / "BMS.grp"

    generate(
        path,
        write_ip_mapping(tmp_path, EXAMPLE_DEVICE, OTHER_DEVICE),
        "--archiver-out",
        str(group),
    )

    # Every object in the mapping file, not only the new ones, then the default
    # IOC's statistics PVs for both devices
    assert group.read_text().splitlines() == [
        "SV-BM-CH1-01:RUN 1000 Monitor",
        *[f"{row[-1]} {1000 if row[2] >= 3 else 1} Monitor" for row in EXAMPLE_ROWS],
        *[
            f"{pv_name} 5 Monitor"
            for pv_name, _ in statistics_pvs(
                DEFAULT_IOC_NAME, [EXAMPLE_DEVICE, OTHER_DEVICE]
            )
        ],
    ]


def test_generate_names_the_statistics_pvs_after_the_ioc(tmp_path: Path):
    group = tmp_path / "BMS.grp"

    generate(
        tmp_path / "mapping.csv",
        IP_MAPPING_FILE,
        "--archiver-out",
        str(group),
        "--ioc-name",
        "SV-BM-SERV-03",
    )

    statistics = [line for line in group.read_text().splitlines() if ":STATS:" in line]
    assert statistics[0] == "SV-BM-SERV-03:STATS:TotalSubscriptions 5 Monitor"
    assert statistics[-1] == (
        f"SV-BM-SERV-03:STATS:Device:{EXAMPLE_DEVICE}:CountNotResponding 5 Monitor"
    )


def test_generate_rejects_pv_names_under_the_ioc_name(tmp_path: Path):
    """serve would refuse to start, as the IOC's statistics PVs are under its
    name, so nothing is written"""
    rows = f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    path = write_mapping(tmp_path, rows)
    group = tmp_path / "BMS.grp"

    with pytest.raises(
        IocNameClashError,
        match="under the IOC name SV-BM-CH1-01, which is used for the IOC's "
        "statistics PVs: SV-BM-CH1-01:FLOW$",
    ):
        generate(
            path,
            write_ip_mapping(tmp_path, EXAMPLE_DEVICE, OTHER_DEVICE),
            "--archiver-out",
            str(group),
            "--ioc-name",
            "SV-BM-CH1-01",
        )

    assert path.read_text() == HEADINGS + rows
    assert not group.exists()


def test_generate_rejects_objects_already_in_the_mapping_file(tmp_path: Path):
    """IFM only send new objects, so one already known is a mistake, which is
    fixed by editing the mapping file by hand"""
    rows = f"{EXAMPLE_DEVICE},Gizmo,1,4,IO_B,Out,SV-BM-EHAHU-10:GF:GIZ:OUT\n"
    path = write_mapping(tmp_path, rows)

    with pytest.raises(
        KnownObjectError,
        match=rf"1 object\(s\) in EDE file .* are already in the mapping file: "
        rf"device {EXAMPLE_DEVICE} object 1:4 \(row 9\)$",
    ):
        generate(path)

    assert path.read_text() == HEADINGS + rows


def test_generate_rejects_new_pv_names_already_in_the_mapping_file(tmp_path: Path):
    rows = f"{EXAMPLE_DEVICE},Gizmo,0,99,IO_B,Temp,SV-BM-EHAHU-10:GF:GIZ:AI6\n"
    path = write_mapping(tmp_path, rows)

    with pytest.raises(
        DuplicatePvNameError,
        match=r"1 new PV name\(s\) from EDE file .* are already in the mapping "
        r"file: SV-BM-EHAHU-10:GF:GIZ:AI6 \(row 10\)$",
    ):
        generate(path)

    assert path.read_text() == HEADINGS + rows


@pytest.mark.parametrize(
    "rows, error",
    [
        # A device already in the mapping file
        (
            f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n",
            rf"Device\(s\) \[{OTHER_DEVICE}\] in mapping file .* have no entry",
        ),
        # A new device in the EDE file
        ("", rf"Device\(s\) \[{EXAMPLE_DEVICE}\] in EDE file .* have no entry"),
    ],
)
def test_generate_rejects_devices_without_an_ip_address(
    tmp_path: Path, rows: str, error: str
):
    path = write_mapping(tmp_path, rows)

    with pytest.raises(IpMappingError, match=error):
        generate(path, write_ip_mapping(tmp_path, 1))

    assert path.read_text() == HEADINGS + rows


def test_generate_rejects_unknown_suffix(tmp_path: Path, capsys):
    with (
        patch("fastcs_bacnet.core.ede_parser.parse_ede") as parse_ede,
        pytest.raises(SystemExit),
    ):
        generate(tmp_path / "mapping.txt")

    parse_ede.assert_not_called()
    assert "must have one of the suffixes" in capsys.readouterr().err


def test_serve_runs_the_ioc_from_the_mapping_file(tmp_path: Path):
    path = write_mapping(
        tmp_path,
        f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
        f"{EXAMPLE_DEVICE},Gizmo,4,3,IO_B,Run,SV-BM-EHAHU-10:GF:GIZ:RUN\n",
    )

    ioc = serve(path, write_ip_mapping(tmp_path, EXAMPLE_DEVICE, OTHER_DEVICE))

    (entries,), kwargs = ioc.call_args
    assert {
        (
            entry.subscription_id.socket_address.ip_address,
            entry.subscription_id.socket_address.device_instance,
            entry.subscription_id.object_id.object_type,
            entry.subscription_id.object_id.object_instance,
        ): (entry.pv_name, entry.object_name)
        for entry in entries
    } == {
        ("10.0.0.55", OTHER_DEVICE, "analog-input", 1): ("SV-BM-CH1-01:FLOW", "IO_A"),
        (
            f"10.0.0.{EXAMPLE_DEVICE % 250}",
            EXAMPLE_DEVICE,
            "binary-output",
            3,
        ): ("SV-BM-EHAHU-10:GF:GIZ:RUN", "IO_B"),
    }
    assert kwargs.pop("ip_mapping").keys() == {EXAMPLE_DEVICE, OTHER_DEVICE}
    assert kwargs == {
        "device_id": IOC_DEVICE_ID,
        "bacnet_address": None,
        "screens_dir": DEFAULT_SCREENS_DIR,
        "ioc_name": "SV-BM-SERV-02",
    }


def test_serve_passes_the_ip_mapping(tmp_path: Path):
    """For naming the senders of packets that cannot be decoded"""
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    )
    ip_mapping = tmp_path / "ip_map.csv"
    ip_mapping.write_text(
        f"device,ip,description\n{OTHER_DEVICE},10.0.0.1,Chiller #1\n"
        f"{EXAMPLE_DEVICE},10.0.0.2,\n"
    )

    ioc = serve(path, ip_mapping)

    assert {
        device: (mapped.socket_address.ip_address, mapped.description)
        for device, mapped in ioc.call_args.kwargs["ip_mapping"].items()
    } == {OTHER_DEVICE: ("10.0.0.1", "Chiller #1"), EXAMPLE_DEVICE: ("10.0.0.2", "")}


def test_serve_options(tmp_path: Path):
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    )

    ioc = serve(
        path,
        write_ip_mapping(tmp_path, OTHER_DEVICE),
        "--screens-dir",
        str(tmp_path),
        "--ioc-name",
        "SV-BM-SERV-03",
        device_id="4194302",
    )

    kwargs = dict(ioc.call_args.kwargs)
    del kwargs["ip_mapping"]
    assert kwargs == {
        "device_id": 4194302,
        "bacnet_address": None,
        "screens_dir": tmp_path,
        "ioc_name": "SV-BM-SERV-03",
    }


@pytest.mark.parametrize("device_id", ["random", "RANDOM"])
def test_serve_device_id_can_be_random(tmp_path: Path, device_id: str):
    """For testing, BAC0 can pick a random device ID, but only when asked to"""
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    )

    ioc = serve(path, write_ip_mapping(tmp_path, OTHER_DEVICE), device_id=device_id)

    assert ioc.call_args.kwargs["device_id"] is None


def test_serve_requires_a_device_id(capsys):
    """So production never runs with a default (random) device ID"""
    with pytest.raises(SystemExit):
        main(["serve", "mapping.csv", "ip_map.csv"])

    assert "required: device_id" in capsys.readouterr().err


# 0 is a valid BACnet device ID, but BAC0 takes it as none given, and picks a
# random one; 4194303 means any device
@pytest.mark.parametrize("device_id", ["0", "-1", "4194303", "1.5", "abc", ""])
def test_serve_rejects_invalid_device_ids(capsys, device_id: str):
    with pytest.raises(SystemExit):
        main(["serve", "mapping.csv", "ip_map.csv", device_id])

    assert (
        "device_id: must be a BACnet device ID from 1 to 4194302, 'from-ip' or "
        f"'random', not {device_id!r}"
    ) in capsys.readouterr().err


def write_one_object(tmp_path: Path) -> tuple[Path, Path]:
    """A mapping file of one object, and the IP mapping file it needs"""
    return (
        write_mapping(
            tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
        ),
        write_ip_mapping(tmp_path, OTHER_DEVICE),
    )


# Every machine has the loopback address, 127.0.0.1/8, the only one in 127.0.0.0/8
@pytest.mark.parametrize("device_id", ["from-ip", "FROM-IP"])
def test_serve_device_id_from_the_bacnet_address(tmp_path: Path, device_id: str):
    ioc = serve(
        *write_one_object(tmp_path),
        "--bacnet-network",
        "127.0.0.0/8",
        device_id=device_id,
    )

    # 127.0.0.1 gives 0, 0 and 1
    assert ioc.call_args.kwargs["device_id"] == 1
    assert ioc.call_args.kwargs["bacnet_address"] == IPv4Interface("127.0.0.1/8")


def test_serve_bacnet_network_with_a_given_device_id(tmp_path: Path):
    ioc = serve(*write_one_object(tmp_path), "--bacnet-network", "127.0.0.0/8")

    assert ioc.call_args.kwargs["device_id"] == IOC_DEVICE_ID
    assert ioc.call_args.kwargs["bacnet_address"] == IPv4Interface("127.0.0.1/8")


def test_serve_device_id_from_ip_needs_the_bacnet_network(capsys):
    """BAC0's own choice of address, the default route's, is not on the BMS
    network in Kubernetes, so the device ID would be wrong"""
    with pytest.raises(SystemExit):
        main(["serve", "mapping.csv", "ip_map.csv", "from-ip"])

    assert "device_id 'from-ip' needs --bacnet-network" in capsys.readouterr().err


# A network with host bits set, and not a network
@pytest.mark.parametrize("network", ["192.168.4.243/16", "BMS"])
def test_serve_rejects_invalid_bacnet_networks(capsys, network: str):
    with pytest.raises(SystemExit):
        main(
            [
                "serve",
                "mapping.csv",
                "ip_map.csv",
                "from-ip",
                "--bacnet-network",
                network,
            ]
        )

    assert (
        "--bacnet-network: must be an IPv4 network such as 192.168.0.0/16, "
        f"not {network!r}"
    ) in capsys.readouterr().err


def test_serve_needs_an_address_in_the_bacnet_network(tmp_path: Path):
    # TEST-NET-1, reserved for documentation, so never this machine's
    with pytest.raises(
        LocalAddressError, match="BACnet network 192.0.2.0/24, found none"
    ):
        serve(*write_one_object(tmp_path), "--bacnet-network", "192.0.2.0/24")


@pytest.mark.usefixtures("ca_server_variables")
def test_serve_keeps_channel_access_to_the_ca_network(tmp_path: Path):
    # Every machine has the loopback address, 127.0.0.1/8
    ioc = serve(*write_one_object(tmp_path), "--ca-network", "127.0.0.0/8")

    ioc.assert_called_once()
    assert {name: os.environ.get(name) for name in CA_SERVER_VARIABLES} == {
        "EPICS_CAS_INTF_ADDR_LIST": "127.0.0.1",
        "EPICS_CAS_AUTO_BEACON_ADDR_LIST": "NO",
        "EPICS_CAS_BEACON_ADDR_LIST": "127.255.255.255",
    }


@pytest.mark.usefixtures("ca_server_variables")
def test_serve_without_a_ca_network_leaves_channel_access_alone(tmp_path: Path):
    serve(*write_one_object(tmp_path))

    assert {
        name: os.environ.get(name) for name in CA_SERVER_VARIABLES
    } == dict.fromkeys(CA_SERVER_VARIABLES)


@pytest.mark.usefixtures("ca_server_variables")
def test_serve_needs_an_address_in_the_ca_network(tmp_path: Path):
    """Nothing is started, or changed, without the address"""
    with pytest.raises(
        LocalAddressError, match="Channel Access network 192.0.2.0/24, found none"
    ):
        serve(*write_one_object(tmp_path), "--ca-network", "192.0.2.0/24")

    assert {
        name: os.environ.get(name) for name in CA_SERVER_VARIABLES
    } == dict.fromkeys(CA_SERVER_VARIABLES)


def test_serve_rejects_invalid_ca_networks(capsys):
    with pytest.raises(SystemExit):
        main(["serve", "mapping.csv", "ip_map.csv", "random", "--ca-network", "x"])

    assert "--ca-network: must be an IPv4 network" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args, level",
    [
        ([], LogLevel.INFO),
        (["--log-level", "DEBUG"], LogLevel.DEBUG),
        (["--log-level", "warning"], LogLevel.WARNING),
    ],
)
def test_log_level(tmp_path: Path, args: list[str], level: LogLevel):
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    )

    with patch("fastcs_bacnet.__main__.configure_logging") as configure_logging:
        serve(path, write_ip_mapping(tmp_path, OTHER_DEVICE), *args)

    configure_logging.assert_called_once_with(level)


def test_log_level_must_be_known(capsys):
    with pytest.raises(SystemExit):
        main(
            [
                "serve",
                "mapping.csv",
                "ip_map.csv",
                str(IOC_DEVICE_ID),
                "--log-level",
                "LOUD",
            ]
        )

    assert "--log-level" in capsys.readouterr().err


def test_serve_rejects_devices_without_an_ip_address(tmp_path: Path):
    path = write_mapping(
        tmp_path, f"{OTHER_DEVICE},Chiller,0,1,IO_A,Flow,SV-BM-CH1-01:FLOW\n"
    )

    with pytest.raises(IpMappingError, match=rf"\[{OTHER_DEVICE}\] in mapping file"):
        serve(path, write_ip_mapping(tmp_path, 1))
