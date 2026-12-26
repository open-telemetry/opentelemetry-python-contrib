# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe the server a client is configured for and the peer it reached."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import ipaddress
import re
from typing import TYPE_CHECKING, Any, cast

from opentelemetry.semconv.attributes.db_attributes import DB_NAMESPACE
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PEER_ADDRESS,
    NETWORK_PEER_PORT,
    NETWORK_TRANSPORT,
    NetworkTransportValues,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)

if TYPE_CHECKING:
    from opentelemetry.instrumentation.valkey.types import (
        AsyncValkeyInstance,
        ValkeyInstance,
    )
    from opentelemetry.util.types import AttributeValue

_DEFAULT_HOST = "localhost"
_DEFAULT_PORT = 6379
_DEFAULT_NAMESPACE = "0"

# Underscores are not valid in DNS names but are common in container names.
_HOST_NAME_PATTERN = re.compile(r"[\w.-]{1,253}")


def _is_valid_host(host: Any) -> bool:
    """Return whether a configured host is a plain host name or IP address.

    Anything else, such as a URL passed as the host by mistake, can carry
    credentials and must not be reported.
    """
    if not isinstance(host, str):
        return False
    if _HOST_NAME_PATTERN.fullmatch(host):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _get_connection_attributes(
    instance: ValkeyInstance | AsyncValkeyInstance,
) -> dict[str, AttributeValue]:
    """Return the connection-derived span/metric attributes for a Valkey client.

    Cluster clients hold a node manager rather than a single connection pool,
    and clients built in tests may have a mocked pool, so this returns an
    empty dict when the attributes are unavailable.
    """
    connection_pool = getattr(instance, "connection_pool", None)
    connection_kwargs = getattr(connection_pool, "connection_kwargs", None)
    if not isinstance(connection_kwargs, dict):
        return {}
    connection_kwargs = cast("dict[str, Any]", connection_kwargs)

    attributes: dict[str, AttributeValue] = {}

    db = connection_kwargs.get("db")
    # Written directly rather than through a helper because the default index 0
    # is falsy and must still be reported.
    attributes[DB_NAMESPACE] = _DEFAULT_NAMESPACE if db is None else str(db)

    # A Unix domain socket path is both the configured address and the peer
    # address. Over TCP the configured host may be a DNS name, so the resolved
    # peer is read from the socket instead, see _get_network_peer_attributes.
    if "path" in connection_kwargs:
        path = connection_kwargs.get("path", "")
        # A URL passed as the path by mistake can carry credentials.
        if "://" not in str(path):
            attributes[SERVER_ADDRESS] = path
            attributes[NETWORK_PEER_ADDRESS] = path
        attributes[NETWORK_TRANSPORT] = NetworkTransportValues.UNIX.value
    else:
        host = connection_kwargs.get("host", _DEFAULT_HOST)
        if _is_valid_host(host):
            attributes[SERVER_ADDRESS] = host
            attributes[SERVER_PORT] = int(connection_kwargs.get("port", _DEFAULT_PORT))
        attributes[NETWORK_TRANSPORT] = NetworkTransportValues.TCP.value

    return attributes


def _get_network_peer_attributes(connection: Any) -> dict[str, AttributeValue]:
    """Return ``network.peer.*`` for the TCP socket a connection is using.

    valkey-py exposes no public accessor for the connected socket, so this
    reads the private ``_sock`` of sync connections and ``_writer`` of asyncio
    connections. Unix domain sockets are skipped because their peer is the
    configured path, which _get_connection_attributes already reports.
    """
    peername: Any = None
    try:
        sock = getattr(connection, "_sock", None)
        if sock is not None:
            peername = sock.getpeername()
        else:
            writer = getattr(connection, "_writer", None)
            if writer is not None:
                peername = writer.get_extra_info("peername")
    except OSError:
        return {}
    # IPv4 peers are (host, port) and IPv6 peers (host, port, flowinfo, scope_id).
    if not isinstance(peername, tuple):
        return {}
    peer = cast("tuple[Any, ...]", peername)
    if len(peer) < 2:
        return {}
    address, port = peer[:2]
    if not isinstance(address, str) or not isinstance(port, int):
        return {}
    return {NETWORK_PEER_ADDRESS: address, NETWORK_PEER_PORT: port}
