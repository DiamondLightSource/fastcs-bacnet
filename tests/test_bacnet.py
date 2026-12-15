# Tests for the Bacnet side of the application
import asyncio
from pathlib import Path

import pytest
from bacpypes3.primitivedata import PropertyIdentifier
from pytest import LogCaptureFixture, approx

from fastcs_bacnet.core.BAC0.bacnet_client import BacnetClient
from fastcs_bacnet.core.BAC0.subscription_id import (
    IPv4SocketAddress,
    ObjectIdentifier,
    SubscriptionID,
)
from tests.conftest import (
    BACNET_SERVER_IP,
    DeviceData,
    ObjectData,
    bac0_client,
    create_bacnet_server,
)

# Longer than starting the subscriptions can take: the client waits up to its
# default initial_update_timeout, 30 s, for each device's first updates
START_TIMEOUT = 40.0


async def test_subscribing_to_non_existent_device(
    loguru_caplog: LogCaptureFixture,
    unused_tcp_port_factory,
    bac0_config_reduce_apdu_retries: Path,
):
    """Test the behaviour when attempting to subscribe to a device that doesn't exist"""

    object_type = "analog-output"
    object_instance = 2

    fake_subscription = SubscriptionID(
        IPv4SocketAddress(BACNET_SERVER_IP, unused_tcp_port_factory(), 555),
        ObjectIdentifier(object_type, object_instance),
    )

    async with bac0_client(json_file=bac0_config_reduce_apdu_retries) as bac0:
        bacnet_client = BacnetClient(
            bac0,
            initial_subscriptions=[fake_subscription],
            ip_mapping={},
        )
        await asyncio.wait_for(bacnet_client.start_subscriptions(), START_TIMEOUT)
        # While the timeout does happen a quicker than this, loguru seems to need a
        # few seconds to collect the log messages
        await asyncio.sleep(5)

    # Reported in one line, without a traceback, as a device not responding is
    # expected
    assert (
        f"Subscription to {fake_subscription} failed: no response" in loguru_caplog.text
    )
    assert "Traceback" not in loguru_caplog.text


@pytest.mark.xfail(reason="Waiting for fix for BAC0 #584", raises=AssertionError)
async def test_responding_to_device_starting(
    loguru_caplog: LogCaptureFixture,
    unused_tcp_port_factory,
    bac0_config_reduce_apdu_retries: Path,
):
    """Test that we can subscribe to a device that starts up after our client -
    i.e. that we can respond to an I-Am notification and open subscriptions"""

    object_type = "analog-output"
    object_instance = 2
    object_value = 5.9

    port = unused_tcp_port_factory()
    device_id = 555

    server_address = IPv4SocketAddress(BACNET_SERVER_IP, port, device_id)
    obj_id = ObjectIdentifier(object_type, object_instance)
    subscription = SubscriptionID(
        server_address,
        obj_id,
    )

    # Set up data for our new device
    data = DeviceData(
        "NewDevice",
        BACNET_SERVER_IP,
        port,
        device_id,
        [ObjectData(object_type, object_instance, object_value, "ABC-123")],
    )

    async with bac0_client(json_file=bac0_config_reduce_apdu_retries) as bac0:
        bacnet_client = BacnetClient(
            bac0,
            initial_subscriptions=[subscription],
            ip_mapping={},
            subscription_lifetime=5,
        )
        present_values = []

        def record_present_value(identifier, value):
            if identifier == PropertyIdentifier.presentValue:
                present_values.append(value)

        bacnet_client.get_subscription(subscription).cov_callback_holder.add(
            record_present_value
        )
        await asyncio.wait_for(bacnet_client.start_subscriptions(), START_TIMEOUT)
        await asyncio.sleep(5)  # Ensure initial attempt to subscribe fails

        # TODO: The creation of this server should emit an I-Am message, but as of issue
        # #584 in BAC0 it does not. Re-visit this test when we have a fix for that.
        device = create_bacnet_server(data)
        # Give time for the subscription to retry after I-Am received
        await asyncio.sleep(2)

    # Disconnected even when an assertion fails, as it does until BAC0 #584 is
    # fixed, so its sockets are closed
    try:
        # Confirm I-Am was received
        server_ipaddr = IPv4SocketAddress(BACNET_SERVER_IP, port, device_id)
        assert f"Received I-Am from device {server_ipaddr}" in loguru_caplog.text
        # And that we have the right value
        assert present_values[-1] == approx(object_value)
    finally:
        await device.disconnect()
