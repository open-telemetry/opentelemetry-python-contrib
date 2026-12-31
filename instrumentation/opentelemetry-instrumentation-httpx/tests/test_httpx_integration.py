# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=too-many-lines

import abc
import asyncio
import inspect
import typing
import unittest
from unittest import mock

import httpx
import respx

try:
    # wrapt 2.0.0+
    from wrapt import BaseObjectProxy  # pylint: disable=no-name-in-module
except ImportError:
    from wrapt import ObjectProxy as BaseObjectProxy

import opentelemetry.instrumentation.httpx
from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
    HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
    _StabilityMode,
)
from opentelemetry.instrumentation.httpx import (
    AsyncOpenTelemetryTransport,
    HTTPXClientInstrumentor,
    SyncOpenTelemetryTransport,
    _apply_request_client_attributes_to_span,
)
from opentelemetry.instrumentation.utils import suppress_http_instrumentation
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.sdk import resources
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_FLAVOR,
    HTTP_HOST,
    HTTP_METHOD,
    HTTP_SCHEME,
    HTTP_STATUS_CODE,
    HTTP_URL,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_NAME,
    NET_PEER_PORT,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_REQUEST_METHOD_ORIGINAL,
    HTTP_RESPONSE_STATUS_CODE,
)
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PEER_ADDRESS,
    NETWORK_PEER_PORT,
    NETWORK_PROTOCOL_VERSION,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv.attributes.url_attributes import URL_FULL
from opentelemetry.semconv.schemas import Schemas
from opentelemetry.test.mock_textmap import MockTextMapPropagator
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import StatusCode

if typing.TYPE_CHECKING:
    from opentelemetry.instrumentation.httpx import (
        AsyncRequestHook,
        AsyncResponseHook,
        RequestHook,
        RequestInfo,
        ResponseHook,
        ResponseInfo,
    )
    from opentelemetry.metrics import MeterProvider
    from opentelemetry.sdk.trace.export import SpanExporter
    from opentelemetry.trace import TracerProvider
    from opentelemetry.trace.span import Span


HTTP_RESPONSE_BODY = "http.response.body"
SCHEMA_URL = Schemas.V1_21_0.value


def _is_url_tuple(request: "RequestInfo"):
    """Determine if request url format is for httpx versions < 0.20.0."""
    return isinstance(request[1], tuple) and len(request[1]) == 4


def _async_call(coro: typing.Coroutine) -> asyncio.Task:
    return asyncio.run(coro)


def _response_hook(span, request: "RequestInfo", response: "ResponseInfo"):
    assert _is_url_tuple(request) or isinstance(request.url, httpx.URL)
    span.set_attribute(
        HTTP_RESPONSE_BODY,
        "".join([part.decode() for part in response[2]]),
    )


async def _async_response_hook(span: "Span", request: "RequestInfo", response: "ResponseInfo"):
    assert _is_url_tuple(request) or isinstance(request.url, httpx.URL)
    span.set_attribute(
        HTTP_RESPONSE_BODY,
        "".join([part.decode() async for part in response[2]]),
    )


def _request_hook(span: "Span", request: "RequestInfo"):
    assert _is_url_tuple(request) or isinstance(request.url, httpx.URL)
    url = httpx.URL(request[1])
    span.update_name("GET" + str(url))


async def _async_request_hook(span: "Span", request: "RequestInfo"):
    assert _is_url_tuple(request) or isinstance(request.url, httpx.URL)
    url = httpx.URL(request[1])
    span.update_name("GET" + str(url))


def _no_update_request_hook(span: "Span", request: "RequestInfo"):
    return 123


async def _async_no_update_request_hook(span: "Span", request: "RequestInfo"):
    return 123


# pylint: disable=too-many-public-methods

SCOPE = "opentelemetry.instrumentation.httpx"


