# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Checks that application data never reaches any exported telemetry field.

Every test plants ``_SECRET`` and searches the complete export for it, so that a
leak through a field nobody thought of is caught too.
"""

import io
import logging
from unittest import IsolatedAsyncioTestCase, mock

import valkey
import valkey.asyncio
import valkey.asyncio.client
import valkey.asyncio.cluster
import valkey.cluster
from fakeredis import FakeAsyncValkey, FakeStrictValkey

from opentelemetry.instrumentation.valkey import ValkeyInstrumentor
from opentelemetry.semconv.attributes.db_attributes import (
    DB_OPERATION_NAME,
    DB_QUERY_TEXT,
    DB_RESPONSE_STATUS_CODE,
    DB_STORED_PROCEDURE_NAME,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import StatusCode

_SECRET = "fakePASSWORD"

# (name, arguments, db.operation.name, db.query.text)
_COMMANDS = [
    ("inline", (f"SET key {_SECRET}",), "SET", "SET ? ?"),
    ("inline and split", ("SET key", _SECRET), "SET", "SET ? ?"),
    ("inline bytes", (f"SET key {_SECRET}".encode(),), "SET", "SET ? ?"),
    ("split bytes", (b"SET", b"key", _SECRET.encode()), "SET", "SET ? ?"),
    ("inline auth", (f"AUTH user {_SECRET}",), "AUTH", "AUTH ? ?"),
    ("subcommand", ("CONFIG SET", "requirepass", _SECRET), "CONFIG SET", "CONFIG SET ? ?"),
    ("split subcommand", ("CONFIG", "SET", "requirepass", _SECRET), "CONFIG SET", "CONFIG SET ? ?"),
    ("inline subcommand", (f"CONFIG SET requirepass {_SECRET}",), "CONFIG SET", "CONFIG SET ? ?"),
    ("unknown subcommand", (f"CONFIG {_SECRET}",), "CONFIG", "CONFIG ?"),
    ("not a command", (f"key={_SECRET}", "value"), None, "? ?"),
    ("inline procedure", (f"FCALL myfunc 0 {_SECRET}",), "FCALL", "FCALL ? ? ?"),
    ("not a procedure", ("FCALL", f"key={_SECRET}", 0), "FCALL", "FCALL ? ?"),
]

# (name, configured host), none of which is a valid host.
_HOSTS = [
    ("url", f"valkey://user:{_SECRET}@address"),
    ("user info", f"user:{_SECRET}@address"),
    ("password without a host", f"user:{_SECRET}"),
    ("encoded user info", f"user%3A{_SECRET}%40address"),
]

_LEAKY_ERROR = f"unknown command 'NOPE', with args beginning with: 'key' '{_SECRET}'"


class _SensitiveDataTestBase(TestBase):
    def setUp(self):
        super().setUp()
        # Reporting the query text on the metric must not open another path.
        self._instrument(metric_query_text=True)
        self._log_output = io.StringIO()
        handler = logging.StreamHandler(self._log_output)
        logger = logging.getLogger("opentelemetry.instrumentation.valkey")
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(logger.setLevel, logger.level)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)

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

    def _assert_no_secret_exported(self):
        spans = self.memory_exporter.get_finished_spans()
        self.assertGreater(len(spans), 0)
        for span in spans:
            self.assertNotIn(_SECRET.lower(), span.to_json().lower())
        metrics = self.get_sorted_metrics()
        self.assertGreater(len(metrics), 0)
        for metric in metrics:
            self.assertNotIn(_SECRET.lower(), metric.to_json().lower())
        self.assertNotIn(_SECRET.lower(), self._log_output.getvalue().lower())

    def _assert_operation(self, operation_name, query_text):
        span = self.memory_exporter.get_finished_spans()[-1]
        target = span.attributes.get(DB_STORED_PROCEDURE_NAME)
        self.assertEqual(span.name, " ".join(filter(None, (operation_name, target))) or "valkey")
        self.assertEqual(span.attributes.get(DB_OPERATION_NAME), operation_name)
        self.assertEqual(span.attributes[DB_QUERY_TEXT], query_text)

    def _assert_failed_without_details(self, error_type, status_code=None):
        span = self.memory_exporter.get_finished_spans()[-1]
        self.assertIs(span.status.status_code, StatusCode.ERROR)
        self.assertIsNone(span.status.description)
        self.assertEqual(len(span.events), 0)
        self.assertEqual(span.attributes[ERROR_TYPE], error_type)
        self.assertEqual(span.attributes.get(DB_RESPONSE_STATUS_CODE), status_code)

    def _assert_host(self, address, port):
        span = self.memory_exporter.get_finished_spans()[-1]
        self.assertEqual(span.attributes.get(SERVER_ADDRESS), address)
        self.assertEqual(span.attributes.get(SERVER_PORT), None if address is None else port)


class TestValkeySensitiveData(_SensitiveDataTestBase):
    def test_commands(self):
        for metric_query_text in (False, True):
            self._instrument(metric_query_text=metric_query_text)
            for name, args, operation_name, query_text in _COMMANDS:
                with self.subTest(name, metric_query_text=metric_query_text):
                    client = valkey.Valkey()
                    with mock.patch.object(client, "connection"):
                        client.execute_command(*args)
                    self._assert_operation(operation_name, query_text)
        self._assert_no_secret_exported()

    def test_instrumented_client(self):
        ValkeyInstrumentor().uninstrument()
        client = valkey.Valkey()
        ValkeyInstrumentor.instrument_client(
            client,
            tracer_provider=self.tracer_provider,
            meter_provider=self.meter_provider,
        )
        with mock.patch.object(client, "connection"):
            client.execute_command(f"SET key {_SECRET}")

        self._assert_operation("SET", "SET ? ?")
        self._assert_no_secret_exported()

    def test_pipelines(self):
        same = [(f"SET key {_SECRET}",), (b"SET", "key", _SECRET)]
        mixed = [*same, (f"CONFIG {_SECRET}",)]
        cases = [
            ("repeated command", same, "PIPELINE SET", "SET ? ?"),
            ("mixed commands", mixed, "PIPELINE", "SET ? ?\nSET ? ?\nCONFIG ?"),
        ]
        for name, commands, operation_name, query_text in cases:
            with self.subTest(name):
                pipeline = FakeStrictValkey().pipeline(transaction=False)
                for command in commands:
                    pipeline.execute_command(*command)
                with mock.patch.object(pipeline, "_execute_pipeline", return_value=[]):
                    pipeline.execute()
                self._assert_operation(operation_name, query_text)
        self._assert_no_secret_exported()

    def test_failed_pipeline(self):
        for transaction in (False, True):
            with self.subTest(transaction=transaction):
                client = FakeStrictValkey()
                client.set("foo", "bar")
                pipeline = client.pipeline(transaction=transaction)
                pipeline.get("key")
                pipeline.lpush("foo", _SECRET)
                # The caller still gets the message valkey-py built.
                with self.assertRaisesRegex(valkey.ResponseError, _SECRET):
                    pipeline.execute()
                self._assert_failed_without_details("valkey.exceptions.ResponseError", "WRONGTYPE")
        self._assert_no_secret_exported()

    def test_error_reply_repeating_arguments(self):
        # The second one is a script reply, whose first word is not an error code.
        for message in (_LEAKY_ERROR, f"{_SECRET.upper()} {_SECRET}"):
            with self.subTest(message):
                client = FakeStrictValkey()
                error = valkey.ResponseError(message)
                with mock.patch.object(client, "parse_response", side_effect=error):
                    with self.assertRaises(valkey.ResponseError) as raised:
                        client.get("key")
                self.assertIs(raised.exception, error)
                self.assertEqual(str(raised.exception), message)
                self._assert_failed_without_details("valkey.exceptions.ResponseError")
        self._assert_no_secret_exported()

    def test_host_of_failed_connection(self):
        for name, host in _HOSTS:
            with self.subTest(name):
                client = valkey.Valkey(host=host, port=6380)
                with mock.patch("socket.getaddrinfo", side_effect=OSError("unknown host")):
                    with self.assertRaisesRegex(valkey.ConnectionError, _SECRET):
                        client.get("key")
                self._assert_host(None, None)
                self._assert_failed_without_details("valkey.exceptions.ConnectionError")
        self._assert_no_secret_exported()

    def test_urls(self):
        cases = [
            ("credentials", f"valkey://user:{_SECRET}@1.1.1.1:6380/1", "1.1.1.1"),
            ("credentials and ipv6", f"valkey://user:{_SECRET}@[::1]:6380/1", "::1"),
            ("encoded separators", f"valkey://user%3A{_SECRET}%40server:6380/0", None),
        ]
        for name, url, address in cases:
            with self.subTest(name):
                client = valkey.from_url(url)
                with mock.patch.object(client, "connection"):
                    client.get("key")
                self._assert_host(address, 6380)
        self._assert_no_secret_exported()

    def test_unix_paths(self):
        cases = [
            ("path", valkey.from_url(f"unix://user:{_SECRET}@/tmp/valkey.sock"), "/tmp/valkey.sock"),
            ("url as path", valkey.Valkey(unix_socket_path=f"unix://user:{_SECRET}@/tmp/valkey.sock"), None),
        ]
        for name, client, address in cases:
            with self.subTest(name):
                with mock.patch.object(client, "connection"):
                    client.get("key")
                self._assert_host(address, None)
        self._assert_no_secret_exported()

    def test_failed_cluster_command(self):
        error = valkey.ResponseError(_LEAKY_ERROR)
        with (
            mock.patch.object(valkey.cluster.NodesManager, "initialize"),
            mock.patch.object(valkey.cluster.CommandsParser, "initialize"),
            mock.patch.object(valkey.cluster.ValkeyCluster, "_determine_nodes", return_value=[mock.Mock()]),
            mock.patch.object(valkey.cluster.ValkeyCluster, "_execute_command", side_effect=error),
        ):
            client = valkey.cluster.ValkeyCluster(host="localhost", port=7000)
            with self.assertRaises(valkey.ResponseError):
                client.execute_command(f"SET key {_SECRET}")

        self._assert_operation("SET", "SET ? ?")
        self._assert_failed_without_details("valkey.exceptions.ResponseError")
        self._assert_no_secret_exported()


class TestValkeyAsyncSensitiveData(_SensitiveDataTestBase, IsolatedAsyncioTestCase):
    async def test_commands(self):
        for metric_query_text in (False, True):
            self._instrument(metric_query_text=metric_query_text)
            for name, args, operation_name, query_text in _COMMANDS:
                with self.subTest(name, metric_query_text=metric_query_text):
                    client = valkey.asyncio.Valkey()
                    with mock.patch.object(client, "connection", mock.AsyncMock()):
                        await client.execute_command(*args)
                    self._assert_operation(operation_name, query_text)
        self._assert_no_secret_exported()

    async def test_instrumented_client(self):
        ValkeyInstrumentor().uninstrument()
        client = valkey.asyncio.Valkey()
        ValkeyInstrumentor.instrument_client(
            client,
            tracer_provider=self.tracer_provider,
            meter_provider=self.meter_provider,
        )
        with mock.patch.object(client, "connection", mock.AsyncMock()):
            await client.execute_command(f"SET key {_SECRET}")

        self._assert_operation("SET", "SET ? ?")
        self._assert_no_secret_exported()

    async def test_failed_pipeline(self):
        for transaction in (False, True):
            with self.subTest(transaction=transaction):
                pipeline = FakeAsyncValkey().pipeline(transaction=transaction)
                pipeline.get("key")
                pipeline.lpush("foo", _SECRET)
                # The asyncio side of fakeredis raises redis-py's exceptions, so
                # the replies are patched. A transaction adds MULTI and EXEC.
                error = valkey.ResponseError("WRONGTYPE Operation against a key")
                replies = [b"OK", b"QUEUED", error, [None]] if transaction else [None, error]
                with mock.patch.object(pipeline, "parse_response", mock.AsyncMock(side_effect=replies)):
                    with self.assertRaisesRegex(valkey.ResponseError, _SECRET):
                        await pipeline.execute()
                self._assert_failed_without_details("valkey.exceptions.ResponseError")
        self._assert_no_secret_exported()

    async def test_error_reply_repeating_arguments(self):
        for message in (_LEAKY_ERROR, f"{_SECRET.upper()} {_SECRET}"):
            with self.subTest(message):
                client = FakeAsyncValkey()
                error = valkey.ResponseError(message)
                with mock.patch.object(client, "parse_response", mock.AsyncMock(side_effect=error)):
                    with self.assertRaises(valkey.ResponseError) as raised:
                        await client.get("key")
                self.assertIs(raised.exception, error)
                self._assert_failed_without_details("valkey.exceptions.ResponseError")
        self._assert_no_secret_exported()

    async def test_host_of_failed_connection(self):
        for name, host in _HOSTS:
            with self.subTest(name):
                client = valkey.asyncio.Valkey(host=host, port=6380)
                with mock.patch("asyncio.open_connection", side_effect=OSError("unknown host")):
                    with self.assertRaisesRegex(valkey.ConnectionError, _SECRET):
                        await client.get("key")
                self._assert_host(None, None)
                self._assert_failed_without_details("valkey.exceptions.ConnectionError")
        self._assert_no_secret_exported()

    async def test_failed_cluster_command(self):
        error = valkey.ResponseError(_LEAKY_ERROR)
        client = valkey.asyncio.cluster.ValkeyCluster(host="localhost", port=7000)
        with (
            mock.patch.object(client, "initialize", mock.AsyncMock()),
            mock.patch.object(client, "_initialize", False),
            mock.patch.object(client, "_determine_nodes", mock.AsyncMock(return_value=[mock.Mock()])),
            mock.patch.object(client, "_execute_command", mock.AsyncMock(side_effect=error)),
        ):
            with self.assertRaises(valkey.ResponseError):
                await client.execute_command(f"SET key {_SECRET}")

        self._assert_operation("SET", "SET ? ?")
        self._assert_failed_without_details("valkey.exceptions.ResponseError")
        self._assert_no_secret_exported()
