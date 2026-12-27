# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint:disable=relative-beyond-top-level
# pylint:disable=arguments-differ
# pylint:disable=no-member
# pylint:disable=signature-differs

"""Implementation of the invocation-side open-telemetry interceptor."""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Callable, MutableMapping

import grpc

from opentelemetry import trace
from opentelemetry.instrumentation.grpc import grpcext
from opentelemetry.instrumentation.grpc._utilities import RpcInfo
from opentelemetry.instrumentation.utils import is_instrumentation_enabled
from opentelemetry.propagate import inject
from opentelemetry.propagators.textmap import Setter
from opentelemetry.semconv._incubating.attributes.rpc_attributes import (
    RPC_GRPC_STATUS_CODE,
    RPC_METHOD,
    RPC_SERVICE,
    RPC_SYSTEM,
)
from opentelemetry.trace.status import Status, StatusCode

try:
    # wrapt 2.0.0+
    from wrapt import BaseObjectProxy  # pylint: disable=no-name-in-module
except ImportError:
    from wrapt import ObjectProxy as BaseObjectProxy

logger = logging.getLogger(__name__)


class _CarrierSetter(Setter):
    """We use a custom setter in order to be able to lower case
    keys as is required by grpc.
    """

    def set(self, carrier: MutableMapping[str, str], key: str, value: str):
        carrier[key.lower()] = value


_carrier_setter = _CarrierSetter()


def _make_future_done_callback(span, rpc_info):
    def callback(response_future):
        with trace.use_span(span, end_on_exit=True):
            code = response_future.code()
            if code != grpc.StatusCode.OK:
                rpc_info.error = code
                span.set_attribute(RPC_GRPC_STATUS_CODE, code.value[0])
                span.set_status(
                    Status(
                        status_code=StatusCode.ERROR,
                    )
                )
                return
            response = response_future.result()
            rpc_info.response = response

    return callback


def _safe_invoke(function: Callable, *args):
    function_name = "<unknown>"
    try:
        function_name = function.__name__
        function(*args)
    except Exception as ex:  # pylint:disable=broad-except
        logger.error("Error when invoking function '%s'", function_name, exc_info=ex)


def _end_span_with_error(span: trace.Span, err: Exception) -> None:
    if isinstance(err, grpc.RpcError):
        span.set_attribute(RPC_GRPC_STATUS_CODE, err.code().value[0])
    span.set_status(Status(StatusCode.ERROR, f"{type(err).__name__}: {err}"))
    span.record_exception(err)
    span.end()


class _ServerStreamCall(BaseObjectProxy):
    """Ends the span of a server streaming RPC once its responses are consumed.

    Everything else is passed through to the wrapped call, so callers can still
    use the `grpc.Call` interface, e.g. to cancel the RPC.
    """

    def __init__(self, call: grpc.Call, span: trace.Span) -> None:
        super().__init__(call)
        self._self_span = span
        self._self_ended = False

    def __iter__(self) -> _ServerStreamCall:
        return self

    def __next__(self) -> object:
        try:
            return next(self.__wrapped__)
        except StopIteration:
            self._self_end()
            raise
        except Exception as err:
            if not self._self_ended:
                self._self_ended = True
                _end_span_with_error(self._self_span, err)
            raise

    def cancel(self) -> bool:
        cancelled = self.__wrapped__.cancel()
        code = self.__wrapped__.code()
        if not self._self_ended and code is not grpc.StatusCode.OK:
            self._self_span.set_attribute(RPC_GRPC_STATUS_CODE, code.value[0])
            self._self_span.set_status(Status(StatusCode.ERROR))
        self._self_end()
        return cancelled

    def __del__(self) -> None:
        # The caller may stop reading before the end of the stream.
        self._self_end()

    def _self_end(self) -> None:
        if not self._self_ended:
            self._self_ended = True
            self._self_span.end()


