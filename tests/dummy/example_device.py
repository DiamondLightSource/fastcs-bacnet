"""A dummy BACnet device to run fastcs-bacnet against during development

Run from the repository root with: python -m tests.dummy.example_device
"""

import asyncio

from tests.dummy.BAC0.device import Device


def main():
    asyncio.run(start_dummy_device())


async def start_dummy_device():

    ip = "127.0.0.1"
    Device(ip, 47809, 456, number_of_random_fields=10)

    await asyncio.Event().wait()


if __name__ == "__main__":
    main()
