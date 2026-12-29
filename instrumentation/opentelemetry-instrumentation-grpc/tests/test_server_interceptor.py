# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint:disable=unused-argument
# pylint:disable=no-self-use

import contextlib
import tempfile
import threading
from concurrent import futures
from unittest import mock

import grpc

import opentelemetry.instrumentation.grpc
from opentelemetry import trace
from opentelemetry.instrumentation.grpc import (
    GrpcInstrumentorServer,
    server_interceptor,
)
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.sdk import trace as trace_sdk
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_IP,
    NET_PEER_NAME,
)
from opentelemetry.semconv._incubating.attributes.rpc_attributes import (
    RPC_GRPC_STATUS_CODE,
    RPC_METHOD,
    RPC_SERVICE,
    RPC_SYSTEM,
)
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import StatusCode

from .protobuf.test_server_pb2 import Request, Response
from .protobuf.test_server_pb2_grpc import (
    GRPCTestServerServicer,
    add_GRPCTestServerServicer_to_server,
)


class UnaryUnaryMethodHandler(grpc.RpcMethodHandler):
    def __init__(self, handler):
        self.request_streaming = False
        self.response_streaming = False
        self.request_deserializer = None
        self.response_serializer = None
        self.unary_unary = handler
        self.unary_stream = None
        self.stream_unary = None
        self.stream_stream = None


class UnaryUnaryRpcHandler(grpc.GenericRpcHandler):
    def __init__(self, handler):
        self._unary_unary_handler = handler

    def service(self, handler_call_details):
        return UnaryUnaryMethodHandler(self._unary_unary_handler)


class SuppressRpcInterceptor(grpc.ServerInterceptor):
    """An interceptor which runs the rest of the server interceptor chain
    with instrumentation suppressed."""

    def intercept_service(self, continuation, handler_call_details):
        with suppress_instrumentation():
            return continuation(handler_call_details)


class Servicer(GRPCTestServerServicer):
    """Our test servicer"""

    # pylint:disable=C0103
    def SimpleMethod(self, request, context):
        return Response(
            server_id=request.client_id,
            response_data=request.request_data,
        )

    # pylint:disable=C0103
    def ServerStreamingMethod(self, request, context):
        for data in ("one", "two", "three"):
            yield Response(
                server_id=request.client_id,
                response_data=data,
            )