# Using this wrapper class to have a base class for the tests while also not
# angering pylint or mypy when calling methods not in the class when only
# subclassing abc.ABC.
class BaseTestCases:
    class BaseTest(TestBase, metaclass=abc.ABCMeta):
        # pylint: disable=no-member

        URL = "http://mock/status/200"
        response_hook = staticmethod(_response_hook)
        request_hook = staticmethod(_request_hook)
        no_update_request_hook = staticmethod(_no_update_request_hook)

        # TODO: make this more explicit to tests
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
                    OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
                },
            )
            self.env_patch.start()
            _OpenTelemetrySemanticConventionStability._initialized = False
            respx.start()
            respx.get(self.URL).mock(
                httpx.Response(
                    200,
                    text="Hello!",
                    extensions={"http_version": b"HTTP/1.1"},
                )
            )

        # pylint: disable=invalid-name
        def tearDown(self):
            super().tearDown()
            self.env_patch.stop()
            respx.stop()
            HTTPXClientInstrumentor().uninstrument()

        def assert_span(self, exporter: "SpanExporter" = None, num_spans: int = 1):
            if exporter is None:
                exporter = self.memory_exporter
            span_list = exporter.get_finished_spans()
            self.assertEqual(num_spans, len(span_list))
            if num_spans == 0:
                return None
            if num_spans == 1:
                return span_list[0]
            return span_list

        def assert_metrics(self, num_metrics: int = 1):
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), num_metrics)
            return metrics

        @abc.abstractmethod
        def perform_request(
            self,
            url: str,
            method: str = "GET",
            headers: dict[str, str] = None,
            client: httpx.Client | httpx.AsyncClient | None = None,
        ):
            pass

        def test_basic(self):
            result = self.perform_request(self.URL)
            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()

            self.assertIs(span.kind, trace.SpanKind.CLIENT)
            self.assertEqual(span.name, "GET")

            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_URL: self.URL,
                    HTTP_STATUS_CODE: 200,
                },
            )

            self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

            self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.httpx)

        def test_basic_metrics(self):
            self.perform_request(self.URL)
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(duration_data_point.count, 1)
            self.assertEqual(
                dict(duration_data_point.attributes),
                {
                    HTTP_STATUS_CODE: 200,
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    HTTP_HOST: "mock",
                    NET_PEER_NAME: "mock",
                    HTTP_FLAVOR: "1.1",
                },
            )
            self.assertEqual(duration_data_point.count, 1)
            self.assertTrue(duration_data_point.min >= 0)
            self.assertTrue(duration_data_point.max >= 0)
            self.assertTrue(duration_data_point.sum >= 0)
            self.assertEqual(
                duration_data_point.explicit_bounds,
                HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
            )

        def test_basic_metrics_with_port_and_unset_semconv(self):
            url = "http://mock:8080/status/200"
            with mock.patch.dict("os.environ", {}, clear=False) as env:
                with respx.mock:
                    env.pop(OTEL_SEMCONV_STABILITY_OPT_IN, None)
                    _OpenTelemetrySemanticConventionStability._initialized = False
                    respx.get(url).mock(
                        httpx.Response(
                            200,
                            text="Hello!",
                            extensions={"http_version": b"HTTP/1.1"},
                        )
                    )
                    if hasattr(self, "create_transport"):
                        client = self.create_client(self.create_transport())
                        self.perform_request(url, client=client)
                    else:
                        client = self.create_client()
                        HTTPXClientInstrumentor.instrument_client(client)
                        try:
                            self.perform_request(url, client=client)
                        finally:
                            HTTPXClientInstrumentor.uninstrument_client(client)

            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            self.assertEqual(metrics[0].name, "http.client.duration")
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(duration_data_point.count, 1)
            self.assertEqual(
                dict(duration_data_point.attributes),
                {
                    HTTP_STATUS_CODE: 200,
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    HTTP_HOST: "mock",
                    NET_PEER_NAME: "mock",
                    NET_PEER_PORT: 8080,
                    HTTP_FLAVOR: "1.1",
                },
            )

        def test_nonstandard_http_method(self):
            respx.route(method="NONSTANDARD").mock(return_value=httpx.Response(405))
            self.perform_request(self.URL, method="NONSTANDARD")
            span = self.assert_span()

            self.assertIs(span.kind, trace.SpanKind.CLIENT)
            self.assertEqual(span.name, "HTTP")
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "_OTHER",
                    HTTP_URL: self.URL,
                    HTTP_STATUS_CODE: 405,
                },
            )

            self.assertIs(span.status.status_code, trace.StatusCode.ERROR)

            self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.httpx)
            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(duration_data_point.count, 1)
            self.assertEqual(
                dict(duration_data_point.attributes),
                {
                    HTTP_STATUS_CODE: 405,
                    HTTP_METHOD: "_OTHER",
                    HTTP_SCHEME: "http",
                    HTTP_HOST: "mock",
                    NET_PEER_NAME: "mock",
                    HTTP_FLAVOR: "1.1",
                },
            )

        def test_nonstandard_http_method_new_semconv(self):
            respx.route(method="NONSTANDARD").mock(return_value=httpx.Response(405))
            self.perform_request(self.URL, method="NONSTANDARD")
            span = self.assert_span()

            self.assertIs(span.kind, trace.SpanKind.CLIENT)
            self.assertEqual(span.name, "HTTP")
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_REQUEST_METHOD: "_OTHER",
                    URL_FULL: self.URL,
                    SERVER_ADDRESS: "mock",
                    NETWORK_PEER_ADDRESS: "mock",
                    HTTP_RESPONSE_STATUS_CODE: 405,
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    ERROR_TYPE: "405",
                    HTTP_REQUEST_METHOD_ORIGINAL: "NONSTANDARD",
                },
            )

            self.assertIs(span.status.status_code, trace.StatusCode.ERROR)

            self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.httpx)
            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(duration_data_point.count, 1)
            self.assertEqual(
                dict(duration_data_point.attributes),
                {
                    HTTP_REQUEST_METHOD: "_OTHER",
                    SERVER_ADDRESS: "mock",
                    HTTP_RESPONSE_STATUS_CODE: 405,
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    ERROR_TYPE: "405",
                },
            )
            self.assertEqual(
                duration_data_point.explicit_bounds,
                HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
            )

        def test_basic_new_semconv(self):
            url = "http://mock:8080/status/200"
            respx.get(url).mock(
                httpx.Response(
                    200,
                    text="Hello!",
                    extensions={"http_version": b"HTTP/1.1"},
                )
            )
            result = self.perform_request(url)
            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()

            self.assertIs(span.kind, trace.SpanKind.CLIENT)
            self.assertEqual(span.name, "GET")

            self.assertEqual(
                span.instrumentation_scope.schema_url,
                SCHEMA_URL,
            )
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_REQUEST_METHOD: "GET",
                    URL_FULL: url,
                    SERVER_ADDRESS: "mock",
                    NETWORK_PEER_ADDRESS: "mock",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    SERVER_PORT: 8080,
                    NETWORK_PEER_PORT: 8080,
                },
            )

            self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

            self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.httpx)

            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(duration_data_point.count, 1)
            self.assertEqual(
                dict(duration_data_point.attributes),
                {
                    SERVER_ADDRESS: "mock",
                    HTTP_REQUEST_METHOD: "GET",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    SERVER_PORT: 8080,
                },
            )

        def test_basic_both_semconv(self):
            url = "http://mock:8080/status/200"  # 8080 because httpx returns None for common ports (http, https, wss)
            respx.get(url).mock(httpx.Response(200, text="Hello!"))
            result = self.perform_request(url)
            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()

            self.assertIs(span.kind, trace.SpanKind.CLIENT)
            self.assertEqual(span.name, "GET")

            self.assertEqual(
                span.instrumentation_scope.schema_url,
                SCHEMA_URL,
            )

            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_REQUEST_METHOD: "GET",
                    HTTP_URL: url,
                    URL_FULL: url,
                    HTTP_HOST: "mock",
                    SERVER_ADDRESS: "mock",
                    NETWORK_PEER_ADDRESS: "mock",
                    NET_PEER_PORT: 8080,
                    HTTP_STATUS_CODE: 200,
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    HTTP_FLAVOR: "1.1",
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    SERVER_PORT: 8080,
                    NETWORK_PEER_PORT: 8080,
                },
            )

            self.assertIs(span.status.status_code, trace.StatusCode.UNSET)

            self.assertEqualSpanInstrumentationScope(span, opentelemetry.instrumentation.httpx)

            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 2)
            # Old convention
            self.assertEqual(
                dict(metrics[0].data.data_points[0].attributes),
                {
                    HTTP_FLAVOR: "1.1",
                    HTTP_HOST: "mock",
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    NET_PEER_NAME: "mock",
                    NET_PEER_PORT: 8080,
                    HTTP_STATUS_CODE: 200,
                },
            )
            self.assertEqual(metrics[0].name, "http.client.duration")
            # New convention
            self.assertEqual(
                dict(metrics[1].data.data_points[0].attributes),
                {
                    HTTP_REQUEST_METHOD: "GET",
                    SERVER_ADDRESS: "mock",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    SERVER_PORT: 8080,
                },
            )
            self.assertEqual(metrics[1].name, "http.client.request.duration")

        def test_basic_multiple(self):
            self.perform_request(self.URL)
            self.perform_request(self.URL)
            self.assert_span(num_spans=2)

        def test_not_foundbasic(self):
            url_404 = "http://mock/status/404"

            with respx.mock:
                respx.get(url_404).mock(httpx.Response(404))
                result = self.perform_request(url_404)

            self.assertEqual(result.status_code, 404)
            span = self.assert_span()
            self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), 404)
            self.assertIs(
                span.status.status_code,
                trace.StatusCode.ERROR,
            )
            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(
                duration_data_point.attributes.get(HTTP_STATUS_CODE),
                404,
            )

        def test_not_foundbasic_new_semconv(self):
            url_404 = "http://mock/status/404"

            with respx.mock:
                respx.get(url_404).mock(httpx.Response(404))
                result = self.perform_request(url_404)

            self.assertEqual(result.status_code, 404)
            span = self.assert_span()
            self.assertEqual(span.attributes.get(HTTP_RESPONSE_STATUS_CODE), 404)
            # new in semconv
            self.assertEqual(span.attributes.get(ERROR_TYPE), "404")

            self.assertIs(
                span.status.status_code,
                trace.StatusCode.ERROR,
            )
            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 1)
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(
                duration_data_point.attributes.get(HTTP_RESPONSE_STATUS_CODE),
                404,
            )
            self.assertEqual(duration_data_point.attributes.get(ERROR_TYPE), "404")

        def test_not_foundbasic_both_semconv(self):
            url_404 = "http://mock/status/404"

            with respx.mock:
                respx.get(url_404).mock(httpx.Response(404))
                result = self.perform_request(url_404)

            self.assertEqual(result.status_code, 404)
            span = self.assert_span()
            self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), 404)
            self.assertEqual(span.attributes.get(HTTP_RESPONSE_STATUS_CODE), 404)
            self.assertEqual(span.attributes.get(ERROR_TYPE), "404")

            self.assertIs(
                span.status.status_code,
                trace.StatusCode.ERROR,
            )
            # Validate metrics
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 2)
            # Old convention
            self.assertEqual(
                metrics[0].data.data_points[0].attributes.get(HTTP_STATUS_CODE),
                404,
            )
            self.assertEqual(metrics[0].data.data_points[0].attributes.get(ERROR_TYPE), None)
            # New convention
            self.assertEqual(
                metrics[1].data.data_points[0].attributes.get(HTTP_RESPONSE_STATUS_CODE),
                404,
            )
            self.assertEqual(
                metrics[1].data.data_points[0].attributes.get(ERROR_TYPE),
                "404",
            )

        def test_suppress_instrumentation(self):
            with suppress_http_instrumentation():
                result = self.perform_request(self.URL)
                self.assertEqual(result.text, "Hello!")

            self.assert_span(num_spans=0)

        def test_distributed_context(self):
            previous_propagator = get_global_textmap()
            try:
                set_global_textmap(MockTextMapPropagator())
                result = self.perform_request(self.URL)
                self.assertEqual(result.text, "Hello!")

                span = self.assert_span()

                headers = dict(respx.calls.last.request.headers)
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

        def test_requests_500_error(self):
            respx.get(self.URL).mock(httpx.Response(500))

            self.perform_request(self.URL)

            span = self.assert_span()
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_URL: self.URL,
                    HTTP_STATUS_CODE: 500,
                },
            )
            self.assertEqual(span.status.status_code, StatusCode.ERROR)

        def test_requests_basic_exception(self):
            with respx.mock, self.assertRaises(Exception):
                respx.get(self.URL).mock(side_effect=Exception)
                self.perform_request(self.URL)

            span = self.assert_span()
            self.assertEqual(span.status.status_code, StatusCode.ERROR)
            self.assertIn("Exception", span.status.description)
            self.assertEqual(span.events[0].attributes["exception.type"], "Exception")
            self.assertIsNone(span.attributes.get(ERROR_TYPE))

        def test_requests_basic_exception_new_semconv(self):
            with respx.mock, self.assertRaises(Exception):
                respx.get(self.URL).mock(side_effect=Exception)
                self.perform_request(self.URL)

            span = self.assert_span()
            self.assertEqual(span.status.status_code, StatusCode.ERROR)
            self.assertIn("Exception", span.status.description)
            self.assertEqual(span.events[0].attributes["exception.type"], "Exception")
            self.assertEqual(span.attributes.get(ERROR_TYPE), "Exception")

        def test_requests_basic_exception_both_semconv(self):
            with respx.mock, self.assertRaises(Exception):
                respx.get(self.URL).mock(side_effect=Exception)
                self.perform_request(self.URL)

            span = self.assert_span()
            self.assertEqual(span.status.status_code, StatusCode.ERROR)
            self.assertIn("Exception", span.status.description)
            self.assertEqual(span.events[0].attributes["exception.type"], "Exception")
            self.assertEqual(span.attributes.get(ERROR_TYPE), "Exception")

        def test_requests_timeout_exception_new_semconv(self):
            url = "http://mock:8080/exception"
            with respx.mock, self.assertRaises(httpx.TimeoutException):
                respx.get(url).mock(side_effect=httpx.TimeoutException)
                self.perform_request(url)

            span = self.assert_span()
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_REQUEST_METHOD: "GET",
                    URL_FULL: url,
                    SERVER_ADDRESS: "mock",
                    SERVER_PORT: 8080,
                    NETWORK_PEER_PORT: 8080,
                    NETWORK_PEER_ADDRESS: "mock",
                    ERROR_TYPE: "TimeoutException",
                },
            )
            self.assertEqual(span.status.status_code, StatusCode.ERROR)

        def test_requests_timeout_exception_both_semconv(self):
            url = "http://mock:8080/exception"
            with respx.mock, self.assertRaises(httpx.TimeoutException):
                respx.get(url).mock(side_effect=httpx.TimeoutException)
                self.perform_request(url)

            span = self.assert_span()
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_REQUEST_METHOD: "GET",
                    HTTP_URL: url,
                    URL_FULL: url,
                    HTTP_HOST: "mock",
                    SERVER_ADDRESS: "mock",
                    NETWORK_PEER_ADDRESS: "mock",
                    NET_PEER_PORT: 8080,
                    SERVER_PORT: 8080,
                    NETWORK_PEER_PORT: 8080,
                    ERROR_TYPE: "TimeoutException",
                },
            )
            self.assertEqual(span.status.status_code, StatusCode.ERROR)

        def test_requests_timeout_exception_metrics(self):
            with respx.mock, self.assertRaises(httpx.TimeoutException):
                respx.get(self.URL).mock(side_effect=httpx.TimeoutException)
                self.perform_request(self.URL)

            metrics = self.assert_metrics(num_metrics=1)
            self.assertEqual(metrics[0].name, "http.client.duration")
            self.assertEqual(metrics[0].data.data_points[0].count, 1)

        def test_requests_timeout_exception_metrics_new_semconv(self):
            with respx.mock, self.assertRaises(httpx.TimeoutException):
                respx.get(self.URL).mock(side_effect=httpx.TimeoutException)
                self.perform_request(self.URL)

            metrics = self.assert_metrics(num_metrics=1)
            self.assertEqual(metrics[0].name, "http.client.request.duration")
            duration_data_point = metrics[0].data.data_points[0]
            self.assertEqual(duration_data_point.count, 1)
            self.assertEqual(
                duration_data_point.attributes.get(ERROR_TYPE),
                "TimeoutException",
            )

        def test_requests_timeout_exception(self):
            with respx.mock, self.assertRaises(httpx.TimeoutException):
                respx.get(self.URL).mock(side_effect=httpx.TimeoutException)
                self.perform_request(self.URL)

            span = self.assert_span()
            self.assertEqual(span.status.status_code, StatusCode.ERROR)

        def test_invalid_url(self):
            url = "invalid://nope/"

            with respx.mock, self.assertRaises(httpx.UnsupportedProtocol):
                respx.post("invalid://nope").pass_through()
                self.perform_request(url, method="POST")

            span = self.assert_span()

            self.assertEqual(span.name, "POST")
            self.assertEqual(span.attributes[HTTP_METHOD], "POST")
            self.assertEqual(span.attributes[HTTP_URL], url)
            self.assertEqual(span.status.status_code, StatusCode.ERROR)

        def test_if_headers_equals_none(self):
            result = self.perform_request(self.URL)
            self.assertEqual(result.text, "Hello!")
            self.assert_span()

        def test_ignores_excluded_urls(self):
            for env_var in (
                "OTEL_PYTHON_HTTPX_EXCLUDED_URLS",
                "OTEL_PYTHON_EXCLUDED_URLS",
            ):
                with self.subTest(env_var=env_var):
                    with mock.patch.dict("os.environ", {env_var: self.URL}, clear=True):
                        client = self.create_client()
                        HTTPXClientInstrumentor().instrument_client(client=client)
                        self.perform_request(self.URL, client=client)
                    self.assert_span(num_spans=0)
                    self.assert_metrics(num_metrics=0)
                    HTTPXClientInstrumentor().uninstrument_client(client)

    class BaseManualTest(BaseTest, metaclass=abc.ABCMeta):
        @abc.abstractmethod
        def create_transport(
            self,
            tracer_provider: typing.Optional["TracerProvider"] = None,
            meter_provider: typing.Optional["MeterProvider"] = None,
            request_hook: typing.Optional["RequestHook"] = None,
            response_hook: typing.Optional["ResponseHook"] = None,
            **kwargs,
        ):
            pass

        @abc.abstractmethod
        def create_client(
            self,
            transport: SyncOpenTelemetryTransport | AsyncOpenTelemetryTransport | None = None,
            **kwargs,
        ):
            pass

        def test_default_client(self):
            client = self.create_client(transport=None)
            result = self.perform_request(self.URL, client=client)
            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=0)

            result = self.perform_request(self.URL)
            self.assertEqual(result.text, "Hello!")
            self.assert_span()

        def test_custom_tracer_provider(self):
            resource = resources.Resource.create({})
            result = self.create_tracer_provider(resource=resource)
            tracer_provider, exporter = result

            transport = self.create_transport(tracer_provider=tracer_provider)
            client = self.create_client(transport)
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span(exporter=exporter)
            self.assertIs(span.resource, resource)

        def test_custom_meter_provider(self):
            meter_provider, memory_reader = self.create_meter_provider()
            transport = self.create_transport(meter_provider=meter_provider)
            client = self.create_client(transport)
            self.perform_request(self.URL, client=client)
            metrics = memory_reader.get_metrics_data().resource_metrics[0]
            self.assertEqual(len(metrics.scope_metrics), 1)
            data_point = metrics.scope_metrics[0].metrics[0].data.data_points[0]
            self.assertEqual(data_point.count, 1)

        def _run_disabled_tracing_metrics_attributes_test(
            self,
            url: str,
            expected_attributes: dict,
            expected_number_of_metrics: int = 1,
        ) -> None:
            with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
                client = self.create_client(self.create_transport(tracer_provider=trace.NoOpTracerProvider()))
                mock_span.is_recording.return_value = False
                self.perform_request(url, client=client)

                self.assertFalse(mock_span.is_recording())
                self.assertTrue(mock_span.is_recording.called)

                metrics = self.assert_metrics(num_metrics=expected_number_of_metrics)
                duration_data_point = metrics[0].data.data_points[0]

                self.assertEqual(duration_data_point.count, 1)
                self.assertEqual(
                    dict(duration_data_point.attributes),
                    expected_attributes,
                )

        def test_metrics_have_response_attributes_with_disabled_tracing(
            self,
        ) -> None:
            """Test that metrics have response attributes when tracing is disabled for old
            semantic conventions."""
            self._run_disabled_tracing_metrics_attributes_test(
                url="http://mock:8080/status/200",
                expected_attributes={
                    HTTP_STATUS_CODE: 200,
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    HTTP_FLAVOR: "1.1",
                    HTTP_HOST: "mock",
                    NET_PEER_NAME: "mock",
                    NET_PEER_PORT: 8080,
                },
                expected_number_of_metrics=1,
            )

        def test_metrics_have_response_attributes_with_disabled_tracing_both_semconv(
            self,
        ) -> None:
            """Test that metrics have response attributes when tracing is disabled for both
            semantic conventions."""
            self._run_disabled_tracing_metrics_attributes_test(
                url="http://mock:8080/status/200",
                expected_attributes={
                    HTTP_STATUS_CODE: 200,
                    HTTP_METHOD: "GET",
                    HTTP_SCHEME: "http",
                    HTTP_FLAVOR: "1.1",
                    HTTP_HOST: "mock",
                    NET_PEER_NAME: "mock",
                    NET_PEER_PORT: 8080,
                },
                expected_number_of_metrics=2,
            )

        def test_metrics_have_response_attributes_with_disabled_tracing_new_semconv(
            self,
        ) -> None:
            """Test that metrics have response attributes when tracing is disabled with new semantic conventions."""
            self._run_disabled_tracing_metrics_attributes_test(
                url="http://mock:8080/status/200",
                expected_attributes={
                    SERVER_ADDRESS: "mock",
                    HTTP_REQUEST_METHOD: "GET",
                    HTTP_RESPONSE_STATUS_CODE: 200,
                    NETWORK_PROTOCOL_VERSION: "1.1",
                    SERVER_PORT: 8080,
                },
                expected_number_of_metrics=1,
            )

        @respx.mock
        def test_metrics_have_error_type_with_disabled_tracing_new_semconv(
            self,
        ) -> None:
            respx.get(self.URL).mock(side_effect=httpx.TimeoutException)
            with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
                client = self.create_client(self.create_transport(tracer_provider=trace.NoOpTracerProvider()))
                mock_span.is_recording.return_value = False
                with self.assertRaises(httpx.TimeoutException):
                    self.perform_request(self.URL, client=client)

            metrics = self.assert_metrics(num_metrics=1)
            self.assertEqual(
                metrics[0].data.data_points[0].attributes.get(ERROR_TYPE),
                "TimeoutException",
            )

        def test_response_hook(self):
            transport = self.create_transport(
                tracer_provider=self.tracer_provider,
                response_hook=self.response_hook,
            )
            client = self.create_client(transport)
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_URL: self.URL,
                    HTTP_STATUS_CODE: 200,
                    HTTP_RESPONSE_BODY: "Hello!",
                },
            )

        def test_request_hook(self):
            transport = self.create_transport(request_hook=self.request_hook)
            client = self.create_client(transport)
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(span.name, "GET" + self.URL)

        def test_request_hook_no_span_change(self):
            transport = self.create_transport(request_hook=self.no_update_request_hook)
            client = self.create_client(transport)
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(span.name, "GET")

        def test_not_recording(self):
            with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
                transport = self.create_transport(tracer_provider=trace.NoOpTracerProvider())
                client = self.create_client(transport)
                mock_span.is_recording.return_value = False
                result = self.perform_request(self.URL, client=client)

                self.assertEqual(result.text, "Hello!")
                self.assert_span(None, 0)
                self.assertFalse(mock_span.is_recording())
                self.assertTrue(mock_span.is_recording.called)
                self.assertFalse(mock_span.set_attribute.called)
                self.assertFalse(mock_span.set_status.called)

        @respx.mock
        def test_not_recording_not_set_attribute_in_exception_new_semconv(
            self,
        ):
            respx.get(self.URL).mock(side_effect=httpx.TimeoutException)
            with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
                transport = self.create_transport(tracer_provider=trace.NoOpTracerProvider())
                client = self.create_client(transport)
                mock_span.is_recording.return_value = False
                try:
                    self.perform_request(self.URL, client=client)
                except httpx.TimeoutException:
                    pass

                self.assert_span(None, 0)
                self.assertFalse(mock_span.is_recording())
                self.assertTrue(mock_span.is_recording.called)
                self.assertFalse(mock_span.set_attribute.called)
                self.assertFalse(mock_span.set_status.called)

        @respx.mock
        def test_client_mounts_with_instrumented_transport(self):
            https_url = "https://mock/status/200"
            respx.get(https_url).mock(httpx.Response(200))
            proxy_mounts = {
                "http://": self.create_transport(proxy=httpx.Proxy("http://localhost:8080")),
                "https://": self.create_transport(proxy=httpx.Proxy("http://localhost:8443")),
            }
            client1 = self.create_client(mounts=proxy_mounts)
            client2 = self.create_client(mounts=proxy_mounts)
            self.perform_request(self.URL, client=client1)
            self.perform_request(https_url, client=client2)
            spans = self.assert_span(num_spans=2)
            self.assertEqual(spans[0].attributes[HTTP_URL], self.URL)
            self.assertEqual(spans[1].attributes[HTTP_URL], https_url)

        def test_ignores_excluded_urls(self):
            for env_var in (
                "OTEL_PYTHON_HTTPX_EXCLUDED_URLS",
                "OTEL_PYTHON_EXCLUDED_URLS",
            ):
                with self.subTest(env_var=env_var):
                    with mock.patch.dict("os.environ", {env_var: self.URL}, clear=True):
                        client = self.create_client()
                        HTTPXClientInstrumentor().instrument_client(client=client)
                        self.perform_request(self.URL, client=client)
                    self.assert_span(num_spans=0)
                    self.assert_metrics(num_metrics=0)
                    HTTPXClientInstrumentor().uninstrument_client(client=client)

        def test_request_header_capture(self):
            test_cases = [
                {
                    "name": "single_header",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Custom-Header",
                    },
                    "request_headers": {"X-Custom-Header": "custom-value"},
                    "expected_attrs": {
                        "http.request.header.x_custom_header": ("custom-value",),
                    },
                },
                {
                    "name": "multiple_headers",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-First-Header,X-Second-Header",
                    },
                    "request_headers": {
                        "X-First-Header": "value1",
                        "X-Second-Header": "value2",
                    },
                    "expected_attrs": {
                        "http.request.header.x_first_header": ("value1",),
                        "http.request.header.x_second_header": ("value2",),
                    },
                },
                {
                    "name": "regex_pattern",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Test-.*",
                    },
                    "request_headers": {
                        "X-Test-One": "one",
                        "X-Test-Two": "two",
                        "X-Not-Matched": "ignored",
                    },
                    "expected_attrs": {
                        "http.request.header.x_test_one": ("one",),
                        "http.request.header.x_test_two": ("two",),
                    },
                    "unexpected_attrs": ["http.request.header.x_not_matched"],
                },
                {
                    "name": "wildcard_all_headers",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": ".*",
                    },
                    "request_headers": {
                        "X-Any-Header": "any-value",
                    },
                    "expected_attrs": {
                        "http.request.header.x_any_header": ("any-value",),
                    },
                },
                {
                    "name": "case_insensitive",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "x-lowercase-config",
                    },
                    "request_headers": {"X-Lowercase-Config": "mixed-case"},
                    "expected_attrs": {
                        "http.request.header.x_lowercase_config": ("mixed-case",),
                    },
                },
            ]

            for test_case in test_cases:
                with self.subTest(name=test_case["name"]):
                    self.memory_exporter.clear()
                    with mock.patch.dict(
                        "os.environ",
                        test_case["env_vars"],
                    ):
                        client = self.create_client()
                        HTTPXClientInstrumentor().instrument_client(client)
                        self.perform_request(
                            self.URL,
                            headers=test_case["request_headers"],
                            client=client,
                        )

                    span = self.assert_span()
                    for attr_name, expected_value in test_case["expected_attrs"].items():
                        self.assertEqual(
                            span.attributes.get(attr_name),
                            expected_value,
                            f"Expected {attr_name} to be {expected_value}",
                        )
                    for attr_name in test_case.get("unexpected_attrs", []):
                        self.assertIsNone(
                            span.attributes.get(attr_name),
                            f"Expected {attr_name} to not be present",
                        )
                    HTTPXClientInstrumentor().uninstrument_client(client)

        def test_response_header_capture(self):
            test_cases = [
                {
                    "name": "single_header",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Response-Header",
                    },
                    "response_headers": {"X-Response-Header": "response-value"},
                    "expected_attrs": {
                        "http.response.header.x_response_header": ("response-value",),
                    },
                },
                {
                    "name": "multiple_headers",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Response-One,X-Response-Two",
                    },
                    "response_headers": {
                        "X-Response-One": "value1",
                        "X-Response-Two": "value2",
                    },
                    "expected_attrs": {
                        "http.response.header.x_response_one": ("value1",),
                        "http.response.header.x_response_two": ("value2",),
                    },
                },
                {
                    "name": "regex_pattern",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Custom-.*",
                    },
                    "response_headers": {
                        "X-Custom-First": "first",
                        "X-Custom-Second": "second",
                        "Content-Type": "text/plain",
                    },
                    "expected_attrs": {
                        "http.response.header.x_custom_first": ("first",),
                        "http.response.header.x_custom_second": ("second",),
                    },
                    "unexpected_attrs": ["http.response.header.content_type"],
                },
                {
                    "name": "wildcard_all_headers",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": ".*",
                    },
                    "response_headers": {"X-Any-Response": "any-value"},
                    "expected_attrs": {
                        "http.response.header.x_any_response": ("any-value",),
                    },
                },
            ]

            for test_case in test_cases:
                with self.subTest(name=test_case["name"]):
                    self.memory_exporter.clear()
                    respx.get(self.URL).mock(
                        httpx.Response(
                            200,
                            text="Test",
                            headers=test_case["response_headers"],
                        )
                    )

                    with mock.patch.dict("os.environ", test_case["env_vars"]):
                        client = self.create_client()
                        HTTPXClientInstrumentor().instrument_client(client)
                        self.perform_request(self.URL, client=client)

                    span = self.assert_span()
                    for attr_name, expected_value in test_case["expected_attrs"].items():
                        self.assertEqual(
                            span.attributes.get(attr_name),
                            expected_value,
                            f"Expected {attr_name} to be {expected_value}",
                        )
                    for attr_name in test_case.get("unexpected_attrs", []):
                        self.assertIsNone(
                            span.attributes.get(attr_name),
                            f"Expected {attr_name} to not be present",
                        )
                    HTTPXClientInstrumentor().uninstrument_client(client)

        def test_header_sanitization(self):
            test_cases = [
                {
                    "name": "request_header_sanitization",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "Authorization,X-Api-Key,X-Safe-Header",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": "authorization,.*api-key.*",
                    },
                    "request_headers": {
                        "Authorization": "Bearer secret",
                        "X-Api-Key": "secret-key",
                        "X-Safe-Header": "safe-value",
                    },
                    "response_headers": {},
                    "expected_attrs": {
                        "http.request.header.authorization": ("[REDACTED]",),
                        "http.request.header.x_api_key": ("[REDACTED]",),
                        "http.request.header.x_safe_header": ("safe-value",),
                    },
                },
                {
                    "name": "response_header_sanitization",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Secret-Token,X-Normal-Header",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": ".*secret.*",
                    },
                    "request_headers": {},
                    "response_headers": {
                        "X-Secret-Token": "secret-value",
                        "X-Normal-Header": "normal-value",
                    },
                    "expected_attrs": {
                        "http.response.header.x_secret_token": ("[REDACTED]",),
                        "http.response.header.x_normal_header": ("normal-value",),
                    },
                },
                {
                    "name": "both_request_and_response_sanitization",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Secret-Request",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Secret-Response",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": ".*secret.*",
                    },
                    "request_headers": {"X-Secret-Request": "req-secret"},
                    "response_headers": {"X-Secret-Response": "resp-secret"},
                    "expected_attrs": {
                        "http.request.header.x_secret_request": ("[REDACTED]",),
                        "http.response.header.x_secret_response": ("[REDACTED]",),
                    },
                },
            ]

            for test_case in test_cases:
                with self.subTest(name=test_case["name"]):
                    self.memory_exporter.clear()
                    respx.get(self.URL).mock(
                        httpx.Response(
                            200,
                            text="Test",
                            headers=test_case.get("response_headers") or {},
                        )
                    )

                    with mock.patch.dict("os.environ", test_case["env_vars"]):
                        client = self.create_client()
                        HTTPXClientInstrumentor().instrument_client(client)
                        self.perform_request(
                            self.URL,
                            headers=test_case.get("request_headers") or None,
                            client=client,
                        )

                    span = self.assert_span()
                    for attr_name, expected_value in test_case["expected_attrs"].items():
                        self.assertEqual(
                            span.attributes.get(attr_name),
                            expected_value,
                            f"Expected {attr_name} to be {expected_value}",
                        )
                    HTTPXClientInstrumentor().uninstrument_client(client)

        def test_no_headers_captured_when_not_configured(self):
            respx.get(self.URL).mock(
                httpx.Response(
                    200,
                    text="Test",
                    headers={"X-Custom-Response": "value"},
                )
            )

            client = self.create_client()
            HTTPXClientInstrumentor().instrument_client(client)
            self.perform_request(
                self.URL,
                headers={"X-Custom-Request": "value"},
                client=client,
            )

            span = self.assert_span()
            self.assertIsNone(span.attributes.get("http.request.header.x_custom_request"))
            self.assertIsNone(span.attributes.get("http.response.header.x_custom_response"))
            HTTPXClientInstrumentor().uninstrument_client(client)

        def test_both_request_and_response_headers_captured(self):
            """Test capturing both request and response headers simultaneously."""
            respx.get(self.URL).mock(
                httpx.Response(
                    200,
                    text="Test",
                    headers={"X-Response-Id": "response-123"},
                )
            )

            with mock.patch.dict(
                "os.environ",
                {
                    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Request-Id",
                    "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Response-Id",
                },
            ):
                client = self.create_client()
                HTTPXClientInstrumentor().instrument_client(client)
                self.perform_request(
                    self.URL,
                    headers={"X-Request-Id": "req-456"},
                    client=client,
                )

            span = self.assert_span()
            self.assertEqual(
                span.attributes.get("http.request.header.x_request_id"),
                ("req-456",),
            )
            self.assertEqual(
                span.attributes.get("http.response.header.x_response_id"),
                ("response-123",),
            )
            HTTPXClientInstrumentor().uninstrument_client(client)

        def test_header_capture_via_transport(self):
            test_cases = [
                {
                    "name": "request_header_capture",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Transport-Request",
                    },
                    "request_headers": {"X-Transport-Request": "req-value"},
                    "response_headers": {},
                    "expected_attrs": {
                        "http.request.header.x_transport_request": ("req-value",),
                    },
                },
                {
                    "name": "response_header_capture",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Transport-Response",
                    },
                    "request_headers": {},
                    "response_headers": {"X-Transport-Response": "resp-value"},
                    "expected_attrs": {
                        "http.response.header.x_transport_response": ("resp-value",),
                    },
                },
                {
                    "name": "header_sanitization",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Secret",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Secret",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": "x-secret",
                    },
                    "request_headers": {"X-Secret": "secret-request"},
                    "response_headers": {"X-Secret": "secret-response"},
                    "expected_attrs": {
                        "http.request.header.x_secret": ("[REDACTED]",),
                        "http.response.header.x_secret": ("[REDACTED]",),
                    },
                },
            ]

            for test_case in test_cases:
                with self.subTest(name=test_case["name"]):
                    self.memory_exporter.clear()
                    respx.get(self.URL).mock(
                        httpx.Response(
                            200,
                            text="Test",
                            headers=test_case.get("response_headers") or {},
                        )
                    )

                    with mock.patch.dict("os.environ", test_case["env_vars"]):
                        transport = self.create_transport()
                        client = self.create_client(transport)
                        self.perform_request(
                            self.URL,
                            headers=test_case.get("request_headers") or None,
                            client=client,
                        )

                    span = self.assert_span()
                    for attr_name, expected_value in test_case["expected_attrs"].items():
                        self.assertEqual(
                            span.attributes.get(attr_name),
                            expected_value,
                            f"Expected {attr_name} to be {expected_value}",
                        )

    @mock.patch.dict("os.environ", {"NO_PROXY": ""}, clear=True)
    class BaseInstrumentorTest(BaseTest, metaclass=abc.ABCMeta):
        @abc.abstractmethod
        def create_client(
            self,
            transport: SyncOpenTelemetryTransport | AsyncOpenTelemetryTransport | None = None,
            **kwargs,
        ):
            pass

        @abc.abstractmethod
        def create_proxy_transport(self, url: str):
            pass

        @abc.abstractmethod
        def get_transport_handler(self, transport):
            pass

        def setUp(self):
            super().setUp()
            self.client = self.create_client()
            HTTPXClientInstrumentor().instrument_client(self.client)

        def tearDown(self):
            # TODO: uninstrument() is required in order to avoid leaks for instrumentations
            # but we should audit the single tests and fix any missing uninstrumentation
            HTTPXClientInstrumentor().uninstrument()

        def create_proxy_mounts(self):
            return {
                "http://": self.create_proxy_transport("http://localhost:8080"),
                "https://": self.create_proxy_transport("http://localhost:8080"),
            }

        def assert_proxy_mounts(self, mounts, num_mounts, transport_type=None):
            self.assertEqual(len(mounts), num_mounts)
            for transport in mounts:
                with self.subTest(transport):
                    if transport is None:
                        continue
                    if transport_type:
                        self.assertIsInstance(
                            transport,
                            transport_type,
                        )
                    else:
                        handler = self.get_transport_handler(transport)
                        self.assertTrue(isinstance(handler, BaseObjectProxy) and handler.__wrapped__)

        def test_custom_tracer_provider(self):
            resource = resources.Resource.create({})
            result = self.create_tracer_provider(resource=resource)
            tracer_provider, exporter = result

            HTTPXClientInstrumentor().instrument(tracer_provider=tracer_provider)
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span(exporter=exporter)
            self.assertIs(span.resource, resource)

        def test_response_hook(self):
            response_hook_key = (
                "async_response_hook" if inspect.iscoroutinefunction(self.response_hook) else "response_hook"
            )
            response_hook_kwargs = {response_hook_key: self.response_hook}
            HTTPXClientInstrumentor().instrument(
                tracer_provider=self.tracer_provider,
                **response_hook_kwargs,
            )
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_URL: self.URL,
                    HTTP_STATUS_CODE: 200,
                    HTTP_RESPONSE_BODY: "Hello!",
                },
            )

        def test_response_hook_sync_async_kwargs(self):
            HTTPXClientInstrumentor().instrument(
                tracer_provider=self.tracer_provider,
                response_hook=_response_hook,
                async_response_hook=_async_response_hook,
            )
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(
                dict(span.attributes),
                {
                    HTTP_METHOD: "GET",
                    HTTP_URL: self.URL,
                    HTTP_STATUS_CODE: 200,
                    HTTP_RESPONSE_BODY: "Hello!",
                },
            )

        def test_request_hook(self):
            request_hook_key = (
                "async_request_hook" if inspect.iscoroutinefunction(self.request_hook) else "request_hook"
            )
            request_hook_kwargs = {request_hook_key: self.request_hook}
            HTTPXClientInstrumentor().instrument(
                tracer_provider=self.tracer_provider,
                **request_hook_kwargs,
            )
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(span.name, "GET" + self.URL)

        def test_request_hook_sync_async_kwargs(self):
            HTTPXClientInstrumentor().instrument(
                tracer_provider=self.tracer_provider,
                request_hook=_request_hook,
                async_request_hook=_async_request_hook,
            )
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(span.name, "GET" + self.URL)

        def test_request_hook_no_span_update(self):
            HTTPXClientInstrumentor().instrument(
                tracer_provider=self.tracer_provider,
                request_hook=self.no_update_request_hook,
            )
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            span = self.assert_span()
            self.assertEqual(span.name, "GET")

        def test_not_recording(self):
            with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
                HTTPXClientInstrumentor().instrument(tracer_provider=trace.NoOpTracerProvider())
                client = self.create_client()

                mock_span.is_recording.return_value = False
                result = self.perform_request(self.URL, client=client)

                self.assertEqual(result.text, "Hello!")
                self.assert_span(None, 0)
                self.assertFalse(mock_span.is_recording())
                self.assertTrue(mock_span.is_recording.called)
                self.assertFalse(mock_span.set_attribute.called)
                self.assertFalse(mock_span.set_status.called)

        @respx.mock
        def test_metrics_have_error_type_with_disabled_tracing_new_semconv(
            self,
        ) -> None:
            respx.get(self.URL).mock(side_effect=httpx.TimeoutException)
            with mock.patch("opentelemetry.trace.INVALID_SPAN") as mock_span:
                HTTPXClientInstrumentor().instrument(tracer_provider=trace.NoOpTracerProvider())
                client = self.create_client()
                mock_span.is_recording.return_value = False
                with self.assertRaises(httpx.TimeoutException):
                    self.perform_request(self.URL, client=client)

            metrics = self.assert_metrics(num_metrics=1)
            self.assertEqual(
                metrics[0].data.data_points[0].attributes.get(ERROR_TYPE),
                "TimeoutException",
            )

        def test_suppress_instrumentation_new_client(self):
            HTTPXClientInstrumentor().instrument()
            with suppress_http_instrumentation():
                client = self.create_client()
                result = self.perform_request(self.URL, client=client)
                self.assertEqual(result.text, "Hello!")

            self.assert_span(num_spans=0)

        def test_instrument_client_called_on_the_instance(self):
            client = self.create_client()
            HTTPXClientInstrumentor().instrument_client(client)
            result = self.perform_request(self.URL, client=client)
            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=1)

        def test_instrument_client_called_on_the_class(self):
            client = self.create_client()
            HTTPXClientInstrumentor.instrument_client(client)
            result = self.perform_request(self.URL, client=client)
            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=1)

        def test_instrumentation_without_client(self):
            HTTPXClientInstrumentor().instrument()
            results = [
                httpx.get(self.URL),
                httpx.request("GET", self.URL),
            ]
            with httpx.stream("GET", self.URL) as stream:
                stream.read()
                results.append(stream)

            spans = self.assert_span(num_spans=len(results))
            for idx, res in enumerate(results):
                with self.subTest(idx=idx, res=res):
                    self.assertEqual(res.text, "Hello!")
                    self.assertEqual(
                        spans[idx].attributes[HTTP_URL],
                        self.URL,
                    )

        def test_uninstrument(self):
            HTTPXClientInstrumentor().instrument()
            HTTPXClientInstrumentor().uninstrument()
            client = self.create_client()
            result = self.perform_request(self.URL, client=client)
            result_no_client = httpx.get(self.URL)
            self.assertEqual(result.text, "Hello!")
            self.assertEqual(result_no_client.text, "Hello!")
            self.assert_span(num_spans=0)

        def test_uninstrument_client(self):
            HTTPXClientInstrumentor().uninstrument_client(self.client)

            result = self.perform_request(self.URL)

            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=0)

        def test_uninstrument_new_client(self):
            HTTPXClientInstrumentor().instrument()
            client1 = self.create_client()
            HTTPXClientInstrumentor().uninstrument_client(client1)

            result = self.perform_request(self.URL, client=client1)
            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=0)

            # Test that other clients as well as instance client is still
            # instrumented
            client2 = self.create_client()
            result = self.perform_request(self.URL, client=client2)
            self.assertEqual(result.text, "Hello!")
            self.assert_span()

            self.memory_exporter.clear()

            result = self.perform_request(self.URL)
            self.assertEqual(result.text, "Hello!")
            self.assert_span()

        @mock.patch.dict("os.environ", {"NO_PROXY": "http://mock/status/200"}, clear=True)
        def test_instrument_with_no_proxy(self):
            proxy_mounts = self.create_proxy_mounts()
            HTTPXClientInstrumentor().instrument()
            client = self.create_client(mounts=proxy_mounts)
            result = self.perform_request(self.URL, client=client)
            self.assert_span(num_spans=1)
            self.assertEqual(result.text, "Hello!")
            self.assert_proxy_mounts(
                client._mounts.values(),
                3,
            )

        def test_instrument_proxy(self):
            proxy_mounts = self.create_proxy_mounts()
            HTTPXClientInstrumentor().instrument()
            client = self.create_client(mounts=proxy_mounts)
            self.perform_request(self.URL, client=client)
            self.assert_span(num_spans=1)
            self.assert_proxy_mounts(
                client._mounts.values(),
                2,
            )

        @mock.patch.dict("os.environ", {"NO_PROXY": "http://mock/status/200"}, clear=True)
        def test_instrument_client_with_no_proxy(self):
            proxy_mounts = self.create_proxy_mounts()
            client = self.create_client(mounts=proxy_mounts)
            self.assert_proxy_mounts(
                client._mounts.values(),
                3,
                (httpx.HTTPTransport, httpx.AsyncHTTPTransport),
            )
            HTTPXClientInstrumentor.instrument_client(client)
            result = self.perform_request(self.URL, client=client)
            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=1)
            self.assert_proxy_mounts(
                client._mounts.values(),
                3,
            )
            HTTPXClientInstrumentor.uninstrument_client(client)

        def test_instrument_client_with_proxy(self):
            proxy_mounts = self.create_proxy_mounts()
            client = self.create_client(mounts=proxy_mounts)
            self.assert_proxy_mounts(
                client._mounts.values(),
                2,
                (httpx.HTTPTransport, httpx.AsyncHTTPTransport),
            )
            HTTPXClientInstrumentor().instrument_client(client)
            result = self.perform_request(self.URL, client=client)
            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=1)
            self.assert_proxy_mounts(
                client._mounts.values(),
                2,
            )
            HTTPXClientInstrumentor().uninstrument_client(client)

        def test_uninstrument_client_with_proxy(self):
            proxy_mounts = self.create_proxy_mounts()
            HTTPXClientInstrumentor().instrument()
            client = self.create_client(mounts=proxy_mounts)
            self.assert_proxy_mounts(
                client._mounts.values(),
                2,
            )

            HTTPXClientInstrumentor().uninstrument_client(client)
            result = self.perform_request(self.URL, client=client)

            self.assertEqual(result.text, "Hello!")
            self.assert_span(num_spans=0)
            self.assert_proxy_mounts(
                client._mounts.values(),
                2,
                (httpx.HTTPTransport, httpx.AsyncHTTPTransport),
            )
            # Test that other clients as well as instance client is still
            # instrumented
            client2 = self.create_client()
            result = self.perform_request(self.URL, client=client2)
            self.assertEqual(result.text, "Hello!")
            self.assert_span()

            self.memory_exporter.clear()

            result = self.perform_request(self.URL)
            self.assertEqual(result.text, "Hello!")
            self.assert_span()

        def test_ignores_excluded_urls(self):
            for env_var in (
                "OTEL_PYTHON_HTTPX_EXCLUDED_URLS",
                "OTEL_PYTHON_EXCLUDED_URLS",
            ):
                with self.subTest(env_var=env_var):
                    client = self.create_client()
                    with mock.patch.dict("os.environ", {env_var: self.URL}, clear=True):
                        HTTPXClientInstrumentor().instrument_client(client=client)
                        self.perform_request(self.URL, client=client)
                    self.assert_span(num_spans=0)
                    self.assert_metrics(num_metrics=0)
                    HTTPXClientInstrumentor().uninstrument_client(client)

        def test_header_capture_with_instrument(self):
            test_cases = [
                {
                    "name": "request_header_capture",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Request",
                    },
                    "request_headers": {"X-Request": "req-value"},
                    "response_headers": {},
                    "expected_attrs": {
                        "http.request.header.x_request": ("req-value",),
                    },
                },
                {
                    "name": "response_header_capture",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Response",
                    },
                    "request_headers": {},
                    "response_headers": {"X-Response": "resp-value"},
                    "expected_attrs": {
                        "http.response.header.x_response": ("resp-value",),
                    },
                },
                {
                    "name": "header_capture_and_sanitization",
                    "env_vars": {
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST": "X-Public-Request,X-Secret-Request",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE": "X-Public-Response,X-Secret-Response",
                        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS": ".*secret.*",
                    },
                    "request_headers": {
                        "X-Public-Request": "public-req",
                        "X-Secret-Request": "secret-req",
                    },
                    "response_headers": {
                        "X-Public-Response": "public-resp",
                        "X-Secret-Response": "secret-resp",
                    },
                    "expected_attrs": {
                        "http.request.header.x_public_request": ("public-req",),
                        "http.request.header.x_secret_request": ("[REDACTED]",),
                        "http.response.header.x_public_response": ("public-resp",),
                        "http.response.header.x_secret_response": ("[REDACTED]",),
                    },
                },
            ]

            for test_case in test_cases:
                with self.subTest(name=test_case["name"]):
                    self.memory_exporter.clear()
                    HTTPXClientInstrumentor().uninstrument()

                    respx.get(self.URL).mock(
                        httpx.Response(
                            200,
                            text="Test",
                            headers=test_case.get("response_headers") or {},
                        )
                    )

                    with mock.patch.dict("os.environ", test_case["env_vars"]):
                        HTTPXClientInstrumentor().instrument()
                        client = self.create_client()
                        self.perform_request(
                            self.URL,
                            headers=test_case.get("request_headers") or None,
                            client=client,
                        )

                    span = self.assert_span()
                    for attr_name, expected_value in test_case["expected_attrs"].items():
                        self.assertEqual(
                            span.attributes.get(attr_name),
                            expected_value,
                            f"Expected {attr_name} to be {expected_value}",
                        )


