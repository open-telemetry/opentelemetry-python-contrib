# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Any
from weakref import WeakSet

import wrapt
from aio_pika import Exchange, Queue, RobustQueue
from aio_pika.abc import AbstractIncomingMessage
from aio_pika.queue import QueueIterator

from opentelemetry import trace
from opentelemetry.instrumentation.aio_pika.callback_decorator import (
    CallbackDecorator,
    QueueIteratorWrapper,
)
from opentelemetry.instrumentation.aio_pika.package import _instruments
from opentelemetry.instrumentation.aio_pika.publish_decorator import (
    PublishDecorator,
)
from opentelemetry.instrumentation.aio_pika.version import __version__
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.trace import Tracer

_INSTRUMENTATION_MODULE_NAME = "opentelemetry.instrumentation.aio_pika"
_INSTRUMENTED_ITERATORS: WeakSet[QueueIterator] = WeakSet()


def _is_instrumented_iterator_callback(callback: Callable[..., Any]) -> bool:
    callback_self = getattr(callback, "__self__", None)
    return (
        isinstance(callback_self, QueueIterator)
        and getattr(callback, "__func__", None) is getattr(type(callback_self), "on_message", None)
        and callback_self in _INSTRUMENTED_ITERATORS
    )


class AioPikaInstrumentor(BaseInstrumentor):
    @staticmethod
    def _instrument_queue(tracer: Tracer):
        async def wrapper(wrapped, instance, args, kwargs):
            async def consume(
                callback: Callable[[AbstractIncomingMessage], Any],
                *fargs,
                **fkwargs,
            ):
                if _is_instrumented_iterator_callback(callback):
                    return await wrapped(callback, *fargs, **fkwargs)
                decorated_callback = CallbackDecorator(tracer, instance).decorate(callback)
                return await wrapped(decorated_callback, *fargs, **fkwargs)

            return await consume(*args, **kwargs)

        def iterator_wrapper(
            wrapped: Callable[..., Any],
            instance: Queue,
            args: tuple[Any, ...],
            kwargs: dict[str, Any],
        ) -> QueueIteratorWrapper:
            queue_iterator = wrapped(*args, **kwargs)
            if isinstance(queue_iterator, QueueIterator):
                _INSTRUMENTED_ITERATORS.add(queue_iterator)
            return QueueIteratorWrapper(queue_iterator, tracer, instance)

        wrapt.wrap_function_wrapper(Queue, "consume", wrapper)
        wrapt.wrap_function_wrapper(Queue, "iterator", iterator_wrapper)
        if "iterator" in RobustQueue.__dict__:
            wrapt.wrap_function_wrapper(RobustQueue, "iterator", iterator_wrapper)

    @staticmethod
    def _instrument_exchange(tracer: Tracer):
        async def wrapper(wrapped, instance, args, kwargs):
            decorated_publish = PublishDecorator(tracer, instance).decorate(wrapped)
            return await decorated_publish(*args, **kwargs)

        wrapt.wrap_function_wrapper(Exchange, "publish", wrapper)

    def _instrument(self, **kwargs):
        tracer_provider = kwargs.get("tracer_provider", None)
        tracer = trace.get_tracer(
            _INSTRUMENTATION_MODULE_NAME,
            __version__,
            tracer_provider,
            schema_url="https://opentelemetry.io/schemas/1.11.0",
        )
        self._instrument_queue(tracer)
        self._instrument_exchange(tracer)

    @staticmethod
    def _uninstrument_queue() -> None:
        unwrap(Queue, "consume")
        unwrap(Queue, "iterator")
        if "iterator" in RobustQueue.__dict__:
            unwrap(RobustQueue, "iterator")

    @staticmethod
    def _uninstrument_exchange():
        unwrap(Exchange, "publish")

    def _uninstrument(self, **kwargs):
        self._uninstrument_queue()
        self._uninstrument_exchange()

    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments
