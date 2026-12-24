# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0


import asyncio
import platform
from collections.abc import Callable
from timeit import default_timer
from unittest.mock import patch

import tornado.testing
import tornado.websocket
from tornado.httpclient import HTTPClientError, HTTPRequest, HTTPResponse
from tornado.testing import AsyncHTTPTestCase

from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.tornado import TornadoInstrumentor
from opentelemetry.sdk.metrics.export import HistogramDataPoint
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_HOST,
    HTTP_METHOD,
    HTTP_ROUTE,
    HTTP_SCHEME,
    HTTP_STATUS_CODE,
    HTTP_TARGET,
    HTTP_URL,
    HTTP_USER_AGENT,
)
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
)
from opentelemetry.semconv.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv.attributes.url_attributes import (
    URL_FULL,
    URL_PATH,
    URL_QUERY,
    URL_SCHEME,
)
from opentelemetry.semconv.attributes.user_agent_attributes import (
    USER_AGENT_ORIGINAL,
)
from opentelemetry.semconv.metrics.http_metrics import HTTP_CLIENT_REQUEST_DURATION
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind

from .test_instrumentation import (  # pylint: disable=no-name-in-module,import-error
    TornadoTest,
)
from .tornado_test_app import RaiseAfterPartialFlushHandler, make_app

NEW_SERVER_METRICS = (
    "http.server.request.duration",
    "http.server.request.body.size",
    "http.server.response.body.size",
)
SCOPE = "opentelemetry.instrumentation.tornado"