class OpenTelemetryClientInterceptor(grpcext.UnaryClientInterceptor, grpcext.StreamClientInterceptor):
    def __init__(self, tracer, filter_=None, request_hook=None, response_hook=None):
        self._tracer = tracer
        self._filter = filter_
        self._request_hook = request_hook
        self._response_hook = response_hook

    def _start_span(self, method, **kwargs):
        service, meth = method.lstrip("/").split("/", 1)
        attributes = {
            RPC_SYSTEM: "grpc",
            RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            RPC_METHOD: meth,
            RPC_SERVICE: service,
        }

        return self._tracer.start_as_current_span(
            name=method,
            kind=trace.SpanKind.CLIENT,
            attributes=attributes,
            **kwargs,
        )

    # pylint:disable=no-self-use
    def _trace_result(self, span, rpc_info, result):
        # If the RPC is called asynchronously, add a callback to end the span
        # when the future is done, else end the span immediately
        if isinstance(result, grpc.Future):
            result.add_done_callback(_make_future_done_callback(span, rpc_info))
            return result
        response = result
        # Handle the case when the RPC is initiated via the with_call
        # method and the result is a tuple with the first element as the
        # response.
        # http://www.grpc.io/grpc/python/grpc.html#grpc.UnaryUnaryMultiCallable.with_call
        if isinstance(result, tuple):
            response = result[0]
        rpc_info.response = response
        if self._response_hook:
            self._call_response_hook(span, response)
        span.end()
        return result

    def _intercept(self, request, metadata, client_info, invoker):
        if not is_instrumentation_enabled():
            return invoker(request, metadata)

        if not metadata:
            mutable_metadata = OrderedDict()
        else:
            mutable_metadata = OrderedDict(metadata)
        with self._start_span(
            client_info.full_method,
            end_on_exit=False,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            result = None
            try:
                inject(mutable_metadata, setter=_carrier_setter)
                metadata = tuple(mutable_metadata.items())

                rpc_info = RpcInfo(
                    full_method=client_info.full_method,
                    metadata=metadata,
                    timeout=client_info.timeout,
                    request=request,
                )
                if self._request_hook:
                    self._call_request_hook(span, request)
                result = invoker(request, metadata)
            except Exception as exc:
                if isinstance(exc, grpc.RpcError):
                    span.set_attribute(
                        RPC_GRPC_STATUS_CODE,
                        exc.code().value[0],
                    )
                span.set_status(
                    Status(
                        status_code=StatusCode.ERROR,
                        description=f"{type(exc).__name__}: {exc}",
                    )
                )
                span.record_exception(exc)
                raise exc
            finally:
                if result is None:
                    span.end()
        return self._trace_result(span, rpc_info, result)

    def _call_request_hook(self, span, request):
        if not callable(self._request_hook):
            return
        _safe_invoke(self._request_hook, span, request)

    def _call_response_hook(self, span, response):
        if not callable(self._response_hook):
            return
        _safe_invoke(self._response_hook, span, response)

    def intercept_unary(self, request, metadata, client_info, invoker):
        if self._filter is not None and not self._filter(client_info):
            return invoker(request, metadata)
        return self._intercept(request, metadata, client_info, invoker)

    # The responses are read after this returns, so the span is ended by the
    # returned _ServerStreamCall.
    def _intercept_server_stream(self, request_or_iterator, metadata, client_info, invoker):
        if not metadata:
            mutable_metadata = OrderedDict()
        else:
            mutable_metadata = OrderedDict(metadata)

        with self._start_span(
            client_info.full_method,
            end_on_exit=False,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            inject(mutable_metadata, setter=_carrier_setter)
            metadata = tuple(mutable_metadata.items())
            try:
                call = invoker(request_or_iterator, metadata)
            except Exception as err:
                _end_span_with_error(span, err)
                raise
            return _ServerStreamCall(call, span)

    def intercept_stream(self, request_or_iterator, metadata, client_info, invoker):
        if not is_instrumentation_enabled():
            return invoker(request_or_iterator, metadata)

        if self._filter is not None and not self._filter(client_info):
            return invoker(request_or_iterator, metadata)

        if client_info.is_server_stream and not client_info.is_client_stream:
            return self._intercept_server_stream(request_or_iterator, metadata, client_info, invoker)

        return self._intercept(request_or_iterator, metadata, client_info, invoker)
