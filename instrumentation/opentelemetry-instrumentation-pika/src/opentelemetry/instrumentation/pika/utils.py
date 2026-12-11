# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable
from logging import getLogger
from os import environ
from typing import Any

from pika.adapters.blocking_connection import (
    _ConsumerDeliveryEvt,
    _QueueConsumerGeneratorInfo,
)
from pika.channel import Channel
from pika.spec import Basic, BasicProperties
from wrapt import ObjectProxy

from opentelemetry import context, propagate, trace
from opentelemetry.instrumentation.utils import is_instrumentation_enabled
from opentelemetry.propagators.textmap import CarrierT, Getter
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_NAME,
    NET_PEER_PORT,
)
from opentelemetry.semconv.trace import (
    MessagingOperationValues,
    SpanAttributes,
)
from opentelemetry.trace import SpanKind, Tracer
from opentelemetry.trace.span import Span
from opentelemetry.util.types import AttributeValue

_LOG = getLogger(__name__)

RABBITMQ_CLUSTER_NAME = "rabbitmq.cluster.name"
RABBITMQ_VHOST_NAME = "rabbitmq.vhost.name"

# Both attributes are in the semantic conventions but still at development
# stability, so they are opt-in.
OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME = "OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME"
OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME = "OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME"


def _is_opt_in_attribute_enabled(env_var_name: str) -> bool:
    return environ.get(env_var_name, "false").strip().lower() == "true"


def _capture_cluster_name() -> bool:
    return _is_opt_in_attribute_enabled(OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME)


def _capture_vhost_name() -> bool:
    return _is_opt_in_attribute_enabled(OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME)


class _PikaGetter(Getter[CarrierT]):  # type: ignore
    def get(self, carrier: CarrierT, key: str) -> list[str] | None:
        value = carrier.get(key, None)
        if value is None:
            return None
        return [value]

    def keys(self, carrier: CarrierT) -> list[str]:
        return []


_pika_getter = _PikaGetter()

HookT = Callable[[Span, bytes, BasicProperties], None]


def dummy_callback(span: Span, body: bytes, properties: BasicProperties): ...


def _decorate_callback(
    callback: Callable[[Channel, Basic.Deliver, BasicProperties, bytes], Any],
    tracer: Tracer,
    task_name: str,
    consume_hook: HookT = dummy_callback,
):
    def decorated_callback(
        channel: Channel,
        method: Basic.Deliver,
        properties: BasicProperties,
        body: bytes,
    ) -> Any:
        if not properties:
            properties = BasicProperties(headers={})
        if properties.headers is None:
            properties.headers = {}
        ctx = propagate.extract(properties.headers, getter=_pika_getter)
        if not ctx:
            ctx = context.get_current()
        token = context.attach(ctx)
        span = _get_span(
            tracer,
            channel,
            properties,
            destination=(method.exchange if method.exchange else method.routing_key),
            span_kind=SpanKind.CONSUMER,
            task_name=task_name,
            operation=MessagingOperationValues.RECEIVE,
        )
        try:
            with trace.use_span(span, end_on_exit=True):
                try:
                    consume_hook(span, body, properties)
                except Exception as hook_exception:  # pylint: disable=W0703
                    _LOG.exception(hook_exception)
                retval = callback(channel, method, properties, body)
        finally:
            if token:
                context.detach(token)
        return retval

    return decorated_callback


def _decorate_basic_publish(
    original_function: Callable[[str, str, bytes, BasicProperties, bool], Any],
    channel: Channel,
    tracer: Tracer,
    publish_hook: HookT = dummy_callback,
):
    def decorated_function(
        exchange: str,
        routing_key: str,
        body: bytes,
        properties: BasicProperties = None,
        mandatory: bool = False,
    ) -> Any:
        if not properties:
            properties = BasicProperties(headers={})
        if properties.headers is None:
            properties.headers = {}
        span = _get_span(
            tracer,
            channel,
            properties,
            destination=exchange if exchange else routing_key,
            span_kind=SpanKind.PRODUCER,
            task_name="(temporary)",
            operation=None,
        )
        if not span:
            return original_function(exchange, routing_key, body, properties, mandatory)
        with trace.use_span(span, end_on_exit=True):
            propagate.inject(properties.headers)
            try:
                publish_hook(span, body, properties)
            except Exception as hook_exception:  # pylint: disable=W0703
                _LOG.exception(hook_exception)
            retval = original_function(exchange, routing_key, body, properties, mandatory)
        return retval

    return decorated_function


