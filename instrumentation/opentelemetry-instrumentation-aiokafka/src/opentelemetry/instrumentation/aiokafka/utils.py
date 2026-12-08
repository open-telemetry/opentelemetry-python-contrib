# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable, MutableSequence, Sequence
from importlib import import_module
from logging import getLogger
from typing import (
    TYPE_CHECKING,
    Any,
    Protocol,
    cast,
)

import aiokafka

from opentelemetry import context, propagate, trace
from opentelemetry.context import Context
from opentelemetry.propagators import textmap
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv.attributes import server_attributes
from opentelemetry.trace import Tracer
from opentelemetry.trace.span import Span

if TYPE_CHECKING:
    from aiokafka.structs import RecordMetadata

    class AIOKafkaGetOneProto(Protocol):
        async def __call__(self, *partitions: aiokafka.TopicPartition) -> aiokafka.ConsumerRecord[object, object]: ...

    class AIOKafkaGetManyProto(Protocol):
        async def __call__(
            self,
            *partitions: aiokafka.TopicPartition,
            timeout_ms: int = 0,
            max_records: int | None = None,
        ) -> dict[
            aiokafka.TopicPartition,
            list[aiokafka.ConsumerRecord[object, object]],
        ]: ...

    class AIOKafkaSendProto(Protocol):
        async def __call__(
            self,
            topic: str,
            value: object | None = None,
            key: object | None = None,
            partition: int | None = None,
            timestamp_ms: int | None = None,
            headers: HeadersT | None = None,
        ) -> asyncio.Future[RecordMetadata]: ...

    ProduceHookT = Callable[[Span, tuple[Any, ...], dict[str, Any]], Awaitable[None]]

    ConsumeHookT = Callable[
        [
            Span,
            aiokafka.ConsumerRecord[object, object],
            tuple[aiokafka.TopicPartition, ...],
            dict[str, Any],
        ],
        Awaitable[None],
    ]

    HeadersT = Sequence[tuple[str, bytes | None]]

_LOG = getLogger(__name__)


def _extract_bootstrap_servers(
    client: aiokafka.AIOKafkaClient,
) -> str | list[str]:
    return client._bootstrap_servers


def _extract_cluster_id_from_client(
    client: aiokafka.AIOKafkaClient,
) -> str | None:
    cluster_id: str | None = getattr(client, "_otel_cluster_id", None)
    return cluster_id if cluster_id else None


_CLUSTER_ID_FAILURE_BACKOFF_SECS = 300  # 5 minutes


def _remember(client: aiokafka.AIOKafkaClient, name: str, value: object) -> None:
    # setattr, because the cache lives on the client and the type does not
    # declare these private attributes.
    setattr(client, name, value)


# Only a v2+ MetadataResponse carries a cluster id.
_MIN_CLUSTER_ID_METADATA_VERSION = 2

# ``MetadataRequest`` has two shapes across the versions we support: 0.13 made it
# a callable builder with ``prepare()``, which AIOKafkaConnection.send needs, while
# 0.9 through 0.12 export a plain list of versioned request classes. aiokafka
# vendored this module in 0.9; 0.8.x still takes it from kafka-python.
try:
    from aiokafka.protocol.metadata import MetadataRequest as _MetadataRequest
except ImportError:
    # aiokafka 0.8.x has no vendored protocol module and depends on
    # kafka-python for it. Imported dynamically because that package is not a
    # declared dependency of the versions this is typechecked against.
    try:
        _MetadataRequest = import_module("kafka.protocol.metadata").MetadataRequest
    except ImportError:
        _MetadataRequest = None


def _build_metadata_request() -> Any | None:
    """Build a metadata request that can carry a cluster id back.

    Returns ``None`` when no supported request version is available, so the
    caller can skip the lookup instead of sending something the broker or the
    connection will reject.
    """
    request_api: Any = _MetadataRequest
    if request_api is None:
        return None
    if isinstance(request_api, list):
        # Lowest version that still carries a cluster id. Before 0.13 the
        # connection writes the struct without negotiating a version, so a
        # request newer than the broker gets an off-schema reply and the
        # connection -- shared with the application -- is closed as out of
        # sync. v2 needs only Kafka 0.10; v5 would need 1.0.
        for request_class in cast("list[Any]", request_api):
            if getattr(request_class, "API_VERSION", -1) >= _MIN_CLUSTER_ID_METADATA_VERSION:
                return request_class(topics=[])
        return None
    return request_api(topics=[], allow_auto_topic_creation=False)


