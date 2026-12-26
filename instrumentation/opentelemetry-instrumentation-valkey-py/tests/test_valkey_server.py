# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Checks how the configured server and the contacted node are reported."""

import os
import shutil
import tempfile
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

import valkey
import valkey.asyncio
import valkey.asyncio.cluster
import valkey.asyncio.connection
import valkey.asyncio.retry
import valkey.asyncio.sentinel
import valkey.cluster
import valkey.connection
import valkey.retry
import valkey.sentinel
from valkey.backoff import NoBackoff

from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.instrumentation.valkey import ValkeyInstrumentor
from opentelemetry.instrumentation.valkey._peer import (
    _capture_peer,
    _PeerCapture,
    _record_network_peer,
)
from opentelemetry.semconv.attributes.db_attributes import DB_NAMESPACE
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PEER_ADDRESS,
    NETWORK_PEER_PORT,
    NETWORK_TRANSPORT,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.test.test_base import TestBase

from .scripted_server import serve

_MISS = b"$-1\r\n"
_SENTINELS = [("two", 26379), ("one", 26379)]
_SENTINEL_ADDRESS = {SERVER_ADDRESS: "one:26379,two:26379/myservice"}


def _peer(server):
    """Return the attributes expected when a scripted server was contacted."""
    return {NETWORK_PEER_ADDRESS: "127.0.0.1", NETWORK_PEER_PORT: server["port"]}


class _ServerTestBase(TestBase):
    def setUp(self):
        super().setUp()
        self._instrument()

    def tearDown(self):
        super().tearDown()
        ValkeyInstrumentor().uninstrument()

    def _instrument(self, **kwargs):
        ValkeyInstrumentor().uninstrument()
        ValkeyInstrumentor().instrument(
            tracer_provider=self.tracer_provider,
            meter_provider=self.meter_provider,
            **kwargs,
        )

    def _assert_reported(self, keys, expected):
        """Assert the given attributes of the last span and its metric point."""
        span = self.memory_exporter.get_finished_spans()[-1]
        self.assertEqual({key: span.attributes[key] for key in keys if key in span.attributes}, expected)
        points = [
            {key: point.attributes[key] for key in keys if key in point.attributes}
            for metric in self.get_sorted_metrics()
            for point in metric.data.data_points
        ]
        self.assertIn(expected, points)

    def _assert_server(self, expected):
        self._assert_reported((SERVER_ADDRESS, SERVER_PORT), expected)
        self._assert_reported((DB_NAMESPACE,), {DB_NAMESPACE: "0"})
        self.assertEqual(self.memory_exporter.get_finished_spans()[-1].attributes[NETWORK_TRANSPORT], "tcp")

    def _assert_peer(self, expected):
        self._assert_reported((NETWORK_PEER_ADDRESS, NETWORK_PEER_PORT), expected)

    def _unix_path(self):
        # The path of a Unix domain socket is limited to about 100 characters.
        directory = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, directory)
        return os.path.join(directory, "valkey.sock")


