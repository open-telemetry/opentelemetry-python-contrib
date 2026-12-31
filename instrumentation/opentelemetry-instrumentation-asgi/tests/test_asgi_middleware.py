# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=too-many-lines

import asyncio
import sys
import time
import unittest
from timeit import default_timer
from unittest import mock

from asgiref.testing import ApplicationCommunicator

import opentelemetry.instrumentation.asgi as otel_asgi
from opentelemetry import trace as trace_api
from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
    _server_active_requests_count_attrs_new,
    _server_active_requests_count_attrs_old,
    _server_duration_attrs_new,
    _server_duration_attrs_old,
    _StabilityMode,
)
from opentelemetry.instrumentation.propagators import (
    TraceResponsePropagator,
    get_global_response_propagator,
    set_global_response_propagator,
)
from opentelemetry.instrumentation.utils import suppress_http_instrumentation
from opentelemetry.sdk import resources
from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
    NumberDataPoint,
)
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_FLAVOR,
    HTTP_HOST,
    HTTP_METHOD,
    HTTP_REQUEST_BODY_CONTENT,
    HTTP_SCHEME,
    HTTP_SERVER_NAME,
    HTTP_STATUS_CODE,
    HTTP_TARGET,
    HTTP_URL,
    HTTP_USER_AGENT,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_HOST_PORT,
    NET_PEER_IP,
    NET_PEER_PORT,
)
from opentelemetry.semconv._incubating.attributes.user_agent_attributes import (
    USER_AGENT_SYNTHETIC_TYPE,
)
from opentelemetry.semconv.attributes.client_attributes import (
    CLIENT_ADDRESS,
    CLIENT_PORT,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
)
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PROTOCOL_VERSION,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv.attributes.url_attributes import (
    URL_PATH,
    URL_QUERY,
    URL_SCHEME,
)
from opentelemetry.semconv.attributes.user_agent_attributes import (
    USER_AGENT_ORIGINAL,
)
from opentelemetry.semconv.metrics import MetricInstruments
from opentelemetry.semconv.metrics.http_metrics import (
    HTTP_SERVER_REQUEST_DURATION,
)
from opentelemetry.test.asgitestutil import (
    AsyncAsgiTestBase,
    setup_testing_defaults,
)
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind, format_span_id, format_trace_id

_expected_metric_names_old = [
    "http.server.active_requests",
    "http.server.duration",
    "http.server.response.size",
    "http.server.request.size",
]
_expected_metric_names_new = [
    "http.server.active_requests",
    "http.server.request.duration",
    "http.server.response.body.size",
    "http.server.request.body.size",
]
_expected_metric_names_both = _expected_metric_names_old
_expected_metric_names_both.extend(_expected_metric_names_new)

_recommended_attrs_old = {
    "http.server.active_requests": _server_active_requests_count_attrs_old,
    "http.server.duration": _server_duration_attrs_old,
    "http.server.response.size": _server_duration_attrs_old,
    "http.server.request.size": _server_duration_attrs_old,
}

_recommended_attrs_new = {
    "http.server.active_requests": _server_active_requests_count_attrs_new,
    "http.server.request.duration": _server_duration_attrs_new,
    "http.server.response.body.size": _server_duration_attrs_new,
    "http.server.request.body.size": _server_duration_attrs_new,
}

_recommended_attrs_both = _recommended_attrs_old.copy()
_recommended_attrs_both.update(_recommended_attrs_new)
_recommended_attrs_both["http.server.active_requests"].extend(_server_active_requests_count_attrs_old)

_SIMULATED_BACKGROUND_TASK_EXECUTION_TIME_S = 0.01


async def http_app(scope, receive, send):
    message = await receive()
    scope["headers"] = [(b"content-length", b"128")]
    assert scope["type"] == "http"
    if message.get("type") == "http.request":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"Content-Type", b"text/plain"],
                    [b"content-length", b"1024"],
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"*"})


async def websocket_app(scope, receive, send):
    assert scope["type"] == "websocket"
    while True:
        message = await receive()
        if message.get("type") == "websocket.connect":
            await send({"type": "websocket.accept"})

        if message.get("type") == "websocket.receive":
            if message.get("text") == "ping":
                await send({"type": "websocket.send", "text": "pong"})

        if message.get("type") == "websocket.disconnect":
            break


async def simple_asgi(scope, receive, send):
    assert isinstance(scope, dict)
    if scope["type"] == "http":
        await http_app(scope, receive, send)
    elif scope["type"] == "websocket":
        await websocket_app(scope, receive, send)


async def long_response_asgi(scope, receive, send):
    assert isinstance(scope, dict)
    assert scope["type"] == "http"
    message = await receive()
    scope["headers"] = [(b"content-length", b"128")]
    assert scope["type"] == "http"
    if message.get("type") == "http.request":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"Content-Type", b"text/plain"],
                    [b"content-length", b"1024"],
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"*", "more_body": True})
        await send({"type": "http.response.body", "body": b"*", "more_body": True})
        await send({"type": "http.response.body", "body": b"*", "more_body": True})
        await send({"type": "http.response.body", "body": b"*", "more_body": False})


async def sized_or_streaming_asgi(scope, receive, send):
    """Serve a sized response on /sized and a streaming one elsewhere.

    A streaming response carries no Content-Length header, which is the case
    an ASGI server produces for chunked transfer.
    """
    assert isinstance(scope, dict)
    assert scope["type"] == "http"
    message = await receive()
    if message.get("type") != "http.request":
        return
    if scope["path"] == "/sized":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"Content-Type", b"text/plain"],
                    [b"content-length", b"1024"],
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"*"})
    else:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [[b"Content-Type", b"text/plain"]],
            }
        )
        await send({"type": "http.response.body", "body": b"*", "more_body": True})
        await send({"type": "http.response.body", "body": b"*", "more_body": False})


async def background_execution_asgi(scope, receive, send):
    assert isinstance(scope, dict)
    assert scope["type"] == "http"
    message = await receive()
    scope["headers"] = [(b"content-length", b"128")]
    assert scope["type"] == "http"
    if message.get("type") == "http.request":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"Content-Type", b"text/plain"],
                    [b"content-length", b"1024"],
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": b"*",
            }
        )
        # Record when the background task starts; the server span must already be ended by now.
        scope["background_task_start_ns"] = time.time_ns()
        time.sleep(_SIMULATED_BACKGROUND_TASK_EXECUTION_TIME_S)


async def background_execution_trailers_asgi(scope, receive, send):
    assert isinstance(scope, dict)
    assert scope["type"] == "http"
    message = await receive()
    scope["headers"] = [(b"content-length", b"128")]
    assert scope["type"] == "http"
    if message.get("type") == "http.request":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"Content-Type", b"text/plain"],
                    [b"content-length", b"1024"],
                ],
                "trailers": True,
            }
        )
        await send({"type": "http.response.body", "body": b"*", "more_body": True})
        await send({"type": "http.response.body", "body": b"*", "more_body": False})
        await send(
            {
                "type": "http.response.trailers",
                "headers": [
                    [b"trailer", b"test-trailer"],
                ],
                "more_trailers": True,
            }
        )
        await send(
            {
                "type": "http.response.trailers",
                "headers": [
                    [b"trailer", b"second-test-trailer"],
                ],
                "more_trailers": False,
            }
        )
        # Record when the background task starts; the server span must already be ended by now.
        scope["background_task_start_ns"] = time.time_ns()
        time.sleep(_SIMULATED_BACKGROUND_TASK_EXECUTION_TIME_S)


async def error_asgi(scope, receive, send):
    assert isinstance(scope, dict)
    assert scope["type"] == "http"
    message = await receive()
    scope["headers"] = [(b"content-length", b"128")]
    if message.get("type") == "http.request":
        try:
            raise ValueError
        except ValueError:
            scope["hack_exc_info"] = sys.exc_info()
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    [b"Content-Type", b"text/plain"],
                    [b"content-length", b"1024"],
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"*"})


class UnhandledException(Exception):
    pass


class ClientDisconnect(Exception):
    """Stands in for starlette.requests.ClientDisconnect.

    Starlette raises it as an ordinary Exception subclass once receive()
    yields http.disconnect, so the middleware sees a plain exception and
    cannot tell it from any other application failure.
    """


def failing_hook(msg):
    def hook(*_):
        raise UnhandledException(msg)

    return hook


SCOPE = "opentelemetry.instrumentation.asgi"