async def _fetch_and_cache_cluster_id(
    client: aiokafka.AIOKafkaClient,
) -> None:
    if getattr(client, "_otel_cluster_id", None):
        return

    failure_time: float | None = getattr(client, "_otel_cluster_id_failure_time", None)
    if failure_time is not None and time.monotonic() - failure_time < _CLUSTER_ID_FAILURE_BACKOFF_SECS:
        return

    request = _build_metadata_request()
    if request is None:
        return

    # Stamped before the first await so every exit honours the backoff, including
    # the no-node path below. Cleared again only once an id actually arrives.
    _remember(client, "_otel_cluster_id_failure_time", time.monotonic())

    try:
        node_id: int | None = cast(int | None, client.get_random_node())
        if node_id is None:
            await client.force_metadata_update()
            node_id = cast(int | None, client.get_random_node())
        if node_id is None:
            return
        response: object = await cast(Any, client).send(node_id, request)
        cluster_id: str = getattr(response, "cluster_id", "") or ""
        if cluster_id:
            _remember(client, "_otel_cluster_id", cluster_id)
            _remember(client, "_otel_cluster_id_failure_time", None)
    except Exception:  # pylint: disable=broad-except
        pass


async def _resolve_cluster_id(client: aiokafka.AIOKafkaClient) -> str | None:
    """Return the cached cluster id, resolving it first if it is still unknown.

    Resolution normally happens once, when the client starts, so this is just an
    attribute read. It retries only when that attempt came back empty -- a broker
    not reachable yet, say -- and the retry is throttled by
    ``_CLUSTER_ID_FAILURE_BACKOFF_SECS``, so a client that can never report an id
    does not ask again for every record.
    """
    cluster_id = _extract_cluster_id_from_client(client)
    if cluster_id:
        return cluster_id
    await _fetch_and_cache_cluster_id(client)
    return _extract_cluster_id_from_client(client)


def _extract_client_id(client: aiokafka.AIOKafkaClient) -> str:
    return client._client_id


def _extract_consumer_group(
    consumer: aiokafka.AIOKafkaConsumer,
) -> str | None:
    return consumer._group_id  # type: ignore[reportUnknownVariableType]