class TestSyncIntegration(BaseTestCases.BaseManualTest):
    def setUp(self):
        super().setUp()
        self.transport = self.create_transport()
        self.client = self.create_client(self.transport)

    def tearDown(self):
        super().tearDown()
        self.client.close()

    def create_transport(
        self,
        tracer_provider: typing.Optional["TracerProvider"] = None,
        meter_provider: typing.Optional["MeterProvider"] = None,
        request_hook: typing.Optional["RequestHook"] = None,
        response_hook: typing.Optional["ResponseHook"] = None,
        **kwargs,
    ):
        transport = httpx.HTTPTransport(**kwargs)
        telemetry_transport = SyncOpenTelemetryTransport(
            transport,
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            request_hook=request_hook,
            response_hook=response_hook,
        )
        return telemetry_transport

    def create_client(
        self,
        transport: SyncOpenTelemetryTransport | None = None,
        **kwargs,
    ):
        return httpx.Client(transport=transport, **kwargs)

    def perform_request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] = None,
        client: httpx.Client | httpx.AsyncClient | None = None,
    ):
        if client is None:
            return self.client.request(method, url, headers=headers)
        return client.request(method, url, headers=headers)

    def test_basic(self):
        self.perform_request(self.URL)
        self.assert_span(num_spans=1)
        self.assert_metrics(num_metrics=1)

    def test_remove_sensitive_params(self):
        new_url = "http://username:password@mock/status/200?sig=secret"
        self.perform_request(new_url)
        span = self.assert_span()

        actual_url = span.attributes[HTTP_URL]

        if "@" in actual_url:
            # If credentials are present, they must be redacted
            self.assertEqual(
                span.attributes[HTTP_URL],
                "http://REDACTED:REDACTED@mock/status/200?sig=REDACTED",
            )
        else:
            # If credentials are removed completely, the query string should still be redacted
            self.assertIn(
                "http://mock/status/200?sig=REDACTED",
                actual_url,
                f"Basic URL structure is incorrect: {actual_url}",
            )


