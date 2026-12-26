# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Checks which operations are reported as failed, and how.

Most tests talk to a scripted server, so that replies pass through the parsers
of valkey-py, which drop most error codes from the exception message.
"""

import socket
import threading
from unittest import IsolatedAsyncioTestCase, mock

import valkey
import valkey.asyncio
import valkey.asyncio.cluster
import valkey.cluster
from fakeredis import FakeAsyncValkey, FakeStrictValkey
from valkey._parsers import BaseParser

from opentelemetry.instrumentation.valkey import ValkeyInstrumentor
from opentelemetry.semconv.attributes.db_attributes import DB_RESPONSE_STATUS_CODE
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import StatusCode

_OK = b"+OK\r\n"
_MISS = b"$-1\r\n"
_WRONGTYPE = b"-WRONGTYPE Operation against a key\r\n"
_OOM = b"-OOM command not allowed\r\n"
_CONFLICT = b"+OK\r\n+QUEUED\r\n*-1\r\n"
_COMMITTED = b"+OK\r\n+QUEUED\r\n*1\r\n+OK\r\n"

# (error reply, exception class, db.response.status_code)
_ERROR_REPLIES = [
    (_WRONGTYPE, "ResponseError", "WRONGTYPE"),
    (_OOM, "OutOfMemoryError", "OOM"),
    (b"-NOSCRIPT No matching script.\r\n", "NoScriptError", "NOSCRIPT"),
    (b"-ERR INTERNAL failure\r\n", "ResponseError", "ERR"),
    (b"-LOADING Valkey is loading\r\n", "BusyLoadingError", "LOADING"),
    # Both of these are raised as the same class.
    (b"-NOAUTH Authentication required.\r\n", "AuthenticationError", "NOAUTH"),
    (b"-WRONGPASS invalid password\r\n", "AuthenticationError", "WRONGPASS"),
    # Made up by a script, so it could be anything.
    (b"-MYCODE failure\r\n", "ResponseError", None),
]

# (name, replies to two commands, exception class, db.response.status_code)
_PIPELINE_REPLIES = [
    ("all successful", (_OK, _MISS), None, None),
    ("one failed", (_MISS, _WRONGTYPE), "ResponseError", "WRONGTYPE"),
    ("different errors", (_OOM, _WRONGTYPE), "OutOfMemoryError", "OOM"),
]


class _ErrorTestBase(TestBase):
    def setUp(self):
        super().setUp()
        ValkeyInstrumentor().instrument(
            tracer_provider=self.tracer_provider,
            meter_provider=self.meter_provider,
        )

    def tearDown(self):
        super().tearDown()
        ValkeyInstrumentor().uninstrument()

    def _serve(self, *replies):
        """Answer each request with the next reply, then drop the connection.

        Returns the arguments a client needs to connect.
        """
        listener = socket.create_server(("127.0.0.1", 0))
        listener.settimeout(10)

        def serve():
            with listener:
                connection, _ = listener.accept()
            with connection:
                connection.settimeout(10)
                for reply in replies:
                    if not connection.recv(65536):
                        return
                    connection.sendall(reply)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        return {
            "host": "127.0.0.1",
            "port": listener.getsockname()[1],
            # Otherwise sent to the server when connecting.
            "lib_name": None,
            "lib_version": None,
        }

    def _assert_last_operation(self, error_type, status_code=None):
        """Assert how the last span and its metric point describe the outcome."""
        span = self.memory_exporter.get_finished_spans()[-1]
        expected = {}
        if error_type is not None:
            expected[ERROR_TYPE] = error_type
        if status_code is not None:
            expected[DB_RESPONSE_STATUS_CODE] = status_code
        self.assertIs(span.status.status_code, StatusCode.UNSET if error_type is None else StatusCode.ERROR)
        self.assertIsNone(span.status.description)
        self.assertEqual(len(span.events), 0)
        self.assertEqual(self._get_error_attributes(span.attributes), expected)

        points = [
            self._get_error_attributes(point.attributes)
            for metric in self.get_sorted_metrics()
            for point in metric.data.data_points
        ]
        self.assertIn(expected, points)

    @staticmethod
    def _get_error_attributes(attributes):
        return {key: attributes[key] for key in (ERROR_TYPE, DB_RESPONSE_STATUS_CODE) if key in attributes}


class TestValkeyErrors(_ErrorTestBase):
    def test_error_replies(self):
        for reply, error_type, status_code in _ERROR_REPLIES:
            with self.subTest(reply), valkey.Valkey(**self._serve(reply)) as client:
                with self.assertRaises(valkey.ValkeyError):
                    client.get("key")
                self._assert_last_operation(f"valkey.exceptions.{error_type}", status_code)

    def test_pipeline_errors(self):
        for name, replies, error_type, status_code in _PIPELINE_REPLIES:
            for raise_on_error in (False, True):
                with (
                    self.subTest(name, raise_on_error=raise_on_error),
                    valkey.Valkey(**self._serve(b"".join(replies))) as client,
                ):
                    pipeline = client.pipeline(transaction=False)
                    pipeline.get("one").get("two")
                    if raise_on_error and error_type:
                        with self.assertRaises(valkey.ResponseError):
                            pipeline.execute()
                    else:
                        results = pipeline.execute(raise_on_error=raise_on_error)
                        self.assertEqual(
                            [isinstance(result, valkey.ResponseError) for result in results],
                            [reply.startswith(b"-") for reply in replies],
                        )
                    self._assert_last_operation(error_type and f"valkey.exceptions.{error_type}", status_code)

    def test_returned_transaction_error(self):
        reply = b"+OK\r\n+QUEUED\r\n+QUEUED\r\n*2\r\n" + _MISS + _WRONGTYPE
        with valkey.Valkey(**self._serve(reply)) as client:
            results = client.pipeline().get("one").get("two").execute(raise_on_error=False)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], valkey.ResponseError)
        self._assert_last_operation("valkey.exceptions.ResponseError", "WRONGTYPE")

    def test_response_hook_receives_returned_errors(self):
        response_hook = mock.Mock()
        ValkeyInstrumentor().uninstrument()
        ValkeyInstrumentor().instrument(response_hook=response_hook)
        with valkey.Valkey(**self._serve(_MISS + _WRONGTYPE)) as client:
            results = client.pipeline(transaction=False).get("one").get("two").execute(raise_on_error=False)
        self.assertIs(response_hook.call_args.args[2], results)

    def test_changed_watched_key(self):
        with valkey.Valkey(**self._serve(_OK, _CONFLICT)) as client:
            pipeline = client.pipeline()
            pipeline.watch("key")
            pipeline.multi()
            pipeline.set("key", "value")
            try:
                raise valkey.ConnectionError("unrelated")
            except valkey.ConnectionError:
                # Python makes the error being handled the context of the new one.
                with self.assertRaises(valkey.WatchError) as raised:
                    pipeline.execute()
                self.assertIsInstance(raised.exception.__context__, valkey.ConnectionError)
        self._assert_last_operation(None)

    def test_retried_transaction(self):
        with valkey.Valkey(**self._serve(_OK, _CONFLICT, _OK, _COMMITTED)) as client:
            result = client.transaction(lambda pipeline: pipeline.multi() or pipeline.set("key", "value"), "key")
        self.assertEqual(result, [True])
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual([span.name for span in spans], ["WATCH", "SET", "WATCH", "SET"])
        for span in spans:
            self.assertIs(span.status.status_code, StatusCode.UNSET)
            self.assertNotIn(ERROR_TYPE, span.attributes)

    def test_lost_watched_connection(self):
        for immediate in (False, True):
            with self.subTest(immediate=immediate), valkey.Valkey(**self._serve(_OK)) as client:
                pipeline = client.pipeline()
                pipeline.watch("key")
                with self.assertRaises(valkey.WatchError):
                    if immediate:
                        pipeline.get("key")
                    else:
                        pipeline.multi()
                        pipeline.set("key", "value")
                        pipeline.execute()
                self._assert_last_operation("valkey.exceptions.ConnectionError")

    def test_built_in_exception(self):
        for error in (TypeError("failed"), ConnectionError("failed"), KeyboardInterrupt()):
            with self.subTest(type(error)):
                client = FakeStrictValkey()
                with (
                    mock.patch.object(client, "parse_response", side_effect=error),
                    self.assertRaises(type(error)) as raised,
                ):
                    client.get("key")
                self.assertIs(raised.exception, error)
                self._assert_last_operation(type(error).__name__)

    def test_cluster(self):
        error = valkey.cluster.ClusterParser.parse_error("CLUSTERDOWN The cluster is down")
        with (
            mock.patch.object(valkey.cluster.NodesManager, "initialize"),
            mock.patch.object(valkey.cluster.CommandsParser, "initialize"),
            mock.patch.object(valkey.cluster.ValkeyCluster, "_determine_nodes", return_value=[mock.Mock()]),
            mock.patch.object(valkey.cluster.ValkeyCluster, "_execute_command", side_effect=error),
            mock.patch.object(valkey.cluster.ClusterPipeline, "send_cluster_commands", return_value=[None, error]),
        ):
            client = valkey.cluster.ValkeyCluster(host="localhost", port=7000)
            with self.assertRaises(valkey.exceptions.ClusterDownError):
                client.get("key")
            self._assert_last_operation("valkey.exceptions.ClusterDownError", "CLUSTERDOWN")
            pipeline = client.pipeline()
            pipeline.get("one")
            pipeline.get("two")
            self.assertEqual(pipeline.execute(raise_on_error=False), [None, error])
            self._assert_last_operation("valkey.exceptions.ClusterDownError", "CLUSTERDOWN")

    def test_uninstrument_restores_parser(self):
        ValkeyInstrumentor().uninstrument()
        original = vars(BaseParser)["parse_error"]
        for _ in range(2):
            ValkeyInstrumentor().instrument()
            self.assertIsNot(vars(BaseParser)["parse_error"], original)
            ValkeyInstrumentor().uninstrument()
            self.assertIs(vars(BaseParser)["parse_error"], original)
        # Parsers have to keep using their own table of exception classes.
        error = valkey.cluster.ClusterParser.parse_error("MOVED 1 localhost:7000")
        self.assertIsInstance(error, valkey.exceptions.MovedError)

    def test_client_without_the_private_parser(self):
        ValkeyInstrumentor().uninstrument()
        with mock.patch("opentelemetry.instrumentation.valkey._get_base_parser", return_value=None):
            ValkeyInstrumentor().instrument(
                tracer_provider=self.tracer_provider,
                meter_provider=self.meter_provider,
            )
            with valkey.Valkey(**self._serve(_WRONGTYPE)) as client:
                with self.assertRaises(valkey.ResponseError):
                    client.get("key")
            ValkeyInstrumentor().uninstrument()
        self._assert_last_operation("valkey.exceptions.ResponseError", "WRONGTYPE")


class TestValkeyAsyncErrors(_ErrorTestBase, IsolatedAsyncioTestCase):
    async def test_error_replies(self):
        for reply, error_type, status_code in _ERROR_REPLIES:
            with self.subTest(reply):
                async with valkey.asyncio.Valkey(**self._serve(reply)) as client:
                    with self.assertRaises(valkey.ValkeyError):
                        await client.get("key")
                self._assert_last_operation(f"valkey.exceptions.{error_type}", status_code)

    async def test_pipeline_errors(self):
        for name, replies, error_type, status_code in _PIPELINE_REPLIES:
            for raise_on_error in (False, True):
                with self.subTest(name, raise_on_error=raise_on_error):
                    async with valkey.asyncio.Valkey(**self._serve(b"".join(replies))) as client:
                        pipeline = client.pipeline(transaction=False)
                        pipeline.get("one").get("two")
                        if raise_on_error and error_type:
                            with self.assertRaises(valkey.ResponseError):
                                await pipeline.execute()
                        else:
                            results = await pipeline.execute(raise_on_error=raise_on_error)
                            self.assertEqual(
                                [isinstance(result, valkey.ResponseError) for result in results],
                                [reply.startswith(b"-") for reply in replies],
                            )
                    self._assert_last_operation(error_type and f"valkey.exceptions.{error_type}", status_code)

    async def test_returned_transaction_error(self):
        reply = b"+OK\r\n+QUEUED\r\n+QUEUED\r\n*2\r\n" + _MISS + _WRONGTYPE
        async with valkey.asyncio.Valkey(**self._serve(reply)) as client:
            results = await client.pipeline().get("one").get("two").execute(raise_on_error=False)
        self.assertIsNone(results[0])
        self.assertIsInstance(results[1], valkey.ResponseError)
        self._assert_last_operation("valkey.exceptions.ResponseError", "WRONGTYPE")

    async def test_changed_watched_key(self):
        async with valkey.asyncio.Valkey(**self._serve(_OK, _CONFLICT)) as client:
            pipeline = client.pipeline()
            await pipeline.watch("key")
            pipeline.multi()
            pipeline.set("key", "value")
            try:
                raise valkey.ConnectionError("unrelated")
            except valkey.ConnectionError:
                with self.assertRaises(valkey.WatchError):
                    await pipeline.execute()
        self._assert_last_operation(None)

    async def test_retried_transaction(self):
        async with valkey.asyncio.Valkey(**self._serve(_OK, _CONFLICT, _OK, _COMMITTED)) as client:
            result = await client.transaction(lambda pipeline: pipeline.multi() or pipeline.set("key", "value"), "key")
        self.assertEqual(result, [True])
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual([span.name for span in spans], ["WATCH", "SET", "WATCH", "SET"])
        for span in spans:
            self.assertIs(span.status.status_code, StatusCode.UNSET)
            self.assertNotIn(ERROR_TYPE, span.attributes)

    async def test_lost_watched_connection(self):
        for immediate in (False, True):
            with self.subTest(immediate=immediate):
                async with valkey.asyncio.Valkey(**self._serve(_OK)) as client:
                    pipeline = client.pipeline()
                    await pipeline.watch("key")
                    with self.assertRaises(valkey.WatchError):
                        if immediate:
                            await pipeline.get("key")
                        else:
                            pipeline.multi()
                            pipeline.set("key", "value")
                            await pipeline.execute()
                self._assert_last_operation("valkey.exceptions.ConnectionError")

    async def test_built_in_exception(self):
        for error in (TypeError("failed"), ConnectionError("failed")):
            with self.subTest(type(error)):
                client = FakeAsyncValkey()
                with (
                    mock.patch.object(client, "parse_response", mock.AsyncMock(side_effect=error)),
                    self.assertRaises(type(error)) as raised,
                ):
                    await client.get("key")
                self.assertIs(raised.exception, error)
                self._assert_last_operation(type(error).__name__)

    async def test_cluster(self):
        error = valkey.asyncio.cluster.ClusterParser.parse_error("CLUSTERDOWN The cluster is down")
        client = valkey.asyncio.cluster.ValkeyCluster(host="localhost", port=7000)
        with (
            mock.patch.object(client, "initialize", mock.AsyncMock()),
            mock.patch.object(client, "_initialize", False),
            mock.patch.object(client, "_determine_nodes", mock.AsyncMock(return_value=[mock.Mock()])),
            mock.patch.object(client, "_execute_command", mock.AsyncMock(side_effect=error)),
            mock.patch.object(client, "aclose", mock.AsyncMock()),
            mock.patch("asyncio.sleep", mock.AsyncMock()),
            mock.patch.object(
                valkey.asyncio.cluster.ClusterPipeline, "_execute", mock.AsyncMock(return_value=[None, error])
            ),
        ):
            with self.assertRaises(valkey.exceptions.ClusterDownError):
                await client.get("key")
            self._assert_last_operation("valkey.exceptions.ClusterDownError", "CLUSTERDOWN")
            pipeline = client.pipeline()
            pipeline.get("one")
            pipeline.get("two")
            self.assertEqual(await pipeline.execute(raise_on_error=False), [None, error])
            self._assert_last_operation("valkey.exceptions.ClusterDownError", "CLUSTERDOWN")
