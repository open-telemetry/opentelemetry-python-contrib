# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Captures the request body the application reads from aiohttp's request
stream.

This feature is experimental.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, TypeVar

import wrapt
from aiohttp import StreamReader

from opentelemetry.util.http._body_capture import BodyBuffer

if TYPE_CHECKING:
    _StreamReaderProxy = wrapt.ObjectProxy[StreamReader]
else:
    # ObjectProxy is only subscriptable at runtime from wrapt 2.5.
    _StreamReaderProxy = wrapt.ObjectProxy

_T = TypeVar("_T")

# StreamReader methods that do not move the read position, including the ones
# that add received data to the stream.
_NON_CONSUMING_METHODS = frozenset(
    {
        "at_eof",
        "begin_http_chunk_receiving",
        "end_http_chunk_receiving",
        "exception",
        "feed_data",
        "feed_eof",
        "get_read_buffer_limits",
        "is_eof",
        "on_eof",
        "set_exception",
        "set_read_chunk_size",
        "total_raw_bytes",
        "wait_eof",
    }
)


# pylint: disable=abstract-method
class CapturingStreamReader(_StreamReaderProxy):
    """Proxies a ``StreamReader``, copying what the application reads.

    Reads through the read methods, the iterators and ``unread_data`` are captured. Calling any other
    method that is not known to leave the stream position alone stops capture, since it may consume
    bytes the proxy cannot see.
    """

    def __init__(self, stream: StreamReader, buffer: BodyBuffer):
        super().__init__(stream)
        self._self_buffer = buffer
        self._self_position: int | None = 0

    def _self_capture(self, data: bytes) -> None:
        if self._self_position is None:
            return
        self._self_buffer.write(self._self_position, data)
        self._self_position += len(data)

    async def _self_capture_read(self, operation: Awaitable[_T]) -> _T:
        try:
            result = await operation
        except asyncio.IncompleteReadError as exc:
            # The application receives the bytes that were read in the error.
            self._self_capture(exc.partial)
            raise
        except BaseException:
            # A failed or cancelled read may have consumed bytes, so the
            # position is unknown. Stop capturing instead of joining parts of
            # the body that are not contiguous.
            self._self_position = None
            raise
        # readchunk returns a tuple of the data and whether it ends an HTTP
        # chunk.
        self._self_capture(result[0] if isinstance(result, tuple) else result)
        return result

    async def read(self, *args: Any, **kwargs: Any) -> bytes:
        return await self._self_capture_read(self.__wrapped__.read(*args, **kwargs))

    async def readany(self, *args: Any, **kwargs: Any) -> bytes:
        return await self._self_capture_read(self.__wrapped__.readany(*args, **kwargs))

    async def readline(self, *args: Any, **kwargs: Any) -> bytes:
        return await self._self_capture_read(self.__wrapped__.readline(*args, **kwargs))

    async def readexactly(self, *args: Any, **kwargs: Any) -> bytes:
        return await self._self_capture_read(self.__wrapped__.readexactly(*args, **kwargs))

    async def readchunk(self, *args: Any, **kwargs: Any) -> Any:
        return await self._self_capture_read(self.__wrapped__.readchunk(*args, **kwargs))

    def read_nowait(self, *args: Any, **kwargs: Any) -> bytes:
        data = self.__wrapped__.read_nowait(*args, **kwargs)
        self._self_capture(data)
        return data

    # The iterators read through methods of the stream they are created from,
    # so create them from the proxy to see those reads.
    def __aiter__(self) -> Any:
        return type(self.__wrapped__).__aiter__(self)

    def iter_chunked(self, *args: Any, **kwargs: Any) -> Any:
        return type(self.__wrapped__).iter_chunked(self, *args, **kwargs)

    def iter_any(self, *args: Any, **kwargs: Any) -> Any:
        return type(self.__wrapped__).iter_any(self, *args, **kwargs)

    def iter_chunks(self, *args: Any, **kwargs: Any) -> Any:
        return type(self.__wrapped__).iter_chunks(self, *args, **kwargs)

    async def _self_readuntil(self, *args: Any, **kwargs: Any) -> bytes:
        return await self._self_capture_read(self.__wrapped__.readuntil(*args, **kwargs))

    def _self_unread_data(self, *args: Any, **kwargs: Any) -> None:
        self.__wrapped__.unread_data(*args, **kwargs)
        if self._self_position is None:
            return
        data = args[0] if args else kwargs.get("data")
        if data is None:
            # Without the data, the new position is unknown, so stop capturing
            # instead of corrupting the buffer.
            self._self_position = None
            return
        # Bytes read again after this are placed at their original position,
        # so they are not recorded twice.
        self._self_position -= len(data)

    def _self_stop_capture_on_call(self, method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def call(*args: Any, **kwargs: Any) -> Any:
            self._self_position = None
            return method(*args, **kwargs)

        return call

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.__wrapped__, name)
        # Methods only some aiohttp versions have. We don't define them on the
        # class itself so they can be queried with hasattr.
        if name == "readuntil":
            return self._self_readuntil
        if name == "unread_data":
            return self._self_unread_data
        if name in _NON_CONSUMING_METHODS or not callable(attribute):
            return attribute
        return self._self_stop_capture_on_call(attribute)
