# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import gzip
from unittest import mock

from tornado import gen
from tornado.testing import AsyncHTTPTestCase

from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.tornado import TornadoInstrumentor
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_REQUEST_BODY_CONTENT,
)
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind

from .tornado_test_app import StreamBodyHandler, make_app

_JSON_BODY = b'{"hello": "world"}'


def _reinstrument(**kwargs):
    TornadoInstrumentor().uninstrument()
    TornadoInstrumentor().instrument(**kwargs)


class TornadoBodyCaptureTest(AsyncHTTPTestCase, TestBase):
    def get_app(self):
        return make_app(trace.get_tracer(__name__))

    def setUp(self):
        super().setUp()
        self.set_sem_conv_mode("default")
        self.addCleanup(
            setattr,
            _OpenTelemetrySemanticConventionStability,
            "_initialized",
            False,
        )
        _reinstrument(capture_request_body=True)

    def tearDown(self):
        TornadoInstrumentor().uninstrument()
        super().tearDown()

    def set_sem_conv_mode(self, mode):
        env_patch = mock.patch.dict("os.environ", {OTEL_SEMCONV_STABILITY_OPT_IN: mode})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        _OpenTelemetrySemanticConventionStability._initialized = False

    def post(self, path, body, content_type="application/json", headers=None):
        all_headers = {"Content-Type": content_type}
        all_headers.update(headers or {})
        response = self.fetch(path, method="POST", body=body, headers=all_headers)
        return response

    def get_server_span(self):
        server_spans = [span for span in self.memory_exporter.get_finished_spans() if span.kind == SpanKind.SERVER]
        self.assertEqual(len(server_spans), 1)
        return server_spans[0]


