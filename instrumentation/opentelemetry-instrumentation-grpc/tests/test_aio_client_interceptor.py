# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import grpc

import opentelemetry.instrumentation.grpc
from opentelemetry import trace
from opentelemetry.instrumentation.grpc import (
    GrpcAioInstrumentorClient,
    aio_client_interceptors,
)
from opentelemetry.instrumentation.grpc._aio_client import (
    UnaryUnaryAioClientInterceptor,
)
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.semconv._incubating.attributes.rpc_attributes import (
    RPC_GRPC_STATUS_CODE,
    RPC_METHOD,
    RPC_SERVICE,
    RPC_SYSTEM,
)
from opentelemetry.test.mock_textmap import MockTextMapPropagator
from opentelemetry.test.test_base import TestBase

from ._aio_client import (
    bidirectional_streaming_method,
    client_streaming_method,
    server_streaming_method,
    simple_method,
)
from ._server import create_test_server
from .protobuf import test_server_pb2_grpc  # pylint: disable=no-name-in-module


class RecordingInterceptor(grpc.aio.UnaryUnaryClientInterceptor):
    recorded_details = None

    async def intercept_unary_unary(self, continuation, client_call_details, request):
        self.recorded_details = client_call_details
        return await continuation(client_call_details, request)


class TestAioClientInterceptor(TestBase, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server = create_test_server(25565)
        self.server.start()

        interceptors = aio_client_interceptors()
        self._channel = grpc.aio.insecure_channel("localhost:25565", interceptors=interceptors)

        self._stub = test_server_pb2_grpc.GRPCTestServerStub(self._channel)

    def tearDown(self):
        super().tearDown()
        self.server.stop(1000)

    async def asyncTearDown(self):
        await self._channel.close()

    async def test_instrument(self):
        instrumentor = GrpcAioInstrumentorClient()

        try:
            instrumentor.instrument()

            channel = grpc.aio.insecure_channel("localhost:25565")
            stub = test_server_pb2_grpc.GRPCTestServerStub(channel)

            response = await simple_method(stub)
            assert response.response_data == "data"

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
        finally:
            instrumentor.uninstrument()

    async def test_uninstrument(self):
        instrumentor = GrpcAioInstrumentorClient()

        instrumentor.instrument()
        instrumentor.uninstrument()

        channel = grpc.aio.insecure_channel("localhost:25565")
        stub = test_server_pb2_grpc.GRPCTestServerStub(channel)

        response = await simple_method(stub)
        assert response.response_data == "data"

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)

    async def test_unary_unary(self):
        response = await simple_method(self._stub)
        assert response.response_data == "data"

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]

        self.assertEqual(span.name, "/GRPCTestServer/SimpleMethod")
        self.assertIs(span.kind, trace.SpanKind.CLIENT)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        self.assertSpanHasAttributes(
            span,
            {
                RPC_METHOD: "SimpleMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    async def test_unary_stream(self):
        async for response in server_streaming_method(self._stub):
            self.assertEqual(response.response_data, "data")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]

        self.assertEqual(span.name, "/GRPCTestServer/ServerStreamingMethod")
        self.assertIs(span.kind, trace.SpanKind.CLIENT)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        self.assertSpanHasAttributes(
            span,
            {
                RPC_METHOD: "ServerStreamingMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    async def test_stream_unary(self):
        response = await client_streaming_method(self._stub)
        assert response.response_data == "data"

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]

        self.assertEqual(span.name, "/GRPCTestServer/ClientStreamingMethod")
        self.assertIs(span.kind, trace.SpanKind.CLIENT)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        self.assertSpanHasAttributes(
            span,
            {
                RPC_METHOD: "ClientStreamingMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    async def test_stream_stream(self):
        async for response in bidirectional_streaming_method(self._stub):
            self.assertEqual(response.response_data, "data")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]

        self.assertEqual(span.name, "/GRPCTestServer/BidirectionalStreamingMethod")
        self.assertIs(span.kind, trace.SpanKind.CLIENT)

        # Check version and name in span's instrumentation info
        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.grpc)

        self.assertSpanHasAttributes(
            span,
            {
                RPC_METHOD: "BidirectionalStreamingMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )

    async def test_error_simple(self):
        with self.assertRaises(grpc.RpcError):
            await simple_method(self._stub, error=True)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )
        self.assertEqual(
            span.attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.INVALID_ARGUMENT.value[0],
        )

    async def test_error_unary_stream(self):
        with self.assertRaises(grpc.RpcError):
            async for _ in server_streaming_method(self._stub, error=True):
                pass

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )
        self.assertEqual(
            span.attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.INVALID_ARGUMENT.value[0],
        )

    async def test_error_stream_unary(self):
        with self.assertRaises(grpc.RpcError):
            await client_streaming_method(self._stub, error=True)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )
        self.assertEqual(
            span.attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.INVALID_ARGUMENT.value[0],
        )

    async def test_error_stream_stream(self):
        with self.assertRaises(grpc.RpcError):
            async for _ in bidirectional_streaming_method(self._stub, error=True):
                pass

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )
        self.assertEqual(
            span.attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.INVALID_ARGUMENT.value[0],
        )

    # pylint:disable=no-self-use
    async def test_client_interceptor_trace_context_propagation(self):
        """ensure that client interceptor correctly inject trace context into all outgoing requests."""

        previous_propagator = get_global_textmap()

        try:
            set_global_textmap(MockTextMapPropagator())

            interceptor = UnaryUnaryAioClientInterceptor(trace.NoOpTracer())
            recording_interceptor = RecordingInterceptor()
            interceptors = [interceptor, recording_interceptor]

            channel = grpc.aio.insecure_channel("localhost:25565", interceptors=interceptors)

            stub = test_server_pb2_grpc.GRPCTestServerStub(channel)
            await simple_method(stub)

            metadata = recording_interceptor.recorded_details.metadata
            assert len(metadata) == 3
            assert metadata.get_all("key") == ["value"]
            assert metadata.get_all("mock-traceid") == ["0"]
            assert metadata.get_all("mock-spanid") == ["0"]
        finally:
            set_global_textmap(previous_propagator)

    async def test_unary_unary_with_suppress_key(self):
        with suppress_instrumentation():
            response = await simple_method(self._stub)
            assert response.response_data == "data"

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 0)

    async def test_unary_stream_with_suppress_key(self):
        with suppress_instrumentation():
            async for response in server_streaming_method(self._stub):
                self.assertEqual(response.response_data, "data")

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 0)

    async def test_stream_unary_with_suppress_key(self):
        with suppress_instrumentation():
            response = await client_streaming_method(self._stub)
            assert response.response_data == "data"

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 0)

    async def test_stream_stream_with_suppress_key(self):
        with suppress_instrumentation():
            async for response in bidirectional_streaming_method(self._stub):
                self.assertEqual(response.response_data, "data")

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 0)

    async def test_unary_unary_add_done_callback_not_implemented(self):
        """Span should still be finished when add_done_callback raises NotImplementedError."""

        def _raise_not_implemented(self_call, callback):
            raise NotImplementedError

        with patch.object(
            grpc.aio.UnaryUnaryCall,
            "add_done_callback",
            _raise_not_implemented,
        ):
            response = await simple_method(self._stub)
            assert response.response_data == "data"

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]

        self.assertEqual(span.name, "/GRPCTestServer/SimpleMethod")
        self.assertIs(span.kind, trace.SpanKind.CLIENT)
        self.assertSpanHasAttributes(
            span,
            {
                RPC_METHOD: "SimpleMethod",
                RPC_SERVICE: "GRPCTestServer",
                RPC_SYSTEM: "grpc",
                RPC_GRPC_STATUS_CODE: grpc.StatusCode.OK.value[0],
            },
        )


