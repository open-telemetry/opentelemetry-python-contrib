# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Checks that each call is reported as exactly one operation."""

import logging
import time
from unittest import IsolatedAsyncioTestCase, mock

import valkey
import valkey.asyncio
import valkey.asyncio.cluster
import valkey.asyncio.sentinel
import valkey.cluster
import valkey.sentinel
from fakeredis import FakeStrictValkey

from opentelemetry.instrumentation.valkey import ValkeyInstrumentor
from opentelemetry.semconv.attributes.db_attributes import (
    DB_OPERATION_BATCH_SIZE,
    DB_OPERATION_NAME,
    DB_QUERY_TEXT,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.network_attributes import NETWORK_TRANSPORT
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import StatusCode

from .scripted_server import serve

_LOGGER_NAME = "opentelemetry.instrumentation.valkey"
_SHA = "e0e1f9fabfc9d4800c877a703b823ac0578ff8db"  # of "return 1"
_MISS = b"$-1\r\n"
_ONE = b":1\r\n"
_NOSCRIPT = b"-NOSCRIPT No matching script.\r\n"
_LOADED = f"$40\r\n{_SHA}\r\n".encode()

# (method, arguments, replies per slot, result, db.operation.name, db.query.text)
_MULTI_KEY_CALLS = [
    ("delete", ("a", "b"), [1, 1], 2, "DEL", "DEL ? ?"),
    ("exists", ("a", "b"), [1, 0], 1, "EXISTS", "EXISTS ? ?"),
    ("touch", ("a", "b"), [1, 0], 1, "TOUCH", "TOUCH ? ?"),
    ("unlink", ("a", "b"), [0, 0], 0, "UNLINK", "UNLINK ? ?"),
    ("mget_nonatomic", (["a"], "b"), [["1"], ["2"]], ["1", "2"], "MGET", "MGET ? ?"),
    ("mset_nonatomic", ({"a": 1, "b": 2},), [True, True], [True, True], "MSET", "MSET ? ? ? ?"),
]


class _OperationTestBase(TestBase):
    def setUp(self):
        super().setUp()
        self.response_hook = mock.Mock()
        self._instrument()

    def tearDown(self):
        super().tearDown()
        ValkeyInstrumentor().uninstrument()

    def _providers(self):
        return {"tracer_provider": self.tracer_provider, "meter_provider": self.meter_provider}

    def _instrument(self):
        ValkeyInstrumentor().instrument(**self._providers(), response_hook=self.response_hook)

    def _instrument_client_only(self, client):
        ValkeyInstrumentor().uninstrument()
        ValkeyInstrumentor.instrument_client(client, **self._providers(), response_hook=self.response_hook)

    def _get_points(self):
        return [point for metric in self.get_sorted_metrics() for point in metric.data.data_points]

    def _assert_operations(self, *names):
        """Assert the operations since the last call, and one sample for each."""
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual([span.attributes[DB_OPERATION_NAME] for span in spans], list(names))
        samples = sum(point.count for point in self._get_points())
        self.assertEqual(samples - getattr(self, "_samples", 0), len(names))
        self._samples = samples
        self.memory_exporter.clear()
        return spans

    def _assert_multi_key_call(self, result, expected_result, operation_name, query_text):
        self.assertEqual(result, expected_result)
        (span,) = self._assert_operations(operation_name)
        self.assertEqual(span.name, operation_name)
        self.assertEqual(span.attributes[DB_QUERY_TEXT], query_text)
        self.assertNotIn(DB_OPERATION_BATCH_SIZE, span.attributes)
        self.assertEqual(self.response_hook.call_args.args[2], expected_result)


class TestValkeyOperations(_OperationTestBase):
    def _cluster(self):
        for target, attribute in (
            (valkey.cluster.NodesManager, "initialize"),
            (valkey.cluster.CommandsParser, "initialize"),
            (valkey.cluster.NodesManager, "get_node_from_slot"),
        ):
            patcher = mock.patch.object(target, attribute)
            patcher.start()
            self.addCleanup(patcher.stop)
        return valkey.cluster.ValkeyCluster(host="seed", port=7000)

    def test_cluster_multi_key_methods(self):
        client = self._cluster()
        for client_only in (False, True):
            if client_only:
                self._instrument_client_only(client)
            for method, args, replies, expected, name, query_text in _MULTI_KEY_CALLS:
                with (
                    self.subTest(method, client_only=client_only),
                    mock.patch.object(valkey.cluster.ClusterPipeline, "send_cluster_commands", return_value=replies),
                ):
                    self._assert_multi_key_call(getattr(client, method)(*args), expected, name, query_text)

    def test_cluster_multi_key_arguments(self):
        client = self._cluster()
        with mock.patch.object(valkey.cluster.ClusterPipeline, "send_cluster_commands", return_value=[["1"], ["2"]]):
            self._assert_multi_key_call(client.mget_nonatomic(iter(["a", "b"])), ["1", "2"], "MGET", "MGET ? ?")
        with self.assertRaisesRegex(TypeError, "mget_nonatomic"):
            client.mget_nonatomic()  # pylint: disable=no-value-for-parameter
        with self.assertRaisesRegex(TypeError, "delete"):
            client.delete(unknown="a")  # pylint: disable=unexpected-keyword-arg
        self._assert_operations()

    def test_cluster_pipeline_is_a_batch(self):
        with mock.patch.object(valkey.cluster.ClusterPipeline, "send_cluster_commands", return_value=[1, 1]):
            self._cluster().pipeline().delete("a").delete("b").execute()
        (span,) = self._assert_operations("PIPELINE DEL")
        self.assertEqual(span.attributes[DB_OPERATION_BATCH_SIZE], 2)

    def test_cluster_setup(self):
        def discover(*_):
            with valkey.Valkey(**serve(self, _MISS)) as other:
                other.get("key")

        with (
            mock.patch.object(valkey.cluster.NodesManager, "initialize", discover),
            mock.patch.object(valkey.cluster.CommandsParser, "initialize", discover),
        ):
            client = valkey.cluster.ValkeyCluster(host="seed", port=7000)
        self._assert_operations()

        # A refresh fails here because the server does not reply.
        node = valkey.cluster.ClusterNode("seed", 7000, valkey_connection=valkey.Valkey(**serve(self)))
        client.nodes_manager.startup_nodes = {node.name: node}
        with self.assertRaises(valkey.exceptions.ValkeyClusterException):
            client.nodes_manager.initialize()
        self._assert_operations()

    def test_missing_script_is_loaded(self):
        for client_only in (False, True):
            with (
                self.subTest(client_only=client_only),
                valkey.Valkey(**serve(self, _NOSCRIPT, _LOADED, _ONE, _ONE)) as client,
            ):
                if client_only:
                    self._instrument_client_only(client)
                script = client.register_script("return 1")
                for _ in range(2):
                    self.assertEqual(script(keys=["key"], args=iter(["value"])), 1)
                    (span,) = self._assert_operations("EVALSHA")
                    self.assertEqual(span.name, f"EVALSHA {_SHA}")
                    self.assertEqual(span.attributes[DB_QUERY_TEXT], "EVALSHA ? ? ? ?")
                    self.assertIs(span.status.status_code, StatusCode.UNSET)
                    self.assertNotIn(ERROR_TYPE, span.attributes)

    def test_failing_script(self):
        with valkey.Valkey(**serve(self, _NOSCRIPT, b"-ERR Error compiling script\r\n")) as client:
            with self.assertRaises(valkey.ResponseError):
                client.register_script("return 1")()
        (span,) = self._assert_operations("EVALSHA")
        self.assertIs(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[ERROR_TYPE], "valkey.exceptions.ResponseError")

    def test_direct_script_commands(self):
        with valkey.Valkey(**serve(self, _NOSCRIPT, _LOADED)) as client:
            with self.assertRaises(valkey.exceptions.NoScriptError):
                client.evalsha(_SHA, 0)
            client.script_load("return 1")
        spans = self._assert_operations("EVALSHA", "SCRIPT LOAD")
        self.assertIs(spans[0].status.status_code, StatusCode.ERROR)

    def test_script_in_pipeline(self):
        exists = b"*1\r\n:0\r\n"
        executed = b"+OK\r\n+QUEUED\r\n+QUEUED\r\n*2\r\n" + _ONE + _MISS
        with valkey.Valkey(**serve(self, exists, _LOADED, executed)) as client:
            pipeline = client.pipeline()
            client.register_script("return 1")(client=pipeline)
            pipeline.get("key")
            self._assert_operations()
            self.assertEqual(pipeline.execute(), [1, None])
        self._assert_operations("MULTI")

    def test_script_arguments_that_can_be_read_once(self):
        client = valkey.Valkey()
        script = client.register_script("return 1")
        pipeline = client.pipeline()
        script(keys=["key"], args=iter(["value"]), client=pipeline)
        self.assertEqual(pipeline.command_stack[0][0], ("EVALSHA", _SHA, 1, "key", "value"))
        # valkey-py does not support this for keys, which must not change.
        with self.assertRaises(TypeError):
            script(keys=iter(["key"]))

        # Not instrumented itself, but the wrappers are in place.
        self._instrument_client_only(valkey.Valkey())
        with mock.patch.object(client, "evalsha") as evalsha:
            script(keys=["key"], args=iter(["value"]))
        evalsha.assert_called_once_with(_SHA, 1, "key", "value")

    def test_script_while_watching(self):
        with valkey.Valkey(**serve(self, b"+OK\r\n", _NOSCRIPT, _LOADED, _ONE, b"+OK\r\n")) as client:
            with client.pipeline() as pipeline:
                pipeline.watch("key")
                self.assertEqual(client.register_script("return 1")(client=pipeline), 1)
                self._assert_operations("WATCH", "EVALSHA")

    def test_script_of_other_client(self):
        with valkey.Valkey(**serve(self, _ONE)) as client:
            self._instrument_client_only(valkey.Valkey())
            client.register_script("return 1")()
        self._assert_operations()

    def test_sentinel_lookup(self):
        server = serve(self, _MISS)

        def discover_master(_):
            with valkey.Valkey(**serve(self, _MISS)) as sentinel:
                sentinel.get("key")
            return server["host"], server["port"]

        sentinel = valkey.sentinel.Sentinel([("sentinel", 26379)], lib_name=None, lib_version=None)
        with mock.patch.object(sentinel, "discover_master", discover_master):
            with sentinel.master_for("myservice") as client:
                client.get("key")
        self._assert_operations("GET")

    def test_commands_of_hooks_are_operations(self):
        other = valkey.Valkey(**serve(self, _MISS))
        self.response_hook.side_effect = lambda *_: self.response_hook.call_count == 1 and other.get("key")
        with other, valkey.Valkey(**serve(self, _MISS)) as client:
            client.set("key", "value")
        self._assert_operations("GET", "SET")

    def test_instrument_client_after_all_clients(self):
        client = FakeStrictValkey()
        other_hook = mock.Mock()
        with self.assertLogs(_LOGGER_NAME, level=logging.WARNING) as logs:
            ValkeyInstrumentor.instrument_client(client, **self._providers(), response_hook=other_hook)
        self.assertIn("already instrumented", logs.output[0])
        client.get("key")
        client.pipeline().get("one").get("two").execute()
        self._assert_operations("GET", "MULTI GET")
        self.assertEqual(self.response_hook.call_count, 2)
        other_hook.assert_not_called()

    def test_instrument_client_before_all_clients(self):
        client = FakeStrictValkey()
        self._instrument_client_only(client)
        self._instrument()
        client.get("key")
        client.pipeline().get("one").get("two").execute()
        self._assert_operations("GET", "MULTI GET")

    def test_batch_size_is_not_on_the_metric(self):
        client = FakeStrictValkey()
        for size in (2, 200):
            pipeline = client.pipeline()
            for _ in range(size):
                pipeline.get("key")
            pipeline.execute()
        spans = self._assert_operations("MULTI GET", "MULTI GET")
        self.assertEqual([span.attributes[DB_OPERATION_BATCH_SIZE] for span in spans], [2, 200])
        (point,) = self._get_points()
        self.assertEqual(point.count, 2)
        self.assertNotIn(DB_OPERATION_BATCH_SIZE, point.attributes)
        self.assertNotIn(NETWORK_TRANSPORT, point.attributes)

    def test_span_and_metric_report_the_same_duration(self):
        self.response_hook.side_effect = lambda *_: time.sleep(0.2)
        client = FakeStrictValkey()
        for error in (None, valkey.ResponseError("failed")):
            with self.subTest(error), mock.patch.object(client, "parse_response", side_effect=[error or b"value"]):
                before = sum(point.sum for point in self._get_points())
                if error is None:
                    client.get("key")
                else:
                    self.assertRaises(valkey.ResponseError, client.get, "key")
                (span,) = self._assert_operations("GET")
                duration = sum(point.sum for point in self._get_points()) - before
                self.assertAlmostEqual(duration, (span.end_time - span.start_time) / 1e9, places=9)
                self.assertLess(duration, 0.2)


class TestValkeyAsyncOperations(_OperationTestBase, IsolatedAsyncioTestCase):
    async def test_cluster_multi_key_methods(self):
        client = valkey.asyncio.cluster.ValkeyCluster(host="seed", port=7000)
        for client_only in (False, True):
            if client_only:
                self._instrument_client_only(client)
            for method, args, replies, expected, name, query_text in _MULTI_KEY_CALLS:
                with (
                    self.subTest(method, client_only=client_only),
                    mock.patch.object(client, "_initialize", False),
                    mock.patch.object(type(client.nodes_manager), "get_node_from_slot"),
                    mock.patch.object(
                        valkey.asyncio.cluster.ClusterPipeline, "_execute", mock.AsyncMock(return_value=replies)
                    ),
                ):
                    self._assert_multi_key_call(await getattr(client, method)(*args), expected, name, query_text)

    async def test_cluster_setup(self):
        async def discover(*_):
            async with valkey.asyncio.Valkey(**serve(self, _MISS)) as other:
                await other.get("key")

        client = valkey.asyncio.cluster.ValkeyCluster(host="seed", port=7000)
        with (
            mock.patch.object(type(client.nodes_manager), "initialize", discover),
            mock.patch.object(client.commands_parser, "initialize", discover),
        ):
            await client.initialize()
        self._assert_operations()

    async def test_missing_script_is_loaded(self):
        for client_only in (False, True):
            with self.subTest(client_only=client_only):
                async with valkey.asyncio.Valkey(**serve(self, _NOSCRIPT, _LOADED, _ONE, _ONE)) as client:
                    if client_only:
                        self._instrument_client_only(client)
                    script = client.register_script("return 1")
                    for _ in range(2):
                        self.assertEqual(await script(keys=["key"], args=iter(["value"])), 1)
                        (span,) = self._assert_operations("EVALSHA")
                        self.assertEqual(span.name, f"EVALSHA {_SHA}")
                        self.assertIs(span.status.status_code, StatusCode.UNSET)

    async def test_failing_script(self):
        async with valkey.asyncio.Valkey(**serve(self, _NOSCRIPT, b"-ERR Error compiling script\r\n")) as client:
            with self.assertRaises(valkey.ResponseError):
                await client.register_script("return 1")()
        (span,) = self._assert_operations("EVALSHA")
        self.assertIs(span.status.status_code, StatusCode.ERROR)

    async def test_script_in_pipeline(self):
        exists = b"*1\r\n:1\r\n"
        executed = b"+OK\r\n+QUEUED\r\n+QUEUED\r\n*2\r\n" + _ONE + _MISS
        async with valkey.asyncio.Valkey(**serve(self, exists, executed)) as client:
            pipeline = client.pipeline()
            await client.register_script("return 1")(client=pipeline)
            pipeline.get("key")
            self._assert_operations()
            self.assertEqual(await pipeline.execute(), [1, None])
        self._assert_operations("MULTI")

    async def test_script_arguments_that_can_be_read_once(self):
        client = valkey.asyncio.Valkey()
        script = client.register_script("return 1")
        pipeline = client.pipeline()
        await script(keys=["key"], args=iter(["value"]), client=pipeline)
        self.assertEqual(pipeline.command_stack[0][0], ("EVALSHA", _SHA, 1, "key", "value"))

        self._instrument_client_only(valkey.asyncio.Valkey())
        with mock.patch.object(client, "evalsha", mock.AsyncMock()) as evalsha:
            await script(keys=["key"], args=iter(["value"]))
        evalsha.assert_called_once_with(_SHA, 1, "key", "value")

    async def test_sentinel_lookup(self):
        server = serve(self, _MISS)

        async def discover_master(_):
            async with valkey.asyncio.Valkey(**serve(self, _MISS)) as sentinel:
                await sentinel.get("key")
            return server["host"], server["port"]

        sentinel = valkey.asyncio.sentinel.Sentinel([("sentinel", 26379)], lib_name=None, lib_version=None)
        with mock.patch.object(sentinel, "discover_master", discover_master):
            async with sentinel.master_for("myservice") as client:
                await client.get("key")
        self._assert_operations("GET")

    async def test_span_and_metric_report_the_same_duration(self):
        self.response_hook.side_effect = lambda *_: time.sleep(0.2)
        async with valkey.asyncio.Valkey(**serve(self, _MISS)) as client:
            await client.get("key")
        (span,) = self._assert_operations("GET")
        (point,) = self._get_points()
        self.assertEqual(point.sum, (span.end_time - span.start_time) / 1e9)
        self.assertLess(point.sum, 0.2)
