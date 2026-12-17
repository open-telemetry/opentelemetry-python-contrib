# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""
Instrument confluent-kafka-python to report instrumentation-confluent-kafka produced and consumed messages

Usage
-----

.. code:: python

    from opentelemetry.instrumentation.confluent_kafka import ConfluentKafkaInstrumentor
    from confluent_kafka import Producer, Consumer

    # Instrument kafka
    ConfluentKafkaInstrumentor().instrument()

    # report a span of type producer with the default settings
    conf1 = {'bootstrap.servers': "localhost:9092"}
    producer = Producer(conf1)
    producer.produce('my-topic',b'raw_bytes')
    conf2 = {'bootstrap.servers': "localhost:9092", 'group.id': "foo", 'auto.offset.reset': 'smallest'}
    # report a span of type consumer with the default settings
    consumer = Consumer(conf2)

    def msg_process(msg):
        print(msg)

    def basic_consume_loop(consumer, topics):
        try:
            consumer.subscribe(topics)
            running = True
            while running:
                msg = consumer.poll(timeout=1.0)
                if msg is None: continue
                if msg.error():
                    if msg.error().code() == KafkaError._PARTITION_EOF:
                        # End of partition event
                        sys.stderr.write(f"{msg.topic()} [{msg.partition()}] reached end at offset {msg.offset()}")
                    elif msg.error():
                        raise KafkaException(msg.error())
                else:
                    msg_process(msg)
        finally:
            # Close down consumer to commit final offsets.
            consumer.close()

    basic_consume_loop(consumer, ["my-topic"])

The ``_instrument()`` method accepts the following keyword args:

- **tracer_provider** (TracerProvider) - an optional tracer provider
- **use_message_context_as_parent** (bool) - use the message trace context as the parent of the consumer ``process`` span when one message is returned. Defaults to ``False``. See `Trace context on the consumer`_.
- **emit_receive_span** (bool) - create a ``recv`` span around each consumer ``poll()`` and ``consume()`` call. Defaults to ``True``. See `Trace context on the consumer`_.
- **instrument_producer** (Callable) - a function with extra user-defined logic to be performed before sending the message

  Function signature:

  .. code:: python

      def instrument_producer(producer: Producer, tracer_provider=None): ...

- **instrument_consumer** (Callable) - a function with extra user-defined logic to be performed after consuming a message

  Function signature:

  .. code:: python

      def instrument_consumer(
          consumer: Consumer, tracer_provider=None, use_message_context_as_parent=False, emit_receive_span=True
      ): ...

For example:

.. code:: python

    from opentelemetry.instrumentation.confluent_kafka import ConfluentKafkaInstrumentor
    from opentelemetry.trace import get_tracer_provider

    from confluent_kafka import Producer, Consumer

    inst = ConfluentKafkaInstrumentor()
    tracer_provider = get_tracer_provider()

    p = Producer({'bootstrap.servers': 'localhost:9092'})
    c = Consumer({
        'bootstrap.servers': 'localhost:9092',
        'group.id': 'mygroup',
        'auto.offset.reset': 'earliest'
    })

    # instrument confluent kafka with produce and consume hooks
    p = inst.instrument_producer(p, tracer_provider)
    c = inst.instrument_consumer(c, tracer_provider=tracer_provider)

    # Using kafka as normal now will automatically generate spans,
    # including user custom attributes added from the hooks
    conf = {'bootstrap.servers': "localhost:9092"}
    p.produce('my-topic',b'raw_bytes')
    msg = c.poll()

Trace context on the consumer
-----------------------------

By default, each ``poll()`` or ``consume()`` call on the consumer runs inside a
``recv`` span. The consumer creates the ``recv`` span for every call, also when
the call returns no message. The ``recv`` span takes the context that is
current when the application calls ``poll()`` or ``consume()`` as its parent,
or is a root span when there is none.

The consumer also creates one ``process`` span per ``poll()`` or ``consume()``
call that returns at least one message. The span stays current until the next
call on the same consumer, so spans the application starts while it handles the
messages become children of the ``process`` span.

By default, the ``recv`` span is the parent of the ``process`` span. The
``process`` span adds a link to the trace context found in the headers of each
message. The trace shape is the same for one message and for a batch.

With ``emit_receive_span=False``, the consumer creates no ``recv`` span, so a
call that returns no message creates no span. The ``process`` span then takes
the context that is current when the application calls ``poll()`` or
``consume()`` as its parent, or is a root span when there is none.

.. code:: python

    ConfluentKafkaInstrumentor().instrument(emit_receive_span=False)
    # or, for one consumer
    c = inst.instrument_consumer(c, emit_receive_span=False)

