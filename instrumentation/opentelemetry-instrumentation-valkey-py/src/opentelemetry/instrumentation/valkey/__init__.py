# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""
Instrument the `valkey`_ client to trace Valkey commands and report the
resulting spans and metrics. This covers single commands, pipelines and
transactions and cluster clients, across both the sync and asyncio APIs.

There are two options for instrumenting code. The first option is to use the
``opentelemetry-instrument`` CLI which will automatically
instrument your Valkey client. The second is to programmatically enable
instrumentation via the following code:

.. _valkey: https://pypi.org/project/valkey/

Usage
-----

Instrument All Clients
**********************

.. code:: python

    import asyncio

    from opentelemetry.instrumentation.valkey import ValkeyInstrumentor
    import valkey

    # Instrument valkey
    ValkeyInstrumentor().instrument()

    # This will report a span with the default settings
    client = valkey.Valkey(host="localhost", port=6379)
    client.get("my-key")

    async def main():
        client = valkey.asyncio.Valkey(host="localhost", port=6379)
        await client.get("my-key")

    asyncio.run(main())

Instrument Single Client
************************

.. code:: python

    from opentelemetry.instrumentation.valkey import ValkeyInstrumentor
    import valkey

    client = valkey.Valkey(host="localhost", port=6379)
    ValkeyInstrumentor().instrument_client(client)

    client.get("my-key")

This has no effect other than a warning while all clients are instrumented, so use
either one or the other.

Request/Response Hooks
**********************

.. code:: python

    def request_hook(span, instance, args, kwargs):
        if span and span.is_recording():
            span.set_attribute("custom_user_attribute_from_request_hook", "some-value")

    def response_hook(span, instance, response):
        if span and span.is_recording():
            span.set_attribute("custom_user_attribute_from_response_hook", "some-value")

    ValkeyInstrumentor().instrument(request_hook=request_hook, response_hook=response_hook)

Both hooks are invoked for single commands and for pipelines, and an exception
raised by a hook is logged and swallowed so that it never breaks the traced
call. The time spent in the response hook is not part of the reported duration.

Suppress Instrumentation
************************

Instrumentation can be suppressed for a block of code, for example to avoid
tracing a client used by another instrumentation:

.. code:: python

    from opentelemetry.instrumentation.utils import suppress_instrumentation

    with suppress_instrumentation():
        client.get("my-key")

Semantic Conventions
--------------------

This instrumentation emits only the stable database, network and server
attribute conventions. There is no ``OTEL_SEMCONV_STABILITY_OPT_IN`` migration
mode. Alongside its spans it reports the ``db.client.operation.duration``
metric.

Its semconv status is nevertheless ``development``, because the Redis/Valkey
specific conventions are themselves still in development. There is no
registered ``db.system.name`` value for Valkey. Thus, the attributes reported
here may therefore still change.

Behaviors the conventions ask instrumentations to document explicitly:

* ``db.namespace`` reports the database index supplied when the connection was
  established. A connection's index can change later through ``SELECT``, but
  reading the current one would cost an extra round trip on every command, so
  the conventions sanction this fallback.
* ``server.address`` and ``server.port`` identify the configured server, and the
  default port 6379 is left out. ``network.peer.address`` and
  ``network.peer.port`` identify the node an operation last contacted.
* The ``server.address`` of a cluster lists its seed nodes in alphabetical order,
  five at most. It is omitted for cluster clients created before instrumenting,
  because valkey-py no longer knows their seed nodes. Create them afterwards to
  have it reported.
* The ``server.address`` of a client using Sentinel lists the Sentinels followed
  by the service name, such as ``one:26379,two:26379/myservice``.
* Each call is reported as one operation, including the commands valkey-py sends by
  itself while executing it, such as asking a Sentinel for a node, loading a missing
  script or looking up the nodes of a cluster. Cluster client methods that split a
  command by slot, such as ``delete()``, report that command.
* ``db.operation.batch.size`` and ``network.transport`` are only reported on spans,
  because the conventions do not define them for the metric.
* Span names hold the operation and the name of the function or script it calls,
  such as ``FCALL myfunc``.
* ``error.type`` is the module-qualified name of the exception class, such as
  ``valkey.exceptions.ConnectionError``. Built-in exceptions have no module.
* ``db.response.status_code`` is the prefix of the server's error reply, such as
  ``WRONGTYPE`` or ``ERR``. Prefixes made up by a script are not reported.
* A pipeline or transaction fails when any of its commands does, including when
  ``raise_on_error=False`` returns the errors instead of raising them. The first
  failed command determines ``error.type`` and ``db.response.status_code``.
* A ``WatchError`` caused by a changed key is not reported as a failure, because
  it is the normal outcome of optimistic locking. When it was caused by a lost
  connection, the underlying error is reported.

Sensitive Data
--------------

Command arguments are masked. The one exception is ``db.stored_procedure.name``,
which holds the function name or script digest passed to ``FCALL`` or ``EVALSHA``:

* ``db.operation.name`` and ``db.query.text`` only hold the command and a known
  subcommand, such as ``CONFIG SET ? ?``. A first word that does not look like a
  command is masked as well, but one that does is reported even if the server
  has no such command.
* Failed operations have no exception event and no status description, because
  error messages can repeat command arguments. The exception itself still reaches
  the caller unchanged.
* ``server.address`` and ``server.port`` are omitted when the configured host is
  not a valid host name or IP address, because a URL passed as the host by mistake
  can carry credentials.

API
---
"""

from __future__ import annotations

import importlib
import inspect
import logging
from typing import TYPE_CHECKING, Any

import valkey
import valkey.asyncio

from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import is_instrumentation_enabled, unwrap
from opentelemetry.instrumentation.valkey._connection import _remember_seed_nodes
from opentelemetry.instrumentation.valkey._convenience import (
    _MULTI_KEY_METHODS,
    _get_multi_key_call,
    _get_script_call,
)
from opentelemetry.instrumentation.valkey._errors import _remember_reply_code
from opentelemetry.instrumentation.valkey._peer import (
    _internal_work,
    _is_operation_in_progress,
    _record_network_peer,
    _track_connect,
)
from opentelemetry.instrumentation.valkey._telemetry import _ValkeyTelemetry
from opentelemetry.instrumentation.valkey.package import _instruments
from opentelemetry.instrumentation.valkey.version import __version__
from opentelemetry.metrics import get_meter
from opentelemetry.semconv.schemas import Schemas
from opentelemetry.trace import get_tracer

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from opentelemetry.instrumentation.valkey.types import (
        RequestHook,
        ResponseHook,
    )
    from opentelemetry.metrics import MeterProvider
    from opentelemetry.trace import TracerProvider

    # wrapt hands a wrapper the wrapped callable, the bound instance and the
    # call's positional and keyword arguments.
    _WrappedFunc = Callable[..., Any]
    _AsyncWrappedFunc = Callable[..., Awaitable[Any]]
    _Wrapper = Callable[[_WrappedFunc, Any, tuple[Any, ...], dict[str, Any]], Any]
    _AsyncWrapper = Callable[
        [_AsyncWrappedFunc, Any, tuple[Any, ...], dict[str, Any]],
        Awaitable[Any],
    ]

    # wrapt ships no type information, so declare the one function used here.
    def _wrap_function_wrapper(
        module: Any,
        name: str,
        wrapper: Callable[..., Any],
    ) -> None: ...

else:
    from wrapt import wrap_function_wrapper as _wrap_function_wrapper

_logger = logging.getLogger(__name__)

# Wrap targets as (module, class name, method name) so that the same table
# drives both wrapping and unwrapping.
_COMMAND_TARGETS = (
    ("valkey", "Valkey", "execute_command"),
    ("valkey.client", "Pipeline", "immediate_execute_command"),
    ("valkey.cluster", "ValkeyCluster", "execute_command"),
)
_PIPELINE_TARGETS = (
    ("valkey.client", "Pipeline", "execute"),
    ("valkey.cluster", "ClusterPipeline", "execute"),
)
_ASYNC_COMMAND_TARGETS = (
    ("valkey.asyncio", "Valkey", "execute_command"),
    ("valkey.asyncio.client", "Pipeline", "immediate_execute_command"),
    ("valkey.asyncio.cluster", "ValkeyCluster", "execute_command"),
)
_ASYNC_PIPELINE_TARGETS = (
    ("valkey.asyncio.client", "Pipeline", "execute"),
    ("valkey.asyncio.cluster", "ClusterPipeline", "execute"),
)
# Every command, pipeline and cluster request is written through these, which
# is where the node an operation was actually sent to becomes known.
_WRITE_TARGETS = (("valkey.connection", "AbstractConnection", "send_packed_command"),)
_ASYNC_WRITE_TARGETS = (("valkey.asyncio.connection", "AbstractConnection", "send_packed_command"),)
# Sentinel connections look up the node before calling the base method.
_CONNECT_TARGETS = (
    ("valkey.connection", "AbstractConnection", "connect"),
    ("valkey.sentinel", "SentinelManagedConnection", "connect"),
)
_ASYNC_CONNECT_TARGETS = (
    ("valkey.asyncio.connection", "AbstractConnection", "connect"),
    ("valkey.asyncio.sentinel", "SentinelManagedConnection", "connect"),
)
# Where the configured seed nodes of a cluster are still known.
_CLUSTER_TARGETS = (("valkey.cluster", "NodesManager", "__init__"),)
_ASYNC_CLUSTER_TARGETS = (("valkey.asyncio.cluster", "ValkeyCluster", "__init__"),)
# Where cluster clients look up the nodes and commands of a cluster by themselves.
_CLUSTER_SETUP_TARGETS = (
    ("valkey.cluster", "ValkeyCluster", "__init__"),
    ("valkey.cluster", "NodesManager", "initialize"),
)
_ASYNC_CLUSTER_SETUP_TARGETS = (("valkey.asyncio.cluster", "ValkeyCluster", "initialize"),)
_SCRIPT_TARGETS = (("valkey.commands.core", "Script", "__call__"),)
_ASYNC_SCRIPT_TARGETS = (("valkey.commands.core", "AsyncScript", "__call__"),)
_MULTI_KEY_TARGETS = tuple(("valkey.cluster", "ValkeyCluster", method) for method in _MULTI_KEY_METHODS)
_ASYNC_MULTI_KEY_TARGETS = tuple(("valkey.asyncio.cluster", "ValkeyCluster", method) for method in _MULTI_KEY_METHODS)

_CLUSTER_CLASSES = (valkey.ValkeyCluster, valkey.asyncio.ValkeyCluster)

# Holds the telemetry of a client passed to instrument_client().
_TELEMETRY_ATTRIBUTE = "_opentelemetry_valkey_telemetry"


def _is_traced() -> bool:
    """Return whether a call is made by the application and to be traced.

    valkey-py sends commands of its own while executing a call, e.g. to find a
    node. They are part of that call.
    """
    return is_instrumentation_enabled() and not _is_operation_in_progress()


def _traced_send_packed_command(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    # Recorded first because a failed write closes the socket. If there is none
    # yet, connecting records it.
    _record_network_peer(instance)
    return func(*args, **kwargs)


async def _async_traced_send_packed_command(
    func: _AsyncWrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    _record_network_peer(instance)
    return await func(*args, **kwargs)


def _traced_connect(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    with _track_connect(instance):
        return func(*args, **kwargs)


async def _async_traced_connect(
    func: _AsyncWrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    with _track_connect(instance):
        return await func(*args, **kwargs)


def _traced_nodes_manager_init(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    func(*args, **kwargs)
    _remember_seed_nodes(instance, args[0] if args else kwargs["startup_nodes"])


def _async_traced_cluster_init(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    func(*args, **kwargs)
    # Discovery only starts with the first command.
    _remember_seed_nodes(instance, instance.nodes_manager.startup_nodes.values())


def _internal_call(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    with _internal_work():
        return func(*args, **kwargs)


async def _async_internal_call(
    func: _AsyncWrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    with _internal_work():
        return await func(*args, **kwargs)


def _get_client_telemetry(client: Any) -> _ValkeyTelemetry | None:
    """Return the telemetry of a client, or None if it is not instrumented."""
    return getattr(client, _TELEMETRY_ATTRIBUTE, None) or ValkeyInstrumentor()._telemetry


def _traced_script_call(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    call = _get_script_call(instance, args, kwargs) if _is_traced() else None
    if call is None:
        return func(*args, **kwargs)
    telemetry = _get_client_telemetry(call.client)
    if telemetry is None:
        return func(*call.args)
    with telemetry.trace_command(call.client, call.command, {}) as ctx:
        ctx.result = func(*call.args)
    return ctx.result


async def _async_traced_script_call(
    func: _AsyncWrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    call = _get_script_call(instance, args, kwargs) if _is_traced() else None
    if call is None:
        return await func(*args, **kwargs)
    telemetry = _get_client_telemetry(call.client)
    if telemetry is None:
        return await func(*call.args)
    with telemetry.trace_command(call.client, call.command, {}) as ctx:
        ctx.result = await func(*call.args)
    return ctx.result


def _traced_parse_error(
    func: _WrappedFunc,
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    exception = func(*args, **kwargs)
    _remember_reply_code(exception, args[0] if args else kwargs.get("response"))
    return exception


def _get_base_parser() -> Any:
    """Return the class every parser inherits ``parse_error`` from.

    It is private to valkey-py. A client without it only loses the error codes
    that valkey-py leaves out of its messages.
    """
    try:
        return importlib.import_module("valkey._parsers").BaseParser
    except (ImportError, AttributeError):
        return None


def _instrument_parser() -> None:
    parser = _get_base_parser()
    parse_error = getattr(parser, "parse_error", None)
    if parse_error is not None and not hasattr(parse_error, "__wrapped__"):
        _wrap_function_wrapper(parser, "parse_error", _traced_parse_error)


def _uninstrument_parser() -> None:
    # unwrap() would replace the classmethod with one bound to the base class,
    # and cluster clients would stop recognizing redirects.
    parser = _get_base_parser()
    if hasattr(getattr(parser, "parse_error", None), "__wrapped__"):
        parser.parse_error = inspect.getattr_static(parser, "parse_error").__wrapped__


def _instrument_internals() -> None:
    """Wrap what does not depend on the telemetry, unless it already is.

    The wrappers do nothing for clients that are not instrumented, so they are shared by
    ``instrument()`` and every ``instrument_client()`` call.
    """
    _instrument_parser()
    for targets, wrapper in (
        (_WRITE_TARGETS, _traced_send_packed_command),
        (_ASYNC_WRITE_TARGETS, _async_traced_send_packed_command),
        (_CONNECT_TARGETS, _traced_connect),
        (_ASYNC_CONNECT_TARGETS, _async_traced_connect),
        (_CLUSTER_TARGETS, _traced_nodes_manager_init),
        (_ASYNC_CLUSTER_TARGETS, _async_traced_cluster_init),
        (_CLUSTER_SETUP_TARGETS, _internal_call),
        (_ASYNC_CLUSTER_SETUP_TARGETS, _async_internal_call),
        (_SCRIPT_TARGETS, _traced_script_call),
        (_ASYNC_SCRIPT_TARGETS, _async_traced_script_call),
    ):
        for module, class_name, method in targets:
            cls = getattr(importlib.import_module(module), class_name)
            if not hasattr(getattr(cls, method), "__wrapped__"):
                _wrap_function_wrapper(module, f"{class_name}.{method}", wrapper)


def _traced_execute_command_factory(telemetry: _ValkeyTelemetry) -> _Wrapper:
    def _traced_execute_command(
        func: _WrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if not _is_traced():
            return func(*args, **kwargs)
        with telemetry.trace_command(instance, args, kwargs) as ctx:
            ctx.result = func(*args, **kwargs)
        return ctx.result

    return _traced_execute_command


def _traced_execute_pipeline_factory(telemetry: _ValkeyTelemetry) -> _Wrapper:
    def _traced_execute_pipeline(
        func: _WrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if not _is_traced():
            return func(*args, **kwargs)
        with telemetry.trace_pipeline(instance, args, kwargs) as ctx:
            ctx.result = func(*args, **kwargs)
        return ctx.result

    return _traced_execute_pipeline


def _async_traced_execute_command_factory(
    telemetry: _ValkeyTelemetry,
) -> _AsyncWrapper:
    async def _async_traced_execute_command(
        func: _AsyncWrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if not _is_traced():
            return await func(*args, **kwargs)
        with telemetry.trace_command(instance, args, kwargs) as ctx:
            ctx.result = await func(*args, **kwargs)
        return ctx.result

    return _async_traced_execute_command


def _async_traced_execute_pipeline_factory(
    telemetry: _ValkeyTelemetry,
) -> _AsyncWrapper:
    async def _async_traced_execute_pipeline(
        func: _AsyncWrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        if not _is_traced():
            return await func(*args, **kwargs)
        with telemetry.trace_pipeline(instance, args, kwargs) as ctx:
            ctx.result = await func(*args, **kwargs)
        return ctx.result

    return _async_traced_execute_pipeline


def _traced_multi_key_factory(telemetry: _ValkeyTelemetry, method: str) -> _Wrapper:
    def _traced_multi_key(
        func: _WrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        call = _get_multi_key_call(instance, method, args, kwargs) if _is_traced() else None
        if call is None:
            return func(*args, **kwargs)
        with telemetry.trace_command(instance, call.command, {}) as ctx:
            ctx.result = func(*call.args)
        return ctx.result

    return _traced_multi_key


def _async_traced_multi_key_factory(telemetry: _ValkeyTelemetry, method: str) -> _AsyncWrapper:
    async def _async_traced_multi_key(
        func: _AsyncWrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        call = _get_multi_key_call(instance, method, args, kwargs) if _is_traced() else None
        if call is None:
            return await func(*args, **kwargs)
        with telemetry.trace_command(instance, call.command, {}) as ctx:
            ctx.result = await func(*call.args)
        return ctx.result

    return _async_traced_multi_key


def _pipeline_wrapper_factory(telemetry: _ValkeyTelemetry, is_async: bool) -> _Wrapper:
    """Wrap ``Valkey.pipeline`` so pipelines of a single client are traced."""
    traced_command: _Wrapper | _AsyncWrapper
    traced_pipeline: _Wrapper | _AsyncWrapper
    if is_async:
        traced_command = _async_traced_execute_command_factory(telemetry)
        traced_pipeline = _async_traced_execute_pipeline_factory(telemetry)
    else:
        traced_command = _traced_execute_command_factory(telemetry)
        traced_pipeline = _traced_execute_pipeline_factory(telemetry)

    def _wrapper(
        func: _WrappedFunc,
        instance: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        pipeline: Any = func(*args, **kwargs)
        setattr(pipeline, _TELEMETRY_ATTRIBUTE, telemetry)
        _wrap_function_wrapper(pipeline, "execute", traced_pipeline)
        if hasattr(pipeline, "immediate_execute_command"):
            # Cluster pipelines do not support immediate execution.
            _wrap_function_wrapper(pipeline, "immediate_execute_command", traced_command)
        return pipeline

    return _wrapper


def _instrument(telemetry: _ValkeyTelemetry) -> None:
    traced_command = _traced_execute_command_factory(telemetry)
    traced_pipeline = _traced_execute_pipeline_factory(telemetry)
    async_traced_command = _async_traced_execute_command_factory(telemetry)
    async_traced_pipeline = _async_traced_execute_pipeline_factory(telemetry)

    targets_and_wrappers: tuple[tuple[tuple[tuple[str, str, str], ...], _Wrapper | _AsyncWrapper], ...] = (
        (_COMMAND_TARGETS, traced_command),
        (_PIPELINE_TARGETS, traced_pipeline),
        (_ASYNC_COMMAND_TARGETS, async_traced_command),
        (_ASYNC_PIPELINE_TARGETS, async_traced_pipeline),
    )
    for targets, wrapper in targets_and_wrappers:
        for module, class_name, method in targets:
            _wrap_function_wrapper(module, f"{class_name}.{method}", wrapper)
    for targets, factory in (
        (_MULTI_KEY_TARGETS, _traced_multi_key_factory),
        (_ASYNC_MULTI_KEY_TARGETS, _async_traced_multi_key_factory),
    ):
        for module, class_name, method in targets:
            _wrap_function_wrapper(module, f"{class_name}.{method}", factory(telemetry, method))
    _instrument_internals()


def _instrument_client(client: Any, telemetry: _ValkeyTelemetry) -> None:
    is_async = isinstance(client, (valkey.asyncio.Valkey, valkey.asyncio.ValkeyCluster))
    traced_command: _Wrapper | _AsyncWrapper
    if is_async:
        traced_command = _async_traced_execute_command_factory(telemetry)
    else:
        traced_command = _traced_execute_command_factory(telemetry)

    _wrap_function_wrapper(client, "execute_command", traced_command)
    _wrap_function_wrapper(client, "pipeline", _pipeline_wrapper_factory(telemetry, is_async))
    if isinstance(client, _CLUSTER_CLASSES):
        factory = _async_traced_multi_key_factory if is_async else _traced_multi_key_factory
        for method in _MULTI_KEY_METHODS:
            _wrap_function_wrapper(client, method, factory(telemetry, method))
    setattr(client, _TELEMETRY_ATTRIBUTE, telemetry)
    _instrument_internals()


class ValkeyInstrumentor(BaseInstrumentor):
    """An instrumentor for Valkey.

    See `BaseInstrumentor`.
    """

    # Used for scripts, which are not bound to a wrapper of their client.
    _telemetry: _ValkeyTelemetry | None = None

    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments

    def instrument(
        self,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        request_hook: RequestHook | None = None,
        response_hook: ResponseHook | None = None,
        metric_query_text: bool = False,
        **kwargs: Any,
    ) -> None:
        """Instruments all Valkey clients.

        Args:
            tracer_provider: A TracerProvider, defaults to global.
            meter_provider: A MeterProvider, defaults to global.
            request_hook: A hook that receives the span, the client or pipeline
                instance and the arguments of the call before it is issued.
            response_hook: A hook that receives the span, the client or pipeline
                instance and the response of the call.
            metric_query_text: Whether to also report ``db.query.text`` on the
                ``db.client.operation.duration`` metric, which is opt-in.
        """
        super().instrument(
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            request_hook=request_hook,
            response_hook=response_hook,
            metric_query_text=metric_query_text,
            **kwargs,
        )

    def _instrument(self, **kwargs: Any) -> None:
        self._telemetry = _build_telemetry(**kwargs)
        _instrument(self._telemetry)

    def _uninstrument(self, **kwargs: Any) -> None:
        for targets in (
            _COMMAND_TARGETS,
            _PIPELINE_TARGETS,
            _ASYNC_COMMAND_TARGETS,
            _ASYNC_PIPELINE_TARGETS,
            _WRITE_TARGETS,
            _ASYNC_WRITE_TARGETS,
            _CONNECT_TARGETS,
            _ASYNC_CONNECT_TARGETS,
            _CLUSTER_TARGETS,
            _ASYNC_CLUSTER_TARGETS,
            _CLUSTER_SETUP_TARGETS,
            _ASYNC_CLUSTER_SETUP_TARGETS,
            _SCRIPT_TARGETS,
            _ASYNC_SCRIPT_TARGETS,
            _MULTI_KEY_TARGETS,
            _ASYNC_MULTI_KEY_TARGETS,
        ):
            for module, class_name, method in targets:
                unwrap(f"{module}.{class_name}", method)
        _uninstrument_parser()
        self._telemetry = None

    @staticmethod
    def instrument_client(
        client: Any,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        request_hook: RequestHook | None = None,
        response_hook: ResponseHook | None = None,
        metric_query_text: bool = False,
    ) -> None:
        """Instrument a single Valkey client.

        This has no effect while all clients are instrumented by ``instrument()``.

        Args:
            client: The Valkey client to instrument.
            tracer_provider: A TracerProvider, defaults to global.
            meter_provider: A MeterProvider, defaults to global.
            request_hook: A hook that receives the span, the client or pipeline
                instance and the arguments of the call before it is issued.
            response_hook: A hook that receives the span, the client or pipeline
                instance and the response of the call.
            metric_query_text: Whether to also report ``db.query.text`` on the
                ``db.client.operation.duration`` metric, which is opt-in.
        """
        if ValkeyInstrumentor().is_instrumented_by_opentelemetry:
            _logger.warning("Attempting to instrument Valkey client while all clients are already instrumented")
            return
        if getattr(client, "_is_instrumented_by_opentelemetry", False):
            _logger.warning("Attempting to instrument Valkey connection while already instrumented")
            return
        _instrument_client(
            client,
            _build_telemetry(
                tracer_provider=tracer_provider,
                meter_provider=meter_provider,
                request_hook=request_hook,
                response_hook=response_hook,
                metric_query_text=metric_query_text,
            ),
        )
        setattr(client, "_is_instrumented_by_opentelemetry", True)

    @staticmethod
    def uninstrument_client(client: Any) -> None:
        """Un-instrument a single Valkey client.

        Pipelines created before this call remain instrumented.
        """
        if not getattr(client, "_is_instrumented_by_opentelemetry", False):
            _logger.warning("Attempting to un-instrument Valkey connection that wasn't instrumented")
            return
        unwrap(client, "execute_command")
        unwrap(client, "pipeline")
        if isinstance(client, _CLUSTER_CLASSES):
            for method in _MULTI_KEY_METHODS:
                unwrap(client, method)
        setattr(client, _TELEMETRY_ATTRIBUTE, None)
        setattr(client, "_is_instrumented_by_opentelemetry", False)


def _build_telemetry(**kwargs: Any) -> _ValkeyTelemetry:
    tracer = get_tracer(
        __name__,
        __version__,
        tracer_provider=kwargs.get("tracer_provider"),
        schema_url=Schemas.V1_25_0.value,
    )
    meter = get_meter(
        __name__,
        __version__,
        meter_provider=kwargs.get("meter_provider"),
        schema_url=Schemas.V1_25_0.value,
    )
    return _ValkeyTelemetry(
        tracer,
        meter,
        request_hook=kwargs.get("request_hook"),
        response_hook=kwargs.get("response_hook"),
        metric_query_text=bool(kwargs.get("metric_query_text", False)),
    )