# pylint: disable=too-many-public-methods
class TestAsgiApplication(AsyncAsgiTestBase):
    def setUp(self):
        super().setUp()

        test_name = ""
        if hasattr(self, "_testMethodName"):
            test_name = self._testMethodName
        sem_conv_mode = "default"
        if "new_semconv" in test_name:
            sem_conv_mode = "http"
        elif "both_semconv" in test_name:
            sem_conv_mode = "http/dup"
        self.env_patch = mock.patch.dict(
            "os.environ",
            {
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )

        _OpenTelemetrySemanticConventionStability._initialized = False

        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        super().tearDown()

    def subTest(self, msg=..., **params):
        sub = super().subTest(msg, **params)
        self.memory_exporter.clear()
        return sub

    # Helper to assert exemplars presence across specified histogram metric names.
    def _assert_exemplars_present(self, metric_names: set[str], context: str = ""):
        metrics = self.get_sorted_metrics(SCOPE)

        found = {name: 0 for name in metric_names}
        for metric in metrics:
            if metric.name not in metric_names:
                continue
            for point in metric.data.data_points:
                found[metric.name] += 1
                exemplars = getattr(point, "exemplars", None)
                self.assertIsNotNone(
                    exemplars,
                    msg=f"Expected exemplars list attribute on histogram data point for {metric.name} ({context})",
                )
                self.assertGreater(
                    len(exemplars or []),
                    0,
                    msg=f"Expected at least one exemplar on histogram data point for {metric.name} ({context}) but none found.",
                )
                for ex in exemplars or []:
                    if hasattr(ex, "span_id"):
                        self.assertNotEqual(ex.span_id, 0)
                    if hasattr(ex, "trace_id"):
                        self.assertNotEqual(ex.trace_id, 0)
        for name, count in found.items():
            self.assertGreater(
                count,
                0,
                msg=f"Did not encounter any data points for metric {name} while checking exemplars ({context}).",
            )

    # pylint: disable=too-many-locals
    def validate_outputs(
        self,
        outputs,
        error=None,
        modifiers=None,
        old_sem_conv=True,
        new_sem_conv=False,
    ):
        # Ensure modifiers is a list
        modifiers = modifiers or []
        # Check for expected outputs
        self.assertTrue(outputs, "ASGI application produced no response messages")
        response_start = outputs[0]
        response_final_body = [output for output in outputs if output["type"] == "http.response.body"][-1]

        self.assertEqual(response_start["type"], "http.response.start")
        self.assertEqual(response_final_body["type"], "http.response.body")
        self.assertEqual(response_final_body.get("more_body", False), False)

        # Check http response body
        self.assertEqual(response_final_body["body"], b"*")

        # Check http response start
        self.assertEqual(response_start["status"], 200)
        self.assertEqual(
            response_start["headers"],
            [[b"Content-Type", b"text/plain"], [b"content-length", b"1024"]],
        )

        exc_info = self.scope.get("hack_exc_info")
        if error:
            self.assertIs(exc_info[0], error)
            self.assertIsInstance(exc_info[1], error)
            self.assertIsNotNone(exc_info[2])
        else:
            self.assertIsNone(exc_info)

        # Check spans
        span_list = self.get_finished_spans()

        expected_old = [
            {
                "name": "GET / http receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.request"},
            },
            {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    HTTP_STATUS_CODE: 200,
                    "asgi.event.type": "http.response.start",
                },
            },
            {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.response.body"},
            },
            {
                "name": "GET /",
                "kind": trace_api.SpanKind.SERVER,
                "attributes": {
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    NET_HOST_PORT: 80,
                    HTTP_HOST: "127.0.0.1",
                    HTTP_FLAVOR: "1.0",
                    HTTP_TARGET: "/",
                    HTTP_URL: "http://127.0.0.1/",
                    NET_PEER_IP: "127.0.0.1",
                    NET_PEER_PORT: 32767,
                    HTTP_STATUS_CODE: 200,
                },
            },
        ]
        expected_new = [
            {
                "name": "GET / http receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.request"},
            },
            {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    "asgi.event.type": "http.response.start",
                },
            },
            {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.response.body"},
            },
            {
                "name": "GET /",
                "kind": trace_api.SpanKind.SERVER,
                "attributes": {
                    HTTP_REQUEST_METHOD: "GET",
                    URL_SCHEME: "http",
                    SERVER_ADDRESS: "127.0.0.1",
                    SERVER_PORT: 80,
                    NETWORK_PROTOCOL_VERSION: "1.0",
                    URL_PATH: "/",
                    CLIENT_ADDRESS: "127.0.0.1",
                    CLIENT_PORT: 32767,
                    HTTP_RESPONSE_STATUS_CODE: 200,
                },
            },
        ]
        expected_both = [
            {
                "name": "GET / http receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.request"},
            },
            {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    HTTP_STATUS_CODE: 200,
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    "asgi.event.type": "http.response.start",
                },
            },
            {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.response.body"},
            },
            {
                "name": "GET /",
                "kind": trace_api.SpanKind.SERVER,
                "attributes": {
                    HTTP_REQUEST_METHOD: "GET",
                    URL_SCHEME: "http",
                    SERVER_ADDRESS: "127.0.0.1",
                    SERVER_PORT: 80,
                    NETWORK_PROTOCOL_VERSION: "1.0",
                    URL_PATH: "/",
                    CLIENT_ADDRESS: "127.0.0.1",
                    CLIENT_PORT: 32767,
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    NET_HOST_PORT: 80,
                    HTTP_HOST: "127.0.0.1",
                    HTTP_FLAVOR: "1.0",
                    HTTP_TARGET: "/",
                    HTTP_URL: "http://127.0.0.1/",
                    NET_PEER_IP: "127.0.0.1",
                    NET_PEER_PORT: 32767,
                    HTTP_STATUS_CODE: 200,
                },
            },
        ]
        expected = expected_old
        if new_sem_conv:
            if old_sem_conv:
                expected = expected_both
            else:
                expected = expected_new

        # Run our expected modifiers
        for modifier in modifiers:
            expected = modifier(expected)
        # Check that output matches
        self.assertEqual(len(span_list), len(expected))
        for span, expected in zip(span_list, expected):
            self.assertEqual(span.name, expected["name"])
            self.assertEqual(span.kind, expected["kind"])
            self.assertDictEqual(dict(span.attributes), expected["attributes"])
            self.assertEqual(
                span.instrumentation_scope.name,
                SCOPE,
            )
            if "events" in expected:
                self.assertEqual(len(span.events), len(expected["events"]))
                for event, expected in zip(span.events, expected["events"]):
                    self.assertEqual(event.name, expected["name"])
                    for name, value in expected["attributes"].items():
                        self.assertEqual(event.attributes[name], value)

    async def test_basic_asgi_call(self):
        """Test that spans are emitted as expected."""
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs)

    async def test_basic_asgi_call_new_semconv(self):
        """Test that spans are emitted as expected."""
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, old_sem_conv=False, new_sem_conv=True)

    async def test_basic_asgi_call_both_semconv(self):
        """Test that spans are emitted as expected."""
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, old_sem_conv=True, new_sem_conv=True)

    async def test_asgi_not_recording(self):
        mock_tracer = mock.Mock()
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_as_current_span.return_value = mock_span
        mock_tracer.start_as_current_span.return_value.__enter__ = mock.Mock(return_value=mock_span)
        mock_tracer.start_as_current_span.return_value.__exit__ = mock_span
        with mock.patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
            self.seed_app(app)
            await self.send_default_request()
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

    async def test_asgi_exc_info(self):
        """Test that exception information is emitted as expected."""
        app = otel_asgi.OpenTelemetryMiddleware(error_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, error=ValueError)

    async def test_long_response(self):
        """Test that the server span is ended on the final response body message.

        If the server span is ended early then this test will fail due
        to discrepancies in the expected list of spans and the emitted list of spans.
        """
        app = otel_asgi.OpenTelemetryMiddleware(long_response_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()

        def add_more_body_spans(expected: list):
            more_body_span = {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.response.body"},
            }
            extra_spans = [more_body_span] * 3
            expected[2:2] = extra_spans
            return expected

        self.validate_outputs(outputs, modifiers=[add_more_body_spans])

    async def test_background_execution(self):
        """Test that the server span is ended BEFORE the background task is finished."""
        app = otel_asgi.OpenTelemetryMiddleware(background_execution_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs)
        span_list = self.get_finished_spans()
        server_span = span_list[-1]
        assert server_span.kind == SpanKind.SERVER
        self.assertLessEqual(
            server_span.end_time,
            self.scope["background_task_start_ns"],
        )

    async def test_exclude_internal_spans(self):
        """Test that internal spans are excluded from the emitted spans when
        the `exclude_receive_span` or `exclude_send_span` attributes are set.
        """
        cases = [
            (["receive", "send"], ["GET / http receive", "GET / http send"]),
            (["send"], ["GET / http send"]),
            (["receive"], ["GET / http receive"]),
            ([], []),
        ]
        for exclude_spans, excluded_spans in cases:
            self.memory_exporter.clear()
            app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, exclude_spans=exclude_spans)
            self.seed_app(app)
            await self.send_default_request()
            await self.get_all_output()
            span_list = self.get_finished_spans()
            self.assertTrue(span_list)
            for span in span_list:
                for excluded_span in excluded_spans:
                    self.assertNotEqual(span.name, excluded_span)

    async def test_exclude_internal_spans_from_env(self):
        cases = [
            ("receive,send", {"GET /"}),
            (" send ", {"GET /", "GET / http receive"}),
            ("receive", {"GET /", "GET / http send"}),
            ("", {"GET /", "GET / http receive", "GET / http send"}),
        ]
        for env_value, expected_span_names in cases:
            with self.subTest(env_value=env_value):
                with mock.patch.dict(
                    "os.environ",
                    {otel_asgi.OTEL_PYTHON_ASGI_EXCLUDE_SPANS: env_value},
                ):
                    app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
                self.seed_app(app)
                await self.send_default_request()
                await self.get_all_output()
                span_names = {span.name for span in self.get_finished_spans()}
                self.assertEqual(span_names, expected_span_names)

    async def test_exclude_spans_argument_overrides_env(self):
        with mock.patch.dict(
            "os.environ",
            {otel_asgi.OTEL_PYTHON_ASGI_EXCLUDE_SPANS: "receive,send"},
        ):
            app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, exclude_spans=[])
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        span_names = {span.name for span in self.get_finished_spans()}
        self.assertEqual(span_names, {"GET /", "GET / http receive", "GET / http send"})

    async def test_trailers(self):
        """Test that trailers are emitted as expected and that the server span is ended
        BEFORE the background task is finished."""
        app = otel_asgi.OpenTelemetryMiddleware(background_execution_trailers_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()

        def add_body_and_trailer_span(expected: list):
            body_span = {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.response.body"},
            }
            trailer_span = {
                "name": "GET / http send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "http.response.trailers"},
            }
            expected[2:2] = [body_span]
            expected[4:4] = [trailer_span] * 2
            return expected

        self.validate_outputs(outputs, modifiers=[add_body_and_trailer_span])
        span_list = self.get_finished_spans()
        server_span = span_list[-1]
        assert server_span.kind == SpanKind.SERVER
        self.assertLessEqual(
            server_span.end_time,
            self.scope["background_task_start_ns"],
        )

    async def test_override_span_name(self):
        """Test that default span_names can be overwritten by our callback function."""
        span_name = "Dymaxion"

        def get_predefined_span_details(_):
            return span_name, {}

        def update_expected_span_name(expected):
            for entry in expected:
                if entry["kind"] == trace_api.SpanKind.SERVER:
                    entry["name"] = span_name
                else:
                    entry["name"] = " ".join([span_name] + entry["name"].split(" ")[2:])
            return expected

        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, default_span_details=get_predefined_span_details)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, modifiers=[update_expected_span_name])

    async def test_custom_tracer_provider_otel_asgi(self):
        resource = resources.Resource.create({"service-test-key": "value"})
        result = TestBase.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result

        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, tracer_provider=tracer_provider)
        self.seed_app(app)
        await self.send_default_request()
        span_list = exporter.get_finished_spans()
        for span in span_list:
            self.assertEqual(span.resource.attributes["service-test-key"], "value")

    async def test_no_op_tracer_provider_otel_asgi(self):
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, tracer_provider=trace_api.NoOpTracerProvider())
        self.seed_app(app)
        await self.send_default_request()

        response_start, response_body, *_ = await self.get_all_output()
        self.assertEqual(response_body["body"], b"*")
        self.assertEqual(response_start["status"], 200)

        span_list = self.get_finished_spans()
        self.assertEqual(len(span_list), 0)

    async def test_behavior_with_scope_server_as_none(self):
        """Test that middleware is ok when server is none in scope."""

        def update_expected_server(expected):
            expected[3]["attributes"].update(
                {
                    HTTP_HOST: "0.0.0.0",
                    NET_HOST_PORT: 80,
                    HTTP_URL: "http://0.0.0.0/",
                }
            )
            return expected

        self.scope["server"] = None
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, modifiers=[update_expected_server])

    async def test_behavior_with_scope_server_as_none_new_semconv(self):
        """Test that middleware is ok when server is none in scope."""

        def update_expected_server(expected):
            expected[3]["attributes"].update(
                {
                    SERVER_ADDRESS: "0.0.0.0",
                    SERVER_PORT: 80,
                }
            )
            return expected

        self.scope["server"] = None
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(
            outputs,
            modifiers=[update_expected_server],
            old_sem_conv=False,
            new_sem_conv=True,
        )

    async def test_behavior_with_scope_server_as_none_both_semconv(self):
        """Test that middleware is ok when server is none in scope."""

        def update_expected_server(expected):
            expected[3]["attributes"].update(
                {
                    HTTP_HOST: "0.0.0.0",
                    NET_HOST_PORT: 80,
                    HTTP_URL: "http://0.0.0.0/",
                    SERVER_ADDRESS: "0.0.0.0",
                    SERVER_PORT: 80,
                }
            )
            return expected

        self.scope["server"] = None
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(
            outputs,
            modifiers=[update_expected_server],
            old_sem_conv=True,
            new_sem_conv=True,
        )

    async def test_host_header(self):
        """Test that host header is converted to http.server_name."""
        hostname = b"server_name_1"

        def update_expected_server(expected):
            expected[3]["attributes"].update(
                {
                    HTTP_SERVER_NAME: hostname.decode("utf8"),
                    HTTP_URL: f"http://{hostname.decode('utf8')}/",
                }
            )
            return expected

        self.scope["headers"].append([b"host", hostname])
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, modifiers=[update_expected_server])

    async def test_host_header_both_semconv(self):
        """Test that host header is converted to http.server_name."""
        hostname = b"server_name_1"

        def update_expected_server(expected):
            expected[3]["attributes"].update(
                {
                    HTTP_SERVER_NAME: hostname.decode("utf8"),
                    HTTP_URL: f"http://{hostname.decode('utf8')}/",
                }
            )
            return expected

        self.scope["headers"].append([b"host", hostname])
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(
            outputs,
            modifiers=[update_expected_server],
            old_sem_conv=True,
            new_sem_conv=True,
        )

    async def test_user_agent(self):
        """Test that host header is converted to http.server_name."""
        user_agent = b"test-agent"

        def update_expected_user_agent(expected):
            expected[3]["attributes"].update({HTTP_USER_AGENT: user_agent.decode("utf8")})
            return expected

        self.scope["headers"].append([b"user-agent", user_agent])
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, modifiers=[update_expected_user_agent])

    async def test_user_agent_new_semconv(self):
        """Test that host header is converted to http.server_name."""
        user_agent = b"test-agent"

        def update_expected_user_agent(expected):
            expected[3]["attributes"].update({USER_AGENT_ORIGINAL: user_agent.decode("utf8")})
            return expected

        self.scope["headers"].append([b"user-agent", user_agent])
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(
            outputs,
            modifiers=[update_expected_user_agent],
            old_sem_conv=False,
            new_sem_conv=True,
        )

    async def test_user_agent_both_semconv(self):
        """Test that host header is converted to http.server_name."""
        user_agent = b"test-agent"

        def update_expected_user_agent(expected):
            expected[3]["attributes"].update(
                {
                    HTTP_USER_AGENT: user_agent.decode("utf8"),
                    USER_AGENT_ORIGINAL: user_agent.decode("utf8"),
                }
            )
            return expected

        self.scope["headers"].append([b"user-agent", user_agent])
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        await self.communicator.wait()
        outputs = await self.get_all_output()
        self.validate_outputs(
            outputs,
            modifiers=[update_expected_user_agent],
            old_sem_conv=True,
            new_sem_conv=True,
        )

    async def test_user_agent_synthetic_bot_detection(self):
        """Test that bot user agents are detected as synthetic with type 'bot'"""
        test_cases = [
            b"Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            b"Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
            b"googlebot/1.0",
            b"bingbot/1.0",
        ]

        # Test each user agent case separately to avoid span accumulation
        for user_agent in test_cases:
            with self.subTest(user_agent=user_agent):
                # Clear headers first
                self.scope["headers"] = []

                def update_expected_synthetic_bot(expected, ua: bytes = user_agent):
                    expected[3]["attributes"].update(
                        {
                            HTTP_USER_AGENT: ua.decode("utf8"),
                            USER_AGENT_SYNTHETIC_TYPE: "bot",
                        }
                    )
                    return expected

                self.scope["headers"].append([b"user-agent", user_agent])
                app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
                self.seed_app(app)
                await self.send_default_request()
                outputs = await self.get_all_output()
                self.validate_outputs(outputs, modifiers=[update_expected_synthetic_bot])

    async def test_user_agent_synthetic_test_detection(self):
        """Test that test user agents are detected as synthetic with type 'test'"""
        test_cases = [
            b"alwayson/1.0",
            b"AlwaysOn/2.0",
            b"test-alwayson-client",
        ]

        # Test each user agent case separately to avoid span accumulation
        for user_agent in test_cases:
            with self.subTest(user_agent=user_agent):
                # Clear headers first
                self.scope["headers"] = []

                def update_expected_synthetic_test(expected, ua: bytes = user_agent):
                    expected[3]["attributes"].update(
                        {
                            HTTP_USER_AGENT: ua.decode("utf8"),
                            USER_AGENT_SYNTHETIC_TYPE: "test",
                        }
                    )
                    return expected

                self.scope["headers"].append([b"user-agent", user_agent])
                app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
                self.seed_app(app)
                await self.send_default_request()
                outputs = await self.get_all_output()
                self.validate_outputs(outputs, modifiers=[update_expected_synthetic_test])

    async def test_user_agent_non_synthetic(self):
        """Test that normal user agents are not marked as synthetic"""
        test_cases = [
            b"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            b"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.1.1 Safari/605.1.15",
            b"PostmanRuntime/7.28.4",
            b"curl/7.68.0",
        ]

        # Test each user agent case separately to avoid span accumulation
        for user_agent in test_cases:
            with self.subTest(user_agent=user_agent):
                # Clear headers first
                self.scope["headers"] = []

                def update_expected_non_synthetic(expected, ua: bytes = user_agent):
                    # Should only have the user agent, not synthetic type
                    expected[3]["attributes"].update(
                        {
                            HTTP_USER_AGENT: ua.decode("utf8"),
                        }
                    )
                    return expected

                self.scope["headers"].append([b"user-agent", user_agent])
                app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
                self.seed_app(app)
                await self.send_default_request()
                outputs = await self.get_all_output()
                self.validate_outputs(outputs, modifiers=[update_expected_non_synthetic])

    async def test_user_agent_synthetic_new_semconv(self):
        """Test synthetic user agent detection with new semantic conventions"""
        user_agent = b"Mozilla/5.0 (compatible; Googlebot/2.1)"

        def update_expected_synthetic_new_semconv(expected):
            expected[3]["attributes"].update(
                {
                    USER_AGENT_ORIGINAL: user_agent.decode("utf8"),
                    USER_AGENT_SYNTHETIC_TYPE: "bot",
                }
            )
            return expected

        self.scope["headers"] = []
        self.scope["headers"].append([b"user-agent", user_agent])
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(
            outputs,
            modifiers=[update_expected_synthetic_new_semconv],
            old_sem_conv=False,
            new_sem_conv=True,
        )

    async def test_traceresponse_header(self):
        """Test a traceresponse header is sent when a global propagator is set."""

        orig = get_global_response_propagator()
        set_global_response_propagator(TraceResponsePropagator())

        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        response_start, response_body, *_ = await self.get_all_output()

        span = self.get_finished_spans()[-1]
        self.assertEqual(trace_api.SpanKind.SERVER, span.kind)

        self.assertEqual(response_body["body"], b"*")
        self.assertEqual(response_start["status"], 200)

        trace_id = format_trace_id(span.get_span_context().trace_id)
        span_id = format_span_id(span.get_span_context().span_id)
        trace_flags = span.get_span_context().trace_flags
        traceresponse = f"00-{trace_id}-{span_id}-{trace_flags:02x}"

        self.assertListEqual(
            response_start["headers"],
            [
                [b"Content-Type", b"text/plain"],
                [b"content-length", b"1024"],
                [b"traceresponse", f"{traceresponse}".encode()],
                [b"access-control-expose-headers", b"traceresponse"],
            ],
        )

        set_global_response_propagator(orig)

    async def test_websocket(self):
        self.scope = {
            "method": "GET",
            "type": "websocket",
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 32767),
            "server": ("127.0.0.1", 80),
        }
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_input({"type": "websocket.connect"})
        await self.send_input({"type": "websocket.receive", "text": "ping"})
        await self.send_input({"type": "websocket.disconnect"})
        await self.get_all_output()
        span_list = self.get_finished_spans()
        self.assertEqual(len(span_list), 6)
        expected = [
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.connect"},
            },
            {
                "name": "GET / websocket send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.accept"},
            },
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    "asgi.event.type": "websocket.receive",
                    HTTP_STATUS_CODE: 200,
                },
            },
            {
                "name": "GET / websocket send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    "asgi.event.type": "websocket.send",
                    HTTP_STATUS_CODE: 200,
                },
            },
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.disconnect"},
            },
            {
                "name": "GET /",
                "kind": trace_api.SpanKind.SERVER,
                "attributes": {
                    HTTP_SCHEME: self.scope["scheme"],
                    NET_HOST_PORT: self.scope["server"][1],
                    HTTP_HOST: self.scope["server"][0],
                    HTTP_FLAVOR: self.scope["http_version"],
                    HTTP_TARGET: self.scope["path"],
                    HTTP_URL: f"{self.scope['scheme']}://{self.scope['server'][0]}{self.scope['path']}",
                    NET_PEER_IP: self.scope["client"][0],
                    NET_PEER_PORT: self.scope["client"][1],
                    HTTP_STATUS_CODE: 200,
                    HTTP_METHOD: self.scope["method"],
                },
            },
        ]
        for span, expected in zip(span_list, expected):
            self.assertEqual(span.name, expected["name"])
            self.assertEqual(span.kind, expected["kind"])
            self.assertDictEqual(dict(span.attributes), expected["attributes"])

    async def test_websocket_new_semconv(self):
        self.scope = {
            "method": "GET",
            "type": "websocket",
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 32767),
            "server": ("127.0.0.1", 80),
        }
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_input({"type": "websocket.connect"})
        await self.send_input({"type": "websocket.receive", "text": "ping"})
        await self.send_input({"type": "websocket.disconnect"})
        await self.get_all_output()
        span_list = self.get_finished_spans()
        self.assertEqual(len(span_list), 6)
        expected = [
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.connect"},
            },
            {
                "name": "GET / websocket send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.accept"},
            },
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    "asgi.event.type": "websocket.receive",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                },
            },
            {
                "name": "GET / websocket send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    "asgi.event.type": "websocket.send",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                },
            },
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.disconnect"},
            },
            {
                "name": "GET /",
                "kind": trace_api.SpanKind.SERVER,
                "attributes": {
                    URL_SCHEME: self.scope["scheme"],
                    SERVER_ADDRESS: self.scope["server"][0],
                    SERVER_PORT: self.scope["server"][1],
                    NETWORK_PROTOCOL_VERSION: self.scope["http_version"],
                    URL_PATH: self.scope["path"],
                    CLIENT_ADDRESS: self.scope["client"][0],
                    CLIENT_PORT: self.scope["client"][1],
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    HTTP_REQUEST_METHOD: self.scope["method"],
                },
            },
        ]
        for span, expected in zip(span_list, expected):
            self.assertEqual(span.name, expected["name"])
            self.assertEqual(span.kind, expected["kind"])
            self.assertDictEqual(dict(span.attributes), expected["attributes"])

    async def test_websocket_both_semconv(self):
        self.scope = {
            "method": "GET",
            "type": "websocket",
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 32767),
            "server": ("127.0.0.1", 80),
        }
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_input({"type": "websocket.connect"})
        await self.send_input({"type": "websocket.receive", "text": "ping"})
        await self.send_input({"type": "websocket.disconnect"})
        await self.get_all_output()
        span_list = self.get_finished_spans()
        self.assertEqual(len(span_list), 6)
        expected = [
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.connect"},
            },
            {
                "name": "GET / websocket send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.accept"},
            },
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    "asgi.event.type": "websocket.receive",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    HTTP_STATUS_CODE: 200,
                },
            },
            {
                "name": "GET / websocket send",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {
                    "asgi.event.type": "websocket.send",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    HTTP_STATUS_CODE: 200,
                },
            },
            {
                "name": "GET / websocket receive",
                "kind": trace_api.SpanKind.INTERNAL,
                "attributes": {"asgi.event.type": "websocket.disconnect"},
            },
            {
                "name": "GET /",
                "kind": trace_api.SpanKind.SERVER,
                "attributes": {
                    HTTP_SCHEME: self.scope["scheme"],
                    NET_HOST_PORT: self.scope["server"][1],
                    HTTP_HOST: self.scope["server"][0],
                    HTTP_FLAVOR: self.scope["http_version"],
                    HTTP_TARGET: self.scope["path"],
                    HTTP_URL: f"{self.scope['scheme']}://{self.scope['server'][0]}{self.scope['path']}",
                    NET_PEER_IP: self.scope["client"][0],
                    NET_PEER_PORT: self.scope["client"][1],
                    HTTP_STATUS_CODE: 200,
                    HTTP_METHOD: self.scope["method"],
                    URL_SCHEME: self.scope["scheme"],
                    SERVER_ADDRESS: self.scope["server"][0],
                    SERVER_PORT: self.scope["server"][1],
                    NETWORK_PROTOCOL_VERSION: self.scope["http_version"],
                    URL_PATH: self.scope["path"],
                    CLIENT_ADDRESS: self.scope["client"][0],
                    CLIENT_PORT: self.scope["client"][1],
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    HTTP_REQUEST_METHOD: self.scope["method"],
                },
            },
        ]
        for span, expected in zip(span_list, expected):
            self.assertEqual(span.name, expected["name"])
            self.assertEqual(span.kind, expected["kind"])
            self.assertDictEqual(dict(span.attributes), expected["attributes"])

    async def test_websocket_traceresponse_header(self):
        """Test a traceresponse header is set for websocket messages"""

        orig = get_global_response_propagator()
        set_global_response_propagator(TraceResponsePropagator())

        self.scope = {
            "type": "websocket",
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 32767),
            "server": ("127.0.0.1", 80),
        }
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_input({"type": "websocket.connect"})
        await self.send_input({"type": "websocket.receive", "text": "ping"})
        await self.send_input({"type": "websocket.disconnect"})
        _, socket_send, *_ = await self.get_all_output()

        span = self.get_finished_spans()[-1]
        self.assertEqual(trace_api.SpanKind.SERVER, span.kind)

        trace_id = format_trace_id(span.get_span_context().trace_id)
        span_id = format_span_id(span.get_span_context().span_id)
        trace_flags = span.get_span_context().trace_flags
        traceresponse = f"00-{trace_id}-{span_id}-{trace_flags:02x}"

        self.assertListEqual(
            socket_send["headers"],
            [
                [b"traceresponse", f"{traceresponse}".encode()],
                [b"access-control-expose-headers", b"traceresponse"],
            ],
        )

        set_global_response_propagator(orig)

    async def test_lifespan(self):
        self.scope["type"] = "lifespan"
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        span_list = self.get_finished_spans()
        self.assertEqual(len(span_list), 0)

    async def test_hooks(self):
        def server_request_hook(span, scope):
            span.update_name("name from server hook")

        def client_request_hook(receive_span, scope, message):
            receive_span.update_name("name from client request hook")

        def client_response_hook(send_span, scope, message):
            send_span.set_attribute("attr-from-hook", "value")

        def update_expected_hook_results(expected):
            for entry in expected:
                if entry["kind"] == trace_api.SpanKind.SERVER:
                    entry["name"] = "name from server hook"
                elif entry["name"] == "GET / http receive":
                    entry["name"] = "name from client request hook"
                elif entry["name"] == "GET / http send":
                    entry["attributes"].update({"attr-from-hook": "value"})
            return expected

        app = otel_asgi.OpenTelemetryMiddleware(
            simple_asgi,
            server_request_hook=server_request_hook,
            client_request_hook=client_request_hook,
            client_response_hook=client_response_hook,
        )
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, modifiers=[update_expected_hook_results])

    async def test_hook_exceptions(self):
        def exception_event(msg):
            return {
                "name": "exception",
                "attributes": {
                    "exception.type": f"{__name__}.UnhandledException",
                    "exception.message": msg,
                },
            }

        def update_expected_hook_results(expected):
            for entry in expected:
                if entry["kind"] == trace_api.SpanKind.SERVER:
                    entry["events"] = [exception_event("server request")]
                elif entry["name"] == "GET / http receive":
                    entry["events"] = [exception_event("client request")]
                elif entry["name"] == "GET / http send":
                    entry["events"] = [exception_event("client response")]

            return expected

        app = otel_asgi.OpenTelemetryMiddleware(
            simple_asgi,
            server_request_hook=failing_hook("server request"),
            client_request_hook=failing_hook("client request"),
            client_response_hook=failing_hook("client response"),
        )
        self.seed_app(app)
        await self.send_default_request()
        outputs = await self.get_all_output()
        self.validate_outputs(outputs, modifiers=[update_expected_hook_results])

    async def test_asgi_metrics(self):
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        number_data_point_seen = False
        histogram_data_point_seen = False
        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) != 0)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_old)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(attr, _recommended_attrs_old[metric.name])
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    async def test_asgi_metrics_new_semconv(self):
        # pylint: disable=too-many-nested-blocks
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        number_data_point_seen = False
        histogram_data_point_seen = False
        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) != 0)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_new)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    if metric.name == "http.server.request.duration":
                        self.assertEqual(
                            point.explicit_bounds,
                            HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                        )
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(attr, _recommended_attrs_new[metric.name])
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    async def test_asgi_metrics_both_semconv(self):
        # pylint: disable=too-many-nested-blocks
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        number_data_point_seen = False
        histogram_data_point_seen = False
        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) != 0)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_both)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    if metric.name == "http.server.request.duration":
                        self.assertEqual(
                            point.explicit_bounds,
                            HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                        )
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(attr, _recommended_attrs_both[metric.name])
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    async def test_asgi_metrics_exemplars_expected_old_semconv(self):
        """Failing test placeholder asserting exemplars should be present for duration histogram (old semconv)."""
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        for _ in range(5):
            self.seed_app(app)
            await self.send_default_request()
            await self.get_all_output()
        self._assert_exemplars_present({"http.server.duration"}, context="old semconv")

    async def test_asgi_metrics_exemplars_expected_new_semconv(self):
        """Failing test placeholder asserting exemplars should be present for request duration histogram (new semconv)."""
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        for _ in range(5):
            self.seed_app(app)
            await self.send_default_request()
            await self.get_all_output()
        self._assert_exemplars_present({"http.server.request.duration"}, context="new semconv")

    async def test_asgi_metrics_exemplars_expected_both_semconv(self):
        """Failing test placeholder asserting exemplars should be present for both duration histograms when both semconv modes enabled."""
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        for _ in range(5):
            self.seed_app(app)
            await self.send_default_request()
            await self.get_all_output()
        self._assert_exemplars_present(
            {"http.server.duration", "http.server.request.duration"},
            context="both semconv",
        )

    async def test_basic_metric_success(self):
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        start = default_timer()
        await self.send_default_request()
        duration = max(round((default_timer() - start) * 1000), 0)
        await self.get_all_output()
        expected_duration_attributes = {
            "http.method": "GET",
            "http.host": "127.0.0.1",
            "http.scheme": "http",
            "http.flavor": "1.0",
            "net.host.port": 80,
            "http.status_code": 200,
        }
        expected_requests_count_attributes = {
            "http.method": "GET",
            "http.host": "127.0.0.1",
            "http.scheme": "http",
            "http.flavor": "1.0",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        # pylint: disable=too-many-nested-blocks
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.duration":
                        self.assertAlmostEqual(duration, point.sum, delta=30)
                    elif metric.name == "http.server.response.size":
                        self.assertEqual(1024, point.sum)
                    elif metric.name == "http.server.request.size":
                        self.assertEqual(128, point.sum)
                elif isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    async def test_basic_metric_success_nonrecording_span(self):
        mock_tracer = mock.Mock()
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_as_current_span.return_value = mock_span
        mock_tracer.start_as_current_span.return_value.__enter__ = mock.Mock(return_value=mock_span)
        mock_tracer.start_as_current_span.return_value.__exit__ = mock_span
        with mock.patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
            self.seed_app(app)
            start = default_timer()
            await self.send_default_request()
            duration = max(round((default_timer() - start) * 1000), 0)
            await self.get_all_output()
            expected_duration_attributes = {
                "http.method": "GET",
                "http.host": "127.0.0.1",
                "http.scheme": "http",
                "http.flavor": "1.0",
                "net.host.port": 80,
                "http.status_code": 200,
            }
            expected_requests_count_attributes = {
                "http.method": "GET",
                "http.host": "127.0.0.1",
                "http.scheme": "http",
                "http.flavor": "1.0",
            }
            metrics = self.get_sorted_metrics(SCOPE)
            # pylint: disable=too-many-nested-blocks
            for metric in metrics:
                for point in list(metric.data.data_points):
                    if isinstance(point, HistogramDataPoint):
                        self.assertDictEqual(
                            expected_duration_attributes,
                            dict(point.attributes),
                        )
                        self.assertEqual(point.count, 1)
                        if metric.name == "http.server.duration":
                            self.assertAlmostEqual(duration, point.sum, delta=15)
                        elif metric.name == "http.server.response.size":
                            self.assertEqual(1024, point.sum)
                        elif metric.name == "http.server.request.size":
                            self.assertEqual(128, point.sum)
                    elif isinstance(point, NumberDataPoint):
                        self.assertDictEqual(
                            expected_requests_count_attributes,
                            dict(point.attributes),
                        )
                        self.assertEqual(point.value, 0)

    async def test_basic_metric_success_new_semconv(self):
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        start = default_timer()
        await self.send_default_request()
        duration_s = max(default_timer() - start, 0)
        await self.get_all_output()
        expected_duration_attributes = {
            "http.request.method": "GET",
            "url.scheme": "http",
            "network.protocol.version": "1.0",
            "http.response.status_code": 200,
        }
        expected_requests_count_attributes = {
            "http.request.method": "GET",
            "url.scheme": "http",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        # pylint: disable=too-many-nested-blocks
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s, point.sum, places=2)
                    elif metric.name == "http.server.response.body.size":
                        self.assertEqual(1024, point.sum)
                    elif metric.name == "http.server.request.body.size":
                        self.assertEqual(128, point.sum)
                elif isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    async def test_basic_metric_success_both_semconv(self):
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        start = default_timer()
        await self.send_default_request()
        duration = max(round((default_timer() - start) * 1000), 0)
        duration_s = max(default_timer() - start, 0)
        await self.get_all_output()
        expected_duration_attributes_old = {
            "http.method": "GET",
            "http.host": "127.0.0.1",
            "http.scheme": "http",
            "http.flavor": "1.0",
            "net.host.port": 80,
            "http.status_code": 200,
        }
        expected_requests_count_attributes = {
            "http.method": "GET",
            "http.host": "127.0.0.1",
            "http.scheme": "http",
            "http.flavor": "1.0",
            "http.request.method": "GET",
            "url.scheme": "http",
        }
        expected_duration_attributes_new = {
            "http.request.method": "GET",
            "url.scheme": "http",
            "network.protocol.version": "1.0",
            "http.response.status_code": 200,
        }
        metrics = self.get_sorted_metrics(SCOPE)
        # pylint: disable=too-many-nested-blocks
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s, point.sum, places=2)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.response.body.size":
                        self.assertEqual(1024, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.request.body.size":
                        self.assertEqual(128, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.duration":
                        self.assertAlmostEqual(duration, point.sum, delta=30)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.response.size":
                        self.assertEqual(1024, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.request.size":
                        self.assertEqual(128, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                elif isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    async def test_metric_target_attribute(self):
        expected_target = "/api/user/{id}"

        class TestRoute:
            path_format = expected_target

        async def target_asgi(scope, receive, send):
            assert isinstance(scope, dict)
            if scope["type"] == "http":
                await http_app(scope, receive, send)
                scope["route"] = TestRoute()
            else:
                raise ValueError("websockets not supported")

        app = otel_asgi.OpenTelemetryMiddleware(target_asgi)
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        metrics = self.get_sorted_metrics(SCOPE)
        assertions = 0
        for metric in metrics:
            if metric.name == "http.server.active_requests":
                continue
            for point in metric.data.data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(
                        point.attributes["http.target"],
                        expected_target,
                    )
                    assertions += 1
        self.assertEqual(assertions, 3)

    async def test_response_size_not_carried_into_next_request(self):
        """A response without Content-Length must not report the previous size.

        One middleware instance serves every request, so per-request state
        held on the instance is still there when the next request is served.
        """
        app = otel_asgi.OpenTelemetryMiddleware(sized_or_streaming_asgi)

        self.scope["path"] = "/sized"
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()

        self.scope["path"] = "/streaming"
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()

        points = [
            point
            for metric in self.get_sorted_metrics(SCOPE)
            if metric.name == "http.server.response.size"
            for point in metric.data.data_points
        ]
        # only the first request sent a Content-Length
        self.assertEqual(sum(point.count for point in points), 1)
        self.assertEqual(sum(point.sum for point in points), 1024)

    async def test_response_size_isolated_between_concurrent_requests(self):
        """Response-size state must not leak across interleaved requests.

        A single middleware instance is driven by two requests concurrently.
        The sized request reaches its ``finally`` only after the streaming
        request has started sending, i.e. while the two calls share the
        middleware instance but must keep independent per-request state.
        """

        sized_reached_send = asyncio.Event()
        sized_release = asyncio.Event()

        async def interleaved_asgi(scope, receive, send):
            await receive()
            if scope["path"] == "/sized":
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [[b"content-length", b"1024"]],
                    }
                )
                await send({"type": "http.response.body", "body": b"*"})
                sized_reached_send.set()
                await sized_release.wait()
            else:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [[b"Content-Type", b"text/plain"]],
                    }
                )
                # Wait until the other request has populated response-size
                # state before yielding to this request's own finally.
                await sized_reached_send.wait()
                await send({"type": "http.response.body", "body": b"*"})

        app = otel_asgi.OpenTelemetryMiddleware(interleaved_asgi)

        async def one_request(path):
            scope = {}
            setup_testing_defaults(scope)
            scope["path"] = path
            communicator = ApplicationCommunicator(app, scope)
            await communicator.send_input({"type": "http.request", "body": b""})
            while True:
                try:
                    await communicator.receive_output(0.01)
                except asyncio.TimeoutError:
                    break
            await communicator.wait()

        sized_task = asyncio.ensure_future(one_request("/sized"))
        await sized_reached_send.wait()
        streaming_task = asyncio.ensure_future(one_request("/streaming"))
        # Let the streaming request progress into and through its send.
        await asyncio.sleep(0.05)
        sized_release.set()
        await asyncio.gather(sized_task, streaming_task)

        points = [
            point
            for metric in self.get_sorted_metrics(SCOPE)
            if metric.name == "http.server.response.size"
            for point in metric.data.data_points
        ]
        # Only /sized recorded a response size; /streaming (no
        # Content-Length) must not inherit 1024 from the interleaved request.
        self.assertEqual(sum(point.count for point in points), 1)
        self.assertEqual(sum(point.sum for point in points), 1024)

    async def test_response_size_per_request_with_stacked_middleware(self):
        """Two middleware instances on one app each record their own size."""

        app = otel_asgi.OpenTelemetryMiddleware(otel_asgi.OpenTelemetryMiddleware(sized_or_streaming_asgi))
        self.scope["path"] = "/sized"
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()

        points = [
            point
            for metric in self.get_sorted_metrics(SCOPE)
            if metric.name == "http.server.response.size"
            for point in metric.data.data_points
        ]
        # Identical attributes aggregate into one data point, but both
        # middleware layers recorded the size exactly once.
        self.assertEqual(sum(point.count for point in points), 2)
        self.assertEqual(sum(point.sum for point in points), 2048)

    async def test_response_size_holder_initialized_before_try(self):
        """An early failure must propagate, not be masked by finally."""

        async def dummy_asgi(_scope, _receive, _send):
            raise AssertionError("app must not be reached")

        async def dummy_receive():
            return {}

        async def dummy_send(_message):
            return None

        app = otel_asgi.OpenTelemetryMiddleware(dummy_asgi)
        scope = {}
        setup_testing_defaults(scope)
        with mock.patch.object(app, "_get_otel_receive", side_effect=RuntimeError("boom before send")):
            with self.assertRaisesRegex(RuntimeError, "boom before send"):
                await app(scope, dummy_receive, dummy_send)

    async def test_response_size_holder_reset_between_requests(self):
        """The holder must not outlive the request that created it.

        Both requests run in the context of this test, so a missing reset
        leaves the first request's holder behind: the second request reuses
        it and reports the first response's size again.
        """
        app = otel_asgi.OpenTelemetryMiddleware(sized_or_streaming_asgi)

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(_message):
            return None

        sized_scope = {}
        setup_testing_defaults(sized_scope)
        sized_scope["path"] = "/sized"
        await app(sized_scope, receive, send)
        self.assertIsNone(otel_asgi._response_size_holder.get(None))

        streaming_scope = {}
        setup_testing_defaults(streaming_scope)
        streaming_scope["path"] = "/streaming"
        await app(streaming_scope, receive, send)

        points = [
            point
            for metric in self.get_sorted_metrics(SCOPE)
            if metric.name == "http.server.response.size"
            for point in metric.data.data_points
        ]
        # /streaming sends no Content-Length and must not report 1024.
        self.assertEqual(sum(point.count for point in points), 1)
        self.assertEqual(sum(point.sum for point in points), 1024)

    async def test_response_size_holder_reset_on_exception(self):
        """An exception out of the wrapped app must still reset the holder."""

        async def failing_asgi(_scope, _receive, _send):
            raise ValueError("boom after start")

        app = otel_asgi.OpenTelemetryMiddleware(failing_asgi)

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(_message):
            return None

        scope = {}
        setup_testing_defaults(scope)
        with self.assertRaisesRegex(ValueError, "boom after start"):
            await app(scope, receive, send)
        self.assertIsNone(otel_asgi._response_size_holder.get(None))

    async def test_response_size_holder_reset_on_cancellation(self):
        """A cancelled request must still reset the holder.

        The middleware runs in this test's task, so the cancellation is
        delivered inside ``__call__`` and the assertion below observes the
        very context the middleware set the holder in.
        """
        started = asyncio.Event()

        async def hanging_asgi(_scope, _receive, _send):
            started.set()
            await asyncio.Event().wait()

        app = otel_asgi.OpenTelemetryMiddleware(hanging_asgi)

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(_message):
            return None

        scope = {}
        setup_testing_defaults(scope)
        current = asyncio.current_task()

        async def cancel_once_started():
            await started.wait()
            current.cancel()

        canceller = asyncio.ensure_future(cancel_once_started())
        try:
            with self.assertRaises(asyncio.CancelledError):
                await app(scope, receive, send)
        finally:
            await canceller
        self.assertIsNone(otel_asgi._response_size_holder.get(None))

    async def test_response_size_holder_shared_with_subtask_send(self):
        """A task started by the app sends through the request's holder.

        The response start (the message carrying Content-Length) is sent from
        a task started inside the request while the app's own ``send`` only
        sends the body, so the recorded size proves the subtask inherited the
        holder from the context instead of looking one up of its own.
        """

        async def subtask_asgi(_scope, receive, send):
            await receive()

            async def start_response():
                await send(
                    {
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [[b"content-length", b"1024"]],
                    }
                )

            subtask = asyncio.ensure_future(start_response())
            await subtask
            await send({"type": "http.response.body", "body": b"*"})

        app = otel_asgi.OpenTelemetryMiddleware(subtask_asgi)

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(_message):
            return None

        scope = {}
        setup_testing_defaults(scope)
        await app(scope, receive, send)

        points = [
            point
            for metric in self.get_sorted_metrics(SCOPE)
            if metric.name == "http.server.response.size"
            for point in metric.data.data_points
        ]
        self.assertEqual(sum(point.count for point in points), 1)
        self.assertEqual(sum(point.sum for point in points), 1024)

    async def test_no_metric_for_websockets(self):
        self.scope = {
            "type": "websocket",
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 32767),
            "server": ("127.0.0.1", 80),
        }
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)
        self.seed_app(app)
        await self.send_input({"type": "websocket.connect"})
        await self.send_input({"type": "websocket.receive", "text": "ping"})
        await self.send_input({"type": "websocket.disconnect"})
        await self.get_all_output()
        self.assertEqual(len(self.get_sorted_metrics(SCOPE)), 0)

    async def test_excluded_urls(self):
        self.scope["path"] = "/test_excluded_urls"
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, excluded_urls="test_excluded_urls")
        self.seed_app(app)
        await self.send_default_request()
        await self.get_all_output()
        spans = self.get_finished_spans()
        self.assertEqual(len(spans), 0)

    async def test_no_excluded_urls(self):
        self.scope["path"] = "/test_excluded_urls"
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, excluded_urls="test_excluded_urls")
        self.seed_app(app)
        self.scope["path"] = "/test_no_excluded_urls"
        await self.send_default_request()
        await self.get_all_output()
        spans = self.get_finished_spans()
        self.assertGreater(len(spans), 0)

    async def test_suppress_http_instrumentation(self):
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi)

        async def suppression_wrapper(scope, receive, send):
            with suppress_http_instrumentation():
                await app(scope, receive, send)

        self.seed_app(suppression_wrapper)
        await self.send_default_request()
        await self.get_all_output()
        spans = self.get_finished_spans()
        self.assertEqual(len(spans), 0)