class TestTornadoMetricsInstrumentation(TornadoTest):
    # Return Sequence with one histogram
    def create_histogram_data_points(self, sum_data_point, attributes):
        return [self.create_histogram_data_point(sum_data_point, 1, sum_data_point, sum_data_point, attributes)]

    def test_basic_metrics(self):
        start_time = default_timer()
        response = self.fetch("/")
        client_duration_estimated = (default_timer() - start_time) * 1000

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertEqual(len(metrics), 7)

        (
            client_duration,
            client_request_size,
            client_response_size,
        ) = metrics[:3]

        (
            server_active_request,
            server_duration,
            server_request_size,
            server_response_size,
        ) = metrics[3:]

        self.assertEqual(server_active_request.name, "http.server.active_requests")
        self.assert_metric_expected(
            server_active_request,
            [
                self.create_number_data_point(
                    0,
                    attributes={
                        "http.method": "GET",
                        "http.flavor": "HTTP/1.1",
                        "http.scheme": "http",
                        "http.target": "/",
                        "http.host": response.request.headers["host"],
                    },
                ),
            ],
        )

        self.assertEqual(server_duration.name, "http.server.duration")
        self.assert_metric_expected(
            server_duration,
            self.create_histogram_data_points(
                client_duration_estimated,
                attributes={
                    "http.method": "GET",
                    "http.flavor": "HTTP/1.1",
                    "http.scheme": "http",
                    "http.target": "/",
                    "http.host": response.request.headers["host"],
                    "http.status_code": response.code,
                },
            ),
            est_value_delta=200,
        )

        self.assertEqual(server_request_size.name, "http.server.request.size")
        self.assert_metric_expected(
            server_request_size,
            self.create_histogram_data_points(
                0,
                attributes={
                    "http.status_code": 200,
                    "http.method": "GET",
                    "http.flavor": "HTTP/1.1",
                    "http.scheme": "http",
                    "http.target": "/",
                    "http.host": response.request.headers["host"],
                },
            ),
        )

        self.assertEqual(server_response_size.name, "http.server.response.size")
        self.assert_metric_expected(
            server_response_size,
            self.create_histogram_data_points(
                len(response.body),
                attributes={
                    "http.status_code": response.code,
                    "http.method": "GET",
                    "http.flavor": "HTTP/1.1",
                    "http.scheme": "http",
                    "http.target": "/",
                    "http.host": response.request.headers["host"],
                },
            ),
        )

        self.assertEqual(client_duration.name, "http.client.duration")
        self.assert_metric_expected(
            client_duration,
            self.create_histogram_data_points(
                client_duration_estimated,
                attributes={
                    "http.status_code": response.code,
                    "http.method": "GET",
                    "http.url": response.effective_url,
                },
            ),
            est_value_delta=200,
        )

        self.assertEqual(client_request_size.name, "http.client.request.size")
        self.assert_metric_expected(
            client_request_size,
            self.create_histogram_data_points(
                0,
                attributes={
                    "http.status_code": response.code,
                    "http.method": "GET",
                    "http.url": response.effective_url,
                },
            ),
        )

        self.assertEqual(client_response_size.name, "http.client.response.size")
        self.assert_metric_expected(
            client_response_size,
            self.create_histogram_data_points(
                len(response.body),
                attributes={
                    "http.status_code": response.code,
                    "http.method": "GET",
                    "http.url": response.effective_url,
                },
            ),
        )

    @tornado.testing.gen_test
    async def test_metrics_concurrent_requests(self):
        """
        Test that metrics can handle concurrent requests and calculate in an async-safe way.
        """
        req1 = self.http_client.fetch(self.get_url("/slow?duration=1.0"))
        req2 = self.http_client.fetch(self.get_url("/async"))
        await asyncio.gather(req1, req2)

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertEqual(len(metrics), 7)

        client_duration = metrics[0]
        server_duration = metrics[4]
        self.assertEqual(client_duration.name, "http.client.duration")
        self.assertEqual(server_duration.name, "http.server.duration")

        # Calculating duration requires tracking state via `_HANDLER_STATE_KEY`, so we want to make sure
        # duration is calculated properly per request, and doesn't affect concurrent requests.
        req1_client_duration_data_point = next(
            dp for dp in client_duration.data.data_points if "/slow" in dp.attributes.get("http.url")
        )
        req1_server_duration_data_point = next(
            dp for dp in server_duration.data.data_points if "/slow" in dp.attributes.get("http.target")
        )
        req2_client_duration_data_point = next(
            dp for dp in client_duration.data.data_points if "/async" in dp.attributes.get("http.url")
        )
        req2_server_duration_data_point = next(
            dp for dp in server_duration.data.data_points if "/async" in dp.attributes.get("http.target")
        )

        # Server and client durations should be similar (adjusting for msecs vs secs)

        # Give bigger delta for PyPy coarse timers
        def metrics_delta(delta):
            return 0.05 if platform.python_implementation() == "PyPy" else delta

        self.assertAlmostEqual(
            abs(req1_server_duration_data_point.sum / 1000.0 - req1_client_duration_data_point.sum),
            0.0,
            delta=metrics_delta(0.05),
        )
        self.assertAlmostEqual(
            abs(req2_server_duration_data_point.sum / 1000.0 - req2_client_duration_data_point.sum),
            0.0,
            delta=metrics_delta(0.05),
        )

        # Make sure duration is roughly equivalent to expected (req1/slow) should be around 1 second
        self.assertAlmostEqual(
            req1_server_duration_data_point.sum / 1000.0,
            1.0,
            delta=metrics_delta(0.1),
            msg="Should have been about 1 second",
        )
        self.assertAlmostEqual(
            req2_server_duration_data_point.sum / 1000.0,
            0.0,
            delta=metrics_delta(0.1),
            msg="Should have been really short",
        )

    def test_metric_uninstrument(self):
        self.fetch("/")
        TornadoInstrumentor().uninstrument()
        self.fetch("/")

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertEqual(len(metrics), 7)

        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)

    def test_exclude_lists(self):
        def test_excluded(path):
            self.fetch(path)

            # Verify no server metrics written (only client ones should exist)
            metrics = self.get_sorted_metrics(SCOPE)
            for metric in metrics:
                self.assertTrue("http.server" not in metric.name, metric)
            self.assertEqual(len(metrics), 3, metrics)

        test_excluded("/healthz")
        test_excluded("/ping")


