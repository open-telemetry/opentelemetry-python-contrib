# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import Mock, patch

from pyramid.config import Configurator
from pyramid.exceptions import URLDecodeError
from pyramid.request import Request
from pyramid.response import Response

from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.propagators import (
    TraceResponsePropagator,
    get_global_response_propagator,
    set_global_response_propagator,
)
from opentelemetry.instrumentation.pyramid import (
    PyramidInstrumentor,
    callbacks,
)
from opentelemetry.instrumentation.pyramid.callbacks import _get_request_url
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_FLAVOR,
    HTTP_HOST,
    HTTP_METHOD,
    HTTP_ROUTE,
    HTTP_SCHEME,
    HTTP_SERVER_NAME,
    HTTP_STATUS_CODE,
    HTTP_TARGET,
    HTTP_URL,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_HOST_NAME,
    NET_HOST_PORT,
)
from opentelemetry.semconv.attributes import exception_attributes
from opentelemetry.test.wsgitestutil import WsgiTestBase
from opentelemetry.util.http import get_excluded_urls

# pylint: disable=import-error
from .pyramid_base_test import InstrumentationTest


def expected_attributes(override_attributes):
    default_attributes = {
        HTTP_METHOD: "GET",
        HTTP_SERVER_NAME: "localhost",
        HTTP_SCHEME: "http",
        NET_HOST_PORT: 80,
        NET_HOST_NAME: "localhost",
        HTTP_HOST: "localhost",
        HTTP_TARGET: "/",
        HTTP_FLAVOR: "1.1",
        HTTP_STATUS_CODE: 200,
        HTTP_URL: "http://localhost/",
    }
    for key, val in override_attributes.items():
        default_attributes[key] = val
    return default_attributes


