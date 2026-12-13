# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from collections.abc import Callable
from functools import partial
from unittest import IsolatedAsyncioTestCase

import grpc

from opentelemetry.instrumentation.grpc import GrpcAioInstrumentorClient
from opentelemetry.test.test_base import TestBase

from ._aio_client import simple_method
from ._hooks import RecordingHook
from ._server import create_test_server
from .protobuf import test_server_pb2_grpc  # pylint: disable=no-name-in-module


def request_hook(span, request):
    span.set_attribute("request_data", request.request_data)


def response_hook(span, response):
    span.set_attribute("response_data", response)


def request_hook_with_exception(_span, _request):
    raise Exception()  # pylint: disable=broad-exception-raised


def response_hook_with_exception(_span, _response):
    raise Exception()  # pylint: disable=broad-exception-raised


class TestAioClientInterceptorWithHooks(TestBase, IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.server = create_test_server(25565)
        self.server.start()

    def tearDown(self):
        super().tearDown()
        self.server.stop(None)

    async def test_request_and_response_hooks(self) -> None:
        await self._assert_request_and_response_hooks(request_hook, response_hook)

    async def test_callable_object_hooks(self) -> None:
        request = RecordingHook(request_hook)
        response = RecordingHook(response_hook)
        await self._assert_request_and_response_hooks(request, response)
        self.assertEqual(len(request.calls), 1)
        self.assertEqual(len(response.calls), 1)

    async def test_partial_hooks(self) -> None:
        await self._assert_request_and_response_hooks(partial(request_hook), partial(response_hook))

    async def _assert_request_and_response_hooks(
        self, on_request: Callable[..., None], on_response: Callable[..., None]
    ) -> None:
        instrumentor = GrpcAioInstrumentorClient()

        try:
            instrumentor.instrument(
                request_hook=on_request,
                response_hook=on_response,
            )

            channel = grpc.aio.insecure_channel(
                "localhost:25565",
            )
            stub = test_server_pb2_grpc.GRPCTestServerStub(channel)

            response = await simple_method(stub)
            assert response.response_data == "data"

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            span = spans[0]

            self.assertIn("request_data", span.attributes)
            self.assertEqual(span.attributes["request_data"], "data")

            self.assertIn("response_data", span.attributes)
            self.assertEqual(span.attributes["response_data"], "")
        finally:
            instrumentor.uninstrument()

    async def test_hooks_with_exception(self) -> None:
        await self._assert_hooks_with_exception(request_hook_with_exception, response_hook_with_exception)

    async def test_callable_hooks_with_exception(self) -> None:
        request = RecordingHook(request_hook_with_exception)
        response = RecordingHook(response_hook_with_exception)
        await self._assert_hooks_with_exception(request, response)
        self.assertEqual(len(request.calls), 1)
        self.assertEqual(len(response.calls), 1)

    async def _assert_hooks_with_exception(
        self, on_request: Callable[..., None], on_response: Callable[..., None]
    ) -> None:
        instrumentor = GrpcAioInstrumentorClient()

        try:
            instrumentor.instrument(
                request_hook=on_request,
                response_hook=on_response,
            )

            channel = grpc.aio.insecure_channel(
                "localhost:25565",
            )
            stub = test_server_pb2_grpc.GRPCTestServerStub(channel)

            response = await simple_method(stub)
            assert response.response_data == "data"

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(spans), 1)
            span = spans[0]

            self.assertEqual(span.name, "/GRPCTestServer/SimpleMethod")
        finally:
            instrumentor.uninstrument()