class TornadoSemconvTestBase(AsyncHTTPTestCase, TestBase):
    def get_app(self):
        tracer = trace.get_tracer(__name__)
        app = make_app(tracer)
        return app

    def tearDown(self):
        TornadoInstrumentor().uninstrument()
        super().tearDown()

    @staticmethod
    def _get_server_span(spans):
        for span in spans:
            if span.kind == SpanKind.SERVER:
                return span
        return None

    @staticmethod
    def _get_client_span(spans):
        for span in spans:
            if span.kind == SpanKind.CLIENT:
                return span
        return None

    def _assert_server_metric_samples(
        self, expected_status: int, histogram_names: tuple[str, str], status_attribute: str, response_size: int
    ) -> None:
        metrics = {metric.name: metric for metric in self.get_sorted_metrics(SCOPE)}

        for name in histogram_names:
            data_points = metrics[name].data.data_points
            self.assertEqual(len(data_points), 1, name)
            self.assertEqual(data_points[0].count, 1, name)
            self.assertEqual(data_points[0].attributes[status_attribute], expected_status, name)
            self.assertIs(type(data_points[0].attributes[status_attribute]), int, name)

        self.assertEqual(metrics[histogram_names[1]].data.data_points[0].sum, response_size)
        self.assertIs(type(metrics[histogram_names[1]].data.data_points[0].sum), int)

        active_requests = metrics["http.server.active_requests"].data.data_points
        self.assertEqual(sum(data_point.value for data_point in active_requests), 0)

    def _assert_server_metrics_recorded_once(
        self, path: str, expected_status: int, histogram_names: tuple[str, str], status_attribute: str
    ) -> None:
        response = self.fetch(path)
        self.assertEqual(response.code, expected_status)
        self._assert_server_metric_samples(expected_status, histogram_names, status_attribute, len(response.body))

    def _assert_metrics_when_finish_fails(self, histogram_names: tuple[str, str], status_attribute: str) -> None:
        RaiseAfterPartialFlushHandler.on_finish_called = False
        with self.assertRaises(HTTPClientError):
            self.fetch("/raise_after_partial_flush")
        self.assertFalse(RaiseAfterPartialFlushHandler.on_finish_called)
        self._assert_server_metric_samples(200, histogram_names, status_attribute, 8)

    def _assert_metrics_on_http_error_after_flush(
        self, histogram_names: tuple[str, str], status_attribute: str
    ) -> None:
        response = self.fetch("/raise_403_after_flush")
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, b"done")
        self._assert_server_metric_samples(200, histogram_names, status_attribute, len(response.body))

    async def _assert_websocket_rejection_metrics(
        self,
        histogram_names: tuple[str, str],
        status_attribute: str,
    ) -> None:
        with self.assertRaises(HTTPClientError) as raised:
            await tornado.websocket.websocket_connect(f"ws://127.0.0.1:{self.get_http_port()}/ws_reject")
        self.assertEqual(raised.exception.code, 403)
        self._assert_server_metric_samples(403, histogram_names, status_attribute, 0)


