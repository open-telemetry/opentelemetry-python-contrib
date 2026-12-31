# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Span and metric handling for traced Valkey calls."""

# pyright: reportUnusedFunction=false, reportUnusedClass=false

from __future__ import annotations

import logging
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from opentelemetry.instrumentation.valkey._commands import (
    _format_command_args,
    _get_operation_name,
    _get_stored_procedure_name,
)
from opentelemetry.instrumentation.valkey._connection import (
    _get_connection_attributes,
    _get_transport_attributes,
)
from opentelemetry.instrumentation.valkey._errors import (
    _get_error_attributes,
    _get_failure,
)
from opentelemetry.instrumentation.valkey._peer import _capture_peer, _PeerCapture
from opentelemetry.instrumentation.valkey._pipelines import (
    _get_batch_operation_name,
    _get_batch_query_text,
    _get_batch_stored_procedure_name,
    _get_command_stack,
    _get_returned_error,
)
from opentelemetry.semconv.attributes.db_attributes import (
    DB_OPERATION_BATCH_SIZE,
    DB_OPERATION_NAME,
    DB_QUERY_TEXT,
    DB_STORED_PROCEDURE_NAME,
    DB_SYSTEM_NAME,
)
from opentelemetry.semconv.metrics.db_metrics import DB_CLIENT_OPERATION_DURATION
from opentelemetry.trace import SpanKind, Status, StatusCode

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from opentelemetry.instrumentation.valkey.types import (
        RequestHook,
        ResponseHook,
    )
    from opentelemetry.metrics import Histogram, Meter
    from opentelemetry.trace import Span, Tracer
    from opentelemetry.util.types import AttributeValue

_logger = logging.getLogger(__name__)

# ``db.system.name`` has no generated enum member for Valkey: it is absent from
# the semantic conventions registry, both in the stable and in the incubating
# module. Track https://github.com/open-telemetry/semantic-conventions and swap
# this literal for ``DbSystemNameValues.VALKEY`` once the value is registered.
DB_SYSTEM_NAME_VALKEY = "valkey"

# https://opentelemetry.io/docs/specs/semconv/database/database-metrics/
_DB_DURATION_BUCKETS = [0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10]


def _get_common_attributes(
    instance: Any,
    operation_name: str,
    stored_procedure_name: str | None,
) -> dict[str, AttributeValue]:
    """Return the attributes reported on both the span and the duration metric."""
    attributes: dict[str, AttributeValue] = {DB_SYSTEM_NAME: DB_SYSTEM_NAME_VALKEY}
    if operation_name:
        attributes[DB_OPERATION_NAME] = operation_name
    attributes.update(_get_connection_attributes(instance))
    if stored_procedure_name is not None:
        attributes[DB_STORED_PROCEDURE_NAME] = stored_procedure_name
    return attributes


def _get_span_only_attributes(
    instance: Any,
    query_text: str,
    operation_batch_size: int | None,
) -> dict[str, AttributeValue]:
    """Return the attributes that the conventions do not define for the metric.

    Each batch size in particular would add a time series.
    """
    attributes: dict[str, AttributeValue] = {DB_QUERY_TEXT: query_text}
    attributes |= _get_transport_attributes(instance)
    if operation_batch_size is not None:
        attributes[DB_OPERATION_BATCH_SIZE] = operation_batch_size
    return attributes


def _get_span_name(operation_name: str, stored_procedure_name: str | None) -> str:
    """Build the span name from the operation and the procedure it calls.

    The Redis conventions exclude ``db.namespace`` from the span name because a
    numeric database index reads confusingly.
    """
    return " ".join(filter(None, (operation_name, stored_procedure_name))) or DB_SYSTEM_NAME_VALKEY


def _create_duration_histogram(meter: Meter) -> Histogram:
    """Create the ``db.client.operation.duration`` histogram."""
    return meter.create_histogram(
        name=DB_CLIENT_OPERATION_DURATION,
        description="Duration of database client operations.",
        unit="s",
        explicit_bucket_boundaries_advisory=_DB_DURATION_BUCKETS,
    )


def _execute_hook(hook: Callable[..., None], *args: Any) -> None:
    """Call a user supplied hook, logging and swallowing any exception."""
    try:
        # A hook may use another client, whose node is not the operation's.
        with _capture_peer(None):
            hook(*args)
    # pylint: disable-next=broad-except
    except Exception:
        _logger.warning("Exception raised by hook %r", hook, exc_info=True)


@dataclass
class _CallContext:
    """Carries the wrapped call's result back into the tracing helper."""

    span: Span
    result: Any = None
    # A failure reported through the result rather than raised.
    returned_error: Exception | None = None
    # What the caller was already handling, which is unrelated to this call.
    handled_exception: BaseException | None = None
    peer_attributes: dict[str, AttributeValue] = field(default_factory=dict)  # pyright: ignore[reportUnknownVariableType]


