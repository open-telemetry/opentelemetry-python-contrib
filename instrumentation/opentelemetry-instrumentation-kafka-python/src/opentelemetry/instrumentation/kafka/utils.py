# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import json
from collections.abc import Callable
from logging import getLogger

from kafka.record.abc import ABCRecord

from opentelemetry import context, propagate, trace
from opentelemetry.propagators import textmap
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv.trace import SpanAttributes
from opentelemetry.trace import Tracer
from opentelemetry.trace.span import Span
from opentelemetry.util.types import AttributeValue

_LOG = getLogger(__name__)


class KafkaPropertiesExtractor:
    @staticmethod
    def extract_bootstrap_servers(instance):
        return instance.config.get("bootstrap_servers")

    @staticmethod
    def _extract_argument(key, position, default_value, args, kwargs):
        if len(args) > position:
            return args[position]
        return kwargs.get(key, default_value)

    @staticmethod
    def extract_send_topic(args, kwargs):
        """extract topic from `send` method arguments in KafkaProducer class"""
        return KafkaPropertiesExtractor._extract_argument("topic", 0, "unknown", args, kwargs)

    @staticmethod
    def extract_send_headers(args, kwargs):
        """extract headers from `send` method arguments in KafkaProducer class"""
        return KafkaPropertiesExtractor._extract_argument("headers", 3, None, args, kwargs)

    @staticmethod
    def extract_send_partition(future) -> int | None:
        """Extract the assigned partition from the future returned by `send`.

        `send()` resolves the partition internally (randomly for keyless
        messages), so it must be read back from the future rather than
        recomputed with the partitioner.
        """
        try:
            return future._produce_future.topic_partition[1]
        except (AttributeError, IndexError, TypeError) as exception:
            _LOG.debug("Unable to extract partition: %s", exception)
            return None


ProduceHookT = Callable[[Span, list, dict], None] | None
ConsumeHookT = Callable[[Span, ABCRecord, list, dict], None] | None


class KafkaContextGetter(textmap.Getter[textmap.CarrierT]):
    def get(self, carrier: textmap.CarrierT, key: str) -> list[str] | None:
        if carrier is None:
            return None

        for item_key, value in carrier:
            if item_key == key:
                if value is not None:
                    return [value.decode()]
        return None

    def keys(self, carrier: textmap.CarrierT) -> list[str]:
        if carrier is None:
            return []
        return [key for (key, value) in carrier]


class KafkaContextSetter(textmap.Setter[textmap.CarrierT]):
    def set(self, carrier: textmap.CarrierT, key: str, value: str) -> None:
        if carrier is None or key is None:
            return

        if value:
            value = value.encode()
        carrier[:] = [item for item in carrier if item[0] != key]
        carrier.append((key, value))


_kafka_getter = KafkaContextGetter()
_kafka_setter = KafkaContextSetter()


def _get_attributes(
    bootstrap_servers: list[str],
    topic: str,
    partition: int | None = None,
) -> dict[str, AttributeValue]:
    attributes: dict[str, AttributeValue] = {
        messaging_attributes.MESSAGING_SYSTEM: messaging_attributes.MessagingSystemValues.KAFKA.value,
        SpanAttributes.MESSAGING_DESTINATION: topic,
        SpanAttributes.MESSAGING_URL: json.dumps(bootstrap_servers),
    }
    if partition is not None:
        attributes[SpanAttributes.MESSAGING_KAFKA_PARTITION] = partition
    return attributes


def _get_span_name(operation: str, topic: str):
    return f"{topic} {operation}"


def _wrap_send(tracer: Tracer, produce_hook: ProduceHookT) -> Callable:
    def _traced_send(func, instance, args, kwargs):
        # Inject into a copy, so the caller's list is left as it was and
        # reusing it for the next send does not carry this span's context.
        headers = KafkaPropertiesExtractor.extract_send_headers(args, kwargs)
        headers = [] if headers is None else list(headers)
        if len(args) > 3:
            args = (*args[:3], headers, *args[4:])
        else:
            kwargs["headers"] = headers

        topic = KafkaPropertiesExtractor.extract_send_topic(args, kwargs)
        bootstrap_servers = KafkaPropertiesExtractor.extract_bootstrap_servers(instance)
        span_name = _get_span_name("send", topic)
        attributes = _get_attributes(bootstrap_servers, topic)
        with tracer.start_as_current_span(span_name, kind=trace.SpanKind.PRODUCER, attributes=attributes) as span:
            propagate.inject(
                headers,
                context=trace.set_span_in_context(span),
                setter=_kafka_setter,
            )
            try:
                if callable(produce_hook):
                    produce_hook(span, args, kwargs)
            except Exception as hook_exception:  # pylint: disable=W0703
                _LOG.exception(hook_exception)

            future = func(*args, **kwargs)
            partition = KafkaPropertiesExtractor.extract_send_partition(future)
            if partition is not None:
                span.set_attribute(SpanAttributes.MESSAGING_KAFKA_PARTITION, partition)
            return future

    return _traced_send


def _create_consumer_span(
    tracer,
    consume_hook,
    record,
    extracted_context,
    bootstrap_servers,
    args,
    kwargs,
):
    span_name = _get_span_name("receive", record.topic)
    attributes = _get_attributes(bootstrap_servers, record.topic, record.partition)
    with tracer.start_as_current_span(
        span_name,
        context=extracted_context,
        kind=trace.SpanKind.CONSUMER,
        attributes=attributes,
    ) as span:
        new_context = trace.set_span_in_context(span, extracted_context)
        token = context.attach(new_context)
        try:
            if callable(consume_hook):
                consume_hook(span, record, args, kwargs)
        except Exception as hook_exception:  # pylint: disable=W0703
            _LOG.exception(hook_exception)
        if token:
            context.detach(token)


def _wrap_next(
    tracer: Tracer,
    consume_hook: ConsumeHookT,
) -> Callable:
    def _traced_next(func, instance, args, kwargs):
        record = func(*args, **kwargs)

        if record:
            bootstrap_servers = KafkaPropertiesExtractor.extract_bootstrap_servers(instance)

            extracted_context = propagate.extract(record.headers, getter=_kafka_getter)
            _create_consumer_span(
                tracer,
                consume_hook,
                record,
                extracted_context,
                bootstrap_servers,
                args,
                kwargs,
            )
        return record

    return _traced_next