def _extract_argument(
    key: str,
    position: int,
    default_value: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    if len(args) > position:
        return args[position]
    return kwargs.get(key, default_value)


def _extract_send_topic(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """extract topic from `send` method arguments in AIOKafkaProducer class"""
    return _extract_argument("topic", 0, "unknown", args, kwargs)


def _extract_send_value(args: tuple[Any, ...], kwargs: dict[str, Any]) -> object | None:
    """extract value from `send` method arguments in AIOKafkaProducer class"""
    return _extract_argument("value", 1, None, args, kwargs)


def _extract_send_key(args: tuple[Any, ...], kwargs: dict[str, Any]) -> object | None:
    """extract key from `send` method arguments in AIOKafkaProducer class"""
    return _extract_argument("key", 2, None, args, kwargs)


def _extract_send_headers(args: tuple[Any, ...], kwargs: dict[str, Any]) -> HeadersT | None:
    """extract headers from `send` method arguments in AIOKafkaProducer class"""
    return _extract_argument("headers", 5, None, args, kwargs)


def _move_headers_to_kwargs(args: tuple[Any], kwargs: dict[str, Any]) -> tuple[tuple[Any], dict[str, Any]]:
    """Move headers from args to kwargs"""
    if len(args) > 5:
        kwargs["headers"] = args[5]
    return args[:5], kwargs


def _deserialize_key(key: object | None) -> str | None:
    if key is None:
        return None

    if isinstance(key, bytes):
        with contextlib.suppress(UnicodeDecodeError):
            return key.decode()

    return str(key)


async def _extract_send_partition(
    instance: aiokafka.AIOKafkaProducer,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> int | None:
    """extract partition `send` method arguments, using the `_partition` method in AIOKafkaProducer class"""
    try:
        topic = _extract_send_topic(args, kwargs)
        key = _extract_send_key(args, kwargs)
        value = _extract_send_value(args, kwargs)
        partition = _extract_argument("partition", 3, None, args, kwargs)
        key_bytes = cast(
            "bytes | None",
            instance._key_serializer(key)  # type: ignore[reportUnknownMemberType]
            if instance._key_serializer  # type: ignore[reportUnknownMemberType]
            else key,
        )
        value_bytes = cast(
            "bytes | None",
            instance._value_serializer(value)  # type: ignore[reportUnknownMemberType]
            if instance._value_serializer  # type: ignore[reportUnknownMemberType]
            else value,
        )
        valid_types = (bytes, bytearray, memoryview, type(None))
        if type(key_bytes) not in valid_types or type(value_bytes) not in valid_types:
            return None

        await instance.client._wait_on_metadata(topic)  # type: ignore[reportUnknownMemberType]

        return instance._partition(  # type: ignore[reportUnknownMemberType]
            topic, partition, key, value, key_bytes, value_bytes
        )
    except Exception as exception:  # pylint: disable=W0703
        _LOG.debug("Unable to extract partition: %s", exception)
        return None


class AIOKafkaContextGetter(textmap.Getter["HeadersT"]):
    def get(self, carrier: HeadersT, key: str) -> list[str] | None:
        for item_key, value in carrier:
            if item_key == key:
                if value is not None:
                    return [value.decode()]
        return None

    def keys(self, carrier: HeadersT) -> list[str]:
        return [key for (key, _) in carrier]


class AIOKafkaContextSetter(textmap.Setter["HeadersT"]):
    def set(self, carrier: HeadersT, key: str | None, value: str | None) -> None:
        if key is None:
            return

        if not isinstance(carrier, MutableSequence):
            _LOG.warning("Unable to set context in headers. Headers is immutable")
            return

        if value is not None:
            carrier.append((key, value.encode()))
        else:
            carrier.append((key, value))


_aiokafka_getter = AIOKafkaContextGetter()
_aiokafka_setter = AIOKafkaContextSetter()


def _get_base_attributes(
    *,
    bootstrap_servers: str | list[str],
    client_id: str,
    topic: str,
    partition: int | None,
    key: str | None,
    cluster_id: str | None = None,
) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        messaging_attributes.MESSAGING_SYSTEM: messaging_attributes.MessagingSystemValues.KAFKA.value,  # pyright: ignore[reportDeprecated]
        server_attributes.SERVER_ADDRESS: json.dumps(bootstrap_servers),
        messaging_attributes.MESSAGING_CLIENT_ID: client_id,
        messaging_attributes.MESSAGING_DESTINATION_NAME: topic,
    }

    if cluster_id:
        attributes[messaging_attributes.MESSAGING_KAFKA_CLUSTER_ID] = cluster_id

    if partition is not None:
        attributes[messaging_attributes.MESSAGING_DESTINATION_PARTITION_ID] = str(partition)

    if key is not None:
        attributes[messaging_attributes.MESSAGING_KAFKA_MESSAGE_KEY] = key

    return attributes


def _get_send_attributes(
    *,
    bootstrap_servers: str | list[str],
    client_id: str,
    topic: str,
    partition: int | None,
    key: str | None,
    cluster_id: str | None = None,
) -> dict[str, Any]:
    attributes = _get_base_attributes(
        bootstrap_servers=bootstrap_servers,
        client_id=client_id,
        topic=topic,
        partition=partition,
        key=key,
        cluster_id=cluster_id,
    )

    attributes[messaging_attributes.MESSAGING_OPERATION_NAME] = "send"
    attributes[messaging_attributes.MESSAGING_OPERATION_TYPE] = (
        messaging_attributes.MessagingOperationTypeValues.PUBLISH.value
    )

    return attributes


def _get_receive_attributes(
    *,
    bootstrap_servers: str | list[str],
    client_id: str,
    consumer_group: str | None,
    topic: str,
    partition: int | None,
    key: str | None,
    offset: int,
    cluster_id: str | None = None,
) -> dict[str, Any]:
    attributes = _get_base_attributes(
        bootstrap_servers=bootstrap_servers,
        client_id=client_id,
        topic=topic,
        partition=partition,
        key=key,
        cluster_id=cluster_id,
    )

    if consumer_group is not None:
        attributes[messaging_attributes.MESSAGING_CONSUMER_GROUP_NAME] = consumer_group

    attributes[messaging_attributes.MESSAGING_OPERATION_NAME] = "receive"
    attributes[messaging_attributes.MESSAGING_OPERATION_TYPE] = (
        messaging_attributes.MessagingOperationTypeValues.RECEIVE.value
    )

    attributes[messaging_attributes.MESSAGING_KAFKA_MESSAGE_OFFSET] = offset

    # https://stackoverflow.com/questions/65935155/identify-and-find-specific-message-in-kafka-topic
    # A message within Kafka is uniquely defined by its topic name, topic partition and offset.
    if partition is not None:
        attributes[messaging_attributes.MESSAGING_MESSAGE_ID] = f"{topic}.{partition}.{offset}"

    return attributes


def _get_poll_attributes(
    *,
    bootstrap_servers: str | list[str],
    client_id: str,
    consumer_group: str | None,
    message_count: int,
    cluster_id: str | None = None,
) -> dict[str, Any]:
    attributes: dict[str, Any] = {
        messaging_attributes.MESSAGING_SYSTEM: messaging_attributes.MessagingSystemValues.KAFKA.value,  # pyright: ignore[reportDeprecated]
        server_attributes.SERVER_ADDRESS: json.dumps(bootstrap_servers),
        messaging_attributes.MESSAGING_BATCH_MESSAGE_COUNT: message_count,
        messaging_attributes.MESSAGING_OPERATION_NAME: "receive",
        messaging_attributes.MESSAGING_OPERATION_TYPE: (
            messaging_attributes.MessagingOperationTypeValues.RECEIVE.value
        ),
        messaging_attributes.MESSAGING_CLIENT_ID: client_id,
    }

    if cluster_id:
        attributes[messaging_attributes.MESSAGING_KAFKA_CLUSTER_ID] = cluster_id

    if consumer_group is not None:
        attributes[messaging_attributes.MESSAGING_CONSUMER_GROUP_NAME] = consumer_group

    return attributes


def _get_topic_attributes(
    *,
    bootstrap_servers: str | list[str],
    client_id: str,
    consumer_group: str | None,
    topic: str,
    partition: int,
    message_count: int,
    cluster_id: str | None = None,
) -> dict[str, Any]:
    attributes = _get_base_attributes(
        bootstrap_servers=bootstrap_servers,
        client_id=client_id,
        topic=topic,
        partition=partition,
        key=None,
        cluster_id=cluster_id,
    )

    if consumer_group is not None:
        attributes[messaging_attributes.MESSAGING_CONSUMER_GROUP_NAME] = consumer_group

    attributes[messaging_attributes.MESSAGING_BATCH_MESSAGE_COUNT] = message_count

    attributes[messaging_attributes.MESSAGING_OPERATION_NAME] = "receive"
    attributes[messaging_attributes.MESSAGING_OPERATION_TYPE] = (
        messaging_attributes.MessagingOperationTypeValues.RECEIVE.value
    )

    return attributes


def _get_span_name(operation: str, topic: str):
    return f"{topic} {operation}"


def _wrap_send(  # type: ignore[reportUnusedFunction]
    tracer: Tracer, async_produce_hook: ProduceHookT | None
) -> Callable[..., Awaitable[asyncio.Future[RecordMetadata]]]:
    async def _traced_send(
        func: AIOKafkaSendProto,
        instance: aiokafka.AIOKafkaProducer,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> asyncio.Future[RecordMetadata]:
        args, kwargs = _move_headers_to_kwargs(args, kwargs)
        headers: HeadersT | None = _extract_send_headers(args, kwargs)
        if headers is None:
            headers = []
            kwargs["headers"] = headers

        topic = _extract_send_topic(args, kwargs)
        bootstrap_servers = _extract_bootstrap_servers(instance.client)
        client_id = _extract_client_id(instance.client)
        key = _deserialize_key(_extract_send_key(args, kwargs))
        partition = await _extract_send_partition(instance, args, kwargs)
        span_name = _get_span_name("send", topic)
        attributes = _get_send_attributes(
            bootstrap_servers=bootstrap_servers,
            client_id=client_id,
            topic=topic,
            partition=partition,
            key=key,
            cluster_id=await _resolve_cluster_id(instance.client),
        )
        with tracer.start_as_current_span(span_name, kind=trace.SpanKind.PRODUCER, attributes=attributes) as span:
            propagate.inject(
                headers,
                context=trace.set_span_in_context(span),
                setter=_aiokafka_setter,
            )
            try:
                if async_produce_hook is not None:
                    await async_produce_hook(span, args, kwargs)
            except Exception as hook_exception:  # pylint: disable=W0703
                _LOG.exception(hook_exception)

        return await func(*args, **kwargs)

    return _traced_send


async def _create_consumer_span(
    tracer: Tracer,
    async_consume_hook: ConsumeHookT | None,
    record: aiokafka.ConsumerRecord[object, object],
    extracted_context: Context,
    bootstrap_servers: str | list[str],
    client_id: str,
    consumer_group: str | None,
    args: tuple[aiokafka.TopicPartition, ...],
    kwargs: dict[str, Any],
    cluster_id: str | None = None,
) -> trace.Span:
    span_name = _get_span_name("receive", record.topic)
    attributes = _get_receive_attributes(
        bootstrap_servers=bootstrap_servers,
        client_id=client_id,
        consumer_group=consumer_group,
        topic=record.topic,
        partition=record.partition,
        key=_deserialize_key(record.key),
        offset=record.offset,
        cluster_id=cluster_id,
    )
    with tracer.start_as_current_span(
        span_name,
        context=extracted_context,
        kind=trace.SpanKind.CONSUMER,
        attributes=attributes,
    ) as span:
        new_context = trace.set_span_in_context(span, extracted_context)
        token = context.attach(new_context)
        try:
            if async_consume_hook is not None:
                await async_consume_hook(span, record, args, kwargs)
        except Exception as hook_exception:  # pylint: disable=W0703
            _LOG.exception(hook_exception)
        if token:
            context.detach(token)

    return span


def _wrap_getone(  # type: ignore[reportUnusedFunction]
    tracer: Tracer, async_consume_hook: ConsumeHookT | None
) -> Callable[..., Awaitable[aiokafka.ConsumerRecord[object, object]]]:
    async def _traced_getone(
        func: AIOKafkaGetOneProto,
        instance: aiokafka.AIOKafkaConsumer,
        args: tuple[aiokafka.TopicPartition, ...],
        kwargs: dict[str, Any],
    ) -> aiokafka.ConsumerRecord[object, object]:
        record = await func(*args, **kwargs)

        if record:
            bootstrap_servers = _extract_bootstrap_servers(instance._client)
            client_id = _extract_client_id(instance._client)
            consumer_group = _extract_consumer_group(instance)
            # Cached read only: the record is already dequeued and the position
            # advanced, so awaiting a metadata lookup here risks losing it to an
            # application timeout. start() resolves the id up front.
            cluster_id = _extract_cluster_id_from_client(instance._client)

            extracted_context = propagate.extract(record.headers, getter=_aiokafka_getter)
            await _create_consumer_span(
                tracer,
                async_consume_hook,
                record,
                extracted_context,
                bootstrap_servers,
                client_id,
                consumer_group,
                args,
                kwargs,
                cluster_id,
            )
        return record

    return _traced_getone


def _wrap_getmany(  # type: ignore[reportUnusedFunction]
    tracer: Tracer, async_consume_hook: ConsumeHookT | None
) -> Callable[
    ...,
    Awaitable[
        dict[
            aiokafka.TopicPartition,
            list[aiokafka.ConsumerRecord[object, object]],
        ]
    ],
]:
    async def _traced_getmany(
        func: AIOKafkaGetManyProto,
        instance: aiokafka.AIOKafkaConsumer,
        args: tuple[aiokafka.TopicPartition, ...],
        kwargs: dict[str, Any],
    ) -> dict[aiokafka.TopicPartition, list[aiokafka.ConsumerRecord[object, object]]]:
        records = await func(*args, **kwargs)

        if records:
            bootstrap_servers = _extract_bootstrap_servers(instance._client)
            client_id = _extract_client_id(instance._client)
            consumer_group = _extract_consumer_group(instance)
            # Cached read only: the record is already dequeued and the position
            # advanced, so awaiting a metadata lookup here risks losing it to an
            # application timeout. start() resolves the id up front.
            cluster_id = _extract_cluster_id_from_client(instance._client)

            span_name = _get_span_name(
                "receive",
                ", ".join(sorted({topic.topic for topic in records.keys()})),
            )
            attributes = _get_poll_attributes(
                bootstrap_servers=bootstrap_servers,
                client_id=client_id,
                consumer_group=consumer_group,
                message_count=sum(len(r) for r in records.values()),
                cluster_id=cluster_id,
            )
            with tracer.start_as_current_span(span_name, kind=trace.SpanKind.CONSUMER, attributes=attributes):
                for topic, topic_records in records.items():
                    span_name = _get_span_name("receive", topic.topic)
                    attributes = _get_topic_attributes(
                        bootstrap_servers=bootstrap_servers,
                        client_id=client_id,
                        consumer_group=consumer_group,
                        topic=topic.topic,
                        partition=topic.partition,
                        message_count=len(topic_records),
                        cluster_id=cluster_id,
                    )
                    with tracer.start_as_current_span(
                        span_name, kind=trace.SpanKind.CONSUMER, attributes=attributes
                    ) as topic_span:
                        for record in topic_records:
                            extracted_context = propagate.extract(record.headers, getter=_aiokafka_getter)
                            record_span = await _create_consumer_span(
                                tracer,
                                async_consume_hook,
                                record,
                                extracted_context,
                                bootstrap_servers,
                                client_id,
                                consumer_group,
                                args,
                                kwargs,
                                cluster_id,
                            )
                            topic_span.add_link(record_span.get_span_context())
        return records

    return _traced_getmany
