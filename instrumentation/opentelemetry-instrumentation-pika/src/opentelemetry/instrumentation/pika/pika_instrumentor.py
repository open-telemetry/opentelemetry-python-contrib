# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# pylint: disable=unnecessary-dunder-call

from collections.abc import Collection
from logging import getLogger
from typing import Any

import pika
import wrapt
from packaging import version
from pika.adapters import BlockingConnection
from pika.adapters.blocking_connection import (
    BlockingChannel,
    _QueueConsumerGeneratorInfo,
)
from pika.channel import Channel
from pika.connection import Connection

from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    _get_schema_url_for_signal_types,
    _get_semconv_opt_in_modes,
    _OpenTelemetryStabilitySignalType,
    _StabilityMode,
)
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.pika import utils
from opentelemetry.instrumentation.pika.package import _instruments
from opentelemetry.instrumentation.pika.version import __version__
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.trace import Tracer, TracerProvider

_LOG = getLogger(__name__)
_CTX_KEY = "__otel_task_span"

_FUNCTIONS_TO_UNINSTRUMENT = ["basic_publish"]


def _consumer_callback_attribute_name() -> str:
    pika_version = version.parse(pika.__version__)
    return "on_message_callback" if pika_version >= version.parse("1.0.0") else "consumer_cb"