def _report_failure(span: Span, exception: BaseException) -> dict[str, AttributeValue]:
    """Mark the span as failed and return the error attributes for the metric."""
    error_attributes = _get_error_attributes(exception)
    if span.is_recording():
        span.set_attributes(error_attributes)
        # The message is left out because it can repeat command arguments or the
        # credentials of a malformed host.
        span.set_status(Status(StatusCode.ERROR))
    return error_attributes


class _ValkeyTelemetry:
    """Span and metric handling shared by the sync and async wrappers."""

    def __init__(
        self,
        tracer: Tracer,
        meter: Meter,
        request_hook: RequestHook | None = None,
        response_hook: ResponseHook | None = None,
        metric_query_text: bool = False,
    ) -> None:
        self._tracer = tracer
        self._duration_histogram = _create_duration_histogram(meter)
        self._request_hook = request_hook
        self._response_hook = response_hook
        self._metric_query_text = metric_query_text

    @contextmanager
    def trace_command(
        self,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Iterator[_CallContext]:
        """Trace a single Valkey command."""
        with self._trace(
            instance,
            _get_operation_name(args),
            args,
            kwargs,
            query_text=_format_command_args(args),
            stored_procedure_name=_get_stored_procedure_name(args),
        ) as ctx:
            yield ctx

    @contextmanager
    def trace_pipeline(
        self,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Iterator[_CallContext]:
        """Trace the execution of a Valkey pipeline.

        A pipeline holding exactly one command is traced identically to that
        command executed directly, rather than as a one-item batch.
        """
        command_stack = _get_command_stack(instance)
        operation_name = (
            _get_operation_name(command_stack[0])
            if len(command_stack) == 1
            else _get_batch_operation_name(instance, command_stack)
        )
        # A request holding a single operation is not a batch, while an empty
        # one still is and reports a size of zero.
        batch_size = len(command_stack) if len(command_stack) != 1 else None
        with self._trace(
            instance,
            operation_name,
            args,
            kwargs,
            query_text=_get_batch_query_text(command_stack),
            stored_procedure_name=_get_batch_stored_procedure_name(command_stack),
            operation_batch_size=batch_size,
        ) as ctx:
            yield ctx
            ctx.returned_error = _get_returned_error(ctx.result)

    @contextmanager
    def _trace(
        self,
        instance: Any,
        operation_name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        query_text: str,
        stored_procedure_name: str | None = None,
        operation_batch_size: int | None = None,
    ) -> Iterator[_CallContext]:
        attributes = _get_common_attributes(instance, operation_name, stored_procedure_name)
        span_attributes = attributes | _get_span_only_attributes(instance, query_text, operation_batch_size)
        if self._metric_query_text:
            attributes[DB_QUERY_TEXT] = query_text

        # The span and the metric share these, so that they report the same
        # duration. It is measured with a clock that never jumps.
        start_time = time.time_ns()
        start_counter = time.perf_counter_ns()
        duration = 0
        # Failures are reported by hand so that exception messages stay out of the
        # span, and so that a changed watched key, which is control flow rather
        # than a failure, leaves the span status untouched.
        with self._tracer.start_as_current_span(
            _get_span_name(operation_name, stored_procedure_name),
            kind=SpanKind.CLIENT,
            attributes=span_attributes,
            start_time=start_time,
            record_exception=False,
            set_status_on_exception=False,
            end_on_exit=False,
        ) as span:
            ctx = _CallContext(span=span, handled_exception=sys.exc_info()[1])
            try:
                try:
                    if self._request_hook is not None:
                        _execute_hook(self._request_hook, span, instance, args, kwargs)
                    with _capture_peer(_PeerCapture(ctx.peer_attributes)):
                        yield ctx
                finally:
                    duration = time.perf_counter_ns() - start_counter
            except BaseException as exc:  # pylint: disable=broad-except
                failure = _get_failure(exc, ctx.handled_exception)
                if failure is not None:
                    attributes.update(_report_failure(span, failure))
                raise
            else:
                if ctx.returned_error is not None:
                    attributes.update(_report_failure(span, ctx.returned_error))
                if self._response_hook is not None:
                    _execute_hook(self._response_hook, span, instance, ctx.result)
            finally:
                attributes.update(ctx.peer_attributes)
                if ctx.peer_attributes and span.is_recording():
                    span.set_attributes(ctx.peer_attributes)
                self._duration_histogram.record(duration / 1e9, attributes=attributes)
                span.end(end_time=start_time + duration)
