# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import contextlib
import types
from unittest import mock

import psycopg2

import opentelemetry.instrumentation.psycopg2
from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor
from opentelemetry.sdk import resources
from opentelemetry.semconv._incubating.attributes.db_attributes import (
    DB_NAME,
    DB_STATEMENT,
    DB_SYSTEM,
    DB_USER,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_NAME,
    NET_PEER_PORT,
)
from opentelemetry.semconv.attributes.db_attributes import (
    DB_NAMESPACE,
    DB_QUERY_TEXT,
    DB_SYSTEM_NAME,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.test.test_base import TestBase


@contextlib.contextmanager
def use_semconv_opt_in(sem_conv_mode):
    env_patch = mock.patch.dict(
        "os.environ",
        {OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode},
    )
    _OpenTelemetrySemanticConventionStability._initialized = False
    env_patch.start()
    try:
        yield
    finally:
        env_patch.stop()
        _OpenTelemetrySemanticConventionStability._initialized = False


class MockCursor:
    execute = mock.MagicMock(spec=types.MethodType)
    execute.__name__ = "execute"

    executemany = mock.MagicMock(spec=types.MethodType)
    executemany.__name__ = "executemany"

    callproc = mock.MagicMock(spec=types.MethodType)
    callproc.__name__ = "callproc"

    rowcount = "SomeRowCount"

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self


class MockConnection:
    commit = mock.MagicMock(spec=types.MethodType)
    commit.__name__ = "commit"

    rollback = mock.MagicMock(spec=types.MethodType)
    rollback.__name__ = "rollback"

    def __init__(self, *args, **kwargs):
        self.cursor_factory = kwargs.pop("cursor_factory", None)

    def cursor(self, name=None, cursor_factory=None):
        cursor_factory = cursor_factory or self.cursor_factory
        if cursor_factory:
            return cursor_factory(self)
        return MockCursor()

    def get_dsn_parameters(self):  # pylint: disable=no-self-use
        return {"dbname": "test"}


def mock_connect(dsn=None, connection_factory=None, **kwargs):
    return (connection_factory or MockConnection)(dsn, **kwargs)


class MockConnectionInfo:
    dbname = "test"
    host = "localhost"
    port = 5432
    user = "testuser"


class MockConnectionWithInfo(MockConnection):
    info = MockConnectionInfo()


class TestPostgresqlIntegration(TestBase):  # pylint: disable=too-many-public-methods
    def setUp(self):
        super().setUp()
        self.cursor_mock = mock.patch("opentelemetry.instrumentation.psycopg2.pg_cursor", MockCursor)
        self.pg_connection_mock = mock.patch("opentelemetry.instrumentation.psycopg2.PgConnection", MockConnection)
        self.connection_mock = mock.patch("psycopg2.connect", mock_connect)

        self.cursor_mock.start()
        self.pg_connection_mock.start()
        self.connection_mock.start()

    def tearDown(self):
        super().tearDown()
        self.memory_exporter.clear()
        self.cursor_mock.stop()
        self.pg_connection_mock.stop()
        self.connection_mock.stop()
        with self.disable_logging():
            Psycopg2Instrumentor().uninstrument()

    # pylint: disable=unused-argument
    def test_instrumentor(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")

        cursor = cnx.cursor()

        query = "SELECT * FROM test"
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.psycopg2)

        # check that no spans are generated after uninstrument
        Psycopg2Instrumentor().uninstrument()

        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor()
        query = "SELECT * FROM test"
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    def test_instrumentor_with_cursor_factory_in_cursor_call(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor(cursor_factory=MockCursor)
        cursor.execute("SELECT * FROM test")

        self.assertIsInstance(cursor, MockCursor)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    def test_instrumentor_with_positional_cursor_factory_in_cursor_call(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor(None, MockCursor)
        cursor.execute("SELECT * FROM test")

        self.assertIsInstance(cursor, MockCursor)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    def test_instrumentor_with_custom_connection_factory(self):
        class CustomConnection(MockConnection):
            pass

        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test", connection_factory=CustomConnection)
        cursor = cnx.cursor(cursor_factory=MockCursor)
        cursor.execute("SELECT * FROM test")

        self.assertIsInstance(cnx, CustomConnection)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    def test_callable_factories_are_not_wrapped(self):
        def connection_factory(*args, **kwargs):
            return MockConnection(*args, **kwargs)

        def cursor_factory(*args, **kwargs):
            return MockCursor(*args, **kwargs)

        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test", connection_factory=connection_factory)
        self.assertIs(type(cnx), MockConnection)

        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor(cursor_factory=cursor_factory)
        self.assertIs(type(cursor), MockCursor)

    def test_connection_factory_that_is_not_a_connection_subclass(self):
        class ConnectionProxy:
            def __init__(self, *args, **kwargs):
                self._connection = MockConnection(*args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._connection, name)

        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test", connection_factory=ConnectionProxy)
        self.assertIs(type(cnx), ConnectionProxy)
        cnx.cursor().execute("SELECT * FROM test")

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    def test_positional_connection_factory(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect("dbname=test", MockConnection)
        self.assertIs(type(cnx), MockConnection)
        cnx.cursor().execute("SELECT * FROM test")

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    def test_uninstrument_connection_stops_tracing_cursor_factory_in_cursor_call(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")
        cnx = Psycopg2Instrumentor().uninstrument_connection(cnx)
        cursor = cnx.cursor(cursor_factory=MockCursor)
        cursor.execute("SELECT * FROM test")

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    def test_cursor_factory_in_cursor_call_is_reused_and_not_traced_twice(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")
        first = cnx.cursor(cursor_factory=MockCursor)
        second = cnx.cursor(cursor_factory=MockCursor)
        self.assertIs(type(first), type(second))

        # An already traced factory must not be wrapped again
        cursor = cnx.cursor(cursor_factory=cnx.cursor_factory)
        cursor.execute("SELECT * FROM test")
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    def test_cursor_factory_class_that_is_not_a_cursor_subclass_is_not_wrapped(self):
        class NotACursor:
            def __init__(self, *args, **kwargs):
                pass

        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")
        self.assertIs(type(cnx.cursor(cursor_factory=NotACursor)), NotACursor)
        self.assertIs(type(cnx.cursor(None, NotACursor)), NotACursor)

    def test_cursor_factory_in_cursor_call_uses_tracer_provider_of_reinstrumented_connection(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")
        # Keep the cursors alive, so that their traced classes stay cached
        old = cnx.cursor(cursor_factory=MockCursor)
        old.execute("SELECT * FROM test")
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)
        self.memory_exporter.clear()

        tracer_provider, exporter = self.create_tracer_provider()
        cnx = Psycopg2Instrumentor().uninstrument_connection(cnx)
        cnx = Psycopg2Instrumentor().instrument_connection(cnx, tracer_provider=tracer_provider)
        first = cnx.cursor(cursor_factory=MockCursor)
        first.execute("SELECT * FROM test")
        second = cnx.cursor(cursor_factory=MockCursor)
        second.execute("SELECT * FROM test")

        self.assertIs(type(first), type(second))
        self.assertIsNot(type(first), type(old))
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
        self.assertEqual(len(exporter.get_finished_spans()), 2)

    def test_span_name(self):
        Psycopg2Instrumentor().instrument()

        cnx = psycopg2.connect(database="test")

        cursor = cnx.cursor()

        cursor.execute("Test query", ("param1Value", False))
        cursor.execute(
            """multi
        line
        query"""
        )
        cursor.execute("tab\tseparated query")
        cursor.execute("/* leading comment */ query")
        cursor.execute("/* leading comment */ query /* trailing comment */")
        cursor.execute("query /* trailing comment */")
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 6)
        self.assertEqual(spans_list[0].name, "Test")
        self.assertEqual(spans_list[1].name, "multi")
        self.assertEqual(spans_list[2].name, "tab")
        self.assertEqual(spans_list[3].name, "query")
        self.assertEqual(spans_list[4].name, "query")
        self.assertEqual(spans_list[5].name, "query")

    def test_span_name_comment_or_whitespace_only(self):
        # Regression: a comment-only or whitespace-only statement is truthy but has
        # no tokens after leading-comment stripping; get_operation_name must not
        # raise IndexError.
        Psycopg2Instrumentor().instrument()
        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor()
        cursor.execute("/* comment only */")
        cursor.execute("   ")
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 2)
        # No tokens survive comment/whitespace stripping, so operation_name is
        # empty and the span name falls back to the db vendor.
        self.assertEqual(spans_list[0].name, "postgresql")
        self.assertEqual(spans_list[1].name, "postgresql")

    # pylint: disable=unused-argument
    def test_not_recording(self):
        mock_tracer = mock.Mock()
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_span.return_value = mock_span
        Psycopg2Instrumentor().instrument()
        with mock.patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            cnx = psycopg2.connect(database="test")
            cursor = cnx.cursor()
            query = "SELECT * FROM test"
            cursor.execute(query)
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

        Psycopg2Instrumentor().uninstrument()

    # pylint: disable=unused-argument
    def test_custom_tracer_provider(self):
        resource = resources.Resource.create({})
        result = self.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result

        Psycopg2Instrumentor().instrument(tracer_provider=tracer_provider)

        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor()
        query = "SELECT * FROM test"
        cursor.execute(query)

        spans_list = exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]

        self.assertIs(span.resource, resource)

    # pylint: disable=unused-argument
    def test_instrument_connection(self):
        cnx = psycopg2.connect(database="test")
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

        cnx = Psycopg2Instrumentor().instrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    # pylint: disable=unused-argument
    def test_instrument_connection_with_instrument(self):
        cnx = psycopg2.connect(database="test")
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

        Psycopg2Instrumentor().instrument()
        cnx = Psycopg2Instrumentor().instrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    # pylint: disable=unused-argument
    def test_instrument_connection_is_idempotent(self):
        cnx = psycopg2.connect(database="test")
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

        instrumentor = Psycopg2Instrumentor()
        cnx = instrumentor.instrument_connection(cnx)
        cnx = instrumentor.instrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    def test_instrument_connection_with_custom_cursor_factory_instrument_then_uninstrument(
        self,
    ):
        instrumentor = Psycopg2Instrumentor()
        cnx = psycopg2.connect(database="test", cursor_factory=MockCursor)
        query = "SELECT * FROM test"

        self.assertIs(cnx.cursor_factory, MockCursor)

        cnx = instrumentor.instrument_connection(cnx)
        self.assertIsNot(cnx.cursor_factory, MockCursor)

        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = instrumentor.uninstrument_connection(cnx)
        self.assertIs(cnx.cursor_factory, MockCursor)

        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    def test_uninstrument_connection_is_idempotent(self):
        instrumentor = Psycopg2Instrumentor()
        cnx = psycopg2.connect(database="test")
        query = "SELECT * FROM test"

        cnx = instrumentor.instrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = instrumentor.uninstrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = instrumentor.uninstrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    def test_instrument_connection_reinstrument_after_uninstrument(self):
        instrumentor = Psycopg2Instrumentor()
        cnx = psycopg2.connect(database="test")
        query = "SELECT * FROM test"

        cnx = instrumentor.instrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = instrumentor.uninstrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = instrumentor.instrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 2)

    # pylint: disable=unused-argument
    def test_uninstrument_connection_with_instrument(self):
        Psycopg2Instrumentor().instrument()
        cnx = psycopg2.connect(database="test")
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = Psycopg2Instrumentor().uninstrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    # pylint: disable=unused-argument
    def test_uninstrument_connection_with_instrument_connection(self):
        cnx = psycopg2.connect(database="test")
        Psycopg2Instrumentor().instrument_connection(cnx)
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

        cnx = Psycopg2Instrumentor().uninstrument_connection(cnx)
        cursor = cnx.cursor()
        cursor.execute(query)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)

    @mock.patch("opentelemetry.instrumentation.dbapi.wrap_connect")
    def test_sqlcommenter_enabled(self, event_mocked):
        cnx = psycopg2.connect(database="test")
        Psycopg2Instrumentor().instrument(enable_commenter=True)
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)
        kwargs = event_mocked.call_args[1]
        self.assertEqual(kwargs["enable_commenter"], True)

    def test_sqlcommenter_enabled_instrument_connection_defaults(self):
        with (
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.__version__",
                "foobar",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.__libpq_version__",
                "foobaz",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.threadsafety",
                "123",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.apilevel",
                "123",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.paramstyle",
                "test",
            ),
        ):
            cnx = psycopg2.connect(database="test")
            cnx = Psycopg2Instrumentor().instrument_connection(
                cnx,
                enable_commenter=True,
            )
            query = "Select 1"
            cursor = cnx.cursor()
            cursor.execute(query)
            spans_list = self.memory_exporter.get_finished_spans()
            span = spans_list[0]
            span_id = format(span.get_span_context().span_id, "016x")
            trace_id = format(span.get_span_context().trace_id, "032x")
            trace_flags = int(span.get_span_context().trace_flags)
            self.assertEqual(
                MockCursor.execute.call_args[0][0],
                f"Select 1 /*db_driver='psycopg2%%3Afoobar',dbapi_level='123',dbapi_threadsafety='123',driver_paramstyle='test',libpq_version='foobaz',traceparent='00-{trace_id}-{span_id}-{trace_flags:02x}'*/",
            )
            self.assertEqual(
                span.attributes[DB_STATEMENT],
                "Select 1",
            )

    def test_sqlcommenter_enabled_instrument_connection_stmt_enabled(self):
        with (
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.__version__",
                "foobar",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.__libpq_version__",
                "foobaz",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.threadsafety",
                "123",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.apilevel",
                "123",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.paramstyle",
                "test",
            ),
        ):
            cnx = psycopg2.connect(database="test")
            cnx = Psycopg2Instrumentor().instrument_connection(
                cnx,
                enable_commenter=True,
                enable_attribute_commenter=True,
            )
            query = "Select 1"
            cursor = cnx.cursor()
            cursor.execute(query)
            spans_list = self.memory_exporter.get_finished_spans()
            span = spans_list[0]
            span_id = format(span.get_span_context().span_id, "016x")
            trace_id = format(span.get_span_context().trace_id, "032x")
            trace_flags = int(span.get_span_context().trace_flags)
            self.assertEqual(
                MockCursor.execute.call_args[0][0],
                f"Select 1 /*db_driver='psycopg2%%3Afoobar',dbapi_level='123',dbapi_threadsafety='123',driver_paramstyle='test',libpq_version='foobaz',traceparent='00-{trace_id}-{span_id}-{trace_flags:02x}'*/",
            )
            self.assertEqual(
                span.attributes[DB_STATEMENT],
                f"Select 1 /*db_driver='psycopg2%%3Afoobar',dbapi_level='123',dbapi_threadsafety='123',driver_paramstyle='test',libpq_version='foobaz',traceparent='00-{trace_id}-{span_id}-{trace_flags:02x}'*/",
            )

    def test_sqlcommenter_enabled_instrument_connection_with_options(self):
        with (
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.__version__",
                "foobar",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.__libpq_version__",
                "foobaz",
            ),
            mock.patch(
                "opentelemetry.instrumentation.psycopg2.psycopg2.threadsafety",
                "123",
            ),
        ):
            cnx = psycopg2.connect(database="test")
            cnx = Psycopg2Instrumentor().instrument_connection(
                cnx,
                enable_commenter=True,
                commenter_options={
                    "dbapi_level": False,
                    "dbapi_threadsafety": True,
                    "driver_paramstyle": False,
                    "foo": "ignored",
                },
            )
            query = "Select 1"
            cursor = cnx.cursor()
            cursor.execute(query)
            spans_list = self.memory_exporter.get_finished_spans()
            span = spans_list[0]
            span_id = format(span.get_span_context().span_id, "016x")
            trace_id = format(span.get_span_context().trace_id, "032x")
            trace_flags = int(span.get_span_context().trace_flags)
            self.assertEqual(
                MockCursor.execute.call_args[0][0],
                f"Select 1 /*db_driver='psycopg2%%3Afoobar',dbapi_threadsafety='123',libpq_version='foobaz',traceparent='00-{trace_id}-{span_id}-{trace_flags:02x}'*/",
            )
            self.assertEqual(
                span.attributes[DB_STATEMENT],
                "Select 1",
            )

    @mock.patch("opentelemetry.instrumentation.dbapi.wrap_connect")
    def test_sqlcommenter_disabled(self, event_mocked):
        cnx = psycopg2.connect(database="test")
        Psycopg2Instrumentor().instrument()
        query = "SELECT * FROM test"
        cursor = cnx.cursor()
        cursor.execute(query)
        kwargs = event_mocked.call_args[1]
        self.assertEqual(kwargs["enable_commenter"], False)

    def test_sqlcommenter_disabled_default_instrument_connection(self):
        cnx = psycopg2.connect(database="test")
        cnx = Psycopg2Instrumentor().instrument_connection(
            cnx,
        )
        query = "Select 1"
        cursor = cnx.cursor()
        cursor.execute(query)
        self.assertEqual(
            MockCursor.execute.call_args[0][0],
            "Select 1",
        )
        spans_list = self.memory_exporter.get_finished_spans()
        span = spans_list[0]
        self.assertEqual(
            span.attributes[DB_STATEMENT],
            "Select 1",
        )

    def test_sqlcommenter_disabled_explicit_instrument_connection(self):
        cnx = psycopg2.connect(database="test")
        cnx = Psycopg2Instrumentor().instrument_connection(
            cnx,
            enable_commenter=False,
        )
        query = "Select 1"
        cursor = cnx.cursor()
        cursor.execute(query)
        self.assertEqual(
            MockCursor.execute.call_args[0][0],
            "Select 1",
        )
        spans_list = self.memory_exporter.get_finished_spans()
        span = spans_list[0]
        self.assertEqual(
            span.attributes[DB_STATEMENT],
            "Select 1",
        )

    def test_no_op_tracer_provider(self):
        Psycopg2Instrumentor().instrument(tracer_provider=trace.NoOpTracerProvider())
        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor()
        query = "SELECT * FROM test"
        cursor.execute(query)
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    def test_span_capture_params_deactivated_by_default(self):
        Psycopg2Instrumentor().instrument()
        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor()
        query = "SELECT * FROM test WHERE id = %s AND name = %s"
        cursor.execute(query, (42, "John Doe"))
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertNotIn("db.statement.parameters", spans_list[0].attributes)

    def test_span_capture_params_activated(self):
        Psycopg2Instrumentor().instrument(capture_parameters=True)
        cnx = psycopg2.connect(database="test")
        cursor = cnx.cursor()
        query = "SELECT * FROM test WHERE id = %s AND name = %s"
        cursor.execute(query, (42, "John Doe"))
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(
            spans_list[0].attributes["db.statement.parameters"],
            "(42, 'John Doe')",
        )

    def test_semconv_stable(self):
        """database,http opt-in emits only stable attributes."""
        with (
            use_semconv_opt_in("database,http"),
            mock.patch("psycopg2.connect", MockConnectionWithInfo),
        ):
            Psycopg2Instrumentor().instrument()

            cnx = psycopg2.connect(database="test")
            cursor = cnx.cursor()
            cursor.execute("SELECT * FROM test")

            spans_list = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans_list), 1)
            span = spans_list[0]

            self.assertEqual(span.attributes[DB_SYSTEM_NAME], "postgresql")
            self.assertEqual(span.attributes[DB_NAMESPACE], "test")
            self.assertEqual(span.attributes[DB_QUERY_TEXT], "SELECT * FROM test")
            self.assertEqual(span.attributes[SERVER_ADDRESS], "localhost")
            self.assertEqual(span.attributes[SERVER_PORT], 5432)
            self.assertNotIn(DB_SYSTEM, span.attributes)
            self.assertNotIn(DB_NAME, span.attributes)
            self.assertNotIn(DB_STATEMENT, span.attributes)
            self.assertNotIn(DB_USER, span.attributes)
            self.assertNotIn(NET_PEER_NAME, span.attributes)
            self.assertNotIn(NET_PEER_PORT, span.attributes)

    def test_semconv_dup(self):
        """database/dup,http/dup opt-in emits both legacy and stable attributes."""
        with (
            use_semconv_opt_in("database/dup,http/dup"),
            mock.patch("psycopg2.connect", MockConnectionWithInfo),
        ):
            Psycopg2Instrumentor().instrument()

            cnx = psycopg2.connect(database="test")
            cursor = cnx.cursor()
            cursor.execute("SELECT * FROM test")

            spans_list = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans_list), 1)
            span = spans_list[0]

            self.assertEqual(span.attributes[DB_SYSTEM], "postgresql")
            self.assertEqual(span.attributes[DB_SYSTEM_NAME], "postgresql")
            self.assertEqual(span.attributes[DB_NAME], "test")
            self.assertEqual(span.attributes[DB_NAMESPACE], "test")
            self.assertEqual(span.attributes[DB_STATEMENT], "SELECT * FROM test")
            self.assertEqual(span.attributes[DB_QUERY_TEXT], "SELECT * FROM test")
            self.assertEqual(span.attributes[DB_USER], "testuser")
            self.assertEqual(span.attributes[NET_PEER_NAME], "localhost")
            self.assertEqual(span.attributes[NET_PEER_PORT], 5432)
            self.assertEqual(span.attributes[SERVER_ADDRESS], "localhost")
            self.assertEqual(span.attributes[SERVER_PORT], 5432)
