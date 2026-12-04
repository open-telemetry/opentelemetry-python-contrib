# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Messaging metrics, reported with the ``messaging`` semantic convention opt-in."""

from __future__ import annotations

import asyncio
from timeit import default_timer
from typing import TYPE_CHECKING

from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
)
from opentelemetry.metrics import Meter
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_CONSUMER_GROUP_NAME,
    MESSAGING_DESTINATION_NAME,
    MESSAGING_DESTINATION_PARTITION_ID,
    MESSAGING_OPERATION_NAME,
    MESSAGING_OPERATION_TYPE,
    MESSAGING_SYSTEM,
    MessagingOperationTypeValues,
    MessagingSystemValues,
)
from opentelemetry.semconv._incubating.metrics.messaging_metrics import (
    MESSAGING_CLIENT_OPERATION_DURATION,
    create_messaging_client_consumed_messages,
    create_messaging_client_sent_messages,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE

if TYPE_CHECKING:
    import aiokafka
    from aiokafka.structs import RecordMetadata

_SEND_OPERATION = "send"
_RECEIVE_OPERATION = "receive"


class KafkaMetrics:
    def __init__(self, meter: Meter) -> None:
        self._operation_duration = meter.create_histogram(
            name=MESSAGING_CLIENT_OPERATION_DURATION,
            description="Duration of messaging operation initiated by a producer or consumer client.",
            unit="s",
            explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
        )
        self._sent_messages = create_messaging_client_sent_messages(meter)
        self._consumed_messages = create_messaging_client_consumed_messages(meter)

    @staticmethod
    def _base_attributes(operation_name: str) -> dict[str, str]:
        return {
            MESSAGING_SYSTEM: MessagingSystemValues.KAFKA.value,
            MESSAGING_OPERATION_NAME: operation_name,
        }

    def record_send(
        self,
        start: float,
        topic: str,
        partition: int | None,
        error: BaseException | None,
    ) -> None:
        attributes = self._base_attributes(_SEND_OPERATION)
        attributes[MESSAGING_DESTINATION_NAME] = topic
        if partition is not None:
            attributes[MESSAGING_DESTINATION_PARTITION_ID] = str(partition)
        if error is not None:
            attributes[ERROR_TYPE] = type(error).__qualname__
        self._sent_messages.add(1, attributes)
        self._operation_duration.record(
            max(default_timer() - start, 0),
            {**attributes, MESSAGING_OPERATION_TYPE: MessagingOperationTypeValues.SEND.value},
        )

    def record_send_result(
        self,
        start: float,
        topic: str,
        partition: int | None,
        future: asyncio.Future[RecordMetadata],
    ) -> None:
        """Records the send once the broker acknowledged (or rejected) the message."""

        def _done(done_future: asyncio.Future[RecordMetadata]) -> None:
            if done_future.cancelled():
                self.record_send(start, topic, partition, asyncio.CancelledError())
                return
            error = done_future.exception()
            if error is None:
                partition_id = getattr(done_future.result(), "partition", partition)
                self.record_send(start, topic, partition_id, None)
            else:
                self.record_send(start, topic, partition, error)

        future.add_done_callback(_done)

    def record_receive(
        self,
        start: float,
        consumer_group: str | None,
        records: dict[aiokafka.TopicPartition, list[aiokafka.ConsumerRecord[object, object]]],
        error: BaseException | None,
    ) -> None:
        attributes = self._base_attributes(_RECEIVE_OPERATION)
        if consumer_group is not None:
            attributes[MESSAGING_CONSUMER_GROUP_NAME] = consumer_group
        duration_attributes = {
            **attributes,
            MESSAGING_OPERATION_TYPE: MessagingOperationTypeValues.RECEIVE.value,
        }
        if len(records) == 1:
            topic_partition = next(iter(records))
            duration_attributes[MESSAGING_DESTINATION_NAME] = topic_partition.topic
            duration_attributes[MESSAGING_DESTINATION_PARTITION_ID] = str(topic_partition.partition)
        if error is not None:
            duration_attributes[ERROR_TYPE] = type(error).__qualname__
        self._operation_duration.record(max(default_timer() - start, 0), duration_attributes)

        for topic_partition, partition_records in records.items():
            if not partition_records:
                continue
            self._consumed_messages.add(
                len(partition_records),
                {
                    **attributes,
                    MESSAGING_DESTINATION_NAME: topic_partition.topic,
                    MESSAGING_DESTINATION_PARTITION_ID: str(topic_partition.partition),
                },
            )
