# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import logging
import os
import threading
import unittest
from unittest.mock import Mock, patch

from typing_extensions import Never

from opentelemetry._logs import NoOpLoggerProvider, SeverityNumber
from opentelemetry._logs import get_logger as APIGetLogger
from opentelemetry.attributes import BoundedAttributes
from opentelemetry.instrumentation.logging import LoggingInstrumentor, _get_log_level
from opentelemetry.instrumentation.logging.handler import (
    _TRACE_CONTEXT_ATTRS,
    LoggingHandler,
    _setup_logging_handler,
)
from opentelemetry.sdk import trace
from opentelemetry.sdk._logs import (
    LoggerProvider,
    LogRecordProcessor,
    ReadableLogRecord,
)
from opentelemetry.sdk.environment_variables import OTEL_ATTRIBUTE_COUNT_LIMIT
from opentelemetry.semconv.attributes import (
    code_attributes,
    exception_attributes,
)
from opentelemetry.trace import (
    INVALID_SPAN_CONTEXT,
    set_span_in_context,
)


class MutatingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.my_special_attr = "my-special-attr-value"
        return super().format(record)


def _make_record(name: str, msg: str = "test message") -> logging.LogRecord:
    return logging.LogRecord(
        name=name,
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=(),
        exc_info=None,
    )