class TestTornadoRequestBodyCapture(TornadoBodyCaptureTest):
    def test_not_captured_by_default(self):
        _reinstrument()
        response = self.post("/echo_body", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    def test_size_alone_does_not_enable_capture(self):
        _reinstrument(captured_request_body_size=4)
        self.post("/echo_body", _JSON_BODY)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    def test_non_positive_size_is_rejected(self):
        TornadoInstrumentor().uninstrument()
        for capture_request_body in (True, False):
            for size in (0, -1):
                with self.subTest(capture_request_body=capture_request_body, size=size):
                    with self.assertRaises(ValueError):
                        TornadoInstrumentor().instrument(
                            capture_request_body=capture_request_body,
                            captured_request_body_size=size,
                        )
                    self.assertFalse(TornadoInstrumentor().is_instrumented_by_opentelemetry)

    def test_default_size(self):
        self.post("/echo_body", b"a" * 2000, content_type="text/plain")
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], "a" * 1024)

    def test_text_body_captured_as_string(self):
        self.post("/echo_body", _JSON_BODY)
        body = self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT]
        self.assertEqual(body, '{"hello": "world"}')
        self.assertIsInstance(body, str)

    def test_binary_body_captured_as_bytes(self):
        self.post("/echo_body", b"\x00\x01\xff", content_type="application/octet-stream")
        body = self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT]
        self.assertEqual(body, b"\x00\x01\xff")
        self.assertIsInstance(body, bytes)

    def test_body_truncated_to_captured_request_body_size(self):
        _reinstrument(capture_request_body=True, captured_request_body_size=6)
        response = self.post("/echo_body", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hell')

    def test_empty_body_not_captured(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    def test_body_captured_when_handler_raises(self):
        response = self.post("/raise_after_body", _JSON_BODY)
        self.assertEqual(response.code, 500)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_content_encoded_body_not_captured(self):
        response = self.post("/echo_body", gzip.compress(_JSON_BODY), headers={"Content-Encoding": "gzip"})
        self.assertEqual(response.code, 200)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    def test_not_captured_when_not_recording(self):
        _reinstrument(tracer_provider=trace.NoOpTracerProvider(), capture_request_body=True)
        response = self.post("/echo_body", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    def test_sem_conv_modes(self):
        for mode in ("http", "http/dup"):
            with self.subTest(mode=mode):
                self.memory_exporter.clear()
                self.set_sem_conv_mode(mode)
                _reinstrument(capture_request_body=True)
                self.post("/echo_body", b"hello", content_type="text/plain")
                self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], "hello")


class TestTornadoStreamedRequestBodyCapture(TornadoBodyCaptureTest):
    def fetch_streamed(self, chunks):
        @gen.coroutine
        def body_producer(write):
            for chunk in chunks:
                yield write(chunk)

        return self.fetch(
            "/stream_body",
            method="POST",
            body_producer=body_producer,
            headers={"Content-Type": "application/json"},
        )

    def test_streamed_body_captured(self):
        response = self.fetch_streamed([b'{"hello"', b": ", b'"world"}'])
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_streamed_body_truncated_to_captured_request_body_size(self):
        _reinstrument(capture_request_body=True, captured_request_body_size=10)
        response = self.fetch_streamed([b'{"hello"', b": ", b'"world"}'])
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": ')

    def test_overridden_data_received_captured_after_parent_request(self):
        class ChildHandler(StreamBodyHandler):
            def data_received(self, chunk):
                self.chunks.append(chunk)

        self._app.add_handlers(r".*", [(r"/child", ChildHandler)])
        self.post("/stream_body", _JSON_BODY)
        self.memory_exporter.clear()

        response = self.post("/child", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_data_received_calling_super_captured_once(self):
        received = []

        class ChildHandler(StreamBodyHandler):
            def data_received(self, chunk):
                received.append(chunk)
                super().data_received(chunk)

        self._app.add_handlers(r".*", [(r"/child", ChildHandler)])
        # Handler classes are patched on their first request, so cover the
        # child being patched both before and after its parent.
        for path in ("/child", "/stream_body", "/child"):
            with self.subTest(path=path):
                self.memory_exporter.clear()
                response = self.post(path, _JSON_BODY)
                self.assertEqual(response.body, _JSON_BODY)
                self.assertEqual(
                    self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT],
                    '{"hello": "world"}',
                )
        self.assertEqual(b"".join(received), _JSON_BODY * 2)

    def test_async_data_received_captured(self):
        class ChildHandler(StreamBodyHandler):
            async def data_received(self, chunk):
                await gen.sleep(0)
                super().data_received(chunk)

        self._app.add_handlers(r".*", [(r"/child", ChildHandler)])
        response = self.post("/child", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_data_received_wrapper_removed_after_request(self):
        handlers = []

        class ChildHandler(StreamBodyHandler):
            def post(self):
                handlers.append((self, "data_received" in self.__dict__))
                super().post()

        self._app.add_handlers(r".*", [(r"/child", ChildHandler)])
        self.post("/child", _JSON_BODY)
        self.assertEqual(len(handlers), 1)
        handler, wrapped_during_request = handlers[0]
        self.assertTrue(wrapped_during_request)
        self.assertNotIn("data_received", handler.__dict__)

    def test_data_received_not_wrapped_when_capture_disabled(self):
        _reinstrument()
        wrapped = []

        class ChildHandler(StreamBodyHandler):
            def post(self):
                wrapped.append("data_received" in self.__dict__)
                super().post()

        self._app.add_handlers(r".*", [(r"/child", ChildHandler)])
        response = self.post("/child", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(wrapped, [False])
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)


class TestTornadoDecompressedRequestBodyCapture(TornadoBodyCaptureTest):
    def get_httpserver_options(self):  # pylint: disable=no-self-use
        return {"decompress_request": True}

    def test_decompressed_body_captured(self):
        response = self.post("/echo_body", gzip.compress(_JSON_BODY), headers={"Content-Encoding": "gzip"})
        self.assertEqual(response.body, _JSON_BODY)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')


class TestTornadoRequestBodyNotCapturedWithInternalSpan(TornadoBodyCaptureTest):
    def get_app(self):
        tracer = trace.get_tracer(__name__)
        app = make_app(tracer)

        def middleware(request):
            """Wraps the request with a server span"""
            with tracer.start_as_current_span("test", kind=SpanKind.SERVER):
                app(request)

        return middleware

    def test_not_captured_on_internal_span(self):
        response = self.post("/echo_body", _JSON_BODY)
        self.assertEqual(response.body, _JSON_BODY)
        spans = self.memory_exporter.get_finished_spans()
        tornado_spans = [span for span in spans if span.name == "POST /echo_body"]
        self.assertEqual(len(tornado_spans), 1)
        self.assertEqual(tornado_spans[0].kind, SpanKind.INTERNAL)
        for span in spans:
            self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)