def _get_span(
    tracer: Tracer,
    channel: Channel | None,
    properties: BasicProperties,
    task_name: str,
    destination: str,
    span_kind: SpanKind,
    operation: MessagingOperationValues | None = None,
) -> Span | None:
    if not is_instrumentation_enabled():
        return None
    task_name = properties.type if properties.type else task_name
    attributes = _get_attributes(channel, properties, destination, operation)
    return tracer.start_span(
        name=_generate_span_name(destination, operation),
        kind=span_kind,
        attributes=attributes,
    )


def _generate_span_name(task_name: str, operation: MessagingOperationValues | None) -> str:
    if not operation:
        return f"{task_name} send"
    return f"{task_name} {operation.value}"


def _get_attributes(
    channel: Channel | None,
    properties: BasicProperties,
    task_destination: str,
    operation: MessagingOperationValues | None = None,
) -> dict[str, AttributeValue]:
    attributes: dict[str, AttributeValue] = {
        messaging_attributes.MESSAGING_SYSTEM: messaging_attributes.MessagingSystemValues.RABBITMQ.value,
        SpanAttributes.MESSAGING_DESTINATION: task_destination,
    }
    if operation:
        attributes[SpanAttributes.MESSAGING_OPERATION] = operation.value
    else:
        attributes[SpanAttributes.MESSAGING_TEMP_DESTINATION] = True
    if properties.message_id:
        attributes[messaging_attributes.MESSAGING_MESSAGE_ID] = properties.message_id
    if properties.correlation_id:
        attributes[SpanAttributes.MESSAGING_CONVERSATION_ID] = properties.correlation_id
    if not channel:
        return attributes
    if not hasattr(channel.connection, "params"):
        connection = channel.connection._impl
    else:
        connection = channel.connection
    attributes[NET_PEER_NAME] = connection.params.host
    attributes[NET_PEER_PORT] = connection.params.port
    if _capture_vhost_name():
        vhost = connection.params.virtual_host
        if vhost:
            attributes[RABBITMQ_VHOST_NAME] = vhost
    if _capture_cluster_name():
        cluster_name = connection.server_properties.get("cluster_name")
        if cluster_name:
            attributes[RABBITMQ_CLUSTER_NAME] = cluster_name
    return attributes


# pylint:disable=abstract-method
class ReadyMessagesDequeProxy(ObjectProxy):
    def __init__(
        self,
        wrapped,
        queue_consumer_generator: _QueueConsumerGeneratorInfo,
        tracer: Tracer | None,
        consume_hook: HookT = dummy_callback,
    ):
        super().__init__(wrapped)
        self._self_active_token = None
        self._self_tracer = tracer
        self._self_consume_hook = consume_hook
        self._self_queue_consumer_generator = queue_consumer_generator

    def popleft(self, *args, **kwargs):
        try:
            # end active context if exists
            if self._self_active_token:
                context.detach(self._self_active_token)
        except Exception as inst_exception:  # pylint: disable=W0703
            _LOG.exception(inst_exception)

        evt = self.__wrapped__.popleft(*args, **kwargs)  # pylint:disable=no-member

        try:
            # If a new message was received, create a span and set as active context
            if isinstance(evt, _ConsumerDeliveryEvt):
                method = evt.method
                properties = evt.properties
                if not properties:
                    properties = BasicProperties(headers={})
                if properties.headers is None:
                    properties.headers = {}
                ctx = propagate.extract(properties.headers, getter=_pika_getter)
                if not ctx:
                    ctx = context.get_current()
                message_ctx_token = context.attach(ctx)
                span = _get_span(
                    self._self_tracer,
                    None,
                    properties,
                    destination=(method.exchange if method.exchange else method.routing_key),
                    span_kind=SpanKind.CONSUMER,
                    task_name=self._self_queue_consumer_generator.consumer_tag,
                    operation=MessagingOperationValues.RECEIVE,
                )
                try:
                    if message_ctx_token:
                        context.detach(message_ctx_token)
                    self._self_active_token = context.attach(trace.set_span_in_context(span))
                    self._self_consume_hook(span, evt.body, properties)
                except Exception as hook_exception:  # pylint: disable=W0703
                    _LOG.exception(hook_exception)
                finally:
                    # We must end the span here, because the next place we can hook
                    # is not the end of the user code, but only when the next message
                    # arrives. we still set this span's context as the active context
                    # so spans created by user code that handles this message will be
                    # children of this one.
                    span.end()
        except Exception as inst_exception:  # pylint: disable=W0703
            _LOG.exception(inst_exception)

        return evt