class PikaInstrumentor(BaseInstrumentor):  # type: ignore
    CONSUMER_CALLBACK_ATTR = _consumer_callback_attribute_name()

    @staticmethod
    def _instrument_channel_consumers(
        channel: BlockingChannel | Channel,
        tracer: Tracer,
        consume_hook: utils.HookT = utils.dummy_callback,
        sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
        registered_tag: str | None = None,
        queue: str | None = None,
    ) -> Any:
        consumer_infos = None
        if isinstance(channel, BlockingChannel):
            consumer_infos = channel._consumer_infos
        elif isinstance(channel, Channel):
            consumer_infos = channel._consumers
        for consumer_tag, consumer_info in consumer_infos.items():
            callback_attr = PikaInstrumentor.CONSUMER_CALLBACK_ATTR
            consumer_callback = getattr(consumer_info, callback_attr, None)
            # Non-blocking Pika channels store the callback directly.
            direct_callback = consumer_callback is None and isinstance(channel, Channel) and callable(consumer_info)
            if direct_callback:
                consumer_callback = consumer_info
            if consumer_callback is None:
                continue
            if hasattr(consumer_callback, "_original_callback"):
                continue
            callback_kwargs = {"queue": queue} if consumer_tag == registered_tag and queue is not None else {}
            decorated_callback = utils._decorate_callback(
                consumer_callback,
                tracer,
                consumer_tag,
                consume_hook,
                sem_conv_opt_in_mode,
                **callback_kwargs,
            )

            decorated_callback._original_callback = consumer_callback
            if direct_callback:
                consumer_infos[consumer_tag] = decorated_callback
            else:
                setattr(consumer_info, callback_attr, decorated_callback)

    @staticmethod
    def _instrument_basic_publish(
        channel: BlockingChannel | Channel,
        tracer: Tracer,
        publish_hook: utils.HookT = utils.dummy_callback,
        sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
    ) -> None:
        original_function = channel.basic_publish
        decorated_function = utils._decorate_basic_publish(
            original_function, channel, tracer, publish_hook, sem_conv_opt_in_mode
        )
        decorated_function._original_function = original_function
        channel.__setattr__("basic_publish", decorated_function)
        channel.basic_publish = decorated_function

    @staticmethod
    def _instrument_channel_functions(
        channel: BlockingChannel | Channel,
        tracer: Tracer,
        publish_hook: utils.HookT = utils.dummy_callback,
        sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
    ) -> None:
        if hasattr(channel, "basic_publish"):
            PikaInstrumentor._instrument_basic_publish(channel, tracer, publish_hook, sem_conv_opt_in_mode)

    @staticmethod
    def _uninstrument_channel_functions(
        channel: BlockingChannel | Channel,
    ) -> None:
        for function_name in _FUNCTIONS_TO_UNINSTRUMENT:
            if not hasattr(channel, function_name):
                continue
            function = getattr(channel, function_name)
            if hasattr(function, "_original_function"):
                channel.__setattr__(function_name, function._original_function)
        unwrap(channel, "basic_consume")

    @staticmethod
    # Make sure that the spans are created inside hash them set as parent and not as brothers
    def instrument_channel(
        channel: BlockingChannel | Channel,
        tracer_provider: TracerProvider | None = None,
        publish_hook: utils.HookT = utils.dummy_callback,
        consume_hook: utils.HookT = utils.dummy_callback,
    ) -> None:
        if not hasattr(channel, "_is_instrumented_by_opentelemetry"):
            channel._is_instrumented_by_opentelemetry = False
        if channel._is_instrumented_by_opentelemetry:
            _LOG.warning("Attempting to instrument Pika channel while already instrumented!")
            return
        signal = _OpenTelemetryStabilitySignalType.MESSAGING
        sem_conv_opt_in_mode = _get_semconv_opt_in_modes((signal,))[signal]
        tracer = trace.get_tracer(
            __name__,
            __version__,
            tracer_provider,
            schema_url=_get_schema_url_for_signal_types([signal]),
        )
        PikaInstrumentor._instrument_channel_consumers(channel, tracer, consume_hook, sem_conv_opt_in_mode)
        PikaInstrumentor._decorate_basic_consume(channel, tracer, consume_hook, sem_conv_opt_in_mode)
        PikaInstrumentor._instrument_channel_functions(channel, tracer, publish_hook, sem_conv_opt_in_mode)

    @staticmethod
    def uninstrument_channel(channel: BlockingChannel) -> None:
        if not hasattr(channel, "_is_instrumented_by_opentelemetry") or not channel._is_instrumented_by_opentelemetry:
            _LOG.error("Attempting to uninstrument Pika channel while already uninstrumented!")
            return

        for consumers_tag, client_info in channel._consumer_infos.items():
            callback_attr = PikaInstrumentor.CONSUMER_CALLBACK_ATTR
            consumer_callback = getattr(client_info, callback_attr, None)
            if hasattr(consumer_callback, "_original_callback"):
                channel._consumer_infos[consumers_tag] = consumer_callback._original_callback
        PikaInstrumentor._uninstrument_channel_functions(channel)

    def _decorate_channel_function(
        self,
        tracer_provider: TracerProvider | None,
        publish_hook: utils.HookT = utils.dummy_callback,
        consume_hook: utils.HookT = utils.dummy_callback,
    ) -> None:
        def wrapper(wrapped, instance, args, kwargs):
            channel = wrapped(*args, **kwargs)
            self.instrument_channel(
                channel,
                tracer_provider=tracer_provider,
                publish_hook=publish_hook,
                consume_hook=consume_hook,
            )
            return channel

        wrapt.wrap_function_wrapper(BlockingConnection, "channel", wrapper)
        wrapt.wrap_function_wrapper(Connection, "channel", wrapper)

    @staticmethod
    def _decorate_basic_consume(
        channel: BlockingChannel | Channel,
        tracer: Tracer | None,
        consume_hook: utils.HookT = utils.dummy_callback,
        sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
    ) -> None:
        def wrapper(wrapped, instance, args, kwargs):
            return_value = wrapped(*args, **kwargs)
            # Pika < 1 takes the callback before the queue; newer versions take the queue first.
            queue_index = 0 if PikaInstrumentor.CONSUMER_CALLBACK_ATTR == "on_message_callback" else 1
            queue = kwargs.get("queue", args[queue_index] if len(args) > queue_index else None)
            PikaInstrumentor._instrument_channel_consumers(
                channel, tracer, consume_hook, sem_conv_opt_in_mode, return_value, queue
            )
            return return_value

        wrapt.wrap_function_wrapper(channel, "basic_consume", wrapper)

    @staticmethod
    def _decorate_queue_consumer_generator(
        tracer_provider: TracerProvider | None,
        consume_hook: utils.HookT = utils.dummy_callback,
        sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
    ) -> None:
        tracer = trace.get_tracer(
            __name__,
            __version__,
            tracer_provider,
            schema_url=_get_schema_url_for_signal_types([_OpenTelemetryStabilitySignalType.MESSAGING]),
        )

        def wrapper(wrapped, instance, args, kwargs):
            res = wrapped(*args, **kwargs)
            instance.pending_events = utils.ReadyMessagesDequeProxy(
                instance.pending_events, instance, tracer, consume_hook, sem_conv_opt_in_mode
            )
            return res

        wrapt.wrap_function_wrapper(_QueueConsumerGeneratorInfo, "__init__", wrapper)

    def _instrument(self, **kwargs: dict[str, Any]) -> None:
        signal = _OpenTelemetryStabilitySignalType.MESSAGING
        sem_conv_opt_in_mode = _get_semconv_opt_in_modes((signal,))[signal]
        tracer_provider: TracerProvider = kwargs.get("tracer_provider", None)
        publish_hook: utils.HookT = kwargs.get("publish_hook", utils.dummy_callback)
        consume_hook: utils.HookT = kwargs.get("consume_hook", utils.dummy_callback)

        self.__setattr__("__opentelemetry_tracer_provider", tracer_provider)
        self._decorate_channel_function(
            tracer_provider,
            publish_hook=publish_hook,
            consume_hook=consume_hook,
        )

        self._decorate_queue_consumer_generator(
            tracer_provider, consume_hook=consume_hook, sem_conv_opt_in_mode=sem_conv_opt_in_mode
        )

    def _uninstrument(self, **kwargs: dict[str, Any]) -> None:
        if hasattr(self, "__opentelemetry_tracer_provider"):
            delattr(self, "__opentelemetry_tracer_provider")
        unwrap(BlockingConnection, "channel")
        unwrap(Connection, "channel")
        unwrap(_QueueConsumerGeneratorInfo, "__init__")

    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments
