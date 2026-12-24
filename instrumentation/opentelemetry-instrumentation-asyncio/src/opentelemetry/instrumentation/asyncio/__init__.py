# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
"""
.. asyncio: https://github.com/python/asyncio

The opentelemetry-instrumentation-asyncio package allows tracing asyncio applications.
The metric for coroutine, future, is generated even if there is no setting to generate a span.

Run instrumented application
------------------------------
1. coroutine
----------------
.. code:: python

    # export OTEL_PYTHON_ASYNCIO_COROUTINE_NAMES_TO_TRACE=sleep

    import asyncio
    from opentelemetry.instrumentation.asyncio import AsyncioInstrumentor

    AsyncioInstrumentor().instrument()

    async def main():
        await asyncio.create_task(asyncio.sleep(0.1))

    asyncio.run(main())

2. future
------------
.. code:: python

    # export OTEL_PYTHON_ASYNCIO_FUTURE_TRACE_ENABLED=true

    import asyncio
    from opentelemetry.instrumentation.asyncio import AsyncioInstrumentor

    AsyncioInstrumentor().instrument()

    async def main():
        future = asyncio.Future()
        future.set_result(1)
        await asyncio.ensure_future(future)

    asyncio.run(main())

3. to_thread
-------------
.. code:: python

    # export OTEL_PYTHON_ASYNCIO_TO_THREAD_FUNCTION_NAMES_TO_TRACE=func

    import asyncio
    from opentelemetry.instrumentation.asyncio import AsyncioInstrumentor

    AsyncioInstrumentor().instrument()

    async def main():
        await asyncio.to_thread(func)

    def func():
        pass

    asyncio.run(main())


asyncio metric types
---------------------

Common tags: ``type``, ``name``, ``state`` (process metrics).

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Specific attributes
   * - ``asyncio.process.duration``
     - Histogram
     - Duration of asyncio process
     - —
   * - ``asyncio.process.created``
     - Counter
     - Number of asyncio process
     - —
   * - ``asyncio.eventloop.delay``
     - Histogram
     - Delay of a callback scheduled every 100ms, a high delay means that the loop is blocked
     - none
   * - ``asyncio.task.count``
     - ObservableUpDownCounter
     - Number of tasks that are not done yet
     - none

The ``asyncio.eventloop.delay`` and ``asyncio.task.count`` metrics are reported when
``OTEL_PYTHON_ASYNCIO_EVENT_LOOP_METRICS_ENABLED`` is ``true`` for the event loops
started after the instrumentation (and the loop running when ``instrument()`` is
called). ``type`` is ``coroutine``, ``future`` or ``to_thread``, ``name`` is the process
name and ``state`` is ``finished``, ``cancelled`` or ``exception``. These metrics are not
defined by the semantic conventions yet, the delay is modeled after
``nodejs.eventloop.delay``.

API
---
"""

import asyncio
import functools
import sys
from asyncio import futures
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator
from timeit import default_timer
from typing import Any, ParamSpec, TypeVar

from wrapt import wrap_function_wrapper as _wrap

from opentelemetry.instrumentation.asyncio._metrics import _EventLoopMetrics
from opentelemetry.instrumentation.asyncio.instrumentation_state import (
    _is_instrumented,
)
from opentelemetry.instrumentation.asyncio.package import _instruments
from opentelemetry.instrumentation.asyncio.utils import (
    get_coros_to_trace,
    get_event_loop_metrics_enabled,
    get_future_trace_enabled,
    get_to_thread_to_trace,
)
from opentelemetry.instrumentation.asyncio.version import __version__
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.metrics import get_meter
from opentelemetry.trace import get_tracer
from opentelemetry.trace.status import Status, StatusCode

P = ParamSpec("P")
R = TypeVar("R")

ASYNCIO_PREFIX = "asyncio"


class AsyncioInstrumentor(BaseInstrumentor):
    """
    An instrumentor for asyncio

    See `BaseInstrumentor`
    """

    methods_with_coroutine = [
        "create_task",
        "ensure_future",
        "wait_for",
        "wait",
        "as_completed",
        "run_coroutine_threadsafe",
    ]

    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments

    def _instrument(self, **kwargs):
        self._tracer = get_tracer(__name__, __version__, kwargs.get("tracer_provider"))
        self._meter = get_meter(__name__, __version__, kwargs.get("meter_provider"))

        self._coros_name_to_trace = get_coros_to_trace()
        self._future_active_enabled = get_future_trace_enabled()
        self._to_thread_name_to_trace = get_to_thread_to_trace()

        self.process_duration_histogram = self._meter.create_histogram(
            name="asyncio.process.duration",
            description="Duration of asyncio process",
            unit="s",
        )
        self.process_created_counter = self._meter.create_counter(
            name="asyncio.process.created",
            description="Number of asyncio process",
            unit="{process}",
        )

        for method in self.methods_with_coroutine:
            self.instrument_method_with_coroutine(method)

        self.instrument_gather()
        self.instrument_to_thread()
        self.instrument_taskgroup_create_task()

        self._event_loop_metrics = None
        if get_event_loop_metrics_enabled():
            self._event_loop_metrics = _EventLoopMetrics(self._meter)
            self.instrument_event_loop()

    def _uninstrument(self, **kwargs):
        for method in self.methods_with_coroutine:
            uninstrument_method_with_coroutine(method)
        uninstrument_gather()
        uninstrument_to_thread()
        uninstrument_taskgroup_create_task()
        if getattr(self, "_event_loop_metrics", None) is not None:
            self._event_loop_metrics.stop()
            self._event_loop_metrics = None
            uninstrument_event_loop()

    def instrument_event_loop(self) -> None:
        """Monitors the event loops when they start to run, and the currently running loop."""
        event_loop_metrics = self._event_loop_metrics

        def wrap_run_forever(method, instance, args, kwargs):
            event_loop_metrics.monitor(instance)
            return method(*args, **kwargs)

        _wrap(asyncio.BaseEventLoop, "run_forever", wrap_run_forever)
        try:
            event_loop_metrics.monitor(asyncio.get_running_loop())
        except RuntimeError:
            # no running event loop
            pass

    def instrument_method_with_coroutine(self, method_name: str):
        """
        Instruments specified asyncio method.
        """

        def wrap_coro_or_future(method, instance, args, kwargs):
            # If the first argument is a coroutine or future,
            # we decorate it with a span and return the task.
            if args and len(args) > 0:
                first_arg = args[0]
                # Check if it's a coroutine or future and wrap it
                if asyncio.iscoroutine(first_arg) or futures.isfuture(first_arg):
                    args = (self.trace_item(first_arg),) + args[1:]
                # Check if it's a list and wrap each item
                elif isinstance(first_arg, list):
                    args = (list(self._trace_awaitables(first_arg)),) + args[1:]
            return method(*args, **kwargs)

        _wrap(asyncio, method_name, wrap_coro_or_future)

    def instrument_gather(self):
        def wrap_coros_or_futures(method, instance, args, kwargs):
            if args and len(args) > 0:
                wrapped_args = tuple(self._trace_awaitables(args))
                return method(*wrapped_args, **kwargs)
            return method(*args, **kwargs)

        _wrap(asyncio, "gather", wrap_coros_or_futures)

    def _trace_awaitables(self, items: Iterable[Awaitable[Any]]) -> Iterator[Awaitable[Any]]:
        # Reuse wrappers so asyncio can deduplicate repeated awaitables.
        traced_items: dict[Awaitable[Any], Awaitable[Any]] = {}
        for item in items:
            if item not in traced_items:
                traced_items[item] = self.trace_item(item)
            yield traced_items[item]

    def instrument_to_thread(self) -> None:
        def wrap_to_thread(method, instance, args, kwargs) -> None:
            if args:
                first_arg = args[0]
                # Wrap the first argument
                wrapped_first_arg = self.wrap_to_thread_func(first_arg)
                wrapped_args = (wrapped_first_arg,) + args[1:]

                return method(*wrapped_args, **kwargs)
            return method(*args, **kwargs)

        _wrap(asyncio, "to_thread", wrap_to_thread)

    def instrument_taskgroup_create_task(self) -> None:
        # TaskGroup.create_task was added in Python 3.11
        if sys.version_info < (3, 11):
            return

        def wrap_taskgroup_create_task(method, instance, args, kwargs) -> None:
            if args:
                coro = args[0]
                wrapped_coro = self.trace_coroutine(coro)
                wrapped_args = (wrapped_coro,) + args[1:]
                return method(*wrapped_args, **kwargs)
            return method(*args, **kwargs)

        _wrap(
            asyncio.TaskGroup,  # pylint: disable=no-member
            "create_task",
            wrap_taskgroup_create_task,
        )

    def trace_to_thread(self, func: Callable[P, R]) -> Callable[P, R]:
        return self.wrap_to_thread_func(func)

    def wrap_to_thread_func(self, func: Callable[P, R]) -> Callable[P, R]:
        """
        Wrap a function so that its execution in the worker thread is
        measured and, if enabled, traced.
        """
        func_name = _get_func_name(func)

        @functools.wraps(func)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            start = default_timer()
            span = (
                self._tracer.start_span(f"{ASYNCIO_PREFIX} to_thread-{func_name}")
                if func_name in self._to_thread_name_to_trace
                else None
            )
            attr = {"type": "to_thread", "name": func_name}
            exception = None
            try:
                result = func(*args, **kwargs)
                attr["state"] = "finished"
                return result
            # Match trace_coroutine and trace_future: a cancellation is
            # recorded as state="cancelled" but not as a span error.
            except asyncio.CancelledError:
                attr["state"] = "cancelled"
                raise
            except BaseException as exc:
                exception = exc
                attr["state"] = determine_state(exc)
                raise
            finally:
                self.record_process(start, attr, span, exception)

        return wrapper

    def trace_item(self, coro_or_future):
        """Trace a coroutine or future item."""
        # Task is already traced, return it
        if isinstance(coro_or_future, asyncio.Task):
            return coro_or_future
        if asyncio.iscoroutine(coro_or_future):
            return self.trace_coroutine(coro_or_future)
        if futures.isfuture(coro_or_future):
            return self.trace_future(coro_or_future)
        return coro_or_future

    async def trace_coroutine(self, coro):
        """
        Wrap a coroutine so that we measure its duration, metrics, etc.
        If already instrumented, simply 'await coro' to preserve call behavior.
        """
        if _is_instrumented(coro):
            return await coro

        if not hasattr(coro, "__name__"):
            return await coro
        start = default_timer()
        attr = {
            "type": "coroutine",
            "name": coro.__name__,
        }
        span = (
            self._tracer.start_span(f"{ASYNCIO_PREFIX} coro-" + coro.__name__)
            if coro.__name__ in self._coros_name_to_trace
            else None
        )
        exception = None
        try:
            attr["state"] = "finished"
            return await coro
        # CancelledError is raised when a coroutine is cancelled
        # before it has a chance to run. We don't want to record
        # this as an error.
        # Still it needs to be raised in order for `asyncio.wait_for`
        # to properly work with timeout and raise accordingly `asyncio.TimeoutError`
        except asyncio.CancelledError:
            attr["state"] = "cancelled"
            raise
        except Exception as exc:
            exception = exc
            state = determine_state(exception)
            attr["state"] = state
            raise
        finally:
            self.record_process(start, attr, span, exception)

    def trace_future(self, future):
        """
        Wrap a Future's done callback. If already instrumented, skip re-wrapping.
        """
        if _is_instrumented(future):
            return future

        start = default_timer()
        span = self._tracer.start_span(f"{ASYNCIO_PREFIX} future") if self._future_active_enabled else None

        def callback(f):
            attr = {
                "type": "future",
                "state": ("cancelled" if f.cancelled() else determine_state(f.exception())),
            }
            self.record_process(start, attr, span, None if f.cancelled() else f.exception())

        future.add_done_callback(callback)
        return future

    def record_process(self, start: float, attr: dict, span=None, exception=None) -> None:
        """
        Record the processing time, update histogram and counter, and handle span.

        :param start: Start time of the process.
        :param attr: Attributes for the histogram and counter.
        :param span: Optional span for tracing.
        :param exception: Optional exception occurred during the process.
        """
        duration = max(default_timer() - start, 0)
        self.process_duration_histogram.record(duration, attr)
        self.process_created_counter.add(1, attr)

        if span:
            if span.is_recording() and exception:
                span.set_status(Status(StatusCode.ERROR))
                span.record_exception(exception)
            span.end()


def _get_func_name(func: object) -> str | None:
    func_name = getattr(func, "__name__", None)
    while func_name is None and isinstance(func, functools.partial):
        func = func.func
        func_name = getattr(func, "__name__", None)
    return func_name


def determine_state(exception: BaseException) -> str:
    if isinstance(exception, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exception, asyncio.TimeoutError):
        return "timeout"
    if exception:
        return "exception"
    return "finished"


def uninstrument_event_loop() -> None:
    unwrap(asyncio.BaseEventLoop, "run_forever")


def uninstrument_taskgroup_create_task() -> None:
    # TaskGroup.create_task was added in Python 3.11
    if sys.version_info < (3, 11):
        return
    unwrap(asyncio.TaskGroup, "create_task")  # pylint: disable=no-member


def uninstrument_to_thread() -> None:
    unwrap(asyncio, "to_thread")


def uninstrument_gather() -> None:
    unwrap(asyncio, "gather")


def uninstrument_method_with_coroutine(method_name: str) -> None:
    """
    Uninstrument specified asyncio method.
    """
    unwrap(asyncio, method_name)
