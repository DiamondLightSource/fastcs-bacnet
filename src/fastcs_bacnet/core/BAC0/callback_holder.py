"""Running the callbacks for an object's CoV updates, so that one failing
cannot stop the others"""

import asyncio
from collections.abc import Callable, Coroutine
from inspect import iscoroutinefunction
from typing import Any, TypeGuard

from bacpypes3.primitivedata import PropertyIdentifier
from fastcs.logging import logger

# Callbacks for a CoV update are given the identifier of the property that changed
# (e.g. PropertyIdentifier.presentValue) and its new value, whose type depends on
# the property (e.g. a float, a BinaryPV or StatusFlags)

# Type of function that gets called when a CoV update is received
type SyncCovCallback = Callable[[PropertyIdentifier, Any], None]
# Type of coroutine that gets called when a CoV update is received
type AsyncCovCallback = Callable[[PropertyIdentifier, Any], Coroutine[None, None, None]]
# Either kind of callback
type CovCallback = SyncCovCallback | AsyncCovCallback


class NotCallableError(TypeError):
    """Raised when something added to a CovCallbackHolder is not callable"""


class CovCallbackHolder:
    """
    Stores callback functions and coroutines that run when a CoV update is received
    from an object subscription

    All callbacks must take 2 parameters: the PropertyIdentifier of the property
    that changed, and its new value
    """

    _sync_callbacks: list[SyncCovCallback]
    _async_callbacks: list[AsyncCovCallback]

    _next_callback_key: int = 0

    # Stores all callbacks with their assigned key
    _callback_dict: dict[int, CovCallback]

    def __init__(self):
        self._sync_callbacks = []
        self._async_callbacks = []
        self._callback_dict = {}

    def add(self, callback: CovCallback) -> int:
        """
        Adds a callback function / coroutine to the holder

        Returns a "key" (int) to reference the callback later
        for getting or removing
        """

        if self.is_async_callback(callback):
            self._async_callbacks.append(callback)
        elif self.is_sync_callback(callback):
            self._sync_callbacks.append(callback)
        else:
            raise NotCallableError(
                "Callback added to CovCallbackHolder is not callable"
            )

        callback_key = self._next_callback_key
        self._next_callback_key += 1

        self._callback_dict[callback_key] = callback

        return callback_key

    def get(self, key: int) -> CovCallback:
        """
        Returns callback

        key: Corresponding key to the callback
        """
        return self._callback_dict[key]

    def remove(self, key: int):
        """
        Removes a callback

        key: Corresponding key to the callback
        """
        callback_instance = self._callback_dict.pop(key)

        if self.is_sync_callback(callback_instance):
            self._sync_callbacks.remove(callback_instance)
        elif self.is_async_callback(callback_instance):
            self._async_callbacks.remove(callback_instance)

    def remove_all(self):
        self._sync_callbacks = []
        self._async_callbacks = []
        self._callback_dict = {}

    async def run_callbacks(
        self, property_identifier: PropertyIdentifier, property_value: Any
    ):
        """
        Calls all callbacks added to the holder

        This should be called when a CoV update is received
        """

        for sync_callback in self._sync_callbacks:
            try:
                sync_callback(property_identifier, property_value)
            except Exception:
                logger.exception("Error raised in CoV sync callback: ")

        # Each callback catches its own exception, so one failing does not make
        # the TaskGroup cancel the others
        async with asyncio.TaskGroup() as group:
            for async_callback in self._async_callbacks:
                group.create_task(
                    self._run_async_callback(
                        async_callback, property_identifier, property_value
                    )
                )

    @staticmethod
    async def _run_async_callback(
        callback: AsyncCovCallback,
        property_identifier: PropertyIdentifier,
        property_value: Any,
    ):
        """Awaits a callback, logging any exception it raises"""
        try:
            await callback(property_identifier, property_value)
        except Exception:
            logger.exception("Error raised in CoV async callback: ")

    # Two functions, as each is a type guard for its own kind of callback
    def is_sync_callback(self, callback: CovCallback) -> TypeGuard[SyncCovCallback]:
        return callable(callback) and not iscoroutinefunction(callback)

    def is_async_callback(self, callback: CovCallback) -> TypeGuard[AsyncCovCallback]:
        return iscoroutinefunction(callback)
