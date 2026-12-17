# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=no-name-in-module,import-outside-toplevel

from types import SimpleNamespace
from unittest import mock

from opentelemetry.instrumentation.confluent_kafka import (
    AutoInstrumentedConsumer,
    AutoInstrumentedProducer,
    ConfluentKafkaInstrumentor,
    ProxiedConsumer,
    ProxiedProducer,
)
from opentelemetry.instrumentation.confluent_kafka.utils import (
    KafkaContextGetter,
    KafkaContextSetter,
)
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_MESSAGE_ID,
    MESSAGING_OPERATION,
    MESSAGING_SYSTEM,
    MessagingOperationTypeValues,
    MessagingSystemValues,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv.trace import (
    MessagingDestinationKindValues,
    SpanAttributes,
)
from opentelemetry.test.samplertestutil import CapturingSampler
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind

from .utils import MockConsumer, MockedMessage, MockedProducer

_CONSUMER_CONFIG = {
    "bootstrap.servers": "localhost:29092",
    "group.id": "mygroup",
    "auto.offset.reset": "earliest",
}

_PER_MESSAGE_ATTRIBUTES = (
    SpanAttributes.MESSAGING_KAFKA_PARTITION,
    SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET,
    MESSAGING_MESSAGE_ID,
)

# W3C Trace Context example identifiers, used as literal fixtures.
_TRACE_ID_A = 0x0AF7651916CD43DD8448EB211C80319C
_SPAN_ID_A = 0xB7AD6B7169203331
_TRACE_ID_B = 0x4BF92F3577B34DA6A3CE929D0E0E4736
_SPAN_ID_B = 0x00F067AA0BA902B7


def _traceparent_header(trace_id: int, span_id: int) -> tuple[str, bytes]:
    return ("traceparent", f"00-{trace_id:032x}-{span_id:016x}-01".encode())


_HEADER_A = _traceparent_header(_TRACE_ID_A, _SPAN_ID_A)
_HEADER_B = _traceparent_header(_TRACE_ID_B, _SPAN_ID_B)
# all-zero trace and span ids are not a valid trace context
_HEADER_INVALID = _traceparent_header(0, 0)