class TestAsyncIntegration(BaseTestCases.BaseManualTest):
    response_hook = staticmethod(_async_response_hook)
    request_hook = staticmethod(_async_request_hook)
    no_update_request_hook = staticmethod(_async_no_update_request_hook)

    def setUp(self):
        super().setUp()
        self.transport = self.create_transport()
        self.client = self.create_client(self.transport)

    def create_transport(
        self,
        tracer_provider: typing.Optional["TracerProvider"] = None,
        meter_provider: typing.Optional["MeterProvider"] = None,
        request_hook: typing.Optional["AsyncRequestHook"] = None,
        response_hook: typing.Optional["AsyncResponseHook"] = None,
        **kwargs,
    ):
        transport = httpx.AsyncHTTPTransport(**kwargs)
        telemetry_transport = AsyncOpenTelemetryTransport(
            transport,
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
            request_hook=request_hook,
            response_hook=response_hook,
        )
        return telemetry_transport

    def create_client(
        self,
        transport: AsyncOpenTelemetryTransport | None = None,
        **kwargs,
    ):
        return httpx.AsyncClient(transport=transport, **kwargs)

    def perform_request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] = None,
        client: httpx.Client | httpx.AsyncClient | None = None,
    ):
        async def _perform_request():
            nonlocal client
            nonlocal method
            if client is None:
                client = self.client
            async with client as _client:
                return await _client.request(method, url, headers=headers)

        return _async_call(_perform_request())

    def test_basic_multiple(self):
        # We need to create separate clients because in httpx >= 0.19,
        # closing the client after "with" means the second http call fails
        self.perform_request(self.URL, client=self.create_client(self.transport))
        self.perform_request(self.URL, client=self.create_client(self.transport))
        self.assert_span(num_spans=2)
        self.assert_metrics(num_metrics=1)

    def test_remove_sensitive_params(self):
        new_url = "http://username:password@mock/status/200?Signature=secret"
        self.perform_request(new_url)
        span = self.assert_span()

        actual_url = span.attributes[HTTP_URL]

        if "@" in actual_url:
            self.assertEqual(
                span.attributes[HTTP_URL],
                "http://REDACTED:REDACTED@mock/status/200?Signature=REDACTED",
            )
        else:
            self.assertIn(
                "http://mock/status/200?Signature=REDACTED",
                actual_url,
                f"If credentials are removed, the query string still should be redacted {actual_url}",
            )


