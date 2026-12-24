# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from opentelemetry import context as context_api
from opentelemetry import trace
from opentelemetry.propagate import extract, inject
from opentelemetry.instrumentation.utils import is_instrumentation_enabled, unwrap
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_DESTINATION_NAME,
    MESSAGING_MESSAGE_ID,
    MESSAGING_OPERATION_NAME,
    MESSAGING_OPERATION_TYPE,
    MESSAGING_SYSTEM,
    MessagingOperationTypeValues,
)
from opentelemetry.trace import SpanKind
from wrapt import wrap_function_wrapper

_MESSAGING_SYSTEM_VALUE = "django.tasks"
_OTEL_CONTEXT_KWARG = "_otel_context"

_WRAPPED_METHODS = ("enqueue", "aenqueue", "call", "acall")


class _TasksInstrumentor:
    def __init__(self, tracer, use_span_links: bool = False):
        self._tracer = tracer
        self._use_span_links = use_span_links

    @staticmethod
    def _attributes(task, operation_type: str) -> dict:
        return {
            MESSAGING_SYSTEM: _MESSAGING_SYSTEM_VALUE,
            MESSAGING_DESTINATION_NAME: task.queue_name,
            MESSAGING_OPERATION_NAME: task.module_path,
            MESSAGING_OPERATION_TYPE: operation_type,
        }

    def _start_consumer_span(self, task, ctx):
        attributes = self._attributes(task, MessagingOperationTypeValues.PROCESS.value)
        span_name = f"{task.name} process"
        if self._use_span_links:
            links = None
            if ctx is not None:
                parent_span_context = trace.get_current_span(ctx).get_span_context()
                if parent_span_context.is_valid:
                    links = [trace.Link(parent_span_context)]
            # Use an empty context so an inline backend does not make the
            # process span a child of the send span that is still current.
            span = self._tracer.start_span(
                span_name,
                context=context_api.Context(),
                links=links,
                kind=SpanKind.CONSUMER,
                attributes=attributes,
            )
            return span, None
        token = context_api.attach(ctx) if ctx is not None else None
        span = self._tracer.start_span(
            span_name,
            context=ctx,
            kind=SpanKind.CONSUMER,
            attributes=attributes,
        )
        return span, token

    def _start_send_span(self, task):
        return self._tracer.start_span(
            f"{task.name} send",
            kind=SpanKind.PRODUCER,
            attributes=self._attributes(task, MessagingOperationTypeValues.SEND.value),
        )

    @staticmethod
    def _prepare_enqueue_args(kwargs):
        kwargs = dict(kwargs) if kwargs is not None else {}
        carrier = {}
        kwargs[_OTEL_CONTEXT_KWARG] = carrier
        return carrier, kwargs

    def enqueue(self, wrapped, task, args, kwargs):
        if not is_instrumentation_enabled():
            return wrapped(*args, **kwargs)

        span = self._start_send_span(task)
        carrier, kwargs = self._prepare_enqueue_args(kwargs)
        with trace.use_span(span, end_on_exit=True, record_exception=True, set_status_on_exception=True):
            inject(carrier)
            result = wrapped(*args, **kwargs)
            if result is not None:
                span.set_attribute(MESSAGING_MESSAGE_ID, result.id)
            return result

    async def aenqueue(self, wrapped, task, args, kwargs):
        if not is_instrumentation_enabled():
            return await wrapped(*args, **kwargs)

        span = self._start_send_span(task)
        carrier, kwargs = self._prepare_enqueue_args(kwargs)
        with trace.use_span(span, end_on_exit=True, record_exception=True, set_status_on_exception=True):
            inject(carrier)
            result = await wrapped(*args, **kwargs)
            if result is not None:
                span.set_attribute(MESSAGING_MESSAGE_ID, result.id)
            return result

    def _prepare_call_args(self, kwargs):
        kwargs = dict(kwargs) if kwargs is not None else {}
        carrier = kwargs.pop(_OTEL_CONTEXT_KWARG, None)
        ctx = None
        if isinstance(carrier, dict):
            try:
                ctx = extract(carrier)
            except Exception:  # pylint: disable=broad-exception-caught
                ctx = None
        return ctx, kwargs

    def call(self, wrapped, task, args, kwargs):
        if not is_instrumentation_enabled():
            return wrapped(*args, **kwargs)

        ctx, kwargs = self._prepare_call_args(kwargs)
        span, token = self._start_consumer_span(task, ctx)
        try:
            with trace.use_span(span, end_on_exit=True, record_exception=True, set_status_on_exception=True):
                return wrapped(*args, **kwargs)
        finally:
            if token is not None:
                context_api.detach(token)

    async def acall(self, wrapped, task, args, kwargs):
        if not is_instrumentation_enabled():
            return await wrapped(*args, **kwargs)

        ctx, kwargs = self._prepare_call_args(kwargs)
        span, token = self._start_consumer_span(task, ctx)
        try:
            with trace.use_span(span, end_on_exit=True, record_exception=True, set_status_on_exception=True):
                return await wrapped(*args, **kwargs)
        finally:
            if token is not None:
                context_api.detach(token)


def instrument_tasks(tracer, use_span_links: bool = False) -> bool:
    """Wrap Django task methods on Django 6.0 and newer."""
    try:
        from django.tasks import Task  # pylint: disable=import-outside-toplevel
    except ImportError:
        return False

    tasks_instrumentor = _TasksInstrumentor(tracer, use_span_links=use_span_links)
    for method in _WRAPPED_METHODS:
        if getattr(Task, method, None) is None:
            continue
        wrap_function_wrapper(
            "django.tasks",
            f"Task.{method}",
            getattr(tasks_instrumentor, method),
        )
    return True


def uninstrument_tasks() -> None:
    try:
        from django.tasks import Task  # pylint: disable=import-outside-toplevel
    except ImportError:
        return

    for method in _WRAPPED_METHODS:
        if getattr(Task, method, None) is None:
            continue
        unwrap(Task, method)
