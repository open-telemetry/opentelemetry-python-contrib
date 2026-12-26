# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the helper modules backing the Valkey instrumentation."""

from types import SimpleNamespace
from unittest import mock

import fakeredis
import valkey

from opentelemetry.instrumentation.valkey._commands import (
    _format_command_args,
    _get_operation_name,
    _get_stored_procedure_name,
)
from opentelemetry.instrumentation.valkey._connection import (
    _get_connection_attributes,
    _get_network_peer_attributes,
    _get_server_attributes,
    _get_transport_attributes,
    _is_valid_host,
)
from opentelemetry.instrumentation.valkey._errors import (
    _get_error_attributes,
    _get_error_status_code,
)
from opentelemetry.instrumentation.valkey._pipelines import (
    _get_batch_operation_name,
    _get_batch_query_text,
    _get_batch_stored_procedure_name,
    _get_command_stack,
)
from opentelemetry.instrumentation.valkey._telemetry import (
    _create_duration_histogram,
    _get_common_attributes,
    _get_span_name,
)
from opentelemetry.semconv.attributes.db_attributes import (
    DB_NAMESPACE,
    DB_OPERATION_NAME,
    DB_RESPONSE_STATUS_CODE,
    DB_STORED_PROCEDURE_NAME,
    DB_SYSTEM_NAME,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PEER_ADDRESS,
    NETWORK_PEER_PORT,
    NETWORK_TRANSPORT,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv.metrics.db_metrics import DB_CLIENT_OPERATION_DURATION
from opentelemetry.test.test_base import TestBase


class TestValkeyUtil(TestBase):
    def test_get_command_stack(self):
        client = fakeredis.FakeStrictValkey()
        pipeline = client.pipeline(transaction=False)
        pipeline.set("key", "value")
        pipeline.get("key")

        cases = [
            ("pipeline", pipeline, [("SET", "key", "value"), ("GET", "key")]),
            (
                "cluster pipeline",
                SimpleNamespace(
                    command_stack=[
                        SimpleNamespace(args=("SET", "key", "value")),
                        SimpleNamespace(args=("GET", "key")),
                    ]
                ),
                [("SET", "key", "value"), ("GET", "key")],
            ),
            (
                "async cluster pipeline keeps the stack on a private attribute",
                SimpleNamespace(_command_stack=[SimpleNamespace(args=("GET", "key"))]),
                [("GET", "key")],
            ),
            (
                "a non-list command stack is treated as empty",
                SimpleNamespace(command_stack="not-a-list"),
                [],
            ),
            (
                "malformed entries are skipped",
                SimpleNamespace(
                    command_stack=[
                        SimpleNamespace(args=("GET", "key")),
                        object(),
                        SimpleNamespace(args="not-a-tuple"),
                    ]
                ),
                [("GET", "key")],
            ),
        ]
        for name, instance, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_command_stack(instance), expected)

    def test_get_error_status_code(self):
        cases = [
            (
                "a response error with a status code",
                valkey.ResponseError("WRONGTYPE Operation against a key"),
                "WRONGTYPE",
            ),
            (
                "a response error without a status code",
                valkey.ResponseError("unknown command 'FOO'"),
                None,
            ),
            (
                "a word made up by a script",
                valkey.ResponseError("CUSTOM failure"),
                None,
            ),
            ("a non-response error", valkey.ConnectionError("connection refused"), None),
        ]
        for name, exception, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_error_status_code(exception), expected)

    def test_get_operation_name_and_query_text(self):
        cases = [
            ("no arguments", (), "", ""),
            ("command", ("GET", "key"), "GET", "GET ?"),
            ("bytes and memoryview", (memoryview(b"GET"), b"key"), "GET", "GET ?"),
            ("undecodable", (b"\xff\xfe", b"key"), "", "? ?"),
            ("repeated spaces", ("CLIENT   ID",), "CLIENT ID", "CLIENT ID"),
            ("case is kept", (b"get", b"key"), "get", "get ?"),
            ("command without operands", ("PING",), "PING", "PING"),
            ("case is preserved", ("config set", "key", "value"), "config set", "config set ? ?"),
            ("repeated whitespace", ("CLIENT \t ID",), "CLIENT ID", "CLIENT ID"),
            ("subcommand as its own argument", ("OBJECT", "ENCODING", "key"), "OBJECT ENCODING", "OBJECT ENCODING ?"),
            ("bytes subcommand", (b"XINFO", b"STREAM", b"key"), "XINFO STREAM", "XINFO STREAM ?"),
            ("mixed string types", ("XINFO", b"STREAM", "key"), "XINFO STREAM", "XINFO STREAM ?"),
            ("container without a subcommand", ("COMMAND",), "COMMAND", "COMMAND"),
            ("unknown subcommand", ("CONFIG", "other"), "CONFIG", "CONFIG ?"),
            ("non-string subcommand", ("CONFIG", 1), "CONFIG", "CONFIG ?"),
            ("subcommand of a regular command", ("GET", "SET"), "GET", "GET ?"),
            ("module command", ("JSON.SET", "key", "$", "1"), "JSON.SET", "JSON.SET ? ? ?"),
            ("empty command", ("", "key"), "", "? ?"),
            ("too long for a command", ("x" * 33, "key"), "", "? ?"),
            ("not a command", ("key=value",), "", "?"),
            ("undecodable bytes", (b"\xff\xfe", "key"), "", "? ?"),
            ("lone surrogate", ("\ud800", "key"), "", "? ?"),
            ("not a string", (1, "key"), "", "? ?"),
        ]
        for name, args, operation_name, query_text in cases:
            with self.subTest(name):
                self.assertEqual(_get_operation_name(args), operation_name)
                self.assertEqual(_format_command_args(args), query_text)

    def test_is_valid_host(self):
        cases = [
            ("localhost", True),
            ("valkey-1.example.com", True),
            ("my_service", True),
            ("10.0.0.1", True),
            ("::1", True),
            ("fe80::1%eth0", True),
            ("valkey://address", False),
            ("valkey://user:password@address:7000/0", False),
            ("user:password@address", False),
            ("user:password", False),
            ("user%3Apassword%40address", False),
            ("address:7000", False),
            ("address/0", False),
            ("some password", False),
            ("", False),
            (None, False),
        ]
        for host, expected in cases:
            with self.subTest(host):
                self.assertIs(_is_valid_host(host), expected)

    def test_get_span_name(self):
        cases = [
            # The database index is deliberately absent from the span name.
            ("named operation", ("GET", None), "GET"),
            ("procedure", ("FCALL", "myfunc"), "FCALL myfunc"),
            ("procedure shared by a batch", ("PIPELINE EVALSHA", "abc123"), "PIPELINE EVALSHA abc123"),
            # A command without arguments must still get a usable span name.
            ("empty operation falls back to the system name", ("", None), "valkey"),
        ]
        for name, args, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_span_name(*args), expected)

    def test_get_common_attributes(self):
        instance = SimpleNamespace()
        cases = [
            (
                "required fields only",
                ("GET", None),
                {DB_SYSTEM_NAME: "valkey", DB_OPERATION_NAME: "GET"},
            ),
            (
                "with optional fields",
                ("PIPELINE", "abc123"),
                {
                    DB_SYSTEM_NAME: "valkey",
                    DB_OPERATION_NAME: "PIPELINE",
                    DB_STORED_PROCEDURE_NAME: "abc123",
                },
            ),
        ]
        for name, args, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_common_attributes(instance, *args), expected)

    def test_get_server_attributes(self):
        cases = [
            ("no endpoints", [], {}),
            ("default port", [("one", 6379)], {SERVER_ADDRESS: "one"}),
            ("other port", [("one", 7000)], {SERVER_ADDRESS: "one", SERVER_PORT: 7000}),
            ("port as text", [("one", "7000")], {SERVER_ADDRESS: "one", SERVER_PORT: 7000}),
            ("ipv6", [("::1", 7000)], {SERVER_ADDRESS: "::1", SERVER_PORT: 7000}),
            ("sorted, default ports", [("two", 6379), ("one", 6379)], {SERVER_ADDRESS: "one,two"}),
            ("sorted, one other port", [("two", 7000), ("one", 6379)], {SERVER_ADDRESS: "one:6379,two:7000"}),
            ("ipv6 list", [("one", 7000), ("::1", 7000)], {SERVER_ADDRESS: "[::1]:7000,one:7000"}),
            ("ipv6 list, default ports", [("one", 6379), ("::1", 6379)], {SERVER_ADDRESS: "::1,one"}),
            ("duplicates", [("one", 7000), ("one", 7000)], {SERVER_ADDRESS: "one", SERVER_PORT: 7000}),
            (
                "at most five",
                [(f"node{index}", 7000) for index in range(7)],
                {SERVER_ADDRESS: "node0:7000,node1:7000,node2:7000,node3:7000,node4:7000"},
            ),
            ("one invalid host", [("one", 7000), ("user:password@two", 7000)], {}),
            ("invalid port", [("one", "port")], {}),
        ]
        for name, endpoints, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_server_attributes(endpoints), expected)

    def test_get_connection_attributes(self):
        cases = [
            ("without a connection pool", SimpleNamespace(), {}),
            (
                "tcp",
                SimpleNamespace(
                    connection_pool=SimpleNamespace(connection_kwargs={"host": "localhost", "port": 6379, "db": 0})
                ),
                {DB_NAMESPACE: "0", SERVER_ADDRESS: "localhost", NETWORK_TRANSPORT: "tcp"},
            ),
            (
                "unix socket",
                SimpleNamespace(connection_pool=SimpleNamespace(connection_kwargs={"path": "/tmp/valkey.sock"})),
                {DB_NAMESPACE: "0", SERVER_ADDRESS: "/tmp/valkey.sock", NETWORK_TRANSPORT: "unix"},
            ),
        ]
        for name, instance, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_connection_attributes(instance) | _get_transport_attributes(instance), expected)

    def test_get_network_peer_attributes(self):
        def sync_connection(peername=None, error=None):
            sock = mock.Mock(spec=["getpeername"])
            sock.getpeername.side_effect = error
            sock.getpeername.return_value = peername
            return SimpleNamespace(_sock=sock)

        def async_connection(peername):
            writer = mock.Mock(spec=["get_extra_info"])
            writer.get_extra_info.return_value = peername
            return SimpleNamespace(_sock=None, _writer=writer)

        cases = [
            (
                "sync ipv4",
                sync_connection(("10.1.2.80", 6379)),
                {NETWORK_PEER_ADDRESS: "10.1.2.80", NETWORK_PEER_PORT: 6379},
            ),
            (
                "sync ipv6",
                sync_connection(("::1", 6379, 0, 0)),
                {NETWORK_PEER_ADDRESS: "::1", NETWORK_PEER_PORT: 6379},
            ),
            (
                "async ipv4",
                async_connection(("10.1.2.80", 6379)),
                {NETWORK_PEER_ADDRESS: "10.1.2.80", NETWORK_PEER_PORT: 6379},
            ),
            (
                "unix socket",
                sync_connection("/tmp/valkey.sock"),
                {NETWORK_PEER_ADDRESS: "/tmp/valkey.sock"},
            ),
            ("unnamed unix socket", sync_connection(""), {}),
            ("async not connected", async_connection(None), {}),
            ("not connected", SimpleNamespace(_sock=None, _writer=None), {}),
            ("socket closed", sync_connection(error=OSError("closed")), {}),
            ("mocked connection", mock.Mock(), {}),
        ]
        for name, connection, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_network_peer_attributes(connection), expected)

    def test_get_stored_procedure_name(self):
        cases = [
            ("evalsha", ("EVALSHA", "abc123", 1, "k"), "abc123"),
            ("evalsha_ro", ("EVALSHA_RO", "abc123", 0), "abc123"),
            ("fcall", ("FCALL", "myfunc", 0), "myfunc"),
            ("fcall_ro", ("FCALL_RO", "myfunc", 0), "myfunc"),
            # EVAL carries the script body rather than a name or a sha1 digest.
            ("eval is not a stored procedure", ("EVAL", "return 1", 0), None),
            ("a plain command is not a stored procedure", ("GET", "key"), None),
            ("evalsha without a name", ("EVALSHA",), None),
            ("bytes", (b"FCALL", b"myfunc", 0), "myfunc"),
            ("memoryview", (memoryview(b"FCALL"), memoryview(b"myfunc"), 0), "myfunc"),
            ("inline", ("fcall myfunc 0",), "myfunc"),
            ("not a valid function name", ("FCALL", "key=value", 0), None),
        ]
        for name, args, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_stored_procedure_name(args), expected)

    def test_get_batch_operation_name(self):
        shared = [("GET", "one"), ("GET", "two")]
        mixed = [("SET", "one", 1), ("GET", "two")]

        cases = [
            (
                "pipeline with a shared command",
                SimpleNamespace(transaction=False),
                shared,
                "PIPELINE GET",
            ),
            (
                "text and bytes are the same command",
                SimpleNamespace(transaction=False),
                [("GET", "one"), (b"GET", b"two")],
                "PIPELINE GET",
            ),
            (
                "pipeline with mixed commands",
                SimpleNamespace(transaction=False),
                mixed,
                "PIPELINE",
            ),
            ("empty pipeline", SimpleNamespace(transaction=False), [], "PIPELINE"),
            (
                "transaction with a shared command",
                SimpleNamespace(transaction=True),
                shared,
                "MULTI GET",
            ),
            (
                # The async pipeline stores the flag under a different name.
                "async transaction",
                SimpleNamespace(is_transaction=True),
                mixed,
                "MULTI",
            ),
            (
                "explicit transaction via .multi()",
                SimpleNamespace(explicit_transaction=True),
                mixed,
                "MULTI",
            ),
        ]
        for name, instance, command_stack, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_batch_operation_name(instance, command_stack), expected)

    def test_get_batch_stored_procedure_name(self):
        cases = [
            (
                "shared stored procedure",
                [("EVALSHA", "abc123", 1, "k"), ("EVALSHA", "abc123", 1, "k2")],
                "abc123",
            ),
            (
                "mismatched stored procedures",
                [("EVALSHA", "abc123", 1, "k"), ("EVALSHA", "def456", 1, "k")],
                None,
            ),
            ("no stored procedures", [("GET", "one"), ("SET", "two", "v")], None),
            ("empty command stack", [], None),
        ]
        for name, command_stack, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_batch_stored_procedure_name(command_stack), expected)

    def test_get_batch_query_text(self):
        cases = [
            # Identical query texts collapse to a single entry.
            ("shared query text", [("GET", "one"), ("GET", "two")], "GET ?"),
            (
                "mixed query text",
                [("SET", "one", 1), ("GET", "two")],
                "SET ? ?\nGET ?",
            ),
            ("empty command stack", [], ""),
        ]
        for name, command_stack, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_batch_query_text(command_stack), expected)

    def test_get_batch_query_text_is_trimmed(self):
        # Every command is short, but joining 300 of them is not.
        command_stack = [("SET", "one", 1), ("GET", "two")] * 150
        query_text = _get_batch_query_text(command_stack)
        self.assertEqual(len(query_text), 1000)
        self.assertTrue(query_text.startswith("SET ? ?\nGET ?\n"))
        self.assertTrue(query_text.endswith("..."))

    def test_query_text_limit(self):
        """The text is only built as far as needed, which must not show."""

        def expected(commands):
            texts = [" ".join([command[0], *("?" for _ in command[1:])]) for command in commands]
            text = texts[0] if len(set(texts)) == 1 else "\n".join(texts)
            return text if len(text) <= 1000 else text[:997] + "..."

        cases = [[("MGET", *("key" for _ in range(count)))] for count in (497, 498, 499, 1000, 5000)]
        for length in range(90, 104):
            cases.append([("GET", "key"), *[("HSETNX", "key")] * 110, ("G" * (length - 80), "key")])
            cases.append([("SET", "k", "v"), *[("PING",)] * 198, ("G" * (length - 88),)])
        cases.append([("GET", "key")] * 5000)
        cases.append([("GET", *["key"] * 5000), ("PING",)])
        for commands in cases:
            with self.subTest(commands=len(commands), arguments=len(commands[-1])):
                self.assertEqual(_get_batch_query_text(commands), expected(commands))

    def test_query_text_construction_is_bounded(self):
        with mock.patch(
            "opentelemetry.instrumentation.valkey._pipelines._format_command_args", wraps=_format_command_args
        ) as format_command_args:
            _get_batch_query_text([("SET", "one", 1), *[("GET", "two")] * 10000])
        self.assertLess(format_command_args.call_count, 200)


