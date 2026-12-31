# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import Token
from types import TracebackType
from typing import Any

from aio_pika import Queue
from aio_pika.abc import AbstractIncomingMessage, AbstractQueueIterator

from opentelemetry import context, propagate, trace
from opentelemetry.context import Context
from opentelemetry.instrumentation.aio_pika.span_builder import SpanBuilder
from opentelemetry.instrumentation.utils import is_instrumentation_enabled
from opentelemetry.semconv.trace import MessagingOperationValues
from opentelemetry.trace import Span, Status, StatusCode, Tracer


def _build_consumer_span(
    tracer: Tracer,
    queue: Queue,
    message: AbstractIncomingMessage,
) -> Span | None:
    builder = SpanBuilder(tracer)
    builder.set_as_consumer()
    builder.set_operation(MessagingOperationValues.RECEIVE)
    builder.set_destination(message.exchange or message.routing_key)
    builder.set_channel(queue.channel)
    builder.set_message(message)
    return builder.build()


class CallbackDecorator:
    def __init__(self, tracer: Tracer, queue: Queue):
        self._tracer = tracer
        self._queue = queue

    def _get_span(self, message: AbstractIncomingMessage) -> Span | None:
        return _build_consumer_span(self._tracer, self._queue, message)

    def decorate(self, callback: Callable[[AbstractIncomingMessage], Any]) -> Callable[[AbstractIncomingMessage], Any]:
        async def decorated(message: AbstractIncomingMessage):
            if not is_instrumentation_enabled():
                return await callback(message)
            headers = message.headers or {}
            ctx = propagate.extract(headers)
            token = context.attach(ctx)
            span = self._get_span(message)
            if not span:
                return await callback(message)
            try:
                with trace.use_span(span, end_on_exit=True):
                    return_value = await callback(message)
            finally:
                if token:
                    context.detach(token)
            return return_value

        return decorated


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class QueueIteratorWrapper:
    """Wrap an aio_pika QueueIterator so each yielded message runs in a consumer span."""

    _iterator: AbstractQueueIterator
    _tracer: Tracer
    _queue: Queue
    _span: Span | None
    _span_token: Token[Context] | None
    _context_token: Token[Context] | None
    _owner_task: asyncio.Task[Any] | None

    def __init__(
        self,
        iterator: AbstractQueueIterator,
        tracer: Tracer,
        queue: Queue,
    ) -> None:
        self._iterator = iterator
        self._tracer = tracer
        self._queue = queue
        self._span = None
        self._span_token = None
        self._context_token = None
        self._owner_task = None

    def _can_detach_tokens(self) -> bool:
        return self._owner_task is None or _current_task() is self._owner_task

    def _start_span(self, message: AbstractIncomingMessage) -> None:
        if not is_instrumentation_enabled():
            return
        headers = message.headers or {}
        ctx = propagate.extract(headers)
        context_token = context.attach(ctx)
        span: Span | None = None
        try:
            span = _build_consumer_span(self._tracer, self._queue, message)
            if span is None:
                context.detach(context_token)
                return
            span_token = context.attach(trace.set_span_in_context(span))
        except BaseException:
            if span is not None:
                span.end()
            context.detach(context_token)
            raise
        self._context_token = context_token
        self._span_token = span_token
        self._owner_task = _current_task()
        self._span = span

    def _end_span(self, exc_val: BaseException | None = None) -> None:
        span = self._span
        self._span = None
        span_token: Token[Context] | None = None
        context_token: Token[Context] | None = None
        if self._can_detach_tokens():
            span_token = self._span_token
            context_token = self._context_token
            self._span_token = None
            self._context_token = None
            self._owner_task = None
        try:
            if span_token is not None:
                context.detach(span_token)
        finally:
            try:
                if context_token is not None:
                    context.detach(context_token)
            finally:
                if span is not None:
                    try:
                        if isinstance(exc_val, Exception) and span.is_recording():
                            span.record_exception(exc_val)
                            span.set_status(
                                Status(
                                    status_code=StatusCode.ERROR,
                                    description=f"{type(exc_val).__name__}: {exc_val}",
                                )
                            )
                    finally:
                        span.end()

    def __aiter__(self) -> QueueIteratorWrapper:
        return self

    async def __aenter__(self) -> QueueIteratorWrapper:
        await self._iterator.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        self._end_span(exc_val)
        return await self._iterator.__aexit__(exc_type, exc_val, exc_tb)

    async def __anext__(self) -> AbstractIncomingMessage:
        self._end_span()
        message = await self._iterator.__anext__()
        self._start_span(message)
        return message

    async def close(self, *args: Any) -> Any:
        self._end_span()
        return await self._iterator.close(*args)

    def __str__(self) -> str:
        return str(self._iterator)

    def __repr__(self) -> str:
        return repr(self._iterator)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._iterator, name)
