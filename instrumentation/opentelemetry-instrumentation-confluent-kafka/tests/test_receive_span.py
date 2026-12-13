# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=no-name-in-module

from types import SimpleNamespace
from unittest import mock

from confluent_kafka import Message

from opentelemetry.instrumentation.confluent_kafka import (
    AutoInstrumentedConsumer,
    ConfluentKafkaInstrumentor,
)
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_MESSAGE_ID,
    MESSAGING_OPERATION,
    MESSAGING_SYSTEM,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv.trace import SpanAttributes
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind, StatusCode

from .test_instrumentation import (
    _CONSUMER_CONFIG,
    _HEADER_A,
    _HEADER_B,
    _SPAN_ID_A,
    _SPAN_ID_B,
    _TRACE_ID_A,
    _TRACE_ID_B,
)
from .utils import MockConsumer, MockedMessage


class TestConsumerReceiveSpan(TestBase):
    """The consumer ``recv`` span and the ``emit_receive_span`` option."""

    def setUp(self) -> None:
        super().setUp()
        self.memory_exporter.clear()
        self.tracer = self.tracer_provider.get_tracer(__name__)

    @staticmethod
    def _instrumented_consumer(messages, **options):
        consumer = MockConsumer(list(messages), _CONSUMER_CONFIG)
        return ConfluentKafkaInstrumentor.instrument_consumer(consumer, **options)

    @staticmethod
    def _link_ids(span) -> list[tuple[int, int]]:
        return [(link.context.trace_id, link.context.span_id) for link in span.links]

    def _assert_child(self, child, parent) -> None:
        self.assertEqual(child.context.trace_id, parent.context.trace_id)
        self.assertEqual(child.parent.span_id, parent.context.span_id)

    def _assert_receive_span(self, span) -> None:
        self.assertEqual(span.name, "recv")
        self.assertEqual(span.kind, SpanKind.CONSUMER)
        self.assertEqual(dict(span.attributes), {})
        self.assertEqual(len(span.links), 0)

    # default: every call runs inside a receive span

    def test_poll_with_message_emits_receive_span_as_process_parent(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 5, [_HEADER_A])])
        consumer.poll()
        consumer.close()  # ends the process span

        receive_span, process_span = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(receive_span)
        self.assertIsNone(receive_span.parent)
        self.assertEqual(process_span.name, "topic-1 process")
        self.assertEqual(process_span.kind, SpanKind.CONSUMER)
        self._assert_child(process_span, receive_span)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        expected = {
            MESSAGING_SYSTEM: "kafka",
            SpanAttributes.MESSAGING_DESTINATION: "topic-1",
            SpanAttributes.MESSAGING_DESTINATION_KIND: "queue",
            MESSAGING_OPERATION: "process",
            SERVER_ADDRESS: "localhost",
            SERVER_PORT: 29092,
            SpanAttributes.MESSAGING_KAFKA_PARTITION: 0,
            SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET: 5,
            MESSAGING_MESSAGE_ID: "topic-1.0.5",
        }
        self.assertEqual(dict(process_span.attributes), expected)
        for key, value in expected.items():
            self.assertIs(type(process_span.attributes[key]), type(value))

    def test_consecutive_polls_with_messages_emit_independent_receive_spans(self) -> None:
        consumer = self._instrumented_consumer(
            [
                MockedMessage("topic-1", 0, 0, []),
                MockedMessage("topic-2", 0, 1, []),
            ]
        )
        consumer.poll()
        consumer.poll()  # ends the first process span before the second recv span starts
        consumer.close()  # ends the second process span

        first_receive, first_process, second_receive, second_process = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(first_receive)
        self._assert_receive_span(second_receive)
        self.assertIsNone(first_receive.parent)
        self.assertIsNone(second_receive.parent)
        self.assertEqual(first_process.name, "topic-1 process")
        self.assertEqual(second_process.name, "topic-2 process")
        self._assert_child(first_process, first_receive)
        self._assert_child(second_process, second_receive)

    def test_consume_with_messages_emits_receive_span_as_process_parent(self) -> None:
        consumer = self._instrumented_consumer(
            [
                MockedMessage("topic-1", 0, 0, [_HEADER_A]),
                MockedMessage("topic-1", 1, 7, [_HEADER_B]),
            ]
        )
        consumer.consume(2)
        consumer.close()  # ends the process span

        receive_span, process_span = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(receive_span)
        self.assertIsNone(receive_span.parent)
        self.assertEqual(process_span.name, "topic-1 process")
        self._assert_child(process_span, receive_span)
        self.assertEqual(
            self._link_ids(process_span),
            [(_TRACE_ID_A, _SPAN_ID_A), (_TRACE_ID_B, _SPAN_ID_B)],
        )

    def test_explicit_true_matches_default(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 5, [])], emit_receive_span=True)
        consumer.poll()
        consumer.close()  # ends the process span

        receive_span, process_span = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(receive_span)
        self._assert_child(process_span, receive_span)

    def test_poll_without_message_emits_receive_span_only(self) -> None:
        consumer = self._instrumented_consumer([])
        consumer.poll()
        consumer.poll()

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        for span in spans:
            self._assert_receive_span(span)
            self.assertIsNone(span.parent)

    def test_consume_without_message_emits_receive_span_only(self) -> None:
        consumer = self._instrumented_consumer([])
        consumer.consume(5)
        consumer.consume(5)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        for span in spans:
            self._assert_receive_span(span)
            self.assertIsNone(span.parent)

    def test_receive_span_uses_ambient_parent(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 0, [_HEADER_A])])
        with self.tracer.start_as_current_span("loop"):
            consumer.poll()
            consumer.close()  # ends the process span

        receive_span, process_span, loop_span = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(receive_span)
        self._assert_child(receive_span, loop_span)
        self._assert_child(process_span, receive_span)

    def test_process_span_stays_current_after_receive_span_ends(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 0, [])])
        consumer.poll()
        with self.tracer.start_as_current_span("handle"):
            pass
        consumer.close()  # ends the process span

        receive_span, handle_span, process_span = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(receive_span)
        self.assertEqual(process_span.name, "topic-1 process")
        self._assert_child(handle_span, process_span)

    def test_message_context_as_parent_links_receive_span(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 0, 5, [_HEADER_A])],
            use_message_context_as_parent=True,
        )
        consumer.poll()
        consumer.close()  # ends the process span

        receive_span, process_span = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(receive_span)
        self.assertEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(process_span.parent.span_id, _SPAN_ID_A)
        self.assertEqual(
            self._link_ids(process_span),
            [
                (_TRACE_ID_A, _SPAN_ID_A),
                (receive_span.context.trace_id, receive_span.context.span_id),
            ],
        )

    def test_library_error_sets_receive_span_status_and_propagates(self) -> None:
        for method in ("poll", "consume"):
            with self.subTest(method=method):
                self.memory_exporter.clear()
                original = MockConsumer([], _CONSUMER_CONFIG)
                consumer = ConfluentKafkaInstrumentor.instrument_consumer(original)
                error = RuntimeError("test error")
                with mock.patch.object(original, method, side_effect=error):
                    with self.assertRaises(RuntimeError) as raised:
                        getattr(consumer, method)()
                self.assertIs(raised.exception, error)

                (receive_span,) = self.memory_exporter.get_finished_spans()
                self.assertEqual(receive_span.name, "recv")
                self.assertEqual(receive_span.status.status_code, StatusCode.ERROR)

    def test_library_error_ends_open_process_span(self) -> None:
        original = MockConsumer([MockedMessage("topic-1", 0, 0, [])], _CONSUMER_CONFIG)
        consumer = ConfluentKafkaInstrumentor.instrument_consumer(original)
        consumer.poll()
        error = RuntimeError("test error")
        with mock.patch.object(original, "poll", side_effect=error):
            with self.assertRaises(RuntimeError) as raised:
                consumer.poll()
        self.assertIs(raised.exception, error)

        first_receive, process_span, failed_receive = self.memory_exporter.get_finished_spans()
        self._assert_child(process_span, first_receive)
        self.assertIsNone(failed_receive.parent)
        self.assertEqual(failed_receive.status.status_code, StatusCode.ERROR)
        self.assertIsNone(consumer._current_consume_span)
        self.assertIsNone(consumer._current_context_token)

    def test_opt_out_library_error_propagates_without_span(self) -> None:
        for method in ("poll", "consume"):
            with self.subTest(method=method):
                self.memory_exporter.clear()
                original = MockConsumer([], _CONSUMER_CONFIG)
                consumer = ConfluentKafkaInstrumentor.instrument_consumer(original, emit_receive_span=False)
                error = RuntimeError("test error")
                with mock.patch.object(original, method, side_effect=error):
                    with self.assertRaises(RuntimeError) as raised:
                        getattr(consumer, method)()
                self.assertIs(raised.exception, error)
                self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    def test_instrument_poll_wrapper_emits_receive_span_as_process_parent(self) -> None:
        instrumentor = ConfluentKafkaInstrumentor()
        instrumentor.instrument(tracer_provider=self.tracer_provider)
        try:
            wrapper = AutoInstrumentedConsumer.poll._self_wrapper  # pylint: disable=no-member
            consumer = SimpleNamespace(config=_CONSUMER_CONFIG, _current_consume_span=None, _current_context_token=None)
            message = MockedMessage("topic-1", 0, 5, [])
            wrapper(lambda *args, **kwargs: message, consumer, (), {})
            wrapper(lambda *args, **kwargs: None, consumer, (), {})  # ends the process span
        finally:
            instrumentor.uninstrument()

        first_receive, process_span, second_receive = self.memory_exporter.get_finished_spans()
        self._assert_receive_span(first_receive)
        self._assert_receive_span(second_receive)
        self.assertEqual(process_span.name, "topic-1 process")
        self._assert_child(process_span, first_receive)

    def test_instrument_emits_receive_span_by_default(self) -> None:
        instrumentor = ConfluentKafkaInstrumentor()
        instrumentor.instrument(tracer_provider=self.tracer_provider)
        try:
            # see TestConsumerParentContext.test_instrument_passes_option_to_poll_wrapper
            for name in ("poll", "consume"):
                wrapper = getattr(AutoInstrumentedConsumer, name)._self_wrapper  # pylint: disable=no-member
                consumer = SimpleNamespace(
                    config=_CONSUMER_CONFIG, _current_consume_span=None, _current_context_token=None
                )
                empty_result = None if name == "poll" else []
                wrapper(lambda *args, result=empty_result, **kwargs: result, consumer, (), {})
        finally:
            instrumentor.uninstrument()

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        for span in spans:
            self._assert_receive_span(span)

    # emit_receive_span=False: no receive span

    def test_opt_out_poll_emits_process_span_only(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 5, [_HEADER_A])], emit_receive_span=False)
        consumer.poll()
        consumer.poll()  # no message: no span
        consumer.close()

        (process_span,) = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.name, "topic-1 process")
        self.assertIsNone(process_span.parent)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])

    def test_opt_out_consume_emits_process_span_only(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 5, [_HEADER_A])], emit_receive_span=False)
        consumer.consume(1)
        consumer.consume(1)  # no message: no span
        consumer.close()

        (process_span,) = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.name, "topic-1 process")
        self.assertIsNone(process_span.parent)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])

    def test_instrument_passes_opt_out_to_wrappers(self) -> None:
        instrumentor = ConfluentKafkaInstrumentor()
        instrumentor.instrument(tracer_provider=self.tracer_provider, emit_receive_span=False)
        try:
            for name in ("poll", "consume"):
                wrapper = getattr(AutoInstrumentedConsumer, name)._self_wrapper  # pylint: disable=no-member
                consumer = SimpleNamespace(
                    config=_CONSUMER_CONFIG, _current_consume_span=None, _current_context_token=None
                )
                empty_result = None if name == "poll" else []
                wrapper(lambda *args, result=empty_result, **kwargs: result, consumer, (), {})
        finally:
            instrumentor.uninstrument()

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    # a real Message reports the length of its value, so a message with a null or
    # empty value is falsy

    def test_poll_with_null_value_message_creates_process_span(self) -> None:
        message = Message(topic="topic-1", partition=0, offset=5, key=b"key-1", value=None, headers=[_HEADER_A])
        self.assertFalse(message)
        consumer = self._instrumented_consumer([message])
        self.assertIs(consumer.poll(), message)
        with self.tracer.start_as_current_span("handle"):
            pass
        consumer.close()  # ends the process span

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual([span.name for span in spans], ["recv", "handle", "topic-1 process"])
        receive_span, handle_span, process_span = spans
        self._assert_child(process_span, receive_span)
        self._assert_child(handle_span, process_span)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self.assertEqual(process_span.attributes[MESSAGING_MESSAGE_ID], "topic-1.0.5")

    def test_opt_out_poll_with_empty_value_message_creates_process_span(self) -> None:
        message = Message(topic="topic-1", partition=0, offset=5, key=b"key-1", value=b"", headers=[_HEADER_A])
        self.assertFalse(message)
        consumer = self._instrumented_consumer([message], emit_receive_span=False)
        self.assertIs(consumer.poll(), message)
        with self.tracer.start_as_current_span("handle"):
            pass
        consumer.close()  # ends the process span

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual([span.name for span in spans], ["handle", "topic-1 process"])
        handle_span, process_span = spans
        self.assertIsNone(process_span.parent)
        self._assert_child(handle_span, process_span)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self.assertEqual(process_span.attributes[MESSAGING_MESSAGE_ID], "topic-1.0.5")