class TestTornadoSemconvDefault(TornadoSemconvTestBase):
    HISTOGRAMS = ("http.server.duration", "http.server.response.size")
    STATUS_ATTRIBUTE: str = HTTP_STATUS_CODE

    def setUp(self):
        super().setUp()
        _OpenTelemetrySemanticConventionStability._initialized = False
        TornadoInstrumentor().instrument()

    def test_server_metrics_recorded_once_on_unhandled_exception(self):
        self._assert_server_metrics_recorded_once("/error", 500, self.HISTOGRAMS, HTTP_STATUS_CODE)

    def test_server_metrics_recorded_once_on_http_error(self):
        self._assert_server_metrics_recorded_once("/raise_403", 403, self.HISTOGRAMS, HTTP_STATUS_CODE)

    def test_server_metrics_recorded_once_on_exception_after_finish(self):
        self._assert_server_metrics_recorded_once("/raise_after_finish", 200, self.HISTOGRAMS, HTTP_STATUS_CODE)

    def test_server_metrics_when_finish_fails_after_partial_flush(self) -> None:
        self._assert_metrics_when_finish_fails(self.HISTOGRAMS, self.STATUS_ATTRIBUTE)

    def test_server_metrics_on_http_error_after_flush(self) -> None:
        self._assert_metrics_on_http_error_after_flush(self.HISTOGRAMS, self.STATUS_ATTRIBUTE)

    @tornado.testing.gen_test()
    async def test_server_metrics_on_websocket_rejection(self) -> None:
        await self._assert_websocket_rejection_metrics(self.HISTOGRAMS, self.STATUS_ATTRIBUTE)

    def test_server_span_attributes_old_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        server_span = self._get_server_span(spans)
        self.assertIsNotNone(server_span)

        # Verify old semconv attributes are present
        self.assertIn(HTTP_METHOD, server_span.attributes)
        self.assertIn(HTTP_SCHEME, server_span.attributes)
        self.assertIn(HTTP_HOST, server_span.attributes)
        self.assertIn(HTTP_TARGET, server_span.attributes)
        self.assertIn(HTTP_STATUS_CODE, server_span.attributes)
        self.assertIn(HTTP_URL, server_span.attributes)
        self.assertIn(HTTP_USER_AGENT, server_span.attributes)
        # Verify new semconv attributes are NOT present
        self.assertNotIn(HTTP_REQUEST_METHOD, server_span.attributes)
        self.assertNotIn(URL_SCHEME, server_span.attributes)
        self.assertNotIn(URL_PATH, server_span.attributes)
        self.assertNotIn(HTTP_RESPONSE_STATUS_CODE, server_span.attributes)
        self.assertNotIn(URL_FULL, server_span.attributes)
        self.assertNotIn(USER_AGENT_ORIGINAL, server_span.attributes)
        # Verify schema URL
        self.assertEqual(
            server_span.instrumentation_scope.schema_url,
            "https://opentelemetry.io/schemas/1.11.0",
        )

    def test_client_span_attributes_old_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        client_span = self._get_client_span(spans)
        self.assertIsNotNone(client_span)

        # Verify old semconv attributes are present
        self.assertIn(HTTP_METHOD, client_span.attributes)
        self.assertIn(HTTP_URL, client_span.attributes)
        self.assertIn(HTTP_STATUS_CODE, client_span.attributes)
        # Verify new semconv attributes are NOT present
        self.assertNotIn(HTTP_REQUEST_METHOD, client_span.attributes)
        self.assertNotIn(URL_FULL, client_span.attributes)
        self.assertNotIn(HTTP_RESPONSE_STATUS_CODE, client_span.attributes)
        self.assertNotIn(SERVER_ADDRESS, client_span.attributes)
        self.assertNotIn(SERVER_PORT, client_span.attributes)

    def test_server_metrics_old_semconv(self):
        """Test that server metrics use old semantic conventions by default."""
        response = self.fetch("/parametrized/hello/?foo=bar")
        self.assertEqual(response.code, 200)
        metrics = self.get_sorted_metrics(SCOPE)

        # Find old semconv metrics
        old_duration_found = False
        new_duration_found = False
        for metric in metrics:
            if not metric.name.startswith("http.server"):
                continue

            if metric.name == "http.server.duration":
                old_duration_found = True
                # Verify unit is milliseconds for old semconv
                self.assertEqual(metric.unit, "ms")
            elif metric.name == "http.server.request.duration":
                new_duration_found = True

            for data_point in metric.data.data_points:
                attributes = dict(data_point.attributes)

                self.assertIn(HTTP_TARGET, attributes)
                self.assertEqual(attributes[HTTP_TARGET], "/parametrized/{message}/")

        self.assertTrue(old_duration_found, "Old semconv metric not found")
        self.assertFalse(new_duration_found, "New semconv metric should not be present")