# pylint: disable=too-many-public-methods
class TestLoggingHandler(unittest.TestCase):
    def test_handler_default_log_level(self):
        processor, logger, handler = set_up_test_logging(logging.NOTSET)

        # Make sure debug messages are ignored by default
        logger.debug("Debug message")
        assert processor.emit_count() == 0

        # Assert emit gets called for warning message
        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message")
        self.assertEqual(processor.emit_count(), 1)

        logger.removeHandler(handler)

    def test_handler_custom_log_level(self):
        processor, logger, handler = set_up_test_logging(logging.ERROR)

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message test custom log level")
        # Make sure any log with level < ERROR is ignored
        assert processor.emit_count() == 0

        with self.assertLogs(level=logging.ERROR):
            logger.error("Mumbai, we have a major problem")
        with self.assertLogs(level=logging.CRITICAL):
            logger.critical("No Time For Caution")
        self.assertEqual(processor.emit_count(), 2)

        logger.removeHandler(handler)

    # pylint: disable=protected-access
    def test_log_record_emit_noop(self):
        noop_logger_provider = NoOpLoggerProvider()
        logger_mock = APIGetLogger(__name__, logger_provider=noop_logger_provider)
        logger = logging.getLogger(__name__)
        handler_mock = Mock(spec=LoggingHandler)
        handler_mock._logger = logger_mock
        handler_mock.level = logging.WARNING
        logger.addHandler(handler_mock)
        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message")

        logger.removeHandler(handler_mock)

    def test_log_flush_noop(self):
        no_op_logger_provider = NoOpLoggerProvider()

        logger = logging.getLogger("foo")
        handler = LoggingHandler(level=logging.NOTSET, logger_provider=no_op_logger_provider)
        logger.addHandler(handler)

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message")

        # the LoggingHandler flush method will call the force_flush method of LoggerProvider in
        # a separate thread if present. NoOpLoggerProvider is not supposed to have that
        with patch("opentelemetry.instrumentation.logging.handler.threading") as threading_mock:
            logger.handlers[0].flush()

        threading_mock.Thread.assert_not_called()

        logger.removeHandler(handler)

    def test_log_record_no_span_context(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        # Assert emit gets called for warning message
        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message")

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertEqual(record.log_record.trace_id, INVALID_SPAN_CONTEXT.trace_id)
        self.assertEqual(record.log_record.span_id, INVALID_SPAN_CONTEXT.span_id)
        self.assertEqual(
            record.log_record.trace_flags,
            INVALID_SPAN_CONTEXT.trace_flags,
        )

        logger.removeHandler(handler)

    def test_log_record_observed_timestamp(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message")

        record = processor.get_log_record(0)
        self.assertIsNotNone(record.log_record.observed_timestamp)

        logger.removeHandler(handler)

    def test_log_record_user_attributes(self):
        """Attributes can be injected into logs by adding them to the ReadWriteLogRecord"""
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        # Assert emit gets called for warning message
        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message", extra={"http.status_code": 200})

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertEqual(len(record.log_record.attributes), 1)
        self.assertEqual(record.log_record.attributes["http.status_code"], 200)
        self.assertTrue(isinstance(record.log_record.attributes, BoundedAttributes))

        logger.removeHandler(handler)

    def test_log_record_with_code_attributes(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING, log_code_attributes=True)

        # Assert emit gets called for warning message
        with self.assertLogs(level=logging.WARNING):
            logger.warning("Warning message", extra={"http.status_code": 200})

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertEqual(len(record.log_record.attributes), 4)
        self.assertEqual(record.log_record.attributes["http.status_code"], 200)
        self.assertTrue(record.log_record.attributes[code_attributes.CODE_FILE_PATH].endswith("test_handler.py"))
        self.assertEqual(
            record.log_record.attributes[code_attributes.CODE_FUNCTION_NAME],
            "test_log_record_with_code_attributes",
        )
        # The line of the log statement is not a constant (changing tests may change that),
        # so only check that the attribute is present.
        self.assertTrue(code_attributes.CODE_LINE_NUMBER in record.log_record.attributes)
        self.assertTrue(isinstance(record.log_record.attributes, BoundedAttributes))

        logger.removeHandler(handler)

    def test_log_record_exception(self):
        """Exception information will be included in attributes"""
        processor, logger, handler = set_up_test_logging(logging.ERROR)

        try:
            raise ZeroDivisionError("division by zero")
        except ZeroDivisionError:
            with self.assertLogs(level=logging.ERROR):
                logger.exception("Zero Division Error")

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertTrue(isinstance(record.log_record.body, str))
        self.assertEqual(record.log_record.body, "Zero Division Error")
        self.assertEqual(
            record.log_record.attributes[exception_attributes.EXCEPTION_TYPE],
            ZeroDivisionError.__name__,
        )
        self.assertEqual(
            record.log_record.attributes[exception_attributes.EXCEPTION_MESSAGE],
            "division by zero",
        )
        stack_trace = record.log_record.attributes[exception_attributes.EXCEPTION_STACKTRACE]
        self.assertIsInstance(stack_trace, str)
        self.assertTrue("Traceback" in stack_trace)
        self.assertTrue("ZeroDivisionError" in stack_trace)
        self.assertTrue("division by zero" in stack_trace)
        self.assertTrue(__file__ in stack_trace)

        logger.removeHandler(handler)

    def test_log_record_exception_message_uses_str_of_exception(self):
        """exception.message is str(exception), as Span.record_exception exports"""
        for exc, expected in (
            (OSError(2, "No such file or directory"), "[Errno 2] No such file or directory"),
            (ValueError("bad value", 42), "('bad value', 42)"),
        ):
            with self.subTest(exception=repr(exc)):
                processor, logger, handler = set_up_test_logging(logging.ERROR)
                try:
                    raise exc
                except type(exc):
                    with self.assertLogs(level=logging.ERROR):
                        logger.exception("failed")

                record = processor.get_log_record(0)
                self.assertEqual(
                    record.log_record.attributes[exception_attributes.EXCEPTION_MESSAGE],
                    expected,
                )
                logger.removeHandler(handler)

    def test_log_record_recursive_exception(self):
        """Exception information will be included in attributes even though it is recursive"""
        processor, logger, handler = set_up_test_logging(logging.ERROR)

        try:
            raise ZeroDivisionError(ZeroDivisionError(ZeroDivisionError("division by zero")))
        except ZeroDivisionError:
            with self.assertLogs(level=logging.ERROR):
                logger.exception("Zero Division Error")

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertEqual(record.log_record.body, "Zero Division Error")
        self.assertEqual(
            record.log_record.attributes[exception_attributes.EXCEPTION_TYPE],
            ZeroDivisionError.__name__,
        )
        self.assertEqual(
            record.log_record.attributes[exception_attributes.EXCEPTION_MESSAGE],
            "division by zero",
        )
        stack_trace = record.log_record.attributes[exception_attributes.EXCEPTION_STACKTRACE]
        self.assertIsInstance(stack_trace, str)
        self.assertTrue("Traceback" in stack_trace)
        self.assertTrue("ZeroDivisionError" in stack_trace)
        self.assertTrue("division by zero" in stack_trace)
        self.assertTrue(__file__ in stack_trace)

        logger.removeHandler(handler)

    def test_log_exc_info_false(self):
        """Exception information will not be included in attributes"""
        processor, logger, handler = set_up_test_logging(logging.NOTSET)

        try:
            raise ZeroDivisionError("division by zero")
        except ZeroDivisionError:
            with self.assertLogs(level=logging.ERROR):
                logger.error("Zero Division Error", exc_info=False)

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertEqual(record.log_record.body, "Zero Division Error")
        self.assertNotIn(
            exception_attributes.EXCEPTION_TYPE,
            record.log_record.attributes,
        )
        self.assertNotIn(
            exception_attributes.EXCEPTION_MESSAGE,
            record.log_record.attributes,
        )
        self.assertNotIn(
            exception_attributes.EXCEPTION_STACKTRACE,
            record.log_record.attributes,
        )

        logger.removeHandler(handler)

    def test_log_record_exception_with_object_payload(self):
        processor, logger, handler = set_up_test_logging(logging.ERROR)

        class CustomException(Exception):
            def __str__(self):
                return "CustomException stringified"

        try:
            raise CustomException("CustomException message")
        except CustomException as exception:
            with self.assertLogs(level=logging.ERROR):
                logger.exception(exception)

        record = processor.get_log_record(0)

        self.assertIsNotNone(record)
        self.assertTrue(isinstance(record.log_record.body, str))
        self.assertEqual(record.log_record.body, "CustomException stringified")
        self.assertEqual(
            record.log_record.attributes[exception_attributes.EXCEPTION_TYPE],
            CustomException.__name__,
        )
        self.assertEqual(
            record.log_record.attributes[exception_attributes.EXCEPTION_MESSAGE],
            "CustomException stringified",
        )
        stack_trace = record.log_record.attributes[exception_attributes.EXCEPTION_STACKTRACE]
        self.assertIsInstance(stack_trace, str)
        self.assertTrue("Traceback" in stack_trace)
        self.assertTrue("CustomException" in stack_trace)
        self.assertTrue(__file__ in stack_trace)

        logger.removeHandler(handler)

    def test_log_record_trace_correlation(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        tracer = trace.TracerProvider().get_tracer(__name__)
        with tracer.start_as_current_span("test") as span:
            mock_context = set_span_in_context(span)

            with patch(
                "opentelemetry.instrumentation.logging.handler.get_current",
                return_value=mock_context,
            ):
                with self.assertLogs(level=logging.CRITICAL):
                    logger.critical("Critical message within span")

                record = processor.get_log_record(0)

                self.assertEqual(
                    record.log_record.body,
                    "Critical message within span",
                )
                self.assertEqual(record.log_record.severity_text, "FATAL")
                self.assertEqual(
                    record.log_record.severity_number,
                    SeverityNumber.FATAL,
                )
                self.assertEqual(record.log_record.context, mock_context)
                span_context = span.get_span_context()
                self.assertEqual(record.log_record.trace_id, span_context.trace_id)
                self.assertEqual(record.log_record.span_id, span_context.span_id)
                self.assertEqual(
                    record.log_record.trace_flags,
                    span_context.trace_flags,
                )

        logger.removeHandler(handler)

    def test_log_record_trace_correlation_deprecated(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        tracer = trace.TracerProvider().get_tracer(__name__)
        with tracer.start_as_current_span("test") as span:
            with self.assertLogs(level=logging.CRITICAL):
                logger.critical("Critical message within span")

            record = processor.get_log_record(0)

            self.assertEqual(record.log_record.body, "Critical message within span")
            self.assertEqual(record.log_record.severity_text, "FATAL")
            self.assertEqual(record.log_record.severity_number, SeverityNumber.FATAL)
            span_context = span.get_span_context()
            self.assertEqual(record.log_record.trace_id, span_context.trace_id)
            self.assertEqual(record.log_record.span_id, span_context.span_id)
            self.assertEqual(record.log_record.trace_flags, span_context.trace_flags)

        logger.removeHandler(handler)

    def test_warning_without_formatter(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING)
        logger.warning("Test message")

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.body, "Test message")

        logger.removeHandler(handler)

    def test_exception_without_formatter(self):
        processor, logger, handler = set_up_test_logging(logging.WARNING)
        logger.exception("Test exception")

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.body, "Test exception")

        logger.removeHandler(handler)

    def test_warning_with_formatter(self):
        processor, logger, handler = set_up_test_logging(
            logging.WARNING,
            formatter=logging.Formatter("%(name)s - %(levelname)s - %(message)s"),
        )
        logger.warning("Test message")

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.body, "foo - WARNING - Test message")

        logger.removeHandler(handler)

    def test_formatter_added_attributes_are_exported(self):
        processor, logger, handler = set_up_test_logging(
            logging.WARNING,
            formatter=MutatingFormatter("%(message)s"),
        )
        logger.warning("Test message")

        record = processor.get_log_record(0)
        logger.removeHandler(handler)
        self.assertEqual(
            record.log_record.attributes.get("my_special_attr"),
            "my-special-attr-value",
        )

    def test_log_body_is_always_string_with_formatter(self):
        processor, logger, handler = set_up_test_logging(
            logging.WARNING,
            formatter=logging.Formatter("%(name)s - %(levelname)s - %(message)s"),
        )
        logger.warning(["something", "of", "note"])

        record = processor.get_log_record(0)
        self.assertIsInstance(record.log_record.body, str)

        logger.removeHandler(handler)

    def test_simple_log_record_processor_custom_single_obj(self):
        """
        Tests that logging a single non-string object uses getMessage
        """
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        # NOTE: the behaviour of `record.getMessage` is detailed in the
        # `logging.Logger.debug` documentation:
        # > The msg is the message format string, and the args are the arguments
        # > which are merged into msg using the string formatting operator. [...]
        # > No % formatting operation is performed on msg when no args are supplied.

        # This test uses the presence of '%s' in the first arg to determine if
        # formatting was applied

        # string msg with no args - getMessage bypasses formatting and sets the string directly
        logger.warning("a string with a percent-s: %s")  # pylint: disable=logging-too-few-args

        # string msg with args - getMessage formats args into the msg
        logger.warning("a string with a percent-s: %s", "and arg")
        # non-string msg with args - getMessage stringifies msg and formats args into it
        logger.warning(["a non-string with a percent-s", "%s"], "and arg")
        # non-string msg with no args - getMessage stringifies the object and bypasses formatting
        logger.warning(["a non-string with a percent-s", "%s"])

        logger.removeHandler(handler)

        assert processor.emit_count() == 4
        expected = [
            ("a string with a percent-s: %s"),
            ("a string with a percent-s: and arg"),
            ("['a non-string with a percent-s', 'and arg']"),
            ("['a non-string with a percent-s', '%s']"),
        ]
        for index, msg in enumerate(expected):
            record = processor.get_log_record(index)
            self.assertEqual(record.log_record.body, msg)

    @patch.dict(os.environ, {"OTEL_SDK_DISABLED": "true"})
    def test_handler_root_logger_with_disabled_sdk_does_not_go_into_recursion_error(
        self,
    ):
        processor, logger, handler = set_up_test_logging(logging.NOTSET, root_logger=True)
        logger.warning("hello")

        self.assertEqual(processor.emit_count(), 0)

        logger.removeHandler(handler)

    @patch.dict(os.environ, {OTEL_ATTRIBUTE_COUNT_LIMIT: "3"})
    def test_otel_attribute_count_limit_respected_in_logging_handler(self):
        """Test that OTEL_ATTRIBUTE_COUNT_LIMIT is properly respected by LoggingHandler."""
        # Create a new LoggerProvider within the patched environment
        # This will create LogRecordLimits() that reads from the environment variable
        logger_provider = LoggerProvider()
        processor = FakeProcessor()
        logger_provider.add_log_record_processor(processor)
        logger = logging.getLogger("env_test")
        handler = LoggingHandler(level=logging.WARNING, logger_provider=logger_provider)
        logger.addHandler(handler)

        # Create a log record with many extra attributes
        extra_attrs = {f"custom_attr_{i}": f"value_{i}" for i in range(10)}

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Test message with many attributes", extra=extra_attrs)

        record = processor.get_log_record(0)

        # With OTEL_ATTRIBUTE_COUNT_LIMIT=3, should have exactly 3 attributes
        total_attrs = len(record.log_record.attributes)
        self.assertEqual(
            total_attrs,
            3,
            f"Should have exactly 3 attributes due to limit, got {total_attrs}",
        )

        # Should have 7 dropped attributes (10 custom - 3 kept = 7 dropped)
        self.assertEqual(
            record.dropped_attributes,
            7,
            f"Should have 7 dropped attributes, got {record.dropped_attributes}",
        )

        logger.removeHandler(handler)

    @patch.dict(os.environ, {OTEL_ATTRIBUTE_COUNT_LIMIT: "5"})
    def test_otel_attribute_count_limit_includes_code_attributes(self):
        """Test that OTEL_ATTRIBUTE_COUNT_LIMIT applies to all attributes including code attributes."""
        # Create a new LoggerProvider within the patched environment
        # This will create LogRecordLimits() that reads from the environment variable
        logger_provider = LoggerProvider()
        processor = FakeProcessor()
        logger_provider.add_log_record_processor(processor)
        logger = logging.getLogger("env_test_2")
        handler = LoggingHandler(level=logging.WARNING, logger_provider=logger_provider)
        logger.addHandler(handler)

        # Create a log record with some extra attributes
        extra_attrs = {f"user_attr_{i}": f"value_{i}" for i in range(8)}

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Test message", extra=extra_attrs)

        record = processor.get_log_record(0)

        # With OTEL_ATTRIBUTE_COUNT_LIMIT=5, should have exactly 5 attributes
        total_attrs = len(record.log_record.attributes)
        self.assertEqual(
            total_attrs,
            5,
            f"Should have exactly 5 attributes due to limit, got {total_attrs}",
        )

        # Should have 3 dropped attributes (8 user - 5 kept = 3 dropped)
        self.assertEqual(
            record.dropped_attributes,
            3,
            f"Should have 3 dropped attributes, got {record.dropped_attributes}",
        )

        logger.removeHandler(handler)

    @patch("opentelemetry.instrumentation.logging.handler.get_logger")
    def test_scope_attributes_passed_to_get_logger(self, mock_get_logger):
        """scope_attributes are forwarded to get_logger on every emit."""
        mock_get_logger.return_value = Mock()
        scope_attrs = {
            "service.name": "test-service",
            "deployment.environment": "prod",
        }
        logger_provider = LoggerProvider()
        logger = logging.getLogger("test_scope_attrs_passed")
        handler = LoggingHandler(
            level=logging.WARNING,
            logger_provider=logger_provider,
            scope_attributes=scope_attrs,
        )
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        logger.warning("Test scope attributes")

        mock_get_logger.assert_called_once()
        _, call_kwargs = mock_get_logger.call_args
        self.assertEqual(call_kwargs.get("attributes"), scope_attrs)

    def test_scope_attributes_appear_on_instrumentation_scope(self):
        """scope_attributes end up on the instrumentation scope of emitted records."""
        scope_attrs = {"service.name": "test-service"}
        processor, logger, handler = set_up_test_logging(logging.WARNING, scope_attributes=scope_attrs)
        self.addCleanup(logger.removeHandler, handler)

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Test instrumentation scope")

        record = processor.get_log_record(0)
        self.assertIsNotNone(record.instrumentation_scope)
        self.assertEqual(
            record.instrumentation_scope.attributes["service.name"],
            "test-service",
        )

    @patch("opentelemetry.instrumentation.logging.handler.get_logger")
    def test_scope_attributes_none_by_default(self, mock_get_logger):
        """Without scope_attributes, get_logger is called with attributes=None."""
        mock_get_logger.return_value = Mock()
        logger_provider = LoggerProvider()
        logger = logging.getLogger("test_scope_attrs_none")
        handler = LoggingHandler(
            level=logging.WARNING,
            logger_provider=logger_provider,
        )
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)

        logger.warning("Test no scope attributes")

        mock_get_logger.assert_called_once()
        _, call_kwargs = mock_get_logger.call_args
        self.assertIsNone(call_kwargs.get("attributes"))

    @staticmethod
    @patch("opentelemetry.instrumentation.logging.handler.get_logger")
    def test_logger_cache_reuses_logger_for_same_record_name(mock_get_logger):
        mock_get_logger.return_value = Mock()
        handler = LoggingHandler(level=logging.NOTSET, logger_provider=LoggerProvider())

        handler.emit(_make_record("same.name"))
        handler.emit(_make_record("same.name"))
        handler.emit(_make_record("same.name"))

        mock_get_logger.assert_called_once()

    @patch("opentelemetry.instrumentation.logging.handler.get_logger")
    def test_logger_cache_misses_for_different_record_names(self, mock_get_logger):
        mock_get_logger.return_value = Mock()
        handler = LoggingHandler(level=logging.NOTSET, logger_provider=LoggerProvider())

        handler.emit(_make_record("name.a"))
        handler.emit(_make_record("name.b"))

        self.assertEqual(mock_get_logger.call_count, 2)

    @patch("opentelemetry.instrumentation.logging.handler.get_logger")
    def test_logger_cache_evicts_least_recently_used_entry(self, mock_get_logger):
        mock_get_logger.return_value = Mock()
        handler = LoggingHandler(level=logging.NOTSET, logger_provider=LoggerProvider())

        for index in range(128):
            handler.emit(_make_record(f"logger.{index}"))
        mock_get_logger.reset_mock()

        handler.emit(_make_record("logger.0"))
        self.assertEqual(mock_get_logger.call_count, 0)

        handler.emit(_make_record("logger.128"))
        mock_get_logger.reset_mock()

        handler.emit(_make_record("logger.1"))
        mock_get_logger.assert_called_once()
        mock_get_logger.reset_mock()

        handler.emit(_make_record("logger.0"))
        mock_get_logger.assert_not_called()

    @patch("opentelemetry.instrumentation.logging.handler.get_logger")
    def test_logger_cache_is_thread_local(self, mock_get_logger):
        mock_get_logger.return_value = Mock()
        handler = LoggingHandler(level=logging.NOTSET, logger_provider=LoggerProvider())

        def emit_twice():
            handler.emit(_make_record("shared.name"))
            handler.emit(_make_record("shared.name"))

        threads = [threading.Thread(target=emit_twice) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(mock_get_logger.call_count, 4)

    def test_logging_handler_without_env_var_uses_default_limit(self):
        """Test that without OTEL_ATTRIBUTE_COUNT_LIMIT, default limit (128) should apply."""
        processor, logger, _ = set_up_test_logging(logging.WARNING)

        # Create a log record with many attributes (more than default limit of 128)
        extra_attrs = {f"attr_{i}": f"value_{i}" for i in range(150)}

        with self.assertLogs(level=logging.WARNING):
            logger.warning("Test message with many attributes", extra=extra_attrs)

        record = processor.get_log_record(0)

        # Should be limited to default limit (128) total attributes
        total_attrs = len(record.log_record.attributes)
        self.assertEqual(
            total_attrs,
            128,
            f"Should have exactly 128 attributes (default limit), got {total_attrs}",
        )

        # Should have 22 dropped attributes (150 user - 128 kept = 22 dropped)
        self.assertEqual(
            record.dropped_attributes,
            22,
            f"Should have 22 dropped attributes, got {record.dropped_attributes}",
        )

    # --- trace context duplication tests (issue #5071) ---

    def test_injected_trace_context_not_duplicated_in_attributes(self):
        """The injected otel* attributes stay off the emitted LogRecord.

        The context is already carried by the first-class trace_id, span_id and
        trace_flags fields, so exporting the copies duplicates it.
        """
        LoggingInstrumentor().instrument(inject_trace_context=True, enable_log_auto_instrumentation=False)
        processor, logger, handler = set_up_test_logging(logging.WARNING)
        try:
            tracer = trace.TracerProvider().get_tracer(__name__)
            with self.assertLogs(level=logging.WARNING):
                with tracer.start_as_current_span("test"):
                    logger.warning("Warning message")

            record = processor.get_log_record(0)
            for name in _TRACE_CONTEXT_ATTRS:
                self.assertNotIn(name, record.log_record.attributes)
        finally:
            logger.removeHandler(handler)
            LoggingInstrumentor().uninstrument()

    def test_first_class_trace_context_still_populated(self):
        """Dropping the copies must not affect the fields that replace them."""
        LoggingInstrumentor().instrument(inject_trace_context=True, enable_log_auto_instrumentation=False)
        processor, logger, handler = set_up_test_logging(logging.WARNING)
        try:
            tracer = trace.TracerProvider().get_tracer(__name__)
            with self.assertLogs(level=logging.WARNING):
                with tracer.start_as_current_span("test") as span:
                    logger.warning("Warning message")
                    span_context = span.get_span_context()

            record = processor.get_log_record(0)
            self.assertEqual(record.log_record.trace_id, span_context.trace_id)
            self.assertEqual(record.log_record.span_id, span_context.span_id)
        finally:
            logger.removeHandler(handler)
            LoggingInstrumentor().uninstrument()

    def test_injected_attributes_remain_on_the_stdlib_record(self):
        """Formatters keep reading them; only the exported copy is dropped."""
        LoggingInstrumentor().instrument(inject_trace_context=True, enable_log_auto_instrumentation=False)
        seen = {}

        class CaptureHandler(logging.Handler):
            def emit(self, record):
                seen.update(vars(record))

        logger = logging.getLogger("test-issue-5071")
        logger.propagate = False
        logger.setLevel(logging.WARNING)
        capture = CaptureHandler()
        logger.addHandler(capture)
        try:
            tracer = trace.TracerProvider().get_tracer(__name__)
            with tracer.start_as_current_span("test") as span:
                logger.warning("Warning message")
                span_context = span.get_span_context()

            for name in _TRACE_CONTEXT_ATTRS:
                self.assertIn(name, seen)

            # Present is not enough: the values have to be the active span's, or
            # a formatter would render placeholder context and look correct.
            self.assertEqual(seen["otelSpanID"], format(span_context.span_id, "016x"))
            self.assertEqual(seen["otelTraceID"], format(span_context.trace_id, "032x"))
            self.assertEqual(seen["otelTraceSampled"], span_context.trace_flags.sampled)
            # This tracer provider carries no resource, so the instrumentor records
            # an empty service name -- the same expectation test_logging.py holds
            # for a provider without one.
            self.assertEqual(seen["otelServiceName"], "")
        finally:
            logger.removeHandler(capture)
            LoggingInstrumentor().uninstrument()

    def test_unrelated_extra_attributes_unaffected(self):
        """Only the four injected names are dropped, nothing else."""
        LoggingInstrumentor().instrument(inject_trace_context=True, enable_log_auto_instrumentation=False)
        processor, logger, handler = set_up_test_logging(logging.WARNING)
        try:
            tracer = trace.TracerProvider().get_tracer(__name__)
            with self.assertLogs(level=logging.WARNING):
                with tracer.start_as_current_span("test"):
                    logger.warning("Warning message", extra={"http.status_code": 200})

            record = processor.get_log_record(0)
            self.assertEqual(record.log_record.attributes["http.status_code"], 200)
            for name in _TRACE_CONTEXT_ATTRS:
                self.assertNotIn(name, record.log_record.attributes)
        finally:
            logger.removeHandler(handler)
            LoggingInstrumentor().uninstrument()

    # --- event_name promotion tests (issue #4743) ---

    def test_otel_event_name_promoted_to_event_name_field(self):
        """otel.event.name in extra is promoted to LogRecord.event_name, not left as an attribute."""
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        with self.assertLogs(level=logging.WARNING):
            logger.warning(
                "something happened",
                extra={"otel.event.name": "my.event"},
            )

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.event_name, "my.event")
        self.assertNotIn("otel.event.name", record.log_record.attributes)

        logger.removeHandler(handler)

    def test_deprecated_event_name_promoted_as_fallback(self):
        """event.name (deprecated) is promoted to LogRecord.event_name when otel.event.name is absent."""
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        with self.assertLogs(level=logging.WARNING):
            logger.warning(
                "something happened",
                extra={"event.name": "legacy.event"},
            )

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.event_name, "legacy.event")
        self.assertNotIn("event.name", record.log_record.attributes)

        logger.removeHandler(handler)

    def test_otel_event_name_takes_precedence_over_deprecated_event_name(self):
        """otel.event.name wins over event.name when both are present."""
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        with self.assertLogs(level=logging.WARNING):
            logger.warning(
                "something happened",
                extra={
                    "otel.event.name": "stable.event",
                    "event.name": "legacy.event",
                },
            )

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.event_name, "stable.event")
        self.assertNotIn("otel.event.name", record.log_record.attributes)
        self.assertNotIn("event.name", record.log_record.attributes)

        logger.removeHandler(handler)

    def test_event_name_is_none_when_not_provided(self):
        """event_name is None when neither otel.event.name nor event.name is passed."""
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        with self.assertLogs(level=logging.WARNING):
            logger.warning("plain log, no event name")

        record = processor.get_log_record(0)
        self.assertIsNone(record.log_record.event_name)

        logger.removeHandler(handler)

    def test_other_extra_attributes_unaffected_by_event_name_promotion(self):
        """Unrelated extra attributes still land in the attributes dict normally."""
        processor, logger, handler = set_up_test_logging(logging.WARNING)

        with self.assertLogs(level=logging.WARNING):
            logger.warning(
                "something happened",
                extra={
                    "otel.event.name": "my.event",
                    "http.status_code": 200,
                },
            )

        record = processor.get_log_record(0)
        self.assertEqual(record.log_record.event_name, "my.event")
        self.assertEqual(record.log_record.attributes["http.status_code"], 200)
        self.assertNotIn("otel.event.name", record.log_record.attributes)

        logger.removeHandler(handler)


