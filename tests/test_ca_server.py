# Tests for keeping the IOC's Channel Access server to one network
import os
from ipaddress import IPv4Interface

import pytest

from fastcs_bacnet.core.ca_server import ca_server_environment, restrict_ca_server

# A node's address on the primary network
NODE_ADDRESS = IPv4Interface("172.23.245.103/20")
NODE_ENVIRONMENT = {
    "EPICS_CAS_INTF_ADDR_LIST": "172.23.245.103",
    "EPICS_CAS_AUTO_BEACON_ADDR_LIST": "NO",
    "EPICS_CAS_BEACON_ADDR_LIST": "172.23.255.255",
}


@pytest.fixture
def epics_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with none of the variables set, and put them back afterwards"""
    for name in NODE_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)


def test_ca_server_environment():
    assert ca_server_environment(NODE_ADDRESS) == NODE_ENVIRONMENT


def test_ca_server_environment_beacons_to_the_network_broadcast_address():
    assert (
        ca_server_environment(IPv4Interface("172.23.4.10/16"))[
            "EPICS_CAS_BEACON_ADDR_LIST"
        ]
        == "172.23.255.255"
    )
    assert (
        ca_server_environment(IPv4Interface("172.23.4.10/24"))[
            "EPICS_CAS_BEACON_ADDR_LIST"
        ]
        == "172.23.4.255"
    )


@pytest.mark.usefixtures("epics_environment")
def test_restrict_ca_server(loguru_caplog: pytest.LogCaptureFixture):
    restrict_ca_server(NODE_ADDRESS)

    assert {name: os.environ[name] for name in NODE_ENVIRONMENT} == NODE_ENVIRONMENT
    assert "WARNING" not in [record.levelname for record in loguru_caplog.records]
    assert (
        "Serving Channel Access only on 172.23.245.103, with beacons to "
        "172.23.255.255" in loguru_caplog.text
    )


@pytest.mark.usefixtures("epics_environment")
def test_restrict_ca_server_replaces_other_settings(
    monkeypatch: pytest.MonkeyPatch, loguru_caplog: pytest.LogCaptureFixture
):
    """Settings that would let it use other networks are replaced, and the same
    settings are left without a warning"""
    monkeypatch.setenv("EPICS_CAS_AUTO_BEACON_ADDR_LIST", "YES")
    monkeypatch.setenv("EPICS_CAS_BEACON_ADDR_LIST", "172.23.255.255")

    restrict_ca_server(NODE_ADDRESS)

    assert {name: os.environ[name] for name in NODE_ENVIRONMENT} == NODE_ENVIRONMENT
    assert [
        record.message
        for record in loguru_caplog.records
        if record.levelname == "WARNING"
    ] == ["Replacing EPICS_CAS_AUTO_BEACON_ADDR_LIST=YES with NO"]