class TestConfluentKafka(TestBase):  # pylint: disable=too-many-public-methods
    def _configure_sampler(self, sampler: CapturingSampler) -> None:
        self.tracer_provider, self.memory_exporter = self.create_tracer_provider(sampler=sampler)
        self.addCleanup(self.tracer_provider.shutdown)

    def test_produce_attributes_passed_to_sampler(self) -> None:
        sampler = CapturingSampler()
        self._configure_sampler(sampler)
        producer = ConfluentKafkaInstrumentor().instrument_producer(
            MockedProducer([], {"bootstrap.servers": "broker-a:9092,broker-b:9093"}),
            tracer_provider=self.tracer_provider,
        )

        producer.produce("topic-1", value="value-1")

        expected = {
            MESSAGING_SYSTEM: MessagingSystemValues.KAFKA.value,
            SpanAttributes.MESSAGING_DESTINATION: "topic-1",
            SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
            MESSAGING_OPERATION: MessagingOperationTypeValues.PUBLISH.value,
            SERVER_ADDRESS: "broker-a",
            SERVER_PORT: 9092,
        }
        self.assertEqual(sampler.kind, SpanKind.PRODUCER)
        self.assertEqual(sampler.attributes, expected)
        for key, value in expected.items():
            self.assertIs(type(sampler.attributes[key]), type(value))
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].attributes, expected)

    def test_consumer_attributes_passed_to_sampler(self) -> None:
        for method in ("poll", "consume"):
            with self.subTest(method=method):
                sampler = CapturingSampler()
                self._configure_sampler(sampler)
                consumer = ConfluentKafkaInstrumentor().instrument_consumer(
                    MockConsumer(
                        [MockedMessage("topic-1", 0, 0, [])],
                        {"bootstrap.servers": "broker-a:9092", "group.id": "group-1"},
                    ),
                    tracer_provider=self.tracer_provider,
                    emit_receive_span=False,
                )
                self.addCleanup(consumer.close)

                with mock.patch.object(sampler, "should_sample", wraps=sampler.should_sample) as should_sample:
                    getattr(consumer, method)()
                consumer.close()

                expected = {
                    MESSAGING_SYSTEM: MessagingSystemValues.KAFKA.value,
                    SpanAttributes.MESSAGING_DESTINATION: "topic-1",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                    MESSAGING_OPERATION: MessagingOperationTypeValues.PROCESS.value,
                    SERVER_ADDRESS: "broker-a",
                    SERVER_PORT: 9092,
                }
                # poll returns one record and consume returned exactly one record,
                # so both carry the per-record attributes
                expected[SpanAttributes.MESSAGING_KAFKA_PARTITION] = 0
                expected[SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET] = 0
                expected[MESSAGING_MESSAGE_ID] = "topic-1.0.0"
                self.assertEqual(sampler.kind, SpanKind.CONSUMER)
                self.assertEqual(sampler.attributes, expected)
                for key, value in expected.items():
                    self.assertIs(type(sampler.attributes[key]), type(value))
                self.assertEqual(should_sample.call_count, 1)
                self.assertEqual(should_sample.call_args_list[0].args[3], SpanKind.CONSUMER)
                self.assertEqual(should_sample.call_args_list[0].args[4], expected)
                spans = self.memory_exporter.get_finished_spans()
                self.assertEqual(len(spans), 1)
                self.assertEqual(spans[0].attributes, expected)

    def test_attributes_control_sampling(self) -> None:
        for method in ("produce", "poll", "consume"):
            for topic, expected_count in (("sample", 1), ("drop", 0)):
                with self.subTest(method=method, topic=topic):
                    sampler = CapturingSampler(required_attributes={SpanAttributes.MESSAGING_DESTINATION: "sample"})
                    self._configure_sampler(sampler)
                    if method == "produce":
                        messages = []
                        producer = ConfluentKafkaInstrumentor().instrument_producer(
                            MockedProducer(messages, {"bootstrap.servers": "localhost:9092"}),
                            tracer_provider=self.tracer_provider,
                        )
                        producer.produce(topic, value="value-1")
                        self.assertEqual(len(messages), 1)
                        self.assertEqual(messages[0].topic(), topic)
                    else:
                        record = MockedMessage(topic, 0, 0, [])
                        consumer = ConfluentKafkaInstrumentor().instrument_consumer(
                            MockConsumer([record], {"bootstrap.servers": "localhost:9092", "group.id": "group-1"}),
                            tracer_provider=self.tracer_provider,
                            emit_receive_span=False,
                        )
                        self.addCleanup(consumer.close)
                        result = getattr(consumer, method)()
                        self.assertEqual(result, record if method == "poll" else [record])
                        consumer.close()
                    self.assertEqual(len(self.memory_exporter.get_finished_spans()), expected_count)

    def test_library_errors_propagate(self) -> None:
        sampler = CapturingSampler()
        self._configure_sampler(sampler)
        for method in ("produce", "poll", "consume"):
            with self.subTest(method=method):
                if method == "produce":
                    original = MockedProducer([], {"bootstrap.servers": "localhost:9092"})
                    client = ConfluentKafkaInstrumentor().instrument_producer(
                        original, tracer_provider=self.tracer_provider
                    )
                    args = ("topic-1",)
                else:
                    original = MockConsumer([], {"bootstrap.servers": "localhost:9092", "group.id": "group-1"})
                    client = ConfluentKafkaInstrumentor().instrument_consumer(
                        original, tracer_provider=self.tracer_provider
                    )
                    self.addCleanup(client.close)
                    args = ()
                error = RuntimeError("test error")
                with mock.patch.object(original, method, side_effect=error):
                    with self.assertRaises(RuntimeError) as raised:
                        getattr(client, method)(*args)
                self.assertIs(raised.exception, error)

    def test_instrument_api(self) -> None:
        from confluent_kafka import Consumer, Producer  # noqa: PLC0415

        instrumentation = ConfluentKafkaInstrumentor()

        producer = Producer({"bootstrap.servers": "localhost:29092"})
        producer = instrumentation.instrument_producer(producer)

        self.assertEqual(producer.__class__, ProxiedProducer)

        producer = instrumentation.uninstrument_producer(producer)
        self.assertEqual(producer.__class__, Producer)

        consumer = Consumer(
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            }
        )

        consumer = instrumentation.instrument_consumer(consumer)
        self.assertEqual(consumer.__class__, ProxiedConsumer)

        consumer = instrumentation.uninstrument_consumer(consumer)
        self.assertEqual(consumer.__class__, Consumer)

        consumer = Consumer(
            **{
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            }
        )

        consumer = instrumentation.instrument_consumer(consumer)
        self.assertEqual(consumer.__class__, ProxiedConsumer)

        consumer = instrumentation.uninstrument_consumer(consumer)
        self.assertEqual(consumer.__class__, Consumer)

    def test_instrument_api_with_instrument(self) -> None:
        ConfluentKafkaInstrumentor().instrument()

        from confluent_kafka import Consumer, Producer  # noqa: PLC0415

        producer = Producer({"bootstrap.servers": "localhost:29092"})
        self.assertEqual(producer.__class__, AutoInstrumentedProducer)

        consumer = Consumer(
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            }
        )
        self.assertEqual(consumer.__class__, AutoInstrumentedConsumer)

        consumer = Consumer(
            **{
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            }
        )
        self.assertEqual(consumer.__class__, AutoInstrumentedConsumer)

        ConfluentKafkaInstrumentor().uninstrument()

    def test_consumer_commit_method_exists(self) -> None:
        from confluent_kafka import Consumer  # noqa: PLC0415

        instrumentation = ConfluentKafkaInstrumentor()

        consumer = Consumer(
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            }
        )

        consumer = instrumentation.instrument_consumer(consumer)
        self.assertEqual(consumer.__class__, ProxiedConsumer)
        self.assertTrue(hasattr(consumer, "commit"))

    def test_context_setter(self) -> None:
        context_setter = KafkaContextSetter()

        carrier_dict = {"key1": "val1"}
        context_setter.set(carrier_dict, "key2", "val2")
        self.assertGreaterEqual(carrier_dict.items(), {"key2": b"val2"}.items())

        carrier_list = [("key1", "val1")]
        context_setter.set(carrier_list, "key2", "val2")
        self.assertTrue(("key2", b"val2") in carrier_list)

    def test_context_getter(self) -> None:
        context_setter = KafkaContextSetter()
        context_getter = KafkaContextGetter()

        carrier_dict = {}
        context_setter.set(carrier_dict, "key1", "val1")
        self.assertEqual(context_getter.get(carrier_dict, "key1"), ["val1"])
        self.assertEqual(["key1"], context_getter.keys(carrier_dict))

        carrier_list = []
        context_setter.set(carrier_list, "key1", "val1")
        self.assertEqual(context_getter.get(carrier_list, "key1"), ["val1"])
        self.assertEqual(["key1"], context_getter.keys(carrier_list))

    def test_poll(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        mocked_messages = [
            MockedMessage("topic-10", 0, 0, []),
            MockedMessage("topic-20", 2, 4, []),
            MockedMessage("topic-30", 1, 3, []),
        ]
        expected_spans = [
            {
                "name": "topic-10 process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    SpanAttributes.MESSAGING_KAFKA_PARTITION: 0,
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-10",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                    MESSAGING_MESSAGE_ID: "topic-10.0.0",
                    SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET: 0,
                },
            },
            {
                "name": "topic-20 process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    SpanAttributes.MESSAGING_KAFKA_PARTITION: 2,
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-20",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                    MESSAGING_MESSAGE_ID: "topic-20.2.4",
                    SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET: 4,
                },
            },
            {
                "name": "topic-30 process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    SpanAttributes.MESSAGING_KAFKA_PARTITION: 1,
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-30",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                    MESSAGING_MESSAGE_ID: "topic-30.1.3",
                    SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET: 3,
                },
            },
        ]

        consumer = MockConsumer(
            mocked_messages,
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer, emit_receive_span=False)
        consumer.poll()
        consumer.poll()
        consumer.poll()
        consumer.poll()  # empty poll — must not produce a span

        span_list = self.memory_exporter.get_finished_spans()
        self._compare_spans(span_list, expected_spans)

    def test_consume(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        mocked_messages = [
            MockedMessage("topic-1", 0, 0, []),
            MockedMessage("topic-1", 2, 1, []),
            MockedMessage("topic-1", 3, 2, []),
            MockedMessage("topic-2", 0, 0, []),
            MockedMessage("topic-3", 0, 3, []),
            MockedMessage("topic-2", 0, 1, []),
        ]
        expected_spans = [
            {
                # batch of three records: no single partition, offset or message id applies
                "name": "topic-1 process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-1",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                },
                "absent": _PER_MESSAGE_ATTRIBUTES,
            },
            {
                # single record: per-message attributes are set
                "name": "topic-2 process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-2",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                    SpanAttributes.MESSAGING_KAFKA_PARTITION: 0,
                    SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET: 0,
                    MESSAGING_MESSAGE_ID: "topic-2.0.0",
                },
            },
            {
                # batch of two records
                "name": "topic-3 process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-3",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                },
                "absent": _PER_MESSAGE_ATTRIBUTES,
            },
        ]

        consumer = MockConsumer(
            mocked_messages,
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )

        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer, emit_receive_span=False)
        consumer.consume(3)
        consumer.consume(1)
        consumer.consume(2)
        consumer.consume(1)  # empty consume — must not produce a span
        span_list = self.memory_exporter.get_finished_spans()
        self._compare_spans(span_list, expected_spans)

    def test_poll_empty_does_not_create_span(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        consumer = MockConsumer(
            [],
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer, emit_receive_span=False)
        consumer.poll()
        consumer.poll()

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

    def test_consume_empty_does_not_create_span(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        consumer = MockConsumer(
            [],
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer, emit_receive_span=False)
        consumer.consume(5)
        consumer.consume(5)

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

    def test_poll_empty_cleans_up_previous_span_and_token(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        consumer = MockConsumer(
            [MockedMessage("topic-1", 0, 0, [])],
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        consumer = instrumentation.instrument_consumer(consumer)
        consumer.poll()  # non-empty: sets _current_consume_span and _current_context_token
        self.assertIsNotNone(consumer._current_consume_span)
        self.assertIsNotNone(consumer._current_context_token)

        consumer.poll()  # empty: should clean up both
        self.assertIsNone(consumer._current_consume_span)
        self.assertIsNone(consumer._current_context_token)

    def test_consume_empty_cleans_up_previous_span_and_token(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        consumer = MockConsumer(
            [MockedMessage("topic-1", 0, 0, [])],
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        consumer = instrumentation.instrument_consumer(consumer)
        consumer.consume(1)  # non-empty: sets _current_consume_span and _current_context_token
        self.assertIsNotNone(consumer._current_consume_span)
        self.assertIsNotNone(consumer._current_context_token)

        consumer.consume(1)  # empty: should clean up both
        self.assertIsNone(consumer._current_consume_span)
        self.assertIsNone(consumer._current_context_token)

    def test_close(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        mocked_messages = [
            MockedMessage("topic-a", 0, 0, []),
        ]
        expected_spans = [
            {
                "name": "topic-a process",
                "attributes": {
                    MESSAGING_OPERATION: "process",
                    SpanAttributes.MESSAGING_KAFKA_PARTITION: 0,
                    MESSAGING_SYSTEM: "kafka",
                    SpanAttributes.MESSAGING_DESTINATION: "topic-a",
                    SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
                    MESSAGING_MESSAGE_ID: "topic-a.0.0",
                    SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET: 0,
                },
            },
        ]

        consumer = MockConsumer(
            mocked_messages,
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer, emit_receive_span=False)
        consumer.poll()
        consumer.close()

        span_list = self.memory_exporter.get_finished_spans()
        self._compare_spans(span_list, expected_spans)

    def _compare_spans(self, spans, expected_spans):
        self.assertEqual(len(spans), len(expected_spans))
        for span, expected_span in zip(spans, expected_spans):
            self.assertEqual(expected_span["name"], span.name)
            for attribute_key, expected_attribute_value in expected_span["attributes"].items():
                self.assertEqual(expected_attribute_value, span.attributes[attribute_key])
            for attribute_key in expected_span.get("absent", ()):
                self.assertNotIn(attribute_key, span.attributes)

    def _assert_topic(self, span, expected_topic: str) -> None:
        self.assertEqual(
            span.attributes[SpanAttributes.MESSAGING_DESTINATION],
            expected_topic,
        )

    def _assert_span_count(self, span_list, expected_count: int) -> None:
        self.assertEqual(len(span_list), expected_count)

    def test_producer_poll(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        message_queue = []

        producer = MockedProducer(
            message_queue,
            {
                "bootstrap.servers": "localhost:29092",
            },
        )

        producer = instrumentation.instrument_producer(producer)
        producer.produce(topic="topic-1", key="key-1", value="value-1")
        msg = producer.poll()
        self.assertIsNotNone(msg)
        span_list = self.memory_exporter.get_finished_spans()
        self._assert_span_count(span_list, 1)
        self._assert_topic(span_list[0], "topic-1")

    def test_producer_flush(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        message_queue = []

        producer = MockedProducer(
            message_queue,
            {
                "bootstrap.servers": "localhost:29092",
            },
        )

        producer = instrumentation.instrument_producer(producer)
        producer.produce(topic="topic-1", key="key-1", value="value-1")
        msg = producer.flush()
        self.assertIsNotNone(msg)
        span_list = self.memory_exporter.get_finished_spans()
        self._assert_span_count(span_list, 1)
        self._assert_topic(span_list[0], "topic-1")

    def test_poll_no_message(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        mocked_messages = []
        consumer = MockConsumer(
            mocked_messages,
            {
                "bootstrap.servers": "localhost:29092",
                "group.id": "mygroup",
                "auto.offset.reset": "earliest",
            },
        )
        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer, emit_receive_span=False)
        consumer.poll()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

    def test_producer_with_partition(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        message_queue = []

        producer = MockedProducer(
            message_queue,
            {
                "bootstrap.servers": "localhost:29092",
            },
        )

        producer = instrumentation.instrument_producer(producer)
        producer.produce(topic="topic-1", partition=1, key="key-1", value="value-1")
        msg = producer.poll()
        self.assertIsNotNone(msg)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(
            span_list[0].attributes[SpanAttributes.MESSAGING_KAFKA_PARTITION],
            1,
        )

    def test_producer_sets_bootstrap_servers_attributes(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        producer = MockedProducer(
            [],
            {
                "bootstrap.servers": "broker-a:9092,broker-b:9093",
            },
        )

        producer = instrumentation.instrument_producer(producer)
        producer.produce(topic="topic-1", key="k", value="v")

        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[SERVER_ADDRESS], "broker-a")
        self.assertEqual(span.attributes[SERVER_PORT], 9092)

    def test_consumer_sets_bootstrap_servers_attributes(self) -> None:
        instrumentation = ConfluentKafkaInstrumentor()
        consumer = MockConsumer(
            [MockedMessage("topic-1", 0, 0, [])],
            {
                "bootstrap.servers": "broker-1:9092",
                "group.id": "g",
                "auto.offset.reset": "earliest",
            },
        )

        self.memory_exporter.clear()
        consumer = instrumentation.instrument_consumer(consumer)
        consumer.poll()
        # Second (empty) poll ends the in-flight `<topic> process` span so it
        # shows up in the exporter.
        consumer.poll()

        process_span = next(s for s in self.memory_exporter.get_finished_spans() if s.name == "topic-1 process")
        self.assertEqual(process_span.attributes[SERVER_ADDRESS], "broker-1")
        self.assertEqual(process_span.attributes[SERVER_PORT], 9092)


class TestConsumerParentContext(TestBase):
    """Parent and links of the consumer ``process`` span.

    See https://github.com/open-telemetry/opentelemetry-python-contrib/issues/5195
    for the expected behavior of ``use_message_context_as_parent``.

    These tests set ``emit_receive_span=False``, so that the ``process`` span is the
    only consumer span. ``test_receive_span.py`` covers the ``recv`` span.
    """

    def setUp(self) -> None:
        super().setUp()
        self.memory_exporter.clear()
        self.tracer = self.tracer_provider.get_tracer(__name__)

    @staticmethod
    def _instrumented_consumer(messages, **options):
        consumer = MockConsumer(list(messages), _CONSUMER_CONFIG)
        return ConfluentKafkaInstrumentor.instrument_consumer(consumer, emit_receive_span=False, **options)

    def _poll_and_handle(self, consumer) -> None:
        consumer.poll()
        with self.tracer.start_as_current_span("handle"):
            pass
        consumer.poll()  # empty poll ends the process span

    def _consume_and_handle(self, consumer, num_messages: int) -> None:
        consumer.consume(num_messages)
        with self.tracer.start_as_current_span("handle"):
            pass
        consumer.consume(num_messages)  # empty consume ends the process span

    @staticmethod
    def _link_ids(span) -> list[tuple[int, int]]:
        return [(link.context.trace_id, link.context.span_id) for link in span.links]

    def _assert_child(self, child, parent) -> None:
        self.assertEqual(child.context.trace_id, parent.context.trace_id)
        self.assertEqual(child.parent.span_id, parent.context.span_id)

    # default: links, never a message parent

    def test_default_single_record_links_message_context(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 5, [_HEADER_A])])
        self._poll_and_handle(consumer)

        handle_span, process_span = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.name, "topic-1 process")
        self.assertIsNone(process_span.parent)
        self.assertNotEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self._assert_child(handle_span, process_span)

    def test_explicit_false_matches_default(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 2, 9, [_HEADER_A])],
            use_message_context_as_parent=False,
        )
        self._consume_and_handle(consumer, 1)

        handle_span, process_span = self.memory_exporter.get_finished_spans()
        self.assertIsNone(process_span.parent)
        self.assertNotEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self.assertEqual(process_span.attributes[MESSAGING_MESSAGE_ID], "topic-1.2.9")
        self._assert_child(handle_span, process_span)

    def test_default_batch_links_each_record(self) -> None:
        consumer = self._instrumented_consumer(
            [
                MockedMessage("topic-1", 0, 0, [_HEADER_A]),
                MockedMessage("topic-1", 1, 7, [_HEADER_B]),
            ]
        )
        self._consume_and_handle(consumer, 2)

        handle_span, process_span = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.name, "topic-1 process")
        self.assertIsNone(process_span.parent)
        self.assertNotIn(process_span.context.trace_id, (_TRACE_ID_A, _TRACE_ID_B))
        self.assertEqual(
            self._link_ids(process_span),
            [(_TRACE_ID_A, _SPAN_ID_A), (_TRACE_ID_B, _SPAN_ID_B)],
        )
        for attribute_key in _PER_MESSAGE_ATTRIBUTES:
            self.assertNotIn(attribute_key, process_span.attributes)
        self._assert_child(handle_span, process_span)

    def test_default_with_ambient_span_uses_ambient_parent(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 0, [_HEADER_A])])
        with self.tracer.start_as_current_span("loop"):
            self._poll_and_handle(consumer)

        handle_span, process_span, loop_span = self.memory_exporter.get_finished_spans()
        self._assert_child(process_span, loop_span)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self._assert_child(handle_span, process_span)

    def test_default_without_trace_context_creates_root_span(self) -> None:
        consumer = self._instrumented_consumer([MockedMessage("topic-1", 0, 0, [])])
        consumer.poll()
        consumer.poll()  # empty poll ends the process span

        (process_span,) = self.memory_exporter.get_finished_spans()
        self.assertIsNone(process_span.parent)
        self.assertTrue(process_span.context.is_valid)
        self.assertEqual(len(process_span.links), 0)

    # opt-in: the message context is the parent of a single-record span

    def test_opt_in_poll_uses_message_context_as_parent(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 0, 5, [_HEADER_A])],
            use_message_context_as_parent=True,
        )
        self._poll_and_handle(consumer)

        handle_span, process_span = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.name, "topic-1 process")
        self.assertEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(process_span.parent.span_id, _SPAN_ID_A)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self._assert_child(handle_span, process_span)

    def test_opt_in_consume_single_record_uses_message_context_as_parent(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 2, 9, [_HEADER_A])],
            use_message_context_as_parent=True,
        )
        self._consume_and_handle(consumer, 1)

        handle_span, process_span = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(process_span.parent.span_id, _SPAN_ID_A)
        self.assertEqual(self._link_ids(process_span), [(_TRACE_ID_A, _SPAN_ID_A)])
        self.assertEqual(process_span.attributes[SpanAttributes.MESSAGING_KAFKA_PARTITION], 2)
        self.assertEqual(process_span.attributes[SpanAttributes.MESSAGING_KAFKA_MESSAGE_OFFSET], 9)
        self.assertEqual(process_span.attributes[MESSAGING_MESSAGE_ID], "topic-1.2.9")
        self._assert_child(handle_span, process_span)

    def test_opt_in_batch_keeps_links(self) -> None:
        consumer = self._instrumented_consumer(
            [
                MockedMessage("topic-1", 0, 0, [_HEADER_A]),
                MockedMessage("topic-1", 1, 7, [_HEADER_B]),
            ],
            use_message_context_as_parent=True,
        )
        self._consume_and_handle(consumer, 2)

        handle_span, process_span = self.memory_exporter.get_finished_spans()
        self.assertIsNone(process_span.parent)
        self.assertNotIn(process_span.context.trace_id, (_TRACE_ID_A, _TRACE_ID_B))
        self.assertEqual(
            self._link_ids(process_span),
            [(_TRACE_ID_A, _SPAN_ID_A), (_TRACE_ID_B, _SPAN_ID_B)],
        )
        for attribute_key in _PER_MESSAGE_ATTRIBUTES:
            self.assertNotIn(attribute_key, process_span.attributes)
        self._assert_child(handle_span, process_span)

    def test_opt_in_with_ambient_span_links_ambient_context(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 0, 0, [_HEADER_A])],
            use_message_context_as_parent=True,
        )
        with self.tracer.start_as_current_span("loop"):
            self._poll_and_handle(consumer)

        handle_span, process_span, loop_span = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(process_span.parent.span_id, _SPAN_ID_A)
        self.assertEqual(
            self._link_ids(process_span),
            [
                (_TRACE_ID_A, _SPAN_ID_A),
                (loop_span.context.trace_id, loop_span.context.span_id),
            ],
        )
        self._assert_child(handle_span, process_span)

    def test_opt_in_missing_context_with_ambient_span_uses_ambient_parent(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 0, 0, [])],
            use_message_context_as_parent=True,
        )
        with self.tracer.start_as_current_span("loop"):
            self._poll_and_handle(consumer)

        handle_span, process_span, loop_span = self.memory_exporter.get_finished_spans()
        self._assert_child(process_span, loop_span)
        self.assertEqual(len(process_span.links), 0)
        self._assert_child(handle_span, process_span)

    def test_opt_in_invalid_context_creates_root_span(self) -> None:
        consumer = self._instrumented_consumer(
            [MockedMessage("topic-1", 0, 0, [_HEADER_INVALID])],
            use_message_context_as_parent=True,
        )
        consumer.poll()
        consumer.poll()  # empty poll ends the process span

        (process_span,) = self.memory_exporter.get_finished_spans()
        self.assertIsNone(process_span.parent)
        self.assertTrue(process_span.context.is_valid)
        self.assertEqual(len(process_span.links), 0)

    def test_instrument_passes_option_to_poll_wrapper(self) -> None:
        instrumentor = ConfluentKafkaInstrumentor()
        instrumentor.instrument(
            tracer_provider=self.tracer_provider,
            use_message_context_as_parent=True,
            emit_receive_span=False,
        )
        try:
            # AutoInstrumentedConsumer needs a broker to return messages, so call the
            # wrapt wrapper that instrument() installed with a stub consumer and a stub poll
            wrapper = AutoInstrumentedConsumer.poll._self_wrapper  # pylint: disable=no-member
            consumer = SimpleNamespace(config=_CONSUMER_CONFIG, _current_consume_span=None, _current_context_token=None)
            message = MockedMessage("topic-1", 0, 5, [_HEADER_A])
            wrapper(lambda *args, **kwargs: message, consumer, (), {})
            wrapper(lambda *args, **kwargs: None, consumer, (), {})
        finally:
            instrumentor.uninstrument()

        (process_span,) = self.memory_exporter.get_finished_spans()
        self.assertEqual(process_span.context.trace_id, _TRACE_ID_A)
        self.assertEqual(process_span.parent.span_id, _SPAN_ID_A)

    def test_uninstrument_removes_every_wrapper(self) -> None:
        wrapped = (
            (AutoInstrumentedProducer, "produce"),
            (AutoInstrumentedConsumer, "poll"),
            (AutoInstrumentedConsumer, "consume"),
            (AutoInstrumentedConsumer, "close"),
        )
        instrumentor = ConfluentKafkaInstrumentor()
        instrumentor.instrument(tracer_provider=self.tracer_provider)
        instrumentor.uninstrument()
        for cls, name in wrapped:
            self.assertFalse(hasattr(getattr(cls, name), "__wrapped__"), f"{cls.__name__}.{name} is still wrapped")

        # instrument() after uninstrument() installs exactly one wrapper layer
        instrumentor.instrument(tracer_provider=self.tracer_provider, use_message_context_as_parent=True)
        try:
            for cls, name in wrapped:
                inner = getattr(getattr(cls, name), "__wrapped__", None)
                self.assertIsNotNone(inner, f"{cls.__name__}.{name} is not wrapped")
                self.assertFalse(hasattr(inner, "__wrapped__"), f"{cls.__name__}.{name} is wrapped twice")
        finally:
            instrumentor.uninstrument()