class TestProgrammatic(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()
        # Reset semconv stability to ensure clean state
        _OpenTelemetrySemanticConventionStability._initialized = False

        config = Configurator()
        PyramidInstrumentor().instrument_config(config)

        self.config = config

        self._common_initialization(self.config)

        self.env_patch = patch.dict(
            "os.environ",
            {"OTEL_PYTHON_PYRAMID_EXCLUDED_URLS": "http://localhost/excluded_arg/123,excluded_noarg"},
        )
        self.env_patch.start()
        self.exclude_patch = patch(
            "opentelemetry.instrumentation.pyramid.callbacks._excluded_urls",
            get_excluded_urls("PYRAMID"),
        )
        self.exclude_patch.start()

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            PyramidInstrumentor().uninstrument_config(self.config)

    def test_uninstrument(self):
        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        PyramidInstrumentor().uninstrument_config(self.config)
        # Need to remake the WSGI app export
        self._common_initialization(self.config)

        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

    def test_simple(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/123",
                HTTP_ROUTE: "/hello/{helloid}",
                HTTP_URL: "http://localhost/hello/123",
            }
        )
        self.client.get("/hello/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/{helloid}")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_nonstandard_method(self):
        self.client.open("/hello/123", method="CUSTOM")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "HTTP /hello/{helloid}")

    def test_response_headers(self):
        orig = get_global_response_propagator()
        set_global_response_propagator(TraceResponsePropagator())

        response = self.client.get("/hello/500")
        self.assertTraceResponseHeaderMatchesSpan(response.headers, self.memory_exporter.get_finished_spans()[0])

        set_global_response_propagator(orig)

    def test_not_recording(self):
        mock_tracer = Mock()
        mock_span = Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_span.return_value = mock_span
        with patch("opentelemetry.trace.get_tracer"):
            self.client.get("/hello/123")
            span_list = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(span_list), 0)
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

    def test_404(self):
        expected_attrs = expected_attributes(
            {
                HTTP_METHOD: "POST",
                HTTP_TARGET: "/bye",
                HTTP_STATUS_CODE: 404,
                HTTP_URL: "http://localhost/bye",
            }
        )

        resp = self.client.post("/bye")
        self.assertEqual(404, resp.status_code)
        resp.close()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "POST /bye")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)
        self.assertEqual(len(span_list[0].events), 0)

    def test_internal_error(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/500",
                HTTP_ROUTE: "/hello/{helloid}",
                HTTP_STATUS_CODE: 500,
                HTTP_URL: "http://localhost/hello/500",
            }
        )
        resp = self.client.get("/hello/500")
        self.assertEqual(500, resp.status_code)
        resp.close()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/{helloid}")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)
        self.assertEqual(span_list[0].status.status_code, trace.StatusCode.ERROR)
        self.assertIn("HTTPInternalServerError", span_list[0].status.description)
        self.assertEqual(
            span_list[0].events[0].attributes[exception_attributes.EXCEPTION_TYPE],
            "pyramid.httpexceptions.HTTPInternalServerError",
        )

    def test_internal_exception(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/900",
                HTTP_ROUTE: "/hello/{helloid}",
                HTTP_STATUS_CODE: 500,
                HTTP_URL: "http://localhost/hello/900",
            }
        )
        with self.assertRaises(NotImplementedError):
            resp = self.client.get("/hello/900")
            resp.close()

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/{helloid}")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)
        self.assertEqual(span_list[0].status.status_code, trace.StatusCode.ERROR)
        self.assertEqual(span_list[0].status.description, "error message")

        expected_error_event_attrs = {
            exception_attributes.EXCEPTION_TYPE: "NotImplementedError",
            exception_attributes.EXCEPTION_MESSAGE: "error message",
        }
        self.assertEqual(span_list[0].events[0].name, "exception")
        # Ensure exception event has specific attributes, but allow additional ones
        self.assertLess(
            expected_error_event_attrs.items(),
            dict(span_list[0].events[0].attributes).items(),
        )

    def test_tween_list(self):
        tween_list = "opentelemetry.instrumentation.pyramid.trace_tween_factory\npyramid.tweens.excview_tween_factory"
        config = Configurator(settings={"pyramid.tweens": tween_list})
        PyramidInstrumentor().instrument_config(config)
        self._common_initialization(config)

        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        PyramidInstrumentor().uninstrument_config(config)
        # Need to remake the WSGI app export
        self._common_initialization(config)

        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

    @patch("opentelemetry.instrumentation.pyramid.callbacks._logger")
    def test_warnings(self, mock_logger):
        tween_list = "pyramid.tweens.excview_tween_factory"
        config = Configurator(settings={"pyramid.tweens": tween_list})
        PyramidInstrumentor().instrument_config(config)
        self._common_initialization(config)

        self.client.get("/hello/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)
        self.assertEqual(mock_logger.warning.called, True)

        mock_logger.warning.called = False

        tween_list = "opentelemetry.instrumentation.pyramid.trace_tween_factory"
        config = Configurator(settings={"pyramid.tweens": tween_list})
        self._common_initialization(config)

        self.client.get("/hello/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)
        self.assertEqual(mock_logger.warning.called, True)

    def test_invalid_utf8_url_reaches_app_error_handling(self):
        # WSGI servers pass the raw request path as a latin-1 string, and
        # b"\xde~" is not valid UTF-8, so WebOb cannot decode request.url.
        # Pyramid reports that as URLDecodeError, which the application
        # handles with its own exception view.
        self.config.add_view(
            lambda exc, request: Response("bad url", status=400),
            context=URLDecodeError,
        )
        self._common_initialization(self.config)

        resp = self.client.get(
            "/",
            environ_overrides={"PATH_INFO": "/a/\xde~\xc7\x1fY"},
        )
        self.assertEqual(400, resp.status_code)
        self.assertEqual([b"bad url"], list(resp.response))
        resp.close()

    def test_get_request_url_invalid_utf8(self):
        request = Request.blank("/", environ={"PATH_INFO": "/excluded_noarg/\xde~"})
        self.assertEqual(
            _get_request_url(request),
            "http://localhost:80/excluded_noarg/%DE~",
        )
        self.assertTrue(callbacks._excluded_urls.url_disabled(_get_request_url(request)))

    def test_get_request_url_valid(self):
        request = Request.blank("/hello/123?q=1")
        self.assertEqual(_get_request_url(request), request.url)

    def test_exclude_lists(self):
        self.client.get("/excluded_arg/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

        self.client.get("/excluded_arg/125")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        self.client.get("/excluded_noarg")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        self.client.get("/excluded_noarg2")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