class TestAioClientInterceptorLifecycle(TestBase, IsolatedAsyncioTestCase):
    async def test_unary_unary_cancellation_propagates_to_server(self):
        """Cancelling an in-flight unary-unary RPC must reach the server and end the span."""
        server_started = asyncio.Event()
        server_cancelled = asyncio.Event()

        async def slow_handler(_request, _context):
            server_started.set()
            try:
                await asyncio.sleep(60)
                return b"ok"
            except asyncio.CancelledError:
                server_cancelled.set()
                raise

        handler = grpc.method_handlers_generic_handler(
            "test.CancelService",
            {"Slow": grpc.unary_unary_rpc_method_handler(slow_handler)},
        )
        server = grpc.aio.server()
        server.add_generic_rpc_handlers((handler,))
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        try:
            async with grpc.aio.insecure_channel(
                f"127.0.0.1:{port}",
                interceptors=aio_client_interceptors(),
            ) as channel:
                stub = channel.unary_unary("/test.CancelService/Slow")

                async def invoke():
                    return await stub(b"ping")

                rpc_task = asyncio.create_task(invoke())
                await asyncio.wait_for(server_started.wait(), timeout=2.0)

                rpc_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await rpc_task

                await asyncio.wait_for(server_cancelled.wait(), timeout=2.0)
        finally:
            await server.stop(grace=0)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(
            spans[0].attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.CANCELLED.value[0],
        )

    async def test_stream_unary_write_does_not_deadlock(self):
        """Calling call.write() on a stream-unary RPC must not block on interceptor completion."""

        async def collect_handler(request_iterator, _context):
            chunks = [req async for req in request_iterator]
            return b",".join(chunks)

        handler = grpc.method_handlers_generic_handler(
            "test.StreamService",
            {"Upload": grpc.stream_unary_rpc_method_handler(collect_handler)},
        )
        server = grpc.aio.server()
        server.add_generic_rpc_handlers((handler,))
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        try:
            async with grpc.aio.insecure_channel(
                f"127.0.0.1:{port}",
                interceptors=aio_client_interceptors(),
            ) as channel:
                stub = channel.stream_unary("/test.StreamService/Upload")
                call = stub()
                await asyncio.wait_for(call.write(b"a"), timeout=2.0)
                await asyncio.wait_for(call.write(b"b"), timeout=2.0)
                await asyncio.wait_for(call.done_writing(), timeout=2.0)
                response = await asyncio.wait_for(call, timeout=2.0)
                self.assertEqual(response, b"a,b")
        finally:
            await server.stop(grace=0)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(
            spans[0].attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.OK.value[0],
        )

    async def test_unary_unary_deferred_code_finalizes_in_tracked_task(self):
        """When code()/details() yield after add_done_callback, finish span in a tracked task."""
        interceptor = UnaryUnaryAioClientInterceptor(
            tracer=trace.get_tracer(__name__),
            response_hook=None,
            request_hook=None,
        )
        span_ended = asyncio.Event()

        class DeferredCall:
            def __init__(self):
                self._callbacks = []

            @staticmethod
            async def code():
                await asyncio.sleep(0)
                return grpc.StatusCode.OK

            @staticmethod
            async def details():
                await asyncio.sleep(0)
                return ""

            def add_done_callback(self, cb):
                self._callbacks.append(cb)

        fake_call = DeferredCall()

        async def continuation(_details, _request):
            return fake_call

        details = grpc.aio.ClientCallDetails(
            method="/test.Deferred/Call",
            timeout=None,
            metadata=None,
            credentials=None,
            wait_for_ready=None,
        )
        returned = await interceptor.intercept_unary_unary(continuation, details, b"req")
        self.assertIs(returned, fake_call)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

        for cb in fake_call._callbacks:
            cb(fake_call)

        for _ in range(100):
            if self.memory_exporter.get_finished_spans() and not interceptor._background_tasks:
                span_ended.set()
                break
            await asyncio.sleep(0)

        self.assertTrue(span_ended.is_set())
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)
        self.assertEqual(
            self.memory_exporter.get_finished_spans()[0].attributes[RPC_GRPC_STATUS_CODE],
            grpc.StatusCode.OK.value[0],
        )
        self.assertEqual(len(interceptor._background_tasks), 0)