With ``use_message_context_as_parent=True``, a ``process`` span for one message
uses the trace context from the message headers as its parent, so the producer
span is its direct parent. The span also links to that message context. The
``process`` span also links to the ``recv`` span. With
``emit_receive_span=False``, it links instead to the span that is current when
the application calls the consumer, if there is one. A ``process`` span for
more than one message keeps the default behavior, because the messages can
belong to different traces. A message with no valid trace context also keeps
the default behavior.

The two options are independent. With ``use_message_context_as_parent=True``,
no span is a child of the ``recv`` span, so each ``recv`` span is a trace of
one span. If you do not use the ``recv`` spans, also set
``emit_receive_span=False``.

.. code:: python

    ConfluentKafkaInstrumentor().instrument(use_message_context_as_parent=True)
    # or, for one consumer
    c = inst.instrument_consumer(c, use_message_context_as_parent=True)

A ``process`` span for more than one message carries no partition, offset or
message id, because those identify one message. An application that needs one
span per message can extract the context from the message headers and start a
span with that context as the parent.

"""

from collections.abc import Collection

import confluent_kafka
import wrapt
from confluent_kafka import Consumer, Producer

from opentelemetry import context, propagate, trace
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MessagingOperationTypeValues,
)
from opentelemetry.trace import Tracer

from .package import _instruments
from .utils import (
    KafkaPropertiesExtractor,
    _create_new_consume_span,
    _end_current_consume_span,
    _get_attributes,
    _get_span_name,
    _kafka_setter,
    _receive_span,
)
from .version import __version__


def _capture_config(args, kwargs):
    """Return the config dict that was passed to a Producer/Consumer
    constructor, regardless of whether it was supplied positionally, as
    ``conf=`` kwarg, or (for Consumer) expanded as **kwargs."""
    if args and isinstance(args[0], dict):
        return args[0]
    conf = kwargs.get("conf")
    if isinstance(conf, dict):
        return conf
    # confluent_kafka.Consumer also supports Consumer(**conf) — in that case
    # the kwargs themselves are the config.
    if kwargs:
        return dict(kwargs)
    return None


class AutoInstrumentedProducer(Producer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config = _capture_config(args, kwargs)

    # This method is deliberately implemented in order to allow wrapt to wrap this function
    def produce(self, topic, value=None, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg,useless-super-delegation
        super().produce(topic, value, *args, **kwargs)


class AutoInstrumentedConsumer(Consumer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.config = _capture_config(args, kwargs)
        self._current_consume_span = None

    # This method is deliberately implemented in order to allow wrapt to wrap this function
    def poll(self, timeout=-1):  # pylint: disable=useless-super-delegation
        return super().poll(timeout)

    # This method is deliberately implemented in order to allow wrapt to wrap this function
    def consume(self, *args, **kwargs):  # pylint: disable=useless-super-delegation
        return super().consume(*args, **kwargs)

    # This method is deliberately implemented in order to allow wrapt to wrap this function
    def close(self):  # pylint: disable=useless-super-delegation
        return super().close()


class ProxiedProducer(Producer):
    def __init__(self, producer: Producer, tracer: Tracer):
        self._producer = producer
        self._tracer = tracer
        # Surface the wrapped producer's config (if any) so that
        # KafkaPropertiesExtractor.extract_bootstrap_servers can read it
        # through this proxy.
        self.config = getattr(producer, "config", None)

    def flush(self, timeout=-1):
        return self._producer.flush(timeout)

    def poll(self, timeout=-1):
        return self._producer.poll(timeout)

    def purge(self, in_queue=True, in_flight=True, blocking=True):
        self._producer.purge(in_queue, in_flight, blocking)

    def produce(self, topic, value=None, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg
        new_kwargs = kwargs.copy()
        new_kwargs["topic"] = topic
        new_kwargs["value"] = value

        return ConfluentKafkaInstrumentor.wrap_produce(self._producer.produce, self, self._tracer, args, new_kwargs)

    def original_producer(self):
        return self._producer


class ProxiedConsumer(Consumer):
    def __init__(
        self,
        consumer: Consumer,
        tracer: Tracer,
        use_message_context_as_parent: bool = False,
        emit_receive_span: bool = True,
    ):
        self._consumer = consumer
        self._tracer = tracer
        self._use_message_context_as_parent = use_message_context_as_parent
        self._emit_receive_span = emit_receive_span
        self._current_consume_span = None
        self._current_context_token = None
        # See ProxiedProducer.__init__ for rationale.
        self.config = getattr(consumer, "config", None)

    def close(self, *args, **kwargs):
        return ConfluentKafkaInstrumentor.wrap_close(self._consumer.close, self, args, kwargs)

    def committed(self, partitions, timeout=-1):
        return self._consumer.committed(partitions, timeout)

    def commit(self, *args, **kwargs):
        return self._consumer.commit(*args, **kwargs)

    def consume(self, *args, **kwargs):
        return ConfluentKafkaInstrumentor.wrap_consume(
            self._consumer.consume,
            self,
            self._tracer,
            args,
            kwargs,
            use_message_context_as_parent=self._use_message_context_as_parent,
            emit_receive_span=self._emit_receive_span,
        )

    def get_watermark_offsets(self, partition, timeout=-1, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg
        return self._consumer.get_watermark_offsets(partition, timeout, *args, **kwargs)

    def offsets_for_times(self, partitions, timeout=-1):
        return self._consumer.offsets_for_times(partitions, timeout)

    def poll(self, timeout=-1):
        return ConfluentKafkaInstrumentor.wrap_poll(
            self._consumer.poll,
            self,
            self._tracer,
            [timeout],
            {},
            use_message_context_as_parent=self._use_message_context_as_parent,
            emit_receive_span=self._emit_receive_span,
        )

    def subscribe(self, topics, on_assign=lambda *args: None, *args, **kwargs):  # pylint: disable=keyword-arg-before-vararg
        self._consumer.subscribe(topics, on_assign, *args, **kwargs)

    def original_consumer(self):
        return self._consumer


class ConfluentKafkaInstrumentor(BaseInstrumentor):
    """An instrumentor for confluent kafka module
    See `BaseInstrumentor`
    """

    @staticmethod
    def instrument_producer(producer: Producer, tracer_provider=None) -> ProxiedProducer:
        tracer = trace.get_tracer(
            __name__,
            __version__,
            tracer_provider=tracer_provider,
            schema_url="https://opentelemetry.io/schemas/1.11.0",
        )

        manual_producer = ProxiedProducer(producer, tracer)

        return manual_producer

    @staticmethod
    def instrument_consumer(
        consumer: Consumer,
        tracer_provider=None,
        use_message_context_as_parent: bool = False,
        emit_receive_span: bool = True,
    ) -> ProxiedConsumer:
        tracer = trace.get_tracer(
            __name__,
            __version__,
            tracer_provider=tracer_provider,
            schema_url="https://opentelemetry.io/schemas/1.11.0",
        )

        manual_consumer = ProxiedConsumer(
            consumer,
            tracer,
            use_message_context_as_parent=use_message_context_as_parent,
            emit_receive_span=emit_receive_span,
        )

        return manual_consumer

    @staticmethod
    def uninstrument_producer(producer: Producer) -> Producer:
        if isinstance(producer, ProxiedProducer):
            return producer.original_producer()
        return producer

    @staticmethod
    def uninstrument_consumer(consumer: Consumer) -> Consumer:
        if isinstance(consumer, ProxiedConsumer):
            return consumer.original_consumer()
        return consumer

    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments

    def _instrument(self, **kwargs):
        # TODO: should probably wrap methods directly instead of going through
        # these classes. Hopefully it'll make the patching work if called after
        # the original classes have already been imported,  #4270
        self._original_kafka_producer = confluent_kafka.Producer
        self._original_kafka_consumer = confluent_kafka.Consumer

        confluent_kafka.Producer = AutoInstrumentedProducer
        confluent_kafka.Consumer = AutoInstrumentedConsumer

        tracer_provider = kwargs.get("tracer_provider")
        tracer = trace.get_tracer(
            __name__,
            __version__,
            tracer_provider=tracer_provider,
            schema_url="https://opentelemetry.io/schemas/1.11.0",
        )

        self._tracer = tracer
        use_message_context_as_parent = bool(kwargs.get("use_message_context_as_parent", False))
        emit_receive_span = bool(kwargs.get("emit_receive_span", True))

        def _inner_wrap_produce(func, instance, args, kwargs):
            return ConfluentKafkaInstrumentor.wrap_produce(func, instance, self._tracer, args, kwargs)

        def _inner_wrap_poll(func, instance, args, kwargs):
            return ConfluentKafkaInstrumentor.wrap_poll(
                func,
                instance,
                self._tracer,
                args,
                kwargs,
                use_message_context_as_parent=use_message_context_as_parent,
                emit_receive_span=emit_receive_span,
            )

        def _inner_wrap_consume(func, instance, args, kwargs):
            return ConfluentKafkaInstrumentor.wrap_consume(
                func,
                instance,
                self._tracer,
                args,
                kwargs,
                use_message_context_as_parent=use_message_context_as_parent,
                emit_receive_span=emit_receive_span,
            )

        def _inner_wrap_close(func, instance, args, kwargs):
            return ConfluentKafkaInstrumentor.wrap_close(func, instance, args, kwargs)

        wrapt.wrap_function_wrapper(
            AutoInstrumentedProducer,
            "produce",
            _inner_wrap_produce,
        )

        wrapt.wrap_function_wrapper(
            AutoInstrumentedConsumer,
            "poll",
            _inner_wrap_poll,
        )

        wrapt.wrap_function_wrapper(
            AutoInstrumentedConsumer,
            "consume",
            _inner_wrap_consume,
        )

        wrapt.wrap_function_wrapper(
            AutoInstrumentedConsumer,
            "close",
            _inner_wrap_close,
        )

    def _uninstrument(self, **kwargs):
        confluent_kafka.Producer = self._original_kafka_producer
        confluent_kafka.Consumer = self._original_kafka_consumer

        unwrap(AutoInstrumentedProducer, "produce")
        unwrap(AutoInstrumentedConsumer, "poll")
        unwrap(AutoInstrumentedConsumer, "consume")
        unwrap(AutoInstrumentedConsumer, "close")

    @staticmethod
    def wrap_produce(func, instance, tracer, args, kwargs):
        topic = KafkaPropertiesExtractor.extract_produce_topic(args, kwargs)

        headers = KafkaPropertiesExtractor.extract_produce_headers(args, kwargs)
        if headers is None:
            headers = []
            kwargs["headers"] = headers

        partition = KafkaPropertiesExtractor.extract_produce_partition(args, kwargs)

        span_name = _get_span_name("send", topic)
        bootstrap_servers = KafkaPropertiesExtractor.extract_bootstrap_servers(instance)
        attributes = _get_attributes(
            topic,
            partition=partition,
            operation=MessagingOperationTypeValues.PUBLISH,
            bootstrap_servers=bootstrap_servers,
        )
        with tracer.start_as_current_span(name=span_name, kind=trace.SpanKind.PRODUCER, attributes=attributes):
            propagate.inject(
                headers,
                setter=_kafka_setter,
            )
            return func(*args, **kwargs)

    @staticmethod
    def wrap_poll(
        func,
        instance,
        tracer,
        args,
        kwargs,
        use_message_context_as_parent: bool = False,
        emit_receive_span: bool = True,
    ):
        if instance._current_consume_span:
            _end_current_consume_span(instance)

        # The receive span covers the poll call, also when the call returns no
        # message. The process span starts inside it, so the receive span is the
        # current span when the process span is created. With
        # emit_receive_span=False there is no receive span, and a poll that
        # returns no message creates no span.
        with _receive_span(tracer, emit_receive_span):
            record = func(*args, **kwargs)

            # a Message with a null or empty value is falsy, so test for None
            if record is not None:
                bootstrap_servers = KafkaPropertiesExtractor.extract_bootstrap_servers(instance)
                attributes = _get_attributes(
                    record.topic(),
                    partition=record.partition(),
                    offset=record.offset(),
                    operation=MessagingOperationTypeValues.PROCESS,
                    bootstrap_servers=bootstrap_servers,
                )
                _create_new_consume_span(instance, tracer, [record], attributes, use_message_context_as_parent)

        # attach after the receive span is no longer current, so that the process
        # span stays current until the next call on this consumer
        if record is not None:
            instance._current_context_token = context.attach(trace.set_span_in_context(instance._current_consume_span))

        return record

    @staticmethod
    def wrap_consume(
        func,
        instance,
        tracer,
        args,
        kwargs,
        use_message_context_as_parent: bool = False,
        emit_receive_span: bool = True,
    ):
        if instance._current_consume_span:
            _end_current_consume_span(instance)

        # See wrap_poll for the relation between the receive span and the process
        # span. One process span accounts for all the records of the call.
        with _receive_span(tracer, emit_receive_span):
            records = func(*args, **kwargs)

            if len(records) > 0:
                bootstrap_servers = KafkaPropertiesExtractor.extract_bootstrap_servers(instance)
                # partition, offset and message id identify one record, so they are
                # only set when consume returned exactly one record
                partition = records[0].partition() if len(records) == 1 else None
                offset = records[0].offset() if len(records) == 1 else None
                attributes = _get_attributes(
                    records[0].topic(),
                    partition=partition,
                    offset=offset,
                    operation=MessagingOperationTypeValues.PROCESS,
                    bootstrap_servers=bootstrap_servers,
                )
                _create_new_consume_span(instance, tracer, records, attributes, use_message_context_as_parent)

        if len(records) > 0:
            instance._current_context_token = context.attach(trace.set_span_in_context(instance._current_consume_span))

        return records

    @staticmethod
    def wrap_close(func, instance, args, kwargs):
        if instance._current_consume_span:
            _end_current_consume_span(instance)
        func(*args, **kwargs)
