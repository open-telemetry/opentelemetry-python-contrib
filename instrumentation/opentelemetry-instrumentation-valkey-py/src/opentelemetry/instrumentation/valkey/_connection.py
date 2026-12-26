# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe the server a client is configured for and the peer it reached."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import ipaddress
import logging
import re
from typing import TYPE_CHECKING, Any, cast
from weakref import WeakKeyDictionary

import valkey
import valkey.asyncio
import valkey.asyncio.sentinel
import valkey.sentinel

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
    from collections.abc import Iterable

    from opentelemetry.instrumentation.valkey.types import (
        AsyncValkeyInstance,
        ValkeyInstance,
    )
    from opentelemetry.util.types import AttributeValue

_logger = logging.getLogger(__name__)

_DEFAULT_HOST = "localhost"
_DEFAULT_PORT = 6379
_DEFAULT_NAMESPACE = "0"

# Underscores are not valid in DNS names but are common in container names.
_HOST_NAME_PATTERN = re.compile(r"[\w.-]{1,253}")

# The name of a Sentinel service, as restricted by the server.
_SERVICE_NAME_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,128}")

# How many endpoints the conventions allow in ``server.address``.
_MAX_ENDPOINTS = 5

# ``server.*`` of each cluster, by node manager for sync clients and by client
# for asyncio ones, whose node manager cannot be weakly referenced.
_CLUSTER_SERVERS: WeakKeyDictionary[Any, dict[str, AttributeValue]] = WeakKeyDictionary()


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


def _get_endpoints(nodes: Iterable[Any]) -> list[tuple[Any, Any]]:
    """Return the host and port of every node of a cluster."""
    return [(node.host, node.port) for node in nodes]


def _get_sorted_endpoints(endpoints: list[tuple[Any, Any]]) -> list[tuple[str, int]] | None:
    """Return the distinct endpoints in a stable order, or None if any is invalid."""
    valid: set[tuple[str, int]] = set()
    for host, port in endpoints:
        if not _is_valid_host(host):
            return None
        try:
            valid.add((host, int(port)))
        except (TypeError, ValueError):
            return None
    return sorted(valid)


def _format_endpoints(endpoints: list[tuple[str, int]]) -> str:
    """Join endpoints including their ports, as in ``one:7000,[::1]:7000``."""
    return ",".join(
        f"[{host}]:{port}" if ":" in host else f"{host}:{port}" for host, port in endpoints[:_MAX_ENDPOINTS]
    )


def _get_server_attributes(endpoints: list[tuple[Any, Any]]) -> dict[str, AttributeValue]:
    """Return ``server.*`` for the endpoints a client is configured with.

    ``server.port`` is only used for a single endpoint, and the default port is
    left out unless another endpoint of the list uses a different one.
    """
    servers = _get_sorted_endpoints(endpoints)
    if not servers:
        return {}
    if all(port == _DEFAULT_PORT for _, port in servers):
        return {SERVER_ADDRESS: ",".join(host for host, _ in servers[:_MAX_ENDPOINTS])}
    if len(servers) > 1:
        return {SERVER_ADDRESS: _format_endpoints(servers)}
    host, port = servers[0]
    return {SERVER_ADDRESS: host, SERVER_PORT: port}


def _get_sentinel_server_attributes(connection_pool: Any) -> dict[str, AttributeValue]:
    """Return ``server.address`` for a client that finds its node through Sentinel.

    The Sentinels and the service stay the same when another node takes over.
    """
    service_name = connection_pool.service_name
    if not isinstance(service_name, str) or not _SERVICE_NAME_PATTERN.fullmatch(service_name):
        return {}
    sentinels: list[Any] = connection_pool.sentinel_manager.sentinels
    kwargs: list[dict[str, Any]] = [sentinel.connection_pool.connection_kwargs for sentinel in sentinels]
    endpoints = _get_sorted_endpoints([(each.get("host"), each.get("port")) for each in kwargs])
    if not endpoints:
        return {}
    return {SERVER_ADDRESS: f"{_format_endpoints(endpoints)}/{service_name}"}