# pylint: disable=invalid-name
class SetupLoggingHandlerTestCase(unittest.TestCase):
    def test_basicConfig_works_with_otel_handler(self):
        logger_provider = LoggerProvider()
        with ResetGlobalLoggingState():
            _setup_logging_handler(logger_provider=logger_provider)

            logging.basicConfig(level=logging.INFO)

            root_logger = logging.getLogger()
            stream_handlers = [h for h in root_logger.handlers if isinstance(h, logging.StreamHandler)]
            self.assertEqual(
                len(stream_handlers),
                1,
                "basicConfig should add a StreamHandler even when OTel handler exists",
            )

    def test_basicConfig_preserves_otel_handler(self):
        logger_provider = LoggerProvider()
        with ResetGlobalLoggingState():
            _setup_logging_handler(logger_provider=logger_provider)

            root_logger = logging.getLogger()
            self.assertEqual(
                len(root_logger.handlers),
                1,
                "Should be exactly one OpenTelemetry LoggingHandler",
            )
            handler = root_logger.handlers[0]
            self.assertIsInstance(handler, LoggingHandler)
            logging.basicConfig()

            self.assertGreater(len(root_logger.handlers), 1)

            logging_handlers = [h for h in root_logger.handlers if isinstance(h, LoggingHandler)]
            self.assertEqual(
                len(logging_handlers),
                1,
                "Should still have exactly one OpenTelemetry LoggingHandler",
            )
            root_logger.removeHandler(logging_handlers[0])

    def test_dictConfig_preserves_otel_handler(self):
        logger_provider = LoggerProvider()
        with ResetGlobalLoggingState():
            _setup_logging_handler(logger_provider=logger_provider)

            root_logger = logging.getLogger()
            self.assertEqual(
                len(root_logger.handlers),
                1,
                "Should be exactly one OpenTelemetry LoggingHandler",
            )
            logging.config.dictConfig(
                {
                    "version": 1,
                    "disable_existing_loggers": False,  # If this is True all loggers are disabled. Many unit tests assert loggers emit logs.
                    "handlers": {
                        "console": {
                            "class": "logging.StreamHandler",
                            "level": "DEBUG",
                            "stream": "ext://sys.stdout",
                        },
                    },
                    "loggers": {
                        "": {  # root logger
                            "handlers": ["console"],
                        },
                    },
                }
            )
            self.assertEqual(len(root_logger.handlers), 2)

            logging_handlers = [h for h in root_logger.handlers if isinstance(h, LoggingHandler)]
            self.assertEqual(
                len(logging_handlers),
                1,
                "Should still have exactly one OpenTelemetry LoggingHandler",
            )

            root_logger.removeHandler(logging_handlers[0])

    def test_setup_logging_handler_with_level(self):
        logger_provider = LoggerProvider()
        with ResetGlobalLoggingState():
            handler = _setup_logging_handler(logger_provider=logger_provider, level=logging.ERROR)
            self.assertEqual(handler.level, logging.ERROR)
            logging.getLogger().removeHandler(handler)

    def test_setup_logging_handler_default_level_is_notset(self):
        logger_provider = LoggerProvider()
        with ResetGlobalLoggingState():
            handler = _setup_logging_handler(logger_provider=logger_provider)
            self.assertEqual(handler.level, logging.NOTSET)
            logging.getLogger().removeHandler(handler)