class TestTornadoSemconvHttpNew(TornadoSemconvTestBase):
    HISTOGRAMS = ("http.server.request.duration", "http.server.response.body.size")
    STATUS_ATTRIBUTE: str = HTTP_RESPONSE_STATUS_CODE

    def setUp(self):
        super().setUp()
        _OpenTelemetrySemanticConventionStability._initialized = False
        with patch.dict("os.environ", {OTEL_SEMCONV_STABILITY_OPT_IN: "http"}):
            TornadoInstrumentor().instrument()

    def test_client_spans_and_metrics_use_default_server_port(self) -> None:
        def respond(request: HTTPRequest, callback: Callable[[HTTPResponse], None]) -> None:
            callback(HTTPResponse(request, 200, request_time=0.1))

        cases = (
            ("http://plain.example.com/", "plain.example.com", 80),
            ("https://secure.example.com/", "secure.example.com", 443),
        )
        with patch.object(self.http_client, "fetch_impl", side_effect=respond):
            for url, _, _ in cases:
                self.fetch(url, raise_error=True)

        metrics = {metric.name: metric for metric in self.get_sorted_metrics(SCOPE)}
        points = metrics[HTTP_CLIENT_REQUEST_DURATION].data.data_points
        self.assertEqual(len(points), len(cases))
        attributes_by_host = {point.attributes[SERVER_ADDRESS]: point.attributes for point in points}
        spans_by_url = {
            span.attributes[URL_FULL]: span.attributes
            for span in self.memory_exporter.get_finished_spans()
            if span.kind == SpanKind.CLIENT
        }
        for url, host, port in cases:
            with self.subTest(url=url):
                attributes = attributes_by_host[host]
                self.assertEqual(attributes[HTTP_REQUEST_METHOD], "GET")
                self.assertEqual(attributes[HTTP_RESPONSE_STATUS_CODE], 200)
                self.assertEqual(attributes[SERVER_PORT], port)
                self.assertEqual(spans_by_url[url][SERVER_ADDRESS], host)
                self.assertEqual(spans_by_url[url][SERVER_PORT], port)

    def test_client_span_and_metric_keep_server_address_for_invalid_port(self) -> None:
        def respond(request: HTTPRequest, callback: Callable[[HTTPResponse], None]) -> None:
            callback(HTTPResponse(request, 599, request_time=0.1))

        with patch.object(self.http_client, "fetch_impl", side_effect=respond):
            self.fetch("http://example.com:65536/")

        metrics = {metric.name: metric for metric in self.get_sorted_metrics(SCOPE)}
        points = metrics[HTTP_CLIENT_REQUEST_DURATION].data.data_points
        self.assertEqual(len(points), 1)
        attributes = points[0].attributes
        self.assertEqual(attributes[SERVER_ADDRESS], "example.com")
        self.assertNotIn(SERVER_PORT, attributes)
        client_span = self._get_client_span(self.memory_exporter.get_finished_spans())
        self.assertIsNotNone(client_span)
        self.assertEqual(client_span.attributes[SERVER_ADDRESS], "example.com")
        self.assertNotIn(SERVER_PORT, client_span.attributes)

    def test_server_metrics_recorded_once_on_unhandled_exception(self):
        self._assert_server_metrics_recorded_once("/error", 500, self.HISTOGRAMS, HTTP_RESPONSE_STATUS_CODE)

    def test_server_metrics_recorded_once_on_http_error(self):
        self._assert_server_metrics_recorded_once("/raise_403", 403, self.HISTOGRAMS, HTTP_RESPONSE_STATUS_CODE)

    def test_server_metrics_recorded_once_on_exception_after_finish(self):
        self._assert_server_metrics_recorded_once(
            "/raise_after_finish", 200, self.HISTOGRAMS, HTTP_RESPONSE_STATUS_CODE
        )

    def test_server_metrics_when_finish_fails_after_partial_flush(self) -> None:
        self._assert_metrics_when_finish_fails(self.HISTOGRAMS, self.STATUS_ATTRIBUTE)

    def test_server_metrics_on_http_error_after_flush(self) -> None:
        self._assert_metrics_on_http_error_after_flush(self.HISTOGRAMS, self.STATUS_ATTRIBUTE)

    @tornado.testing.gen_test()
    async def test_server_metrics_on_websocket_rejection(self) -> None:
        await self._assert_websocket_rejection_metrics(self.HISTOGRAMS, self.STATUS_ATTRIBUTE)

    def test_server_span_attributes_new_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        server_span = self._get_server_span(spans)
        self.assertIsNotNone(server_span)

        # Verify new semconv attributes are present
        self.assertIn(HTTP_REQUEST_METHOD, server_span.attributes)
        self.assertIn(URL_SCHEME, server_span.attributes)
        self.assertIn(HTTP_RESPONSE_STATUS_CODE, server_span.attributes)
        self.assertIn(URL_FULL, server_span.attributes)
        self.assertIn(USER_AGENT_ORIGINAL, server_span.attributes)
        self.assertIn(URL_PATH, server_span.attributes)
        # URL_QUERY should not be present for requests without query strings
        self.assertNotIn(URL_QUERY, server_span.attributes)
        # Verify old semconv attributes are NOT present
        self.assertNotIn(HTTP_METHOD, server_span.attributes)
        self.assertNotIn(HTTP_SCHEME, server_span.attributes)
        self.assertNotIn(HTTP_TARGET, server_span.attributes)
        self.assertNotIn(HTTP_STATUS_CODE, server_span.attributes)
        self.assertNotIn(HTTP_URL, server_span.attributes)
        self.assertNotIn(HTTP_USER_AGENT, server_span.attributes)
        # Verify schema URL
        self.assertEqual(
            server_span.instrumentation_scope.schema_url,
            "https://opentelemetry.io/schemas/1.21.0",
        )

    def test_client_span_attributes_new_semconv(self):
        """Test that client spans use new semantic conventions in http mode."""
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        client_span = self._get_client_span(spans)
        self.assertIsNotNone(client_span)

        # Verify new semconv attributes are present
        self.assertIn(HTTP_REQUEST_METHOD, client_span.attributes)
        self.assertIn(URL_FULL, client_span.attributes)
        self.assertIn(HTTP_RESPONSE_STATUS_CODE, client_span.attributes)
        self.assertEqual(client_span.attributes[SERVER_ADDRESS], "127.0.0.1")
        self.assertEqual(client_span.attributes[SERVER_PORT], self.get_http_port())
        self.assertIs(type(client_span.attributes[SERVER_PORT]), int)
        # Verify old semconv attributes are NOT present
        self.assertNotIn(HTTP_METHOD, client_span.attributes)
        self.assertNotIn(HTTP_URL, client_span.attributes)
        self.assertNotIn(HTTP_STATUS_CODE, client_span.attributes)

    @tornado.testing.gen_test()
    async def test_client_span_endpoint_attributes_on_http_error(self) -> None:
        with self.assertRaises(HTTPClientError) as error:
            await self.http_client.fetch(self.get_url("/raise_403"))

        self.assertEqual(error.exception.code, 403)
        client_span = self._get_client_span(self.memory_exporter.get_finished_spans())
        self.assertIsNotNone(client_span)
        self.assertEqual(client_span.attributes[HTTP_RESPONSE_STATUS_CODE], 403)
        self.assertEqual(client_span.attributes[SERVER_ADDRESS], "127.0.0.1")
        self.assertEqual(client_span.attributes[SERVER_PORT], self.get_http_port())
        self.assertIs(type(client_span.attributes[SERVER_PORT]), int)

    def test_server_metrics_new_semconv(self):
        """Test that server metrics use new semantic conventions in http mode."""
        response = self.fetch("/parametrized/hello/?foo=bar")
        self.assertEqual(response.code, 200)
        metrics = self.get_sorted_metrics(SCOPE)

        # Find new semconv metrics
        old_duration_found = False
        new_duration_found = False
        for metric in metrics:
            if not metric.name.startswith("http.server"):
                continue

            if metric.name == "http.server.duration":
                old_duration_found = True
            elif metric.name == "http.server.request.duration":
                new_duration_found = True
                # Verify unit is seconds for new semconv
                self.assertEqual(metric.unit, "s")

            for data_point in metric.data.data_points:
                attributes = dict(data_point.attributes)
                self.assertNotIn(URL_QUERY, attributes)
                self.assertNotIn(URL_PATH, attributes)

                if metric.name in NEW_SERVER_METRICS:
                    self.assertIn(HTTP_ROUTE, attributes)
                    self.assertEqual(attributes[HTTP_ROUTE], "/parametrized/{message}/")

        self.assertFalse(old_duration_found, "Old semconv metric should not be present")
        self.assertTrue(new_duration_found, "New semconv metric not found")

    def test_server_active_requests_unit_new_semconv(self):
        """http.server.active_requests must use the semconv unit {request}."""
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        metrics = self.get_sorted_metrics(SCOPE)

        active_requests = [metric for metric in metrics if metric.name == "http.server.active_requests"]
        self.assertEqual(len(active_requests), 1)
        self.assertEqual(active_requests[0].unit, "{request}")

    def test_url_query_attribute_new_semconv(self):
        """Test that URL_QUERY is set when request has query string."""
        response = self.fetch("/?foo=bar&baz=qux")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        server_span = self._get_server_span(spans)
        self.assertIsNotNone(server_span)

        # Verify URL_QUERY is present when there's a query string
        self.assertIn(URL_QUERY, server_span.attributes)
        self.assertEqual(server_span.attributes[URL_QUERY], "foo=bar&baz=qux")
        # Verify URL_PATH is also present
        self.assertIn(URL_PATH, server_span.attributes)
        self.assertEqual(server_span.attributes[URL_PATH], "/")