def _remember_seed_nodes(owner: Any, nodes: Iterable[Any]) -> None:
    """Keep the address of a cluster before valkey-py replaces its seed nodes.

    By default they give way to the nodes discovered when connecting, which
    change over time and do not identify the cluster.
    """
    try:
        _CLUSTER_SERVERS[owner] = _get_server_attributes(_get_endpoints(nodes))
    # pylint: disable-next=broad-except
    except Exception as exc:
        _logger.debug("Failed to read the Valkey seed nodes: %s", exc, exc_info=True)


def _get_cluster_server_attributes(instance: Any) -> dict[str, AttributeValue] | None:
    """Return ``server.*`` for a cluster client or pipeline, or None for others.

    It is empty for clients created before instrumenting, since their seed nodes
    can no longer be told apart from discovered ones.
    """
    # Async pipelines hold the client, sync ones only share its node manager.
    client = getattr(instance, "_client", instance)
    if isinstance(client, valkey.asyncio.ValkeyCluster):
        return _CLUSTER_SERVERS.get(client, {})
    if isinstance(client, valkey.ValkeyCluster):
        return _CLUSTER_SERVERS.get(client.nodes_manager, {})
    return None


def _get_connection_kwargs(instance: Any) -> dict[str, Any] | None:
    """Return the connection settings of a client that is not a cluster client.

    Clients built in tests may have a mocked pool, for which this returns None.
    """
    connection_pool = getattr(instance, "connection_pool", None)
    connection_kwargs = getattr(connection_pool, "connection_kwargs", None)
    return cast("dict[str, Any]", connection_kwargs) if isinstance(connection_kwargs, dict) else None


def _get_transport_attributes(instance: ValkeyInstance | AsyncValkeyInstance) -> dict[str, AttributeValue]:
    """Return ``network.transport``, which only spans report."""
    if _get_cluster_server_attributes(instance) is not None:
        # Cluster clients cannot be configured with a Unix domain socket.
        return {NETWORK_TRANSPORT: NetworkTransportValues.TCP.value}
    connection_kwargs = _get_connection_kwargs(instance)
    if connection_kwargs is None:
        return {}
    transport = NetworkTransportValues.UNIX if "path" in connection_kwargs else NetworkTransportValues.TCP
    return {NETWORK_TRANSPORT: transport.value}


def _get_connection_attributes(
    instance: ValkeyInstance | AsyncValkeyInstance,
) -> dict[str, AttributeValue]:
    """Return the connection-derived span/metric attributes for a Valkey client.

    This is empty when the attributes are unavailable.
    """
    cluster_server = _get_cluster_server_attributes(instance)
    if cluster_server is not None:
        # Cluster clients cannot be configured with another database.
        return {DB_NAMESPACE: _DEFAULT_NAMESPACE} | cluster_server

    connection_kwargs = _get_connection_kwargs(instance)
    if connection_kwargs is None:
        return {}

    db = connection_kwargs.get("db")
    # Written directly rather than through a helper because the default index 0
    # is falsy and must still be reported.
    attributes: dict[str, AttributeValue] = {DB_NAMESPACE: _DEFAULT_NAMESPACE if db is None else str(db)}

    if "path" in connection_kwargs:
        path = str(connection_kwargs["path"])
        # A URL passed as the path by mistake can carry credentials.
        if "://" not in path:
            attributes[SERVER_ADDRESS] = path
        return attributes

    connection_pool = getattr(instance, "connection_pool", None)
    if isinstance(
        connection_pool,
        (valkey.sentinel.SentinelConnectionPool, valkey.asyncio.sentinel.SentinelConnectionPool),
    ):
        return attributes | _get_sentinel_server_attributes(connection_pool)
    host = connection_kwargs.get("host", _DEFAULT_HOST)
    port = connection_kwargs.get("port", _DEFAULT_PORT)
    return attributes | _get_server_attributes([(host, port)])


def _is_connected(connection: Any) -> bool:
    """Return whether a sync or asyncio connection is open."""
    return getattr(connection, "_sock", None) is not None or getattr(connection, "_writer", None) is not None


def _get_network_peer_attributes(connection: Any) -> dict[str, AttributeValue]:
    """Return ``network.peer.*`` for the socket a connection is using.

    valkey-py exposes no public accessor for the connected socket, so this
    reads the private ``_sock`` of sync connections and ``_writer`` of asyncio
    connections.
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
    # The peer of a Unix domain socket is its path, or empty if it has none.
    if isinstance(peername, str) and peername:
        return {NETWORK_PEER_ADDRESS: peername}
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