class GetLogLevelTestCase(unittest.TestCase):
    def test_get_log_level_none_returns_none(self):
        self.assertIsNone(_get_log_level(None))

    def test_get_log_level_notset(self):
        self.assertEqual(_get_log_level("notset"), logging.NOTSET)

    def test_get_log_level_notset_with_whitespace(self):
        self.assertEqual(_get_log_level(" NOTSET "), logging.NOTSET)

    def test_get_log_level_debug(self):
        self.assertEqual(_get_log_level(" DeBug "), logging.DEBUG)

    def test_get_log_level_info(self):
        self.assertEqual(_get_log_level(" info "), logging.INFO)

    def test_get_log_level_warning(self):
        self.assertEqual(_get_log_level(" warnING "), logging.WARNING)

    def test_get_log_level_error(self):
        self.assertEqual(_get_log_level(" eRroR"), logging.ERROR)

    def test_get_log_level_invalid_falls_back_to_notset(self):
        with self.assertLogs("opentelemetry.instrumentation.logging", level="WARNING") as cm:
            self.assertEqual(_get_log_level("foobar"), logging.NOTSET)
        self.assertTrue(any("foobar" in line for line in cm.output))


def set_up_test_logging(
    level,
    formatter=None,
    root_logger=False,
    log_code_attributes=False,
    scope_attributes=None,
):
    logger_provider = LoggerProvider()
    processor = FakeProcessor()
    logger_provider.add_log_record_processor(processor)
    logger = logging.getLogger(None if root_logger else "foo")
    handler = LoggingHandler(
        level=level,
        logger_provider=logger_provider,
        log_code_attributes=log_code_attributes,
        scope_attributes=scope_attributes,
    )
    if formatter:
        handler.setFormatter(formatter)
    logger.addHandler(handler)
    return processor, logger, handler


class FakeProcessor(LogRecordProcessor):
    def __init__(self):
        self.log_data_emitted = []

    def on_emit(self, log_record: ReadableLogRecord):
        self.log_data_emitted.append(log_record)

    def shutdown(self, timeout_millis: float = 30_000, **_kwargs: Never) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000):
        pass

    def emit_count(self):
        return len(self.log_data_emitted)

    def get_log_record(self, i):
        return self.log_data_emitted[i]


# Any test that calls _init_logging with setup_logging_handler=True
# should call _init_logging within this context manager, to
# ensure the global logging state is reset after the test.
class ResetGlobalLoggingState:
    def __init__(self):
        self.original_basic_config = logging.basicConfig
        self.original_dict_config = logging.config.dictConfig
        self.original_file_config = logging.config.fileConfig
        self.root_logger = logging.getLogger()
        self.original_handlers = None

    def __enter__(self):
        self.original_handlers = self.root_logger.handlers[:]
        self.root_logger.handlers = []
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.root_logger.handlers = []
        for handler in self.original_handlers:
            self.root_logger.addHandler(handler)
        logging.basicConfig = self.original_basic_config
        logging.config.dictConfig = self.original_dict_config
        logging.config.fileConfig = self.original_file_config