class TestAsgiAttributes(unittest.TestCase):
    def setUp(self):
        self.scope = {}
        setup_testing_defaults(self.scope)
        self.span = mock.create_autospec(trace_api.Span, spec_set=True)

    def test_request_attributes(self):
        self.scope["query_string"] = b"foo=bar"
        headers = []
        headers.append((b"host", b"test"))
        self.scope["headers"] = headers

        attrs = otel_asgi.collect_request_attributes(self.scope)

        self.assertDictEqual(
            attrs,
            {
                HTTP_METHOD: "GET",
                HTTP_HOST: "127.0.0.1",
                HTTP_TARGET: "/",
                HTTP_URL: "http://test/?foo=bar",
                NET_HOST_PORT: 80,
                HTTP_SCHEME: "http",
                HTTP_SERVER_NAME: "test",
                HTTP_FLAVOR: "1.0",
                NET_PEER_IP: "127.0.0.1",
                NET_PEER_PORT: 32767,
            },
        )

    def test_request_attributes_new_semconv(self):
        self.scope["query_string"] = b"foo=bar"
        headers = []
        headers.append((b"host", b"test"))
        self.scope["headers"] = headers

        attrs = otel_asgi.collect_request_attributes(
            self.scope,
            _StabilityMode.HTTP,
        )

        self.assertDictEqual(
            attrs,
            {
                HTTP_REQUEST_METHOD: "GET",
                URL_PATH: "/",
                URL_QUERY: "foo=bar",
                SERVER_ADDRESS: "127.0.0.1",
                SERVER_PORT: 80,
                URL_SCHEME: "http",
                NETWORK_PROTOCOL_VERSION: "1.0",
                CLIENT_ADDRESS: "127.0.0.1",
                CLIENT_PORT: 32767,
            },
        )

    def test_request_attributes_both_semconv(self):
        self.scope["query_string"] = b"foo=bar"
        headers = []
        headers.append((b"host", b"test"))
        self.scope["headers"] = headers

        attrs = otel_asgi.collect_request_attributes(
            self.scope,
            _StabilityMode.HTTP_DUP,
        )

        self.assertDictEqual(
            attrs,
            {
                HTTP_METHOD: "GET",
                HTTP_HOST: "127.0.0.1",
                HTTP_TARGET: "/",
                HTTP_URL: "http://test/?foo=bar",
                NET_HOST_PORT: 80,
                HTTP_SCHEME: "http",
                HTTP_SERVER_NAME: "test",
                HTTP_FLAVOR: "1.0",
                NET_PEER_IP: "127.0.0.1",
                NET_PEER_PORT: 32767,
                HTTP_REQUEST_METHOD: "GET",
                URL_PATH: "/",
                URL_QUERY: "foo=bar",
                SERVER_ADDRESS: "127.0.0.1",
                SERVER_PORT: 80,
                URL_SCHEME: "http",
                NETWORK_PROTOCOL_VERSION: "1.0",
                CLIENT_ADDRESS: "127.0.0.1",
                CLIENT_PORT: 32767,
            },
        )

    def test_query_string(self):
        self.scope["query_string"] = b"foo=bar"
        attrs = otel_asgi.collect_request_attributes(self.scope)
        self.assertEqual(attrs[HTTP_URL], "http://127.0.0.1/?foo=bar")

    def test_query_string_new_semconv(self):
        self.scope["query_string"] = b"foo=bar"
        attrs = otel_asgi.collect_request_attributes(
            self.scope,
            _StabilityMode.HTTP,
        )
        self.assertEqual(attrs[URL_SCHEME], "http")
        self.assertEqual(attrs[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(attrs[URL_PATH], "/")
        self.assertEqual(attrs[URL_QUERY], "foo=bar")

    def test_query_string_both_semconv(self):
        self.scope["query_string"] = b"foo=bar"
        attrs = otel_asgi.collect_request_attributes(
            self.scope,
            _StabilityMode.HTTP_DUP,
        )
        self.assertEqual(attrs[HTTP_URL], "http://127.0.0.1/?foo=bar")
        self.assertEqual(attrs[URL_SCHEME], "http")
        self.assertEqual(attrs[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(attrs[URL_PATH], "/")
        self.assertEqual(attrs[URL_QUERY], "foo=bar")

    def test_query_string_percent_bytes(self):
        self.scope["query_string"] = b"foo%3Dbar"
        attrs = otel_asgi.collect_request_attributes(self.scope)
        self.assertEqual(attrs[HTTP_URL], "http://127.0.0.1/?foo=bar")

    def test_query_string_percent_str(self):
        self.scope["query_string"] = "foo%3Dbar"
        attrs = otel_asgi.collect_request_attributes(self.scope)
        self.assertEqual(attrs[HTTP_URL], "http://127.0.0.1/?foo=bar")

    def test_response_attributes(self):
        otel_asgi.set_status_code(self.span, 404)
        expected = (mock.call(HTTP_STATUS_CODE, 404),)
        self.assertEqual(self.span.set_attribute.call_count, 1)
        self.assertEqual(self.span.set_attribute.call_count, 1)
        self.span.set_attribute.assert_has_calls(expected, any_order=True)

    def test_response_attributes_new_semconv(self):
        otel_asgi.set_status_code(
            self.span,
            404,
            None,
            _StabilityMode.HTTP,
        )
        expected = (mock.call(HTTP_RESPONSE_STATUS_CODE, 404),)
        self.assertEqual(self.span.set_attribute.call_count, 1)
        self.assertEqual(self.span.set_attribute.call_count, 1)
        self.span.set_attribute.assert_has_calls(expected, any_order=True)

    def test_response_attributes_both_semconv(self):
        otel_asgi.set_status_code(
            self.span,
            404,
            None,
            _StabilityMode.HTTP_DUP,
        )
        expected = (mock.call(HTTP_STATUS_CODE, 404),)
        expected2 = (mock.call(HTTP_RESPONSE_STATUS_CODE, 404),)
        self.assertEqual(self.span.set_attribute.call_count, 2)
        self.assertEqual(self.span.set_attribute.call_count, 2)
        self.span.set_attribute.assert_has_calls(expected, any_order=True)
        self.span.set_attribute.assert_has_calls(expected2, any_order=True)

    def test_response_attributes_invalid_status_code(self):
        otel_asgi.set_status_code(self.span, "Invalid Status Code")
        self.assertEqual(self.span.set_status.call_count, 1)

    def test_remove_sensitive_params(self):
        self.scope["server"] = ("username:password@mock", 80)
        self.scope["path"] = "/status/200"
        self.scope["query_string"] = b"X-Goog-Signature=1234567890"
        attrs = otel_asgi.collect_request_attributes(self.scope)
        self.assertEqual(
            attrs[HTTP_URL],
            "http://REDACTED:REDACTED@mock/status/200?X-Goog-Signature=REDACTED",
        )

    def test_remove_sensitive_params_from_url_query(self) -> None:
        self.scope["query_string"] = b"X-Goog-Signature=test-value&foo=b%61r"

        for mode in (_StabilityMode.DEFAULT, _StabilityMode.HTTP, _StabilityMode.HTTP_DUP):
            with self.subTest(mode=mode):
                attrs = otel_asgi.collect_request_attributes(self.scope, mode)
                if mode in (_StabilityMode.HTTP, _StabilityMode.HTTP_DUP):
                    self.assertEqual(attrs[URL_QUERY], "X-Goog-Signature=REDACTED&foo=b%61r")
                if mode in (_StabilityMode.DEFAULT, _StabilityMode.HTTP_DUP):
                    self.assertEqual(attrs[HTTP_URL], "http://127.0.0.1/?X-Goog-Signature=REDACTED&foo=bar")

    def test_collect_target_attribute_missing(self):
        self.assertIsNone(otel_asgi._collect_target_attribute(self.scope))

    def test_collect_target_attribute_fastapi(self):
        class TestRoute:
            path_format = "/api/users/{user_id}"

        self.scope["route"] = TestRoute()
        self.assertEqual(
            otel_asgi._collect_target_attribute(self.scope),
            "/api/users/{user_id}",
        )

    def test_collect_target_attribute_fastapi_mounted(self):
        class TestRoute:
            path_format = "/users/{user_id}"

        self.scope["route"] = TestRoute()
        self.scope["root_path"] = "/api/v2"
        self.assertEqual(
            otel_asgi._collect_target_attribute(self.scope),
            "/api/v2/users/{user_id}",
        )

    def test_collect_target_attribute_fastapi_starlette_invalid(self):
        self.scope["route"] = object()
        self.assertIsNone(
            otel_asgi._collect_target_attribute(self.scope),
            "HTTP_TARGET values is not None",
        )


class TestWrappedApplication(AsyncAsgiTestBase):
    async def test_mark_span_internal_in_presence_of_span_from_other_framework(
        self,
    ):
        tracer_provider, exporter = TestBase.create_tracer_provider()
        tracer = tracer_provider.get_tracer(__name__)
        app = otel_asgi.OpenTelemetryMiddleware(simple_asgi, tracer_provider=tracer_provider)

        # Wrapping the otel intercepted app with server span
        async def wrapped_app(scope, receive, send):
            with tracer.start_as_current_span("test", kind=SpanKind.SERVER) as _:
                await app(scope, receive, send)

        self.seed_app(wrapped_app)
        await self.send_default_request()
        await self.get_all_output()
        span_list = exporter.get_finished_spans()

        self.assertEqual(SpanKind.INTERNAL, span_list[0].kind)
        self.assertEqual(SpanKind.INTERNAL, span_list[1].kind)
        self.assertEqual(SpanKind.INTERNAL, span_list[2].kind)
        self.assertEqual(trace_api.SpanKind.INTERNAL, span_list[3].kind)

        # SERVER "test"
        self.assertEqual(SpanKind.SERVER, span_list[4].kind)

        # internal span should be child of the test span we have provided
        self.assertEqual(span_list[4].context.span_id, span_list[3].parent.span_id)


class TestAsgiApplicationRaisingError(AsyncAsgiTestBase):
    def setUp(self):
        super().setUp()

        test_name = ""
        if hasattr(self, "_testMethodName"):
            test_name = self._testMethodName
        sem_conv_mode = "default"
        if "new_semconv" in test_name:
            sem_conv_mode = "http"
        elif "both_semconv" in test_name:
            sem_conv_mode = "http/dup"
        self.env_patch = mock.patch.dict(
            "os.environ",
            {
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )

        _OpenTelemetrySemanticConventionStability._initialized = False
        # setUp above mutates a module global, so drop the cached mapping again
        # instead of leaking this class's opt-in mode into later tests.
        self.addCleanup(
            setattr,
            _OpenTelemetrySemanticConventionStability,
            "_initialized",
            False,
        )

        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def tearDown(self):
        pass

    async def _run_raising_app(self, app, expected_exception, extra_input=()):
        """Drive an application whose request ends in an exception."""
        self.seed_app(otel_asgi.OpenTelemetryMiddleware(app))
        await self.send_default_request()
        for message in extra_input:
            await self.send_input(message)
        with self.assertRaises(expected_exception):
            await self.communicator.wait()

    async def _send_request_to_raising_app(self):
        """Run an application that raises before any response status is sent."""

        async def bad_app(_scope, _receive, _send):
            raise ValueError("whatever")

        await self._run_raising_app(bad_app, ValueError)

    def _get_server_span(self):
        server_spans = [span for span in self.get_finished_spans() if span.kind == SpanKind.SERVER]
        self.assertEqual(len(server_spans), 1)
        return server_spans[0]

    def _single_point_attributes(self, metrics, metric_name):
        """Assert metric_name was recorded once, and return its attributes.

        Naming the metric matters: a loop over every recorded metric proves
        nothing about error.type, because _parse_duration_attrs keeps only the
        attributes listed for the mode in use.
        """
        recorded = [metric for metric in metrics if metric.name == metric_name]
        self.assertEqual(
            len(recorded),
            1,
            f"expected one {metric_name}, recorded {[metric.name for metric in metrics]}",
        )
        points = list(recorded[0].data.data_points)
        self.assertEqual(len(points), 1)
        return dict(points[0].attributes)

    async def test_asgi_value_error_exception(self):
        """
        Test that exception UnboundLocalError local variable 'start' referenced before assignment is not raised
        See https://github.com/open-telemetry/opentelemetry-python-contrib/issues/1883
        """

        async def bad_app(_scope, _receive, _send):
            raise ValueError("whatever")

        app = otel_asgi.OpenTelemetryMiddleware(bad_app)
        self.seed_app(app)
        await self.send_default_request()
        try:
            await self.communicator.wait()
        except ValueError as exc_info:
            self.assertEqual(exc_info.args[0], "whatever")
        except Exception as exc_info:  # pylint: disable=W0703
            self.fail("expecting ValueError('whatever'), received instead: " + str(exc_info))
        else:
            self.fail("expecting ValueError('whatever')")

    async def test_asgi_error_type_new_semconv(self):
        """
        Test that error.type is reported on the server span and on the duration
        metric when the application raises before sending a response status.
        See https://github.com/open-telemetry/opentelemetry-python-contrib/issues/2699
        """
        await self._send_request_to_raising_app()

        span_attributes = dict(self._get_server_span().attributes)
        self.assertEqual(span_attributes.get(ERROR_TYPE), "ValueError")
        self.assertIsInstance(span_attributes.get(ERROR_TYPE), str)

        duration_attributes = self._single_point_attributes(
            self.get_sorted_metrics(SCOPE), HTTP_SERVER_REQUEST_DURATION
        )
        self.assertEqual(duration_attributes.get(ERROR_TYPE), "ValueError")
        self.assertIsInstance(duration_attributes.get(ERROR_TYPE), str)

    async def test_asgi_error_type_both_semconv(self):
        """
        Test that error.type reaches the span and the new duration metric in
        http/dup mode, and stays off the old duration metric.
        """
        await self._send_request_to_raising_app()

        span_attributes = dict(self._get_server_span().attributes)
        self.assertEqual(span_attributes.get(ERROR_TYPE), "ValueError")

        metrics = self.get_sorted_metrics(SCOPE)
        duration_attributes_new = self._single_point_attributes(metrics, HTTP_SERVER_REQUEST_DURATION)
        self.assertEqual(duration_attributes_new.get(ERROR_TYPE), "ValueError")
        duration_attributes_old = self._single_point_attributes(metrics, MetricInstruments.HTTP_SERVER_DURATION)
        self.assertNotIn(ERROR_TYPE, duration_attributes_old)

    async def test_asgi_error_type_not_reported_default_semconv(self):
        """Test that error.type is not reported with the old semantic conventions."""
        await self._send_request_to_raising_app()

        self.assertNotIn(ERROR_TYPE, dict(self._get_server_span().attributes))

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertNotIn(HTTP_SERVER_REQUEST_DURATION, [metric.name for metric in metrics])
        duration_attributes = self._single_point_attributes(metrics, MetricInstruments.HTTP_SERVER_DURATION)
        self.assertNotIn(ERROR_TYPE, duration_attributes)

    async def test_asgi_error_type_keeps_response_status_new_semconv(self):
        """
        Test that an error.type already derived from a status code wins over a
        later exception. A streaming response can send 500, emit chunks and
        then fail, and that request failed with a 500, not with the type that
        aborted the stream.
        """

        async def failing_stream_app(_scope, _receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [[b"Content-Type", b"text/plain"]],
                }
            )
            await send({"type": "http.response.body", "body": b"*", "more_body": True})
            raise ValueError("stream aborted")

        await self._run_raising_app(failing_stream_app, ValueError)

        span_attributes = dict(self._get_server_span().attributes)
        self.assertEqual(span_attributes.get(HTTP_RESPONSE_STATUS_CODE), 500)
        self.assertEqual(span_attributes.get(ERROR_TYPE), "500")

        duration_attributes = self._single_point_attributes(
            self.get_sorted_metrics(SCOPE), HTTP_SERVER_REQUEST_DURATION
        )
        self.assertEqual(duration_attributes.get(ERROR_TYPE), "500")

    async def test_asgi_error_type_keeps_ok_response_status_new_semconv(self):
        """
        Test that an ok status already sent does not suppress error.type. Only
        a status that already produced error.type does, so the exception wins
        here while test_asgi_error_type_keeps_response_status_new_semconv keeps
        "500". Together the two pin the single precondition: a status code in
        the attributes is not by itself a reason to stay silent, which is what
        http-spans.md shows with a server span carrying both status 201 and
        error.type.
        """

        async def failing_stream_app(_scope, _receive, send):
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [[b"Content-Type", b"text/plain"]],
                }
            )
            await send({"type": "http.response.body", "body": b"*", "more_body": True})
            raise ValueError("stream aborted")

        await self._run_raising_app(failing_stream_app, ValueError)

        span_attributes = dict(self._get_server_span().attributes)
        self.assertEqual(span_attributes.get(HTTP_RESPONSE_STATUS_CODE), 200)
        self.assertEqual(span_attributes.get(ERROR_TYPE), "ValueError")

        duration_attributes = self._single_point_attributes(
            self.get_sorted_metrics(SCOPE), HTTP_SERVER_REQUEST_DURATION
        )
        self.assertEqual(duration_attributes.get(ERROR_TYPE), "ValueError")

    async def test_asgi_client_disconnect_is_error_type_new_semconv(self):
        """
        Test that a disconnect-derived exception is reported like any other.

        Starlette turns http.disconnect into ClientDisconnect, an ordinary
        Exception subclass, and this is deliberately not suppressed.
        http-spans.md gives "connection dropped before response body was sent"
        as a server-span example that carries error.type, and its only
        not-an-error carve-out is scoped to HTTP client instrumentation
        cancelling intentionally. Suppressing here would also need a predicate
        that no ASGI middleware has: http.disconnect arrives whenever receive()
        is called after a response was sent, and websocket.disconnect arrives
        when the server closes too, so a seen disconnect does not imply the
        peer went away, let alone that it caused this exception. One extra
        low-cardinality value on the error rate is filterable at query time;
        a silently dropped application error is not.
        """

        async def disconnecting_app(_scope, receive, _send):
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    raise ClientDisconnect

        await self._run_raising_app(
            disconnecting_app,
            ClientDisconnect,
            extra_input=({"type": "http.disconnect"},),
        )

        span_attributes = dict(self._get_server_span().attributes)
        self.assertEqual(span_attributes.get(ERROR_TYPE), "ClientDisconnect")

        duration_attributes = self._single_point_attributes(
            self.get_sorted_metrics(SCOPE), HTTP_SERVER_REQUEST_DURATION
        )
        self.assertEqual(duration_attributes.get(ERROR_TYPE), "ClientDisconnect")


async def read_body_asgi(scope, receive, send):
    """Reads the whole request body and echoes it in the response."""
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body", False):
            break
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [[b"content-type", b"text/plain"]],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def ignore_body_asgi(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"*"})


async def read_body_then_raise_asgi(scope, receive, send):
    await receive()
    raise ValueError


class TestAsgiRequestBodyCapture(AsyncAsgiTestBase):
    def setUp(self):
        super().setUp()
        self.set_sem_conv_mode("default")
        self.addCleanup(
            setattr,
            _OpenTelemetrySemanticConventionStability,
            "_initialized",
            False,
        )
        self.scope["method"] = "POST"
        self.set_content_type("application/json")

    def tearDown(self):
        # Each test waits for the application itself.
        pass

    def set_sem_conv_mode(self, mode):
        env_patch = mock.patch.dict("os.environ", {OTEL_SEMCONV_STABILITY_OPT_IN: mode})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        _OpenTelemetrySemanticConventionStability._initialized = False

    def set_content_type(self, content_type):
        self.scope["headers"] = [(b"content-type", content_type.encode())]

    async def send_body(self, *chunks):
        for index, chunk in enumerate(chunks):
            await self.send_input(
                {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": index < len(chunks) - 1,
                }
            )

    async def run_app(self, app, *chunks, **kwargs):
        """Runs the application and returns the response body."""
        self.seed_app(otel_asgi.OpenTelemetryMiddleware(app, **kwargs))
        await self.send_body(*chunks)
        outputs = await self.get_all_output()
        await self.communicator.wait()
        self.assertEqual(len(outputs), 2)
        return outputs[1]["body"]

    def get_server_span(self):
        server_spans = [span for span in self.get_finished_spans() if span.kind == SpanKind.SERVER]
        self.assertEqual(len(server_spans), 1)
        return server_spans[0]

    async def test_not_captured_by_default(self):
        await self.run_app(read_body_asgi, b'{"hello": "world"}')
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    async def test_size_alone_does_not_enable_capture(self):
        await self.run_app(read_body_asgi, b'{"hello": "world"}', captured_request_body_size=4)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    def test_non_positive_size_is_rejected(self):
        for capture_request_body in (True, False):
            for size in (0, -1):
                with self.subTest(capture_request_body=capture_request_body, size=size):
                    with self.assertRaises(ValueError):
                        otel_asgi.OpenTelemetryMiddleware(
                            read_body_asgi,
                            capture_request_body=capture_request_body,
                            captured_request_body_size=size,
                        )

    async def test_default_size(self):
        self.set_content_type("text/plain")
        await self.run_app(read_body_asgi, b"a" * 2000, capture_request_body=True)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], "a" * 1024)

    async def test_text_body_captured_as_string(self):
        await self.run_app(read_body_asgi, b'{"hello": "world"}', capture_request_body=True)
        body = self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT]
        self.assertEqual(body, '{"hello": "world"}')
        self.assertIsInstance(body, str)

    async def test_binary_body_captured_as_bytes(self):
        self.set_content_type("application/octet-stream")
        await self.run_app(read_body_asgi, b"\x00\x01\xff", capture_request_body=True)
        body = self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT]
        self.assertEqual(body, b"\x00\x01\xff")
        self.assertIsInstance(body, bytes)

    async def test_body_without_content_type_captured_as_bytes(self):
        self.scope["headers"] = []
        await self.run_app(read_body_asgi, b"hello", capture_request_body=True)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], b"hello")

    async def test_chunked_body_captured(self):
        await self.run_app(read_body_asgi, b'{"hello"', b": ", b'"world"}', capture_request_body=True)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    async def test_body_truncated_to_captured_request_body_size(self):
        await self.run_app(
            read_body_asgi, b'{"hello"', b": ", b'"world"}', capture_request_body=True, captured_request_body_size=10
        )
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": ')

    async def test_application_reads_full_body_past_limit(self):
        response_body = await self.run_app(
            read_body_asgi, b'{"hello"', b": ", b'"world"}', capture_request_body=True, captured_request_body_size=6
        )
        self.assertEqual(response_body, b'{"hello": "world"}')
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hell')

    async def test_unread_body_not_captured(self):
        await self.run_app(ignore_body_asgi, b'{"hello": "world"}', capture_request_body=True)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    async def test_captured_with_receive_span_excluded(self):
        await self.run_app(
            read_body_asgi, b'{"hello": "world"}', capture_request_body=True, exclude_spans=["receive", "send"]
        )
        self.assertEqual(len(self.get_finished_spans()), 1)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    async def test_body_captured_when_application_raises(self):
        self.seed_app(otel_asgi.OpenTelemetryMiddleware(read_body_then_raise_asgi, capture_request_body=True))
        await self.send_body(b'{"hello": "world"}')
        with self.assertRaises(ValueError):
            await self.communicator.wait()
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    async def test_content_encoded_body_not_captured(self):
        self.scope["headers"].append((b"content-encoding", b"gzip"))
        await self.run_app(read_body_asgi, b'{"hello": "world"}', capture_request_body=True)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, self.get_server_span().attributes)

    async def test_identity_content_encoding_captured(self):
        self.scope["headers"].append((b"content-encoding", b"identity"))
        await self.run_app(read_body_asgi, b'{"hello": "world"}', capture_request_body=True)
        self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    async def test_not_captured_on_internal_span(self):
        tracer = self.tracer_provider.get_tracer(__name__)
        app = otel_asgi.OpenTelemetryMiddleware(read_body_asgi, capture_request_body=True)

        async def wrapped_app(scope, receive, send):
            with tracer.start_as_current_span("test", kind=SpanKind.SERVER):
                await app(scope, receive, send)

        self.seed_app(wrapped_app)
        await self.send_body(b'{"hello": "world"}')
        outputs = await self.get_all_output()
        await self.communicator.wait()
        self.assertEqual(outputs[1]["body"], b'{"hello": "world"}')
        middleware_spans = [span for span in self.get_finished_spans() if span.name == "POST /"]
        self.assertEqual(len(middleware_spans), 1)
        self.assertEqual(middleware_spans[0].kind, SpanKind.INTERNAL)
        for span in self.get_finished_spans():
            self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)

    async def test_not_captured_when_not_recording(self):
        response_body = await self.run_app(
            read_body_asgi,
            b'{"hello": "world"}',
            tracer_provider=trace_api.NoOpTracerProvider(),
            capture_request_body=True,
        )
        self.assertEqual(response_body, b'{"hello": "world"}')
        self.assertEqual(len(self.get_finished_spans()), 0)

    async def test_websocket_not_captured(self):
        self.scope["type"] = "websocket"
        self.seed_app(otel_asgi.OpenTelemetryMiddleware(websocket_app, capture_request_body=True))
        await self.send_input({"type": "websocket.connect"})
        await self.send_input({"type": "websocket.receive", "text": "ping"})
        await self.send_input({"type": "websocket.disconnect"})
        outputs = await self.get_all_output()
        await self.communicator.wait()
        self.assertEqual(outputs[-1], {"type": "websocket.send", "text": "pong"})
        for span in self.get_finished_spans():
            self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)

    async def test_sem_conv_modes(self):
        for mode in ("http", "http/dup"):
            with self.subTest(mode=mode):
                self.memory_exporter.clear()
                self.set_sem_conv_mode(mode)
                self.set_content_type("text/plain")
                await self.run_app(read_body_asgi, b"hello", capture_request_body=True)
                self.assertEqual(self.get_server_span().attributes[HTTP_REQUEST_BODY_CONTENT], "hello")


if __name__ == "__main__":
    unittest.main()
