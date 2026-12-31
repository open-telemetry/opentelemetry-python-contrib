# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Track the operation in progress and the node it last contacted."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from opentelemetry.instrumentation.valkey._connection import (
    _get_network_peer_attributes,
    _is_connected,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from opentelemetry.util.types import AttributeValue

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PeerCapture:
    """Where to report the peer, and the only connection to report if set."""

    attributes: dict[str, AttributeValue]
    connection: Any = None

    def accepts(self, connection: Any) -> bool:
        return self.connection is None or self.connection is connection


# The capture of the traced operation in progress, through which the connection
# wrappers report the node they contacted.
_ACTIVE_CAPTURE: ContextVar[_PeerCapture | None] = ContextVar("opentelemetry_valkey_peer_capture", default=None)


@contextmanager
def _capture_peer(capture: _PeerCapture | None) -> Iterator[None]:
    """Report contacted nodes to ``capture``, or to nothing if it is None."""
    token = _ACTIVE_CAPTURE.set(capture)
    try:
        yield
    finally:
        _ACTIVE_CAPTURE.reset(token)


def _is_operation_in_progress() -> bool:
    """Return whether valkey-py is executing a traced call, but not its hooks."""
    return _ACTIVE_CAPTURE.get() is not None


@contextmanager
def _internal_work() -> Iterator[None]:
    """Neither trace commands nor report the nodes they are sent to."""
    with _capture_peer(_PeerCapture({})):
        yield


@contextmanager
def _track_connect(connection: Any) -> Iterator[None]:
    """Report the node a connection is being opened to.

    The previous node is forgotten first, so that it is not blamed if this one
    cannot be reached. Opening a connection can involve others, e.g. to ask a
    Sentinel for the address, which must not be mistaken for the node itself.
    """
    capture = _ACTIVE_CAPTURE.get()
    # Pools also ask connections that are already open to connect.
    if capture is None or not capture.accepts(connection) or _is_connected(connection):
        yield
        return
    capture.attributes.clear()
    with _capture_peer(_PeerCapture(capture.attributes, connection)):
        yield
        _record_network_peer(connection)


def _record_network_peer(connection: Any) -> None:
    """Report the node a connection is open to on the operation in progress."""
    capture = _ACTIVE_CAPTURE.get()
    if capture is None or not capture.accepts(connection):
        return
    # Forget the previous node even if this one cannot be determined.
    capture.attributes.clear()
    try:
        capture.attributes.update(_get_network_peer_attributes(connection))
    # pylint: disable-next=broad-except
    except Exception as exc:
        _logger.debug("Failed to read the Valkey peer address: %s", exc, exc_info=True)
