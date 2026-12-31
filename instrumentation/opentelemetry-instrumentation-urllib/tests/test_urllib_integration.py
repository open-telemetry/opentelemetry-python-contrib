# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import abc
import socket
import urllib
from unittest import mock
from unittest.mock import patch
from urllib import request
from urllib.error import HTTPError
from urllib.request import OpenerDirector

from mocket import Mocket, Mocketizer
from mocket.mocks.mockhttp import Entry

import opentelemetry.instrumentation.urllib  # pylint: disable=no-name-in-module,import-error
from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.urllib import (  # pylint: disable=no-name-in-module,import-error
    URLLibInstrumentor,
)
from opentelemetry.instrumentation.utils import (
    suppress_http_instrumentation,
    suppress_instrumentation,
)
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.sdk import resources
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_METHOD,
    HTTP_STATUS_CODE,
    HTTP_URL,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
)
from opentelemetry.semconv.attributes.url_attributes import URL_FULL
from opentelemetry.test.mock_textmap import MockTextMapPropagator
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import StatusCode
from opentelemetry.util.http import get_excluded_urls

# pylint: disable=too-many-public-methods


class URLLibIntegrationTestBase(abc.ABC):
    # pylint: disable=no-member

    URL = "http://mock/status/200"
    URL_TIMEOUT = "http://mock/timeout/0"
    URL_EXCEPTION = "http://mock/exception/0"

    # pylint: disable=invalid-name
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
                "OTEL_PYTHON_URLLIB_EXCLUDED_URLS": "http://localhost/env_excluded_arg/123,env_excluded_noarg",
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )
        _OpenTelemetrySemanticConventionStability._initialized = False
        self.env_patch.start()

        self.exclude_patch = mock.patch(
            "opentelemetry.instrumentation.urllib._excluded_urls_from_env",
            get_excluded_urls("URLLIB"),
        )
        self.exclude_patch.start()

        URLLibInstrumentor().instrument()
        self.mocketizer = Mocketizer(strict_mode=True)
        self.mocketizer.enter()
        Entry.single_register(Entry.GET, self.URL, body=b"Hello!")
        Entry.single_register(
            Entry.GET,
            self.URL_TIMEOUT,
            exception=TimeoutError(),
        )
        Entry.single_register(
            Entry.GET,
            self.URL_EXCEPTION,
            exception=Exception("test"),  # pylint: disable=broad-exception-raised
        )
        Entry.single_register(
            Entry.GET,
            "http://mock/status/500",
            status=500,
        )

    # pylint: disable=invalid-name
    def tearDown(self):
        super().tearDown()
        URLLibInstrumentor().uninstrument()
        self.mocketizer.exit()

    def assert_span(self, exporter=None, num_spans=1):
        if exporter is None:
            exporter = self.memory_exporter
        span_list = exporter.get_finished_spans()
        self.assertEqual(num_spans, len(span_list))
        if num_spans == 0:
            return None
        if num_spans == 1:
            return span_list[0]
        return span_list

    @staticmethod
    @abc.abstractmethod
    def perform_request(
        url: str,
        opener: OpenerDirector = None,
        headers: list[tuple[str, str]] | None = None,
    ):
        pass

    def test_basic(self):
        result = self.perform_request(self.URL)

        self.assertEqual(result.read(), b"Hello!")
        span = self.assert_span()

        self.assertIs(span.kind, trace.SpanKind.CLIENT)
        self.assertEqual(span.name, "GET")

        self.assertEqual(
            span.attributes,
            {
                HTTP_METHOD: "GET",
                HTTP_URL: self.URL,
                HTTP_STATUS_CODE: 200,
            },
        )

        self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.urllib)

    def test_basic_new_semconv(self):
        result = self.perform_request(self.URL)

        self.assertEqual(result.read(), b"Hello!")
        span = self.assert_span()

        self.assertIs(span.kind, trace.SpanKind.CLIENT)
        self.assertEqual(span.name, "GET")

        self.assertEqual(
            span.attributes,
            {
                HTTP_REQUEST_METHOD: "GET",
                URL_FULL: self.URL,
                HTTP_RESPONSE_STATUS_CODE: 200,
            },
        )

        self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.urllib)

    def test_basic_both_semconv(self):
        result = self.perform_request(self.URL)

        self.assertEqual(result.read(), b"Hello!")
        span = self.assert_span()

        self.assertIs(span.kind, trace.SpanKind.CLIENT)
        self.assertEqual(span.name, "GET")

        self.assertEqual(
            span.attributes,
            {
                HTTP_METHOD: "GET",
                HTTP_URL: self.URL,
                HTTP_STATUS_CODE: 200,
                HTTP_REQUEST_METHOD: "GET",
                URL_FULL: self.URL,
                HTTP_RESPONSE_STATUS_CODE: 200,
            },
        )

        self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.urllib)

    def test_excluded_urls_explicit(self):
        url_201 = "http://mock/status/201"
        Entry.single_register(
            Entry.GET,
            url_201,
            status=201,
        )

        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(excluded_urls=".*/201")
        self.perform_request(self.URL)
        self.perform_request(url_201)

        self.assert_span(num_spans=1)

    def test_excluded_urls_from_env(self):
        url = "http://localhost/env_excluded_arg/123"
        Entry.single_register(
            Entry.GET,
            url,
            status=200,
        )

        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument()
        self.perform_request(self.URL)
        self.perform_request(url)

        self.assert_span(num_spans=1)

    def test_not_foundbasic(self):
        url_404 = "http://mock/status/404/"
        Entry.single_register(
            Entry.GET,
            url_404,
            status=404,
        )
        exception = None
        try:
            self.perform_request(url_404)
        except Exception as err:  # pylint: disable=broad-except
            exception = err
        code = exception.code
        self.assertEqual(code, 404)

        span = self.assert_span()

        self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), 404)

        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )

    def test_not_foundbasic_new_semconv(self):
        url_404 = "http://mock/status/404/"
        Entry.single_register(
            Entry.GET,
            url_404,
            status=404,
        )
        exception = None
        try:
            self.perform_request(url_404)
        except Exception as err:  # pylint: disable=broad-except
            exception = err
        code = exception.code
        self.assertEqual(code, 404)

        span = self.assert_span()

        self.assertEqual(span.attributes.get(HTTP_RESPONSE_STATUS_CODE), 404)

        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )

    def test_not_foundbasic_both_semconv(self):
        url_404 = "http://mock/status/404/"
        Entry.single_register(
            Entry.GET,
            url_404,
            status=404,
        )
        exception = None
        try:
            self.perform_request(url_404)
        except Exception as err:  # pylint: disable=broad-except
            exception = err
        code = exception.code
        self.assertEqual(code, 404)

        span = self.assert_span()

        self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), 404)
        self.assertEqual(span.attributes.get(HTTP_RESPONSE_STATUS_CODE), 404)

        self.assertIs(
            span.status.status_code,
            trace.StatusCode.ERROR,
        )

    @staticmethod
    def mock_get_code(*args, **kwargs):
        return None

    @patch("http.client.HTTPResponse.getcode", new=mock_get_code)
    def test_response_code_none(self):
        result = self.perform_request(self.URL)

        self.assertEqual(result.read(), b"Hello!")
        span = self.assert_span()

        self.assertIs(span.kind, trace.SpanKind.CLIENT)
        self.assertEqual(span.name, "GET")

        self.assertEqual(
            span.attributes,
            {
                HTTP_METHOD: "GET",
                HTTP_URL: self.URL,
            },
        )

        self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

        self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.urllib)

    def test_uninstrument(self):
        URLLibInstrumentor().uninstrument()
        result = self.perform_request(self.URL)
        self.assertEqual(result.read(), b"Hello!")
        self.assert_span(num_spans=0)
        # instrument again to avoid annoying warning message
        URLLibInstrumentor().instrument()

    def test_uninstrument_session(self):
        clienr1 = urllib.request.build_opener()
        URLLibInstrumentor().uninstrument_opener(clienr1)

        result = self.perform_request(self.URL, clienr1)
        self.assertEqual(result.read(), b"Hello!")
        self.assert_span(num_spans=0)

        # Test that other sessions as well as global requests is still
        # instrumented
        opener2 = urllib.request.build_opener()
        result = self.perform_request(self.URL, opener2)
        self.assertEqual(result.read(), b"Hello!")
        self.assert_span()

        self.memory_exporter.clear()

        result = self.perform_request(self.URL)
        self.assertEqual(result.read(), b"Hello!")
        self.assert_span()

    def test_suppress_instrumentation(self):
        with suppress_instrumentation():
            result = self.perform_request(self.URL)
            self.assertEqual(result.read(), b"Hello!")

        self.assert_span(num_spans=0)

    def test_suppress_http_instrumentation(self):
        with suppress_http_instrumentation():
            result = self.perform_request(self.URL)
            self.assertEqual(result.read(), b"Hello!")

        self.assert_span(num_spans=0)

    def test_not_recording(self):
        with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
            URLLibInstrumentor().uninstrument()
            URLLibInstrumentor().instrument(tracer_provider=trace.NoOpTracerProvider())
            mock_span.is_recording.return_value = False
            result = self.perform_request(self.URL)
            self.assertEqual(result.read(), b"Hello!")
            self.assert_span(None, 0)
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

    def test_distributed_context(self):
        previous_propagator = get_global_textmap()
        try:
            set_global_textmap(MockTextMapPropagator())
            result = self.perform_request(self.URL)
            self.assertEqual(result.read(), b"Hello!")

            span = self.assert_span()

            headers_ = dict(Mocket.last_request().headers)
            headers = {}
            for k, v in headers_.items():
                headers[k.lower()] = v

            self.assertIn(MockTextMapPropagator.TRACE_ID_KEY, headers)
            self.assertEqual(
                str(span.get_span_context().trace_id),
                headers[MockTextMapPropagator.TRACE_ID_KEY],
            )
            self.assertIn(MockTextMapPropagator.SPAN_ID_KEY, headers)
            self.assertEqual(
                str(span.get_span_context().span_id),
                headers[MockTextMapPropagator.SPAN_ID_KEY],
            )

        finally:
            set_global_textmap(previous_propagator)

    def test_custom_tracer_provider(self):
        resource = resources.Resource.create({})
        result = self.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(tracer_provider=tracer_provider)

        result = self.perform_request(self.URL)
        self.assertEqual(result.read(), b"Hello!")

        span = self.assert_span(exporter=exporter)
        self.assertIs(span.resource, resource)

    def test_requests_exception_with_response(self, *_, **__):
        with self.assertRaises(HTTPError):
            self.perform_request("http://mock/status/500")

        span = self.assert_span()
        self.assertEqual(
            dict(span.attributes),
            {
                HTTP_METHOD: "GET",
                HTTP_URL: "http://mock/status/500",
                HTTP_STATUS_CODE: 500,
            },
        )
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_requests_exception_with_response_new_semconv(self, *_, **__):
        with self.assertRaises(HTTPError):
            self.perform_request("http://mock/status/500")

        span = self.assert_span()
        self.assertEqual(
            dict(span.attributes),
            {
                HTTP_REQUEST_METHOD: "GET",
                URL_FULL: "http://mock/status/500",
                HTTP_RESPONSE_STATUS_CODE: 500,
                ERROR_TYPE: "HTTPError",
            },
        )
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_requests_exception_with_response_both_semconv(self, *_, **__):
        with self.assertRaises(HTTPError):
            self.perform_request("http://mock/status/500")

        span = self.assert_span()
        self.assertEqual(
            dict(span.attributes),
            {
                HTTP_METHOD: "GET",
                HTTP_URL: "http://mock/status/500",
                HTTP_STATUS_CODE: 500,
                HTTP_REQUEST_METHOD: "GET",
                URL_FULL: "http://mock/status/500",
                HTTP_RESPONSE_STATUS_CODE: 500,
                ERROR_TYPE: "HTTPError",
            },
        )
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_requests_basic_exception(self, *_, **__):
        with self.assertRaises(Exception):
            self.perform_request(self.URL_EXCEPTION)

        span = self.assert_span()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_requests_timeout_exception(self, *_, **__):
        with self.assertRaises(Exception):
            opener = urllib.request.build_opener()
            opener.open(self.URL_TIMEOUT, timeout=0.0001)

        span = self.assert_span()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_remove_sensitive_params(self):
        url = "http://username:password@mock/status/200"

        Mocket.reset()
        Entry.single_register(Entry.GET, url, exception=Exception("test"))
        with self.assertRaises(Exception):
            self.perform_request(url)

        span = self.assert_span()
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://REDACTED:REDACTED@mock/status/200",
        )

    def test_hooks(self):
        def request_hook(span, request_obj):
            span.update_name("name set from hook")

        def response_hook(span, request_obj, response):
            span.set_attribute("response_hook_attr", "value")

        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(request_hook=request_hook, response_hook=response_hook)
        result = self.perform_request(self.URL)

        self.assertEqual(result.read(), b"Hello!")
        span = self.assert_span()

        self.assertEqual(span.name, "name set from hook")
        self.assertIn("response_hook_attr", span.attributes)
        self.assertEqual(span.attributes["response_hook_attr"], "value")

    def test_request_hook_exception_preserves_response(self):
        self._assert_hook_exception_preserves_outcome("request", 200)

    def test_response_hook_exception_preserves_response(self):
        self._assert_hook_exception_preserves_outcome("response", 200)

    def test_request_hook_exception_preserves_http_error(self):
        self._assert_hook_exception_preserves_outcome("request", 500)

    def test_response_hook_exception_preserves_http_error(self):
        self._assert_hook_exception_preserves_outcome("response", 500)

    def _assert_hook_exception_preserves_outcome(self, hook_name, status_code):
        hook = mock.Mock(spec=[], side_effect=RuntimeError("hook failed"))
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(**{f"{hook_name}_hook": hook})

        url = f"http://mock/status/{status_code}"
        if status_code == 200:
            result = self.perform_request(url)
            self.assertEqual(result.read(), b"Hello!")
        else:
            with self.assertRaises(HTTPError) as raised:
                self.perform_request(url)
            self.assertEqual(raised.exception.code, status_code)

        hook.assert_called_once()
        span = self.assert_span()
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], status_code)
        self.assertEqual(span.status.status_code, StatusCode.UNSET if status_code == 200 else StatusCode.ERROR)

    def test_no_op_tracer_provider(self):
        URLLibInstrumentor().uninstrument()
        tracer_provider = trace.NoOpTracerProvider()
        URLLibInstrumentor().instrument(tracer_provider=tracer_provider)

        result = self.perform_request(self.URL)
        self.assertEqual(result.read(), b"Hello!")
        self.assert_span(num_spans=0)

    def test_custom_response_headers_captured(self):
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(captured_response_headers=["X-Custom-Header", "X-Another-Header"])

        response_headers = {
            "X-Custom-Header": "custom-value",
            "X-Another-Header": "another-value",
        }
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(url)

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.response.header.x_custom_header"],
            ("custom-value",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_another_header"],
            ("another-value",),
        )
        self.assertNotIn("http.response.header.x_excluded_header", span.attributes)

    def test_custom_headers_not_captured_when_not_configured(self):
        """Test that headers are not captured when env vars are not set."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument()

        self.perform_request(
            self.URL,
            headers=[("X-Request-Header", "request-value")],
        )

        span = self.assert_span(num_spans=1)
        self.assertNotIn("http.request.header.x_request_header", span.attributes)
        self.assertNotIn("http.response.header.x_response_header", span.attributes)

    def test_sensitive_headers_sanitized(self):
        """Test that sensitive header values are redacted."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(
            captured_request_headers=["Authorization", "X-Api-Key"],
            captured_response_headers=["Set-Cookie", "X-Secret"],
            sensitive_headers=[
                "Authorization",
                "X-Api-Key",
                "Set-Cookie",
                "X-Secret",
            ],
        )

        response_headers = {
            "Set-Cookie": "session=abc123",
            "X-Secret": "secret",
        }
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(
            url,
            headers=[
                ("Authorization", "Bearer secret-token"),
                ("X-Api-Key", "secret-key"),
            ],
        )

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.authorization"],
            ("[REDACTED]",),
        )
        self.assertEqual(
            span.attributes["http.request.header.x_api_key"],
            ("[REDACTED]",),
        )
        self.assertEqual(
            span.attributes["http.response.header.set_cookie"],
            ("[REDACTED]",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_secret"],
            ("[REDACTED]",),
        )

    def test_custom_headers_with_regex(self):
        """Test that header capture works with regex patterns."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(
            captured_request_headers=["X-Custom-Request-.*"],
            captured_response_headers=["X-Custom-Response-.*"],
        )

        response_headers = {
            "X-Custom-Response-A": "value-A",
            "X-Custom-Response-B": "value-B",
            "X-Other-Response-Header": "other-value",
        }
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(
            url,
            headers=[
                ("X-Custom-Request-One", "value-one"),
                ("X-Custom-Request-Two", "value-two"),
                ("X-Other-Request-Header", "other-value"),
            ],
        )

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.x_custom_request_one"],
            ("value-one",),
        )
        self.assertEqual(
            span.attributes["http.request.header.x_custom_request_two"],
            ("value-two",),
        )
        self.assertNotIn("http.request.header.x_other_request_header", span.attributes)
        self.assertEqual(
            span.attributes["http.response.header.x_custom_response_a"],
            ("value-A",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_custom_response_b"],
            ("value-B",),
        )
        self.assertNotIn("http.response.header.x_other_response_header", span.attributes)

    def test_custom_headers_case_insensitive(self):
        """Test that header capture is case-insensitive."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(
            captured_request_headers=["x-request-header"],
            captured_response_headers=["x-response-header"],
        )

        response_headers = {"X-ReSPoNse-HeaDER": "custom-value"}
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(
            url,
            headers=[("X-ReQuESt-HeaDER", "custom-value")],
        )

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.x_request_header"],
            ("custom-value",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_response_header"],
            ("custom-value",),
        )

    def test_standard_http_headers_captured(self):
        """Test that standard HTTP headers can be captured."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(
            captured_request_headers=["Content-Type", "Accept"],
            captured_response_headers=["Content-Type", "Server"],
        )

        response_headers = {
            "Content-Type": "text/plain",
            "Server": "TestServer/1.0",
        }
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(
            url,
            headers=[
                ("Content-Type", "application/json"),
                ("Accept", "application/json"),
            ],
        )

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.content_type"],
            ("application/json",),
        )
        self.assertEqual(
            span.attributes["http.request.header.accept"],
            ("application/json",),
        )
        self.assertEqual(
            span.attributes["http.response.header.content_type"],
            ("text/plain",),
        )
        self.assertEqual(
            span.attributes["http.response.header.server"],
            ("TestServer/1.0",),
        )

    def test_capture_all_request_headers(self):
        """Test that all request headers can be captured with .* pattern."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(captured_request_headers=[".*"])

        self.perform_request(
            self.URL,
            headers=[
                ("X-Header-One", "value1"),
                ("X-Header-Two", "value2"),
                ("X-Header-Three", "value3"),
            ],
        )

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.x_header_one"],
            ("value1",),
        )
        self.assertEqual(
            span.attributes["http.request.header.x_header_two"],
            ("value2",),
        )
        self.assertEqual(
            span.attributes["http.request.header.x_header_three"],
            ("value3",),
        )

    def test_capture_all_response_headers(self):
        """Test that all response headers can be captured with .* pattern."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(captured_response_headers=[".*"])

        response_headers = {
            "X-Response-One": "value1",
            "X-Response-Two": "value2",
            "X-Response-Three": "value3",
        }
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(url)

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.response.header.x_response_one"],
            ("value1",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_response_two"],
            ("value2",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_response_three"],
            ("value3",),
        )

    def test_sanitize_with_regex_pattern(self):
        """Test that sanitization works with regex patterns."""
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(
            captured_request_headers=["X-Test.*"],
            sensitive_headers=[".*secret.*"],
        )

        self.perform_request(
            self.URL,
            headers=[
                ("X-Test", "normal-value"),
                ("X-Test-Secret", "secret-value"),
            ],
        )

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.x_test"],
            ("normal-value",),
        )
        self.assertEqual(
            span.attributes["http.request.header.x_test_secret"],
            ("[REDACTED]",),
        )

    @mock.patch.dict(
        "os.environ",
        {
            "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "x-request-one,x-request-two",
            "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "x-response-one",
            "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": "x-request-two",
        },
    )
    def test_capture_and_sanitize_environment_variables(self):
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument()

        response_headers = {
            "X-Response-One": "value1",
            "X-Response-Two": "value2",
        }
        url = "http://mock/capture_headers"
        Entry.single_register(
            Entry.GET,
            url,
            body="Hello!",
            headers=response_headers,
        )
        self.perform_request(url, headers=[("x-request-one", "one"), ("x-request-two", "two")])

        span = self.assert_span(num_spans=1)
        self.assertEqual(
            span.attributes["http.request.header.x_request_one"],
            ("one",),
        )
        self.assertEqual(
            span.attributes["http.request.header.x_request_two"],
            ("[REDACTED]",),
        )
        self.assertEqual(
            span.attributes["http.response.header.x_response_one"],
            ("value1",),
        )
        self.assertNotIn(
            "http.response.header.x_response_two",
            (span.attributes,),
        )

    def test_only_the_first_header_is_sent_with_duplicated_headers(self):
        URLLibInstrumentor().uninstrument()
        URLLibInstrumentor().instrument(
            captured_request_headers=["X-foo"],
        )
        result = self.perform_request(self.URL, headers=[("X-foo", "foo"), ("X-foo", "bar")])
        self.assertEqual(result.read(), b"Hello!")

        span = self.assert_span()

        self.assertEqual(
            span.attributes["http.request.header.x_foo"],
            ("foo",),
        )


class TestURLLibIntegration(URLLibIntegrationTestBase, TestBase):
    @staticmethod
    def perform_request(
        url: str,
        opener: OpenerDirector = None,
        headers: list[tuple[str, str]] | None = None,
    ):
        if not opener:
            opener = urllib.request.build_opener()
        if headers:
            opener.addheaders = headers
        return opener.open(fullurl=url)

    def test_default_timeout_is_kept(self):
        req = request.Request(self.URL)
        result = urllib.request.build_opener().open(req)
        self.assertEqual(result.read(), b"Hello!")
        self.assertIs(req.timeout, socket._GLOBAL_DEFAULT_TIMEOUT)  # pylint: disable=protected-access

    def test_invalid_url(self):
        url = "http://[::1/nope"

        with self.assertRaises(ValueError):
            request.Request(url, method="POST")

        self.assert_span(num_spans=0)

    def test_if_headers_equals_none(self):
        result = self.perform_request(self.URL)
        self.assertEqual(result.read(), b"Hello!")
        self.assert_span()