class TestSyncInstrumentationIntegration(BaseTestCases.BaseInstrumentorTest):
    def create_client(
        self,
        transport: SyncOpenTelemetryTransport | None = None,
        **kwargs,
    ):
        return httpx.Client(**kwargs)

    def perform_request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] = None,
        client: httpx.Client | httpx.AsyncClient | None = None,
    ):
        if client is None:
            return self.client.request(method, url, headers=headers)
        return client.request(method, url, headers=headers)

    def create_proxy_transport(self, url):
        return httpx.HTTPTransport(proxy=httpx.Proxy(url))

    def get_transport_handler(self, transport):
        return getattr(transport, "handle_request", None)

    def test_can_instrument_subclassed_client(self):
        class CustomClient(httpx.Client):
            pass

        client = CustomClient()
        self.assertFalse(isinstance(client._transport.handle_request, BaseObjectProxy))

        HTTPXClientInstrumentor().instrument()

        self.assertTrue(isinstance(client._transport.handle_request, BaseObjectProxy))


class TestAsyncInstrumentationIntegration(BaseTestCases.BaseInstrumentorTest):
    response_hook = staticmethod(_async_response_hook)
    request_hook = staticmethod(_async_request_hook)
    no_update_request_hook = staticmethod(_async_no_update_request_hook)

    def setUp(self):
        super().setUp()
        self.client2 = self.create_client()
        HTTPXClientInstrumentor().instrument_client(self.client2)

    def create_client(
        self,
        transport: AsyncOpenTelemetryTransport | None = None,
        **kwargs,
    ):
        return httpx.AsyncClient(**kwargs)

    def perform_request(
        self,
        url: str,
        method: str = "GET",
        headers: dict[str, str] = None,
        client: httpx.Client | httpx.AsyncClient | None = None,
    ):
        async def _perform_request():
            nonlocal client
            nonlocal method
            if client is None:
                client = self.client
            async with client as _client:
                return await _client.request(method, url, headers=headers)

        return _async_call(_perform_request())

    def create_proxy_transport(self, url):
        return httpx.AsyncHTTPTransport(proxy=httpx.Proxy(url))

    def get_transport_handler(self, transport):
        return getattr(transport, "handle_async_request", None)

    def test_basic_multiple(self):
        # We need to create separate clients because in httpx >= 0.19,
        # closing the client after "with" means the second http call fails
        self.perform_request(self.URL, client=self.client)
        self.perform_request(self.URL, client=self.client2)
        self.assert_span(num_spans=2)
        self.assert_metrics(num_metrics=1)

    def test_async_response_hook_does_nothing_if_not_coroutine(self):
        HTTPXClientInstrumentor().instrument(
            tracer_provider=self.tracer_provider,
            async_response_hook=_response_hook,
        )
        client = self.create_client()
        result = self.perform_request(self.URL, client=client)

        self.assertEqual(result.text, "Hello!")
        span = self.assert_span()
        self.assertEqual(
            dict(span.attributes),
            {
                HTTP_METHOD: "GET",
                HTTP_URL: self.URL,
                HTTP_STATUS_CODE: 200,
            },
        )

    def test_async_request_hook_does_nothing_if_not_coroutine(self):
        HTTPXClientInstrumentor().instrument(
            tracer_provider=self.tracer_provider,
            async_request_hook=_request_hook,
        )
        client = self.create_client()
        result = self.perform_request(self.URL, client=client)

        self.assertEqual(result.text, "Hello!")
        span = self.assert_span()
        self.assertEqual(span.name, "GET")

    def test_can_instrument_subclassed_async_client(self):
        class CustomAsyncClient(httpx.AsyncClient):
            pass

        client = CustomAsyncClient()
        self.assertFalse(isinstance(client._transport.handle_async_request, BaseObjectProxy))

        HTTPXClientInstrumentor().instrument()

        self.assertTrue(isinstance(client._transport.handle_async_request, BaseObjectProxy))


class TestRawURLTupleAttributes(unittest.TestCase):
    """httpx < 0.20 passes raw URL tuples to the transport layer."""

    def _apply_attributes(self, url_tuple):
        module = opentelemetry.instrumentation.httpx._httpx_module
        try:
            module.URL(url_tuple)
        except TypeError:
            self.skipTest("this httpx version does not accept raw URL tuples")
        span_attributes = {}
        metric_attributes = {}
        _apply_request_client_attributes_to_span(
            span_attributes,
            metric_attributes,
            url_tuple,
            "GET",
            _StabilityMode.DEFAULT,
            module,
        )
        return span_attributes

    def test_ipv6_host_is_bracketed(self):
        span_attributes = self._apply_attributes((b"http", b"::1", 8080, b"/foo"))
        self.assertEqual(span_attributes[HTTP_URL], "http://[::1]:8080/foo")

    def test_port_zero_is_kept(self):
        span_attributes = self._apply_attributes((b"http", b"example.com", 0, b"/"))
        self.assertEqual(span_attributes[HTTP_URL], "http://example.com:0/")