class TestTornadoSemconvHttpDup(TornadoSemconvTestBase):
    def setUp(self):
        super().setUp()
        _OpenTelemetrySemanticConventionStability._initialized = False
        with patch.dict("os.environ", {OTEL_SEMCONV_STABILITY_OPT_IN: "http/dup"}):
            TornadoInstrumentor().instrument()

    def test_server_span_attributes_both_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        server_span = self._get_server_span(spans)
        self.assertIsNotNone(server_span)

        # Verify old semconv attributes are present
        self.assertIn(HTTP_METHOD, server_span.attributes)
        self.assertIn(HTTP_SCHEME, server_span.attributes)
        self.assertIn(HTTP_HOST, server_span.attributes)
        self.assertIn(HTTP_TARGET, server_span.attributes)
        self.assertIn(HTTP_STATUS_CODE, server_span.attributes)
        self.assertIn(HTTP_URL, server_span.attributes)
        self.assertIn(HTTP_USER_AGENT, server_span.attributes)
        # Verify new semconv attributes are also present
        self.assertIn(HTTP_REQUEST_METHOD, server_span.attributes)
        self.assertIn(URL_SCHEME, server_span.attributes)
        self.assertIn(HTTP_RESPONSE_STATUS_CODE, server_span.attributes)
        self.assertIn(URL_FULL, server_span.attributes)
        self.assertIn(USER_AGENT_ORIGINAL, server_span.attributes)
        self.assertIn(URL_PATH, server_span.attributes)
        # URL_QUERY should not be present for requests without query strings
        self.assertNotIn(URL_QUERY, server_span.attributes)
        # Verify values match between old and new
        self.assertEqual(
            server_span.attributes[HTTP_METHOD],
            server_span.attributes[HTTP_REQUEST_METHOD],
        )
        self.assertEqual(
            server_span.attributes[HTTP_STATUS_CODE],
            server_span.attributes[HTTP_RESPONSE_STATUS_CODE],
        )
        self.assertEqual(
            server_span.attributes[HTTP_SCHEME],
            server_span.attributes[URL_SCHEME],
        )
        self.assertEqual(
            server_span.attributes[HTTP_URL],
            server_span.attributes[URL_FULL],
        )
        self.assertEqual(
            server_span.attributes[HTTP_USER_AGENT],
            server_span.attributes[USER_AGENT_ORIGINAL],
        )
        # Verify schema URL (in dup mode, schema_url should be the new one)
        self.assertEqual(
            server_span.instrumentation_scope.schema_url,
            "https://opentelemetry.io/schemas/1.21.0",
        )

    def test_client_span_attributes_both_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        client_span = self._get_client_span(spans)
        self.assertIsNotNone(client_span)

        # Verify old semconv attributes are present
        self.assertIn(HTTP_METHOD, client_span.attributes)
        self.assertIn(HTTP_URL, client_span.attributes)
        self.assertIn(HTTP_STATUS_CODE, client_span.attributes)
        # Verify new semconv attributes are also present
        self.assertIn(HTTP_REQUEST_METHOD, client_span.attributes)
        self.assertIn(URL_FULL, client_span.attributes)
        self.assertIn(HTTP_RESPONSE_STATUS_CODE, client_span.attributes)
        self.assertEqual(client_span.attributes[SERVER_ADDRESS], "127.0.0.1")
        self.assertEqual(client_span.attributes[SERVER_PORT], self.get_http_port())
        self.assertIs(type(client_span.attributes[SERVER_PORT]), int)
        # Verify values match between old and new
        self.assertEqual(
            client_span.attributes[HTTP_METHOD],
            client_span.attributes[HTTP_REQUEST_METHOD],
        )
        self.assertEqual(
            client_span.attributes[HTTP_STATUS_CODE],
            client_span.attributes[HTTP_RESPONSE_STATUS_CODE],
        )

    def test_server_metrics_both_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        metrics = self.get_sorted_metrics(SCOPE)

        # Find both old and new semconv metrics
        old_duration_found = False
        new_duration_found = False
        for metric in metrics:
            if not metric.name.startswith("http.server"):
                continue

            if metric.name == "http.server.duration":
                old_duration_found = True
                self.assertEqual(metric.unit, "ms")
            elif metric.name == "http.server.request.duration":
                new_duration_found = True
                self.assertEqual(metric.unit, "s")

            for data_point in metric.data.data_points:
                attributes = dict(data_point.attributes)
                self.assertNotIn(URL_QUERY, attributes)
                self.assertNotIn(URL_PATH, attributes)

                if metric.name in NEW_SERVER_METRICS:
                    self.assertIn(HTTP_ROUTE, attributes)
                    self.assertEqual(attributes[HTTP_ROUTE], "/")

        self.assertTrue(old_duration_found, "Old semconv metric not found")
        self.assertTrue(new_duration_found, "New semconv metric not found")

    def test_server_metrics_method_is_sanitized(self):
        response = self.fetch("/", method="UNKNOWN", allow_nonstandard_methods=True)
        self.assertEqual(response.code, 405)
        metrics = self.get_sorted_metrics(SCOPE)

        old_server_found = False
        new_server_found = False
        old_client_found = False
        new_client_found = False
        for metric in metrics:
            if metric.name not in (
                "http.server.active_requests",
                "http.client.duration",
                "http.client.request.duration",
            ):
                continue

            for data_point in metric.data.data_points:
                attributes = dict(data_point.attributes)
                if old_attribute := attributes.get("http.method"):
                    self.assertEqual(old_attribute, "_OTHER")
                    old_server_found = True if metric.name == "http.server.active_requests" else old_server_found
                    old_client_found = True if metric.name == "http.client.duration" else old_client_found
                if new_attribute := attributes.get("http.request.method"):
                    self.assertEqual(new_attribute, "_OTHER")
                    if metric.name == "http.client.request.duration":
                        self.assertEqual(attributes[SERVER_ADDRESS], "127.0.0.1")
                        self.assertEqual(attributes[SERVER_PORT], self.get_http_port())
                    new_server_found = True if metric.name == "http.server.active_requests" else new_server_found
                    new_client_found = True if metric.name == "http.client.request.duration" else new_client_found

        self.assertTrue(old_server_found, "Old semconv server metric not found")
        self.assertTrue(new_server_found, "New semconv server metric not found")
        self.assertTrue(old_client_found, "Old semconv client metric not found")
        self.assertTrue(new_client_found, "New semconv client metric not found")

    def test_url_query_attribute_both_semconv(self):
        """Test that URL_QUERY is set in dup mode when request has query string."""
        response = self.fetch("/?test=value&another=param")
        self.assertEqual(response.code, 201)
        spans = self.memory_exporter.get_finished_spans()
        server_span = self._get_server_span(spans)
        self.assertIsNotNone(server_span)

        # Verify URL_QUERY is present in new semconv
        self.assertIn(URL_QUERY, server_span.attributes)
        self.assertEqual(server_span.attributes[URL_QUERY], "test=value&another=param")
        # Verify URL_PATH is also present
        self.assertIn(URL_PATH, server_span.attributes)
        self.assertEqual(server_span.attributes[URL_PATH], "/")
        # Verify HTTP_TARGET still contains the full target with query
        self.assertIn(HTTP_TARGET, server_span.attributes)
        self.assertEqual(server_span.attributes[HTTP_TARGET], "/?test=value&another=param")

    def test_client_metrics_both_semconv(self):
        response = self.fetch("/")
        self.assertEqual(response.code, 201)
        metrics = self.get_sorted_metrics(SCOPE)

        # Find both old and new semconv metrics
        old_duration_found = False
        new_duration_found = False
        for metric in metrics:
            if metric.name == "http.client.duration":
                old_duration_found = True
                self.assertEqual(metric.unit, "ms")
            elif metric.name == "http.client.request.duration":
                new_duration_found = True
                self.assertEqual(metric.unit, "s")
            if metric.name in (
                "http.client.request.duration",
                "http.client.request.body.size",
                "http.client.response.body.size",
            ):
                for point in metric.data.data_points:
                    self.assertEqual(point.attributes[SERVER_ADDRESS], "127.0.0.1")
                    self.assertEqual(point.attributes[SERVER_PORT], self.get_http_port())
        self.assertTrue(old_duration_found, "Old semconv client metric not found")
        self.assertTrue(new_duration_found, "New semconv client metric not found")