class TestOpenTelemetryServerInterceptor(TestBase):
    net_peer_span_attributes = {
        NET_PEER_IP: "[::1]",
        NET_PEER_NAME: "localhost",
    }

    @contextlib.contextmanager
    def server(self, max_workers=1, interceptors=None):
        with futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            server = grpc.server(
                executor,
                options=(("grpc.so_reuseport", 0),),
                interceptors=interceptors or [],
            )

            port = server.add_insecure_port("[::]:0")
            channel = grpc.insecure_channel(f"localhost:{port:d}")
            yield server, channel

    def test_disable_next_message_compression(self) -> None:
        def handler(request: bytes, context: grpc.ServicerContext) -> bytes:
            context.set_compression(grpc.Compression.Gzip)
            context.disable_next_message_compression()
            return request

        interceptor = server_interceptor()

        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))
            rpc_call = "TestServicer/handler"
            try:
                server.start()
                response = channel.unary_unary(rpc_call)(b"test")
            finally:
                server.stop(None)

        self.assertEqual(response, b"test")
        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]
        self.assertSpanHasAttributes(span, {RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0]})

    def test_instrumentor(self):
        def handler(request, context):
            return b""

        grpc_server_instrumentor = GrpcInstrumentorServer()
        grpc_server_instrumentor.instrument()

        try:
            with self.server(max_workers=1) as (server, channel):
                server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))
                rpc_call = "TestServicer/handler"
                try:
                    server.start()
                    channel.unary_unary(rpc_call)(b"test")
                finally:
                    server.stop(None)

        finally:
            grpc_server_instrumentor.uninstrument()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]
        self.assertEqual(span.name, rpc_call)
        self.assertIs(span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        # Check attributes
        self.assertSpanHasAttributes(
            span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "handler",
                RPC_SERVICE: "TestServicer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    def test_uninstrument(self):
        def handler(request, context):
            return b""

        grpc_server_instrumentor = GrpcInstrumentorServer()
        grpc_server_instrumentor.instrument()
        grpc_server_instrumentor.uninstrument()
        with self.server(max_workers=1) as (server, channel):
            server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))
            rpc_call = "TestServicer/test"
            try:
                server.start()
                channel.unary_unary(rpc_call)(b"test")
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    def test_create_span(self):
        """Check that the interceptor wraps calls with spans server-side."""

        # Intercept gRPC calls...
        interceptor = server_interceptor()

        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            add_GRPCTestServerServicer_to_server(Servicer(), server)

            rpc_call = "/GRPCTestServer/SimpleMethod"
            request = Request(client_id=1, request_data="test")
            msg = request.SerializeToString()
            try:
                server.start()
                channel.unary_unary(rpc_call)(msg)
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]

        self.assertEqual(span.name, rpc_call)
        self.assertIs(span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        # Check attributes
        self.assertSpanHasAttributes(
            span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "SimpleMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    def test_create_two_spans(self):
        """Verify that the interceptor captures sub spans within the given
        trace"""

        class TwoSpanServicer(GRPCTestServerServicer):
            # pylint:disable=C0103
            def SimpleMethod(self, request, context):
                # create another span
                tracer = trace.get_tracer(__name__)
                with tracer.start_as_current_span("child") as child:
                    child.add_event("child event")

                return Response(
                    server_id=request.client_id,
                    response_data=request.request_data,
                )

        # Intercept gRPC calls...
        interceptor = server_interceptor()

        # setup the server
        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            add_GRPCTestServerServicer_to_server(TwoSpanServicer(), server)

            # setup the RPC
            rpc_call = "/GRPCTestServer/SimpleMethod"
            request = Request(client_id=1, request_data="test")
            msg = request.SerializeToString()
            try:
                server.start()
                channel.unary_unary(rpc_call)(msg)
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 2)
        child_span = spans_list[0]
        parent_span = spans_list[1]

        self.assertEqual(parent_span.name, rpc_call)
        self.assertIs(parent_span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(parent_span, opentelemetry.instrumentation.grpc)

        # Check attributes
        self.assertSpanHasAttributes(
            parent_span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "SimpleMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

        # Check the child span
        self.assertEqual(child_span.name, "child")
        self.assertEqual(parent_span.context.trace_id, child_span.context.trace_id)

    def test_create_span_streaming(self):
        """Check that the interceptor wraps calls with spans server-side, on a
        streaming call."""

        # Intercept gRPC calls...
        interceptor = server_interceptor()

        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            add_GRPCTestServerServicer_to_server(Servicer(), server)

            # setup the RPC
            rpc_call = "/GRPCTestServer/ServerStreamingMethod"
            request = Request(client_id=1, request_data="test")
            msg = request.SerializeToString()
            try:
                server.start()
                list(channel.unary_stream(rpc_call)(msg))
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]

        self.assertEqual(span.name, rpc_call)
        self.assertIs(span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        # Check attributes
        self.assertSpanHasAttributes(
            span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "ServerStreamingMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    def test_create_two_spans_streaming(self):
        """Verify that the interceptor captures sub spans in a
        streaming call, within the given trace"""

        class TwoSpanServicer(GRPCTestServerServicer):
            # pylint:disable=C0103
            def ServerStreamingMethod(self, request, context):
                # create another span
                tracer = trace.get_tracer(__name__)
                with tracer.start_as_current_span("child") as child:
                    child.add_event("child event")

                for data in ("one", "two", "three"):
                    yield Response(
                        server_id=request.client_id,
                        response_data=data,
                    )

        # Intercept gRPC calls...
        interceptor = server_interceptor()

        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            add_GRPCTestServerServicer_to_server(TwoSpanServicer(), server)

            # setup the RPC
            rpc_call = "/GRPCTestServer/ServerStreamingMethod"
            request = Request(client_id=1, request_data="test")
            msg = request.SerializeToString()
            try:
                server.start()
                list(channel.unary_stream(rpc_call)(msg))
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 2)
        child_span = spans_list[0]
        parent_span = spans_list[1]

        self.assertEqual(parent_span.name, rpc_call)
        self.assertIs(parent_span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(parent_span, opentelemetry.instrumentation.grpc)

        # Check attributes
        self.assertSpanHasAttributes(
            parent_span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "ServerStreamingMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

        # Check the child span
        self.assertEqual(child_span.name, "child")
        self.assertEqual(parent_span.context.trace_id, child_span.context.trace_id)

    def test_suppress_instrumentation(self):
        """Check that no span is created for a call when instrumentation
        is suppressed."""

        interceptor = server_interceptor()

        with self.server(
            max_workers=1,
            interceptors=[SuppressRpcInterceptor(), interceptor],
        ) as (server, channel):
            add_GRPCTestServerServicer_to_server(Servicer(), server)

            rpc_call = "/GRPCTestServer/SimpleMethod"
            request = Request(client_id=1, request_data="test")
            msg = request.SerializeToString()
            try:
                server.start()
                channel.unary_unary(rpc_call)(msg)
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    def test_suppress_instrumentation_streaming(self):
        """Check that no span is created for a streaming call when
        instrumentation is suppressed."""

        interceptor = server_interceptor()

        with self.server(
            max_workers=1,
            interceptors=[SuppressRpcInterceptor(), interceptor],
        ) as (server, channel):
            add_GRPCTestServerServicer_to_server(Servicer(), server)

            rpc_call = "/GRPCTestServer/ServerStreamingMethod"
            request = Request(client_id=1, request_data="test")
            msg = request.SerializeToString()
            try:
                server.start()
                list(channel.unary_stream(rpc_call)(msg))
            finally:
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    def test_span_lifetime(self):
        """Check that the span is active for the duration of the call."""

        interceptor = server_interceptor()

        # To capture the current span at the time the handler is called
        active_span_in_handler = None

        def handler(request, context):
            nonlocal active_span_in_handler
            active_span_in_handler = trace.get_current_span()
            return b""

        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))

            active_span_before_call = trace.get_current_span()
            try:
                server.start()
                channel.unary_unary("TestServicer/handler")(b"")
            finally:
                server.stop(None)
        active_span_after_call = trace.get_current_span()

        self.assertEqual(active_span_before_call, trace.INVALID_SPAN)
        self.assertEqual(active_span_after_call, trace.INVALID_SPAN)
        self.assertIsInstance(active_span_in_handler, trace_sdk.Span)
        self.assertIsNone(active_span_in_handler.parent)

    def test_sequential_server_spans(self):
        """Check that sequential RPCs get separate server spans."""

        interceptor = server_interceptor()

        # Capture the currently active span in each thread
        active_spans_in_handler = []

        def handler(request, context):
            active_spans_in_handler.append(trace.get_current_span())
            return b""

        with self.server(
            max_workers=1,
            interceptors=[interceptor],
        ) as (server, channel):
            server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))

            try:
                server.start()
                channel.unary_unary("TestServicer/handler")(b"")
                channel.unary_unary("TestServicer/handler")(b"")
            finally:
                server.stop(None)

        self.assertEqual(len(active_spans_in_handler), 2)
        # pylint:disable=unbalanced-tuple-unpacking
        span1, span2 = active_spans_in_handler
        # Spans should belong to separate traces
        self.assertNotEqual(span1.context.span_id, span2.context.span_id)
        self.assertNotEqual(span1.context.trace_id, span2.context.trace_id)

        for span in (span1, span2):
            # each should be a root span
            self.assertIsNone(span2.parent)

            # check attributes
            self.assertSpanHasAttributes(
                span,
                {
                    **self.net_peer_span_attributes,
                    RPC_METHOD: "handler",
                    RPC_SERVICE: "TestServicer",
                    RPC_SYSTEM: "grpc",
                    RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
                },
            )

    def test_concurrent_server_spans(self):
        """Check that concurrent RPC calls don't interfere with each other.

        This is the same check as test_sequential_server_spans except that the
        RPCs are concurrent. Two handlers are invoked at the same time on two
        separate threads. Each one should see a different active span and
        context.
        """

        interceptor = server_interceptor()

        # Capture the currently active span in each thread
        active_spans_in_handler = []
        latch = get_latch(2)

        def handler(request, context):
            latch()
            active_spans_in_handler.append(trace.get_current_span())
            return b""

        with self.server(
            max_workers=2,
            interceptors=[interceptor],
        ) as (server, channel):
            server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))

            try:
                server.start()
                # Interleave calls so spans are active on each thread at the same
                # time
                with futures.ThreadPoolExecutor(max_workers=2) as tpe:
                    f1 = tpe.submit(channel.unary_unary("TestServicer/handler"), b"")
                    f2 = tpe.submit(channel.unary_unary("TestServicer/handler"), b"")
                futures.wait((f1, f2))
            finally:
                server.stop(None)

        self.assertEqual(len(active_spans_in_handler), 2)
        # pylint:disable=unbalanced-tuple-unpacking
        span1, span2 = active_spans_in_handler
        # Spans should belong to separate traces
        self.assertNotEqual(span1.context.span_id, span2.context.span_id)
        self.assertNotEqual(span1.context.trace_id, span2.context.trace_id)

        for span in (span1, span2):
            # each should be a root span
            self.assertIsNone(span2.parent)

            # check attributes
            self.assertSpanHasAttributes(
                span,
                {
                    **self.net_peer_span_attributes,
                    RPC_METHOD: "handler",
                    RPC_SERVICE: "TestServicer",
                    RPC_SYSTEM: "grpc",
                    RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
                },
            )

    def test_abort(self):
        """Check that we can catch an abort properly"""

        # Intercept gRPC calls...
        interceptor = server_interceptor()

        # our detailed failure message
        failure_message = "This is a test failure"

        # aborting RPC handlers
        def error_status_handler(request, context):
            context.abort(grpc.StatusCode.INTERNAL, failure_message)

        def unset_status_handler(request, context):
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, failure_message)

        rpc_call_error = "TestServicer/error_status_handler"
        rpc_call_unset = "TestServicer/unset_status_handler"

        rpc_calls = {
            rpc_call_error: error_status_handler,
            rpc_call_unset: unset_status_handler,
        }

        for rpc_call, handler in rpc_calls.items():
            with self.server(
                max_workers=1,
                interceptors=[interceptor],
            ) as (server, channel):
                server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))

                server.start()

                with self.assertRaises(Exception):
                    channel.unary_unary(rpc_call)(b"")

                # unfortunately, these are just bare exceptions in grpc...
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 2)

        # check error span
        span = spans_list[0]

        self.assertEqual(span.name, rpc_call_error)
        self.assertIs(span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        # make sure this span errored, with the right status and detail
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(
            span.status.description,
            f"{grpc.StatusCode.INTERNAL}:{failure_message}",
        )

        # Check attributes
        self.assertSpanHasAttributes(
            span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "error_status_handler",
                RPC_SERVICE: "TestServicer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.INTERNAL.value[0],
            },
        )

        # check unset status span
        span = spans_list[1]

        self.assertEqual(span.name, rpc_call_unset)
        self.assertIs(span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        self.assertEqual(span.status.description, None)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)

        # Check attributes
        self.assertSpanHasAttributes(
            span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "unset_status_handler",
                RPC_SERVICE: "TestServicer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.FAILED_PRECONDITION.value[0],
            },
        )

    def test_abort_with_status(self):
        """Check that abort_with_status records the gRPC status code and span status."""

        class _Status(grpc.Status):
            def __init__(self, code, details, trailing_metadata=()):
                self.code = code
                self.details = details
                self.trailing_metadata = trailing_metadata

        interceptor = server_interceptor()
        failure_message = "This is a test failure"
        trailing_metadata = (("meta", "data"),)

        def error_status_handler(request, context):
            context.abort_with_status(_Status(grpc.StatusCode.INTERNAL, failure_message, trailing_metadata))

        def unset_status_handler(request, context):
            context.abort_with_status(_Status(grpc.StatusCode.FAILED_PRECONDITION, failure_message))

        def empty_details_handler(request, context):
            context.abort_with_status(_Status(grpc.StatusCode.UNAVAILABLE, ""))

        def ok_status_handler(request, context):
            context.abort_with_status(_Status(grpc.StatusCode.OK, failure_message))

        cases = (
            (
                "error_status_handler",
                error_status_handler,
                grpc.StatusCode.INTERNAL,
                StatusCode.ERROR,
                f"{grpc.StatusCode.INTERNAL}:{failure_message}",
                trailing_metadata,
            ),
            (
                "unset_status_handler",
                unset_status_handler,
                grpc.StatusCode.FAILED_PRECONDITION,
                StatusCode.UNSET,
                None,
                (),
            ),
            (
                "empty_details_handler",
                empty_details_handler,
                grpc.StatusCode.UNAVAILABLE,
                StatusCode.ERROR,
                f"{grpc.StatusCode.UNAVAILABLE}:",
                (),
            ),
            (
                "ok_status_handler",
                ok_status_handler,
                grpc.StatusCode.UNKNOWN,
                StatusCode.ERROR,
                f"{grpc.StatusCode.UNKNOWN}:",
                (),
            ),
        )

        for method_name, handler, expected_grpc_code, _, _, expected_metadata in cases:
            rpc_call = f"TestServicer/{method_name}"
            with self.server(max_workers=1, interceptors=[interceptor]) as (server, channel):
                server.add_generic_rpc_handlers((UnaryUnaryRpcHandler(handler),))
                server.start()
                with self.assertRaises(grpc.RpcError) as exc_info:
                    channel.unary_unary(rpc_call)(b"")
                self.assertEqual(exc_info.exception.code(), expected_grpc_code)
                if expected_metadata:
                    self.assertIn(expected_metadata[0], exc_info.exception.trailing_metadata())
                server.stop(None)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), len(cases))

        for span, (method_name, _, expected_grpc_code, expected_status, expected_desc, _) in zip(spans_list, cases):
            self.assertEqual(span.name, f"TestServicer/{method_name}")
            self.assertIs(span.kind, trace.SpanKind.SERVER)
            self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)
            self.assertEqual(span.status.status_code, expected_status)
            self.assertEqual(span.status.description, expected_desc)
            self.assertSpanHasAttributes(
                span,
                {
                    **self.net_peer_span_attributes,
                    RPC_METHOD: method_name,
                    RPC_SERVICE: "TestServicer",
                    RPC_SYSTEM: "grpc",
                    RPC_GRPC_STATUS_CODE: expected_grpc_code.value[0],
                },
            )

    def test_non_list_interceptors(self):
        """Check that we handle non-list interceptors correctly."""
        grpc_server_instrumentor = GrpcInstrumentorServer()
        grpc_server_instrumentor.instrument()

        try:
            with self.server(
                max_workers=1,
                interceptors=(mock.MagicMock(),),
            ) as (server, channel):
                add_GRPCTestServerServicer_to_server(Servicer(), server)

                rpc_call = "/GRPCTestServer/SimpleMethod"
                request = Request(client_id=1, request_data="test")
                msg = request.SerializeToString()
                try:
                    server.start()
                    channel.unary_unary(rpc_call)(msg)
                finally:
                    server.stop(None)
        finally:
            grpc_server_instrumentor.uninstrument()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 1)
        span = spans_list[0]

        self.assertEqual(span.name, rpc_call)
        self.assertIs(span.kind, trace.SpanKind.SERVER)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        # Check attributes
        self.assertSpanHasAttributes(
            span,
            {
                **self.net_peer_span_attributes,
                RPC_METHOD: "SimpleMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )


class TestOpenTelemetryServerInterceptorUnix(
    TestOpenTelemetryServerInterceptor,
):
    net_peer_span_attributes = {}

    @contextlib.contextmanager
    def server(self, max_workers=1, interceptors=None):
        with (
            futures.ThreadPoolExecutor(max_workers=max_workers) as executor,
            tempfile.TemporaryDirectory() as tmp,
        ):
            server = grpc.server(
                executor,
                options=(("grpc.so_reuseport", 0),),
                interceptors=interceptors or [],
            )

            sock = f"unix://{tmp}/grpc.sock"
            server.add_insecure_port(sock)
            channel = grpc.insecure_channel(sock)
            yield server, channel


def get_latch(num):
    """Get a countdown latch function for use in n threads."""
    cv = threading.Condition()
    count = 0

    def countdown_latch():
        """Block until n-1 other threads have called."""
        nonlocal count
        cv.acquire()
        count += 1
        cv.notify()
        cv.release()
        cv.acquire()
        while count < num:
            cv.wait()
        cv.release()

    return countdown_latch