class TestValkeyServer(_ServerTestBase):
    def test_default_port(self):
        for client in (
            valkey.Valkey(host="server"),
            valkey.Valkey(host="server", port=6379),
            valkey.from_url("valkey://user:password@server:6379/0"),
        ):
            with mock.patch.object(client, "connection"):
                client.get("key")
            self._assert_server({SERVER_ADDRESS: "server"})
            client.pipeline().execute()
            self._assert_server({SERVER_ADDRESS: "server"})

    def test_peer(self):
        server = serve(self, _MISS, _MISS)
        with valkey.Valkey(**server) as client:
            # The second one uses a connection that is already open.
            for _ in range(2):
                client.get("key")
                self._assert_peer(_peer(server))

    def test_peer_of_unix_socket(self):
        path = self._unix_path()
        with valkey.Valkey(**serve(self, _MISS, path=path)) as client:
            client.pipeline().execute()
            self._assert_peer({})
            client.get("key")
        self._assert_peer({NETWORK_PEER_ADDRESS: path})

    def test_peer_without_requests(self):
        with valkey.Valkey(**serve(self, _MISS)) as client:
            client.get("key")
            client.pipeline().execute()
        self._assert_peer({})

    def test_peer_of_failed_write(self):
        # Waits for a request, so the connection stays open.
        server = serve(self, _MISS)
        with valkey.Valkey(**server) as client:
            with mock.patch("socket.socket.sendall", side_effect=OSError("failed")):
                with self.assertRaises(valkey.ConnectionError):
                    client.get("key")
        self._assert_peer(_peer(server))

    def test_peer_of_failed_reconnect(self):
        # The server stops listening after the first connection.
        retry = valkey.retry.Retry(NoBackoff(), 1)
        with valkey.Valkey(**serve(self), retry=retry, retry_on_error=[valkey.ConnectionError]) as client:
            with self.assertRaisesRegex(valkey.ConnectionError, "connecting to"):
                client.get("key")
        self._assert_peer({})

    def test_unreadable_peer_replaces_previous_one(self):
        attributes = {}
        sock = mock.Mock(spec=["getpeername"])
        sock.getpeername.side_effect = [("10.1.2.80", 7000), OSError("closed")]
        with _capture_peer(_PeerCapture(attributes)):
            _record_network_peer(SimpleNamespace(_sock=sock))
            self.assertEqual(attributes, {NETWORK_PEER_ADDRESS: "10.1.2.80", NETWORK_PEER_PORT: 7000})
            _record_network_peer(SimpleNamespace(_sock=sock))
            self.assertEqual(attributes, {})

    def test_peer_ignores_hooks(self):
        def hook(*_):
            with suppress_instrumentation(), valkey.Valkey(**serve(self, _MISS)) as other:
                other.get("key")

        for hooks in ({"request_hook": hook}, {"response_hook": hook}):
            with self.subTest(hooks):
                self._instrument(**hooks)
                server = serve(self, _MISS)
                with valkey.Valkey(**server) as client:
                    client.get("key")
                    self._assert_peer(_peer(server))
                    client.pipeline().execute()
                    self._assert_peer({})

    def test_sentinel(self):
        servers = [serve(self, _MISS), serve(self, _MISS)]
        # A failover happens after the first command.
        addresses = [(server["host"], server["port"]) for server in servers]
        sentinel = valkey.sentinel.Sentinel(_SENTINELS, lib_name=None, lib_version=None)
        client = sentinel.master_for("myservice")
        with mock.patch.object(sentinel, "discover_master", side_effect=addresses):
            for server in servers:
                client.get("key")
                self._assert_server(_SENTINEL_ADDRESS)
                self._assert_peer(_peer(server))
                client.connection_pool.disconnect()
                sentinel.sentinels.reverse()

    def test_sentinel_replica_and_pipeline(self):
        client = valkey.sentinel.Sentinel(_SENTINELS).slave_for("myservice")
        client.pipeline().execute()
        self._assert_server(_SENTINEL_ADDRESS)

    def test_sentinel_with_unsafe_configuration(self):
        for sentinels, service in ((_SENTINELS, "my/service"), ([("user:password@one", 26379)], "myservice")):
            with self.subTest(service):
                valkey.sentinel.Sentinel(sentinels).master_for(service).pipeline().execute()
                self._assert_server({})

    def test_peer_of_failed_sentinel_lookup(self):
        ValkeyInstrumentor().uninstrument()
        sentinel = valkey.sentinel.Sentinel(_SENTINELS)
        client = sentinel.master_for("myservice")
        # Requests to the Sentinels are then not operations of their own.
        ValkeyInstrumentor.instrument_client(
            client, tracer_provider=self.tracer_provider, meter_provider=self.meter_provider
        )

        def discover_master(_):
            with valkey.Valkey(**serve(self, _MISS)) as other:
                other.get("key")
            raise valkey.sentinel.MasterNotFoundError("not found")

        with mock.patch.object(sentinel, "discover_master", discover_master):
            with self.assertRaises(valkey.ConnectionError):
                client.get("key")
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)
        self._assert_peer({})

    @staticmethod
    def _cluster(*args, **kwargs):
        """Create a client whose seed nodes are replaced when it connects."""

        def initialize(manager):
            manager.startup_nodes = {"found:7001": valkey.cluster.ClusterNode("found", 7001)}

        with (
            mock.patch.object(valkey.cluster.NodesManager, "initialize", initialize),
            mock.patch.object(valkey.cluster.CommandsParser, "initialize"),
        ):
            return valkey.cluster.ValkeyCluster(*args, **kwargs)

    def _assert_cluster_server(self, client, expected):
        client.pipeline().execute()
        self._assert_server(expected)
        with (
            mock.patch.object(client, "_determine_nodes", return_value=[mock.Mock()]),
            mock.patch.object(client, "_execute_command"),
        ):
            client.get("key")
        self._assert_server(expected)

    def test_cluster(self):
        nodes = [valkey.cluster.ClusterNode(host, 7000) for host in ("two", "one")]
        cases = [
            ("host", {"host": "seed", "port": 7000}, {SERVER_ADDRESS: "seed", SERVER_PORT: 7000}),
            ("url", {"url": "valkey://user:password@seed:6379"}, {SERVER_ADDRESS: "seed"}),
            ("nodes", {"startup_nodes": nodes}, {SERVER_ADDRESS: "one:7000,two:7000"}),
            ("unsafe host", {"host": "user:password@seed", "port": 7000}, {}),
        ]
        for name, kwargs, expected in cases:
            with self.subTest(name):
                self._assert_cluster_server(self._cluster(**kwargs), expected)

    def test_cluster_created_before_instrumenting(self):
        ValkeyInstrumentor().uninstrument()
        client = self._cluster(host="seed", port=7000)
        self._instrument()
        self._assert_cluster_server(client, {})

    def test_uninstrument(self):
        ValkeyInstrumentor().uninstrument()
        for cls, method in (
            (valkey.connection.AbstractConnection, "connect"),
            (valkey.connection.AbstractConnection, "send_packed_command"),
            (valkey.sentinel.SentinelManagedConnection, "connect"),
            (valkey.cluster.NodesManager, "__init__"),
            (valkey.asyncio.connection.AbstractConnection, "connect"),
            (valkey.asyncio.connection.AbstractConnection, "send_packed_command"),
            (valkey.asyncio.sentinel.SentinelManagedConnection, "connect"),
            (valkey.asyncio.cluster.ValkeyCluster, "__init__"),
        ):
            with self.subTest(cls=cls, method=method):
                self.assertFalse(hasattr(getattr(cls, method), "__wrapped__"))