class TestValkeyMetrics(TestBase):
    def test_get_error_attributes(self):
        cases = [
            (
                "with a status code",
                valkey.ResponseError("WRONGTYPE Operation against a key"),
                {ERROR_TYPE: "valkey.exceptions.ResponseError", DB_RESPONSE_STATUS_CODE: "WRONGTYPE"},
            ),
            (
                "without a status code",
                valkey.ConnectionError("connection refused"),
                {ERROR_TYPE: "valkey.exceptions.ConnectionError"},
            ),
            (
                "a built-in exception of the same name",
                ConnectionError("connection refused"),
                {ERROR_TYPE: "ConnectionError"},
            ),
        ]
        for name, exception, expected in cases:
            with self.subTest(name):
                self.assertEqual(_get_error_attributes(exception), expected)

    def test_create_duration_histogram(self):
        meter = self.meter_provider.get_meter(__name__)

        histogram = _create_duration_histogram(meter)
        histogram.record(0.25, attributes={DB_SYSTEM_NAME: "valkey"})

        metrics = self.get_sorted_metrics()
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0].name, DB_CLIENT_OPERATION_DURATION)
        self.assertEqual(metrics[0].unit, "s")
        self.assertEqual(metrics[0].description, "Duration of database client operations.")
        data_point = list(metrics[0].data.data_points)[0]
        self.assertEqual(dict(data_point.attributes), {DB_SYSTEM_NAME: "valkey"})
        self.assertEqual(data_point.count, 1)
        self.assertEqual(
            list(data_point.explicit_bounds),
            [0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10],
        )