class TestValkeyAsyncServer(_ServerTestBase, IsolatedAsyncioTestCase):
    async def test_default_port(self):
        for client in (
            valkey.asyncio.Valkey(host="server"),
            valkey.asyncio.Valkey(host="server", port=6379),
            valkey.asyncio.from_url("valkey://user:password@server:6379/0"),
        ):
            await client.pipeline().execute()
            self._assert_server({SERVER_ADDRESS: "server"})

    async def test_peer(self):
        server = serve(self, _MISS, _MISS)
        async with valkey.asyncio.Valkey(**server) as client:
            for _ in range(2):
                await client.get("key")
                self._assert_peer(_peer(server))

    async def test_peer_of_unix_socket(self):
        path = self._unix_path()
        async with valkey.asyncio.Valkey(**serve(self, _MISS, path=path)) as client:
            await client.pipeline().execute()
            self._assert_peer({})
            await client.get("key")
        self._assert_peer({NETWORK_PEER_ADDRESS: path})

    async def test_peer_of_failed_write(self):
        # Waits for a request, so the connection stays open.
        server = serve(self, _MISS)
        async with valkey.asyncio.Valkey(**server) as client:
            with mock.patch("asyncio.StreamWriter.drain", side_effect=OSError("failed")):
                with self.assertRaises(valkey.ConnectionError):
                    await client.get("key")
        self._assert_peer(_peer(server))

    async def test_peer_of_failed_reconnect(self):
        retry = valkey.asyncio.retry.Retry(NoBackoff(), 1)
        client = valkey.asyncio.Valkey(**serve(self), retry=retry, retry_on_error=[valkey.ConnectionError])
        async with client:
            with self.assertRaisesRegex(valkey.ConnectionError, "connecting to"):
                await client.get("key")
        self._assert_peer({})

    async def test_peer_ignores_hooks(self):
        def hook(*_):
            with suppress_instrumentation(), valkey.Valkey(**serve(self, _MISS)) as other:
                other.get("key")

        for hooks in ({"request_hook": hook}, {"response_hook": hook}):
            with self.subTest(hooks):
                self._instrument(**hooks)
                server = serve(self, _MISS)
                async with valkey.asyncio.Valkey(**server) as client:
                    await client.get("key")
                    self._assert_peer(_peer(server))
                    await client.pipeline().execute()
                    self._assert_peer({})

    async def test_sentinel(self):
        servers = [serve(self, _MISS), serve(self, _MISS)]
        addresses = [(server["host"], server["port"]) for server in servers]
        sentinel = valkey.asyncio.sentinel.Sentinel(_SENTINELS, lib_name=None, lib_version=None)
        client = sentinel.master_for("myservice")
        with mock.patch.object(sentinel, "discover_master", side_effect=addresses):
            for server in servers:
                await client.get("key")
                self._assert_server(_SENTINEL_ADDRESS)
                self._assert_peer(_peer(server))
                await client.connection_pool.disconnect()
                sentinel.sentinels.reverse()

    async def test_sentinel_replica_and_pipeline(self):
        client = valkey.asyncio.sentinel.Sentinel(_SENTINELS).slave_for("myservice")
        await client.pipeline().execute()
        self._assert_server(_SENTINEL_ADDRESS)

    async def test_cluster(self):
        found = {"found:7001": SimpleNamespace(host="found", port=7001)}
        nodes = [valkey.asyncio.cluster.ClusterNode(host, 7000) for host in ("two", "one")]
        cases = [
            ("host", {"host": "seed", "port": 7000}, {SERVER_ADDRESS: "seed", SERVER_PORT: 7000}),
            ("nodes", {"startup_nodes": nodes}, {SERVER_ADDRESS: "one:7000,two:7000"}),
            ("unsafe host", {"host": "user:password@seed", "port": 7000}, {}),
        ]
        for name, kwargs, expected in cases:
            with self.subTest(name):
                client = valkey.asyncio.cluster.ValkeyCluster(**kwargs)
                client.nodes_manager.startup_nodes = found
                await client.pipeline().execute()
                self._assert_server(expected)
                with (
                    mock.patch.object(client, "_initialize", False),
                    mock.patch.object(client, "_determine_nodes", mock.AsyncMock(return_value=[mock.Mock()])),
                    mock.patch.object(client, "_execute_command", mock.AsyncMock()),
                ):
                    await client.get("key")
                self._assert_server(expected)

    async def test_cluster_created_before_instrumenting(self):
        ValkeyInstrumentor().uninstrument()
        client = valkey.asyncio.cluster.ValkeyCluster(host="seed", port=7000)
        self._instrument()
        await client.pipeline().execute()
        self._assert_server({})
