# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=too-many-lines

from __future__ import annotations

import io
import sys
import unittest
import wsgiref.util as wsgiref_util
from unittest import mock
from urllib.parse import urlsplit

import opentelemetry.instrumentation.wsgi as otel_wsgi
from opentelemetry import baggage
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
from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
    NumberDataPoint,
)
from opentelemetry.sdk.resources import Resource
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
    NET_HOST_NAME,
    NET_HOST_PORT,
)
from opentelemetry.semconv._incubating.attributes.user_agent_attributes import (
    USER_AGENT_SYNTHETIC_TYPE,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_HEADER_TEMPLATE,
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
    URL_FULL,
    URL_PATH,
    URL_QUERY,
    URL_SCHEME,
)
from opentelemetry.semconv.attributes.user_agent_attributes import (
    USER_AGENT_ORIGINAL,
)
from opentelemetry.test.samplertestutil import CapturingSampler
from opentelemetry.test.test_base import TestBase
from opentelemetry.test.wsgitestutil import WsgiTestBase
from opentelemetry.trace import StatusCode
from opentelemetry.util.http import (
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE,
    OTEL_PYTHON_INSTRUMENTATION_HTTP_CAPTURE_ALL_METHODS,
)


class Response:
    def __init__(self):
        self.iter = iter([b"*"])
        self.close_calls = 0

    def __iter__(self):
        return self

    def __next__(self):
        return next(self.iter)

    def close(self):
        self.close_calls += 1


def simple_wsgi(environ, start_response):
    assert isinstance(environ, dict)
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"*"]


def create_iter_wsgi(response):
    def iter_wsgi(environ, start_response):
        assert isinstance(environ, dict)
        start_response("200 OK", [("Content-Type", "text/plain")])
        return response

    return iter_wsgi


def create_gen_wsgi(response):
    def gen_wsgi(environ, start_response):
        result = create_iter_wsgi(response)(environ, start_response)
        yield from result
        getattr(result, "close", lambda: None)()

    return gen_wsgi


def error_wsgi(environ, start_response):
    assert isinstance(environ, dict)
    exc_info = None
    try:
        raise ValueError
    except ValueError:
        exc_info = sys.exc_info()
    start_response("200 OK", [("Content-Type", "text/plain")], exc_info)
    exc_info = None
    return [b"*"]


def error_wsgi_unhandled(environ, start_response):
    assert isinstance(environ, dict)
    raise ValueError


def wsgi_with_custom_response_headers(environ, start_response):
    assert isinstance(environ, dict)
    start_response(
        "200 OK",
        [
            ("content-type", "text/plain; charset=utf-8"),
            ("content-length", "100"),
            ("my-custom-header", "my-custom-value-1,my-custom-header-2"),
            (
                "my-custom-regex-header-1",
                "my-custom-regex-value-1,my-custom-regex-value-2",
            ),
            (
                "My-Custom-Regex-Header-2",
                "my-custom-regex-value-3,my-custom-regex-value-4",
            ),
            ("My-Secret-Header", "My Secret Value"),
        ],
    )
    return [b"*"]


def wsgi_with_repeat_custom_response_headers(environ, start_response):
    assert isinstance(environ, dict)
    start_response(
        "200 OK",
        [
            ("my-custom-header", "my-custom-value-1"),
            ("my-custom-header", "my-custom-value-2"),
        ],
    )
    return [b"*"]


_expected_metric_names_old = [
    "http.server.active_requests",
    "http.server.duration",
]
_expected_metric_names_new = [
    "http.server.active_requests",
    "http.server.request.duration",
]
_recommended_metrics_attrs_old = {
    "http.server.active_requests": _server_active_requests_count_attrs_old,
    "http.server.duration": _server_duration_attrs_old,
}
_recommended_metrics_attrs_new = {
    "http.server.active_requests": _server_active_requests_count_attrs_new,
    "http.server.request.duration": _server_duration_attrs_new,
}
_server_active_requests_count_attrs_both = _server_active_requests_count_attrs_old
_server_active_requests_count_attrs_both.extend(_server_active_requests_count_attrs_new)
_recommended_metrics_attrs_both = {
    "http.server.active_requests": _server_active_requests_count_attrs_both,
    "http.server.duration": _server_duration_attrs_old,
    "http.server.request.duration": _server_duration_attrs_new,
}

SCOPE = "opentelemetry.instrumentation.wsgi"


# pylint: disable=too-many-public-methods
class TestWsgiApplication(WsgiTestBase):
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

    def validate_response(
        self,
        response,
        error=None,
        span_name="GET /",
        http_method="GET",
        span_attributes=None,
        response_headers=None,
        old_sem_conv=True,
        new_sem_conv=False,
    ):
        while True:
            try:
                value = next(response)
                self.assertEqual(value, b"*")
            except StopIteration:
                break

        expected_headers = [("Content-Type", "text/plain")]
        if response_headers:
            expected_headers.extend(response_headers)

        self.assertEqual(self.status, "200 OK")
        self.assertEqual(self.response_headers, expected_headers)
        if error:
            self.assertIs(self.exc_info[0], error)
            self.assertIsInstance(self.exc_info[1], error)
            self.assertIsNotNone(self.exc_info[2])
        else:
            self.assertIsNone(self.exc_info)

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, span_name)
        self.assertEqual(span_list[0].kind, trace_api.SpanKind.SERVER)
        expected_attributes = {}
        expected_attributes_old = {
            HTTP_SERVER_NAME: "127.0.0.1",
            HTTP_SCHEME: "http",
            NET_HOST_PORT: 80,
            HTTP_HOST: "127.0.0.1",
            HTTP_FLAVOR: "1.0",
            HTTP_URL: "http://127.0.0.1/",
            HTTP_STATUS_CODE: 200,
            NET_HOST_NAME: "127.0.0.1",
        }
        expected_attributes_new = {
            SERVER_PORT: 80,
            SERVER_ADDRESS: "127.0.0.1",
            NETWORK_PROTOCOL_VERSION: "1.0",
            HTTP_RESPONSE_STATUS_CODE: 200,
            URL_SCHEME: "http",
        }
        if old_sem_conv:
            expected_attributes.update(expected_attributes_old)
        if new_sem_conv:
            expected_attributes.update(expected_attributes_new)

        expected_attributes.update(span_attributes or {})
        if http_method is not None:
            if old_sem_conv:
                expected_attributes[HTTP_METHOD] = http_method
            if new_sem_conv:
                expected_attributes[HTTP_REQUEST_METHOD] = http_method
        self.assertEqual(span_list[0].attributes, expected_attributes)

    # Helper modeled after ASGI test suite to assert presence of exemplars on histogram metrics
    def _assert_exemplars_present(self, metric_names, context=""):
        metrics_data = self.memory_metrics_reader.get_metrics_data()
        self.assertTrue(
            len(metrics_data.resource_metrics) > 0,
            f"No resource metrics collected while checking exemplars ({context})",
        )
        checked = set()
        for resource_metric in metrics_data.resource_metrics:
            for scope_metric in resource_metric.scope_metrics:
                for metric in scope_metric.metrics:
                    if metric.name not in metric_names:
                        continue
                    checked.add(metric.name)
                    # Expect exactly one datapoint per histogram metric in these tests
                    data_points = list(metric.data.data_points)
                    self.assertGreater(
                        len(data_points),
                        0,
                        f"No data points for {metric.name} while checking exemplars ({context})",
                    )
                    for point in data_points:
                        if isinstance(point, HistogramDataPoint):
                            self.assertGreater(
                                len(point.exemplars),
                                0,
                                f"Expected at least one exemplar on histogram data point for {metric.name} ({context}) but none found.",
                            )
        # Ensure we actually saw all targeted metrics
        self.assertSetEqual(
            set(metric_names),
            checked,
            f"Did not observe all targeted metrics when asserting exemplars ({context}). Expected {metric_names} got {checked}",
        )

    def test_basic_wsgi_call(self):
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response)

    def test_basic_wsgi_call_new_semconv(self):
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response, old_sem_conv=False, new_sem_conv=True)

    def test_basic_wsgi_call_both_semconv(self):
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response, old_sem_conv=True, new_sem_conv=True)

    def test_baggage_extracted_and_active_in_wrapped_app(self):
        baggage_in_wrapped_app = {}

        def wsgi_capture_baggage(environ, start_response):
            baggage_in_wrapped_app.update(baggage.get_all())
            return simple_wsgi(environ, start_response)

        self.environ["HTTP_BAGGAGE"] = "key1=value1,key2=value2,key3=1%2F3"
        app = otel_wsgi.OpenTelemetryMiddleware(wsgi_capture_baggage)
        response = app(self.environ, self.start_response)
        self.validate_response(response)
        self.assertEqual(
            baggage_in_wrapped_app,
            {"key1": "value1", "key2": "value2", "key3": "1/3"},
        )

    def test_baggage_detached_after_response_is_consumed(self):
        self.environ["HTTP_BAGGAGE"] = "key1=value1"
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response)
        self.assertEqual(dict(baggage.get_all()), {})

    def test_hooks(self):
        hook_headers = (
            "hook_attr",
            "hello otel",
        )

        def request_hook(span, environ):
            span.update_name("name from hook")

        def response_hook(span, environ, status_code, response_headers):
            span.set_attribute("hook_attr", "hello world")
            response_headers.append(hook_headers)

        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, request_hook, response_hook)
        response = app(self.environ, self.start_response)
        self.validate_response(
            response,
            span_name="name from hook",
            span_attributes={"hook_attr": "hello world"},
            response_headers=(hook_headers,),
        )

    def test_wsgi_not_recording(self):
        mock_tracer = mock.Mock()
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_span.return_value = mock_span
        with mock.patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
            # pylint: disable=W0612
            response = app(self.environ, self.start_response)  # noqa: F841
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

    def test_wsgi_iterable(self):
        original_response = Response()
        iter_wsgi = create_iter_wsgi(original_response)
        app = otel_wsgi.OpenTelemetryMiddleware(iter_wsgi)
        response = app(self.environ, self.start_response)
        # Verify that start_response has been called
        self.assertTrue(self.status)
        self.validate_response(response)

        # Verify that close has been called exactly once
        self.assertEqual(1, original_response.close_calls)

    def test_wsgi_generator(self):
        original_response = Response()
        gen_wsgi = create_gen_wsgi(original_response)
        app = otel_wsgi.OpenTelemetryMiddleware(gen_wsgi)
        response = app(self.environ, self.start_response)
        # Verify that start_response has not been called
        self.assertIsNone(self.status)
        self.validate_response(response)

        # Verify that close has been called exactly once
        self.assertEqual(original_response.close_calls, 1)

    def test_wsgi_exc_info(self):
        app = otel_wsgi.OpenTelemetryMiddleware(error_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response, error=ValueError)

    def test_wsgi_internal_error(self):
        app = otel_wsgi.OpenTelemetryMiddleware(error_wsgi_unhandled)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(
            span_list[0].status.status_code,
            StatusCode.ERROR,
        )

    def test_wsgi_metrics(self):
        app = otel_wsgi.OpenTelemetryMiddleware(error_wsgi_unhandled)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        number_data_point_seen = False
        histogram_data_point_seen = False

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) > 0)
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
                    self.assertIn(
                        attr,
                        _recommended_metrics_attrs_old[metric.name],
                    )
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    def test_wsgi_metrics_exemplars_expected_old_semconv(self):  # type: ignore[func-returns-value]
        """Failing test asserting exemplars should be present for duration histogram (old semconv)."""
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        # generate several requests to increase chance of exemplar sampling
        for _ in range(5):
            response = app(self.environ, self.start_response)
            # exhaust response iterable
            for _ in response:
                pass
        self._assert_exemplars_present({"http.server.duration"}, context="old semconv")

    def test_wsgi_metrics_exemplars_expected_new_semconv(self):  # type: ignore[func-returns-value]
        """Failing test asserting exemplars should be present for request duration histogram (new semconv)."""
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        for _ in range(5):
            response = app(self.environ, self.start_response)
            for _ in response:
                pass
        self._assert_exemplars_present({"http.server.request.duration"}, context="new semconv")

    def test_wsgi_metrics_exemplars_expected_both_semconv(self):  # type: ignore[func-returns-value]
        """Failing test asserting exemplars should be present for both duration histograms when both semconv modes enabled."""
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        for _ in range(5):
            response = app(self.environ, self.start_response)
            for _ in response:
                pass
        self._assert_exemplars_present(
            {"http.server.duration", "http.server.request.duration"},
            context="both semconv",
        )

    def test_wsgi_metrics_new_semconv(self):
        # pylint: disable=too-many-nested-blocks
        app = otel_wsgi.OpenTelemetryMiddleware(error_wsgi_unhandled)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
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
                    self.assertIn(
                        attr,
                        _recommended_metrics_attrs_new[metric.name],
                    )
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    def test_wsgi_metrics_both_semconv(self):
        # pylint: disable=too-many-nested-blocks
        app = otel_wsgi.OpenTelemetryMiddleware(error_wsgi_unhandled)
        self.assertRaises(ValueError, app, self.environ, self.start_response)
        number_data_point_seen = False
        histogram_data_point_seen = False

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) != 0)
        for metric in metrics:
            if metric.unit == "ms":
                self.assertEqual(metric.name, "http.server.duration")
            elif metric.unit == "s":
                self.assertEqual(metric.name, "http.server.request.duration")
            else:
                self.assertEqual(metric.name, "http.server.active_requests")
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertEqual(
                            point.explicit_bounds,
                            HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                        )
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(
                        attr,
                        _recommended_metrics_attrs_both[metric.name],
                    )
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    def _get_metric_points(self):
        return {metric.name: list(metric.data.data_points) for metric in self.get_sorted_metrics(SCOPE)}

    def _assert_streamed_request_metrics(self, old_attributes, new_attributes):
        points = self._get_metric_points()
        for name, status_key, expected in (
            ("http.server.duration", HTTP_STATUS_CODE, old_attributes),
            ("http.server.request.duration", HTTP_RESPONSE_STATUS_CODE, new_attributes),
        ):
            with self.subTest(metric=name):
                self.assertEqual(len(points[name]), 1)
                self.assertEqual(points[name][0].count, 1)
                attributes = points[name][0].attributes
                self.assertEqual(
                    {key: attributes[key] for key in (status_key, ERROR_TYPE) if key in attributes},
                    expected,
                )
        self.assertEqual([point.value for point in points["http.server.active_requests"]], [0])

    def _check_generator_metrics(self, status, old_attributes, new_attributes):
        def generator_wsgi(environ, start_response):
            start_response(status, [("Content-Type", "text/plain")])
            yield b"*"

        app = otel_wsgi.OpenTelemetryMiddleware(generator_wsgi)
        response = app(self.environ, self.start_response)
        # The generator has not started, so there is no status yet.
        self.assertIsNone(self.status)
        self.assertNotIn("http.server.request.duration", self._get_metric_points())

        self.assertEqual(list(response), [b"*"])
        self._assert_streamed_request_metrics(old_attributes, new_attributes)

    def test_wsgi_generator_metrics_both_semconv(self):
        self._check_generator_metrics(
            "200 OK",
            {HTTP_STATUS_CODE: 200},
            {HTTP_RESPONSE_STATUS_CODE: 200},
        )

    def test_wsgi_generator_server_error_metrics_both_semconv(self):
        self._check_generator_metrics(
            "500 Internal Server Error",
            {HTTP_STATUS_CODE: 500},
            {HTTP_RESPONSE_STATUS_CODE: 500, ERROR_TYPE: "500"},
        )

    def test_wsgi_generator_error_metrics_both_semconv(self):
        def failing_wsgi(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            yield b"*"
            raise ValueError("broken stream")

        app = otel_wsgi.OpenTelemetryMiddleware(failing_wsgi)
        with self.assertRaises(ValueError):
            list(app(self.environ, self.start_response))

        self._assert_streamed_request_metrics(
            {HTTP_STATUS_CODE: 200},
            {HTTP_RESPONSE_STATUS_CODE: 200, ERROR_TYPE: "ValueError"},
        )
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[ERROR_TYPE], "ValueError")
        self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_wsgi_generator_duration_includes_iteration_new_semconv(self):
        app = otel_wsgi.OpenTelemetryMiddleware(create_gen_wsgi([b"*"]))
        with mock.patch("opentelemetry.instrumentation.wsgi.default_timer", side_effect=[10.0, 12.5]) as timer:
            response = app(self.environ, self.start_response)
            self.assertEqual(timer.call_count, 1)
            list(response)

        point = self._get_metric_points()["http.server.request.duration"][0]
        self.assertEqual(point.sum, 2.5)

    def test_wsgi_response_closed_before_iteration_both_semconv(self):
        # A middleware may drop the body and only call close().
        original_response = Response()
        app = otel_wsgi.OpenTelemetryMiddleware(create_iter_wsgi(original_response))
        app(self.environ, self.start_response).close()

        self.assertEqual(original_response.close_calls, 1)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)
        self._assert_streamed_request_metrics(
            {HTTP_STATUS_CODE: 200},
            {HTTP_RESPONSE_STATUS_CODE: 200},
        )

    def test_wsgi_response_close_error_metrics_both_semconv(self):
        response = mock.MagicMock()
        response.__iter__.return_value = [b"*"]
        response.close.side_effect = ValueError("broken close")
        app = otel_wsgi.OpenTelemetryMiddleware(create_iter_wsgi(response))
        with self.assertRaises(ValueError):
            list(app(self.environ, self.start_response))

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)
        self._assert_streamed_request_metrics(
            {HTTP_STATUS_CODE: 200},
            {HTTP_RESPONSE_STATUS_CODE: 200},
        )

    def test_nonstandard_http_method(self):
        self.environ["REQUEST_METHOD"] = "NONSTANDARD"
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response, span_name="HTTP", http_method="_OTHER")

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_PYTHON_INSTRUMENTATION_HTTP_CAPTURE_ALL_METHODS: "1",
        },
    )
    def test_nonstandard_http_method_allowed(self):
        self.environ["REQUEST_METHOD"] = "NONSTANDARD"
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response, span_name="NONSTANDARD /", http_method="NONSTANDARD")

    def test_default_span_name_missing_path_info(self):
        """Test that default span_names with missing path info."""
        self.environ.pop("PATH_INFO")
        method = self.environ.get("REQUEST_METHOD", "").strip()
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi)
        response = app(self.environ, self.start_response)
        self.validate_response(response, span_name=method)


# pylint: disable=too-many-public-methods
class TestWsgiAttributes(unittest.TestCase):
    def setUp(self):
        self.environ = {}
        wsgiref_util.setup_testing_defaults(self.environ)
        self.span = mock.create_autospec(trace_api.Span, spec_set=True)

    def test_request_attributes(self):
        self.environ["QUERY_STRING"] = "foo=bar"

        attrs = otel_wsgi.collect_request_attributes(self.environ)
        self.assertDictEqual(
            attrs,
            {
                HTTP_METHOD: "GET",
                HTTP_HOST: "127.0.0.1",
                HTTP_URL: "http://127.0.0.1/?foo=bar",
                NET_HOST_PORT: 80,
                HTTP_SCHEME: "http",
                HTTP_SERVER_NAME: "127.0.0.1",
                HTTP_FLAVOR: "1.0",
                NET_HOST_NAME: "127.0.0.1",
            },
        )

    def test_request_attributes_new_semconv(self):
        self.environ["QUERY_STRING"] = "foo=bar"
        self.environ["REQUEST_URI"] = "http://127.0.0.1/?foo=bar"

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP,
        )
        self.assertDictEqual(
            attrs,
            {
                HTTP_REQUEST_METHOD: "GET",
                SERVER_ADDRESS: "127.0.0.1",
                SERVER_PORT: 80,
                NETWORK_PROTOCOL_VERSION: "1.0",
                URL_PATH: "/",
                URL_QUERY: "foo=bar",
                URL_SCHEME: "http",
            },
        )

    _SENSITIVE_QUERY = "file=a.txt&Signature=SUPERSECRET&AWSAccessKeyId=AKIA123"
    _REDACTED_QUERY = "file=a.txt&Signature=REDACTED&AWSAccessKeyId=REDACTED"

    def _setup_sensitive_request(self, target_key="RAW_URI"):
        # Only `target_key` may carry the raw target, so each test reliably
        # exercises the branch it names.
        self.environ.pop("RAW_URI", None)
        self.environ.pop("REQUEST_URI", None)
        self.environ["PATH_INFO"] = "/download"
        self.environ["QUERY_STRING"] = self._SENSITIVE_QUERY
        self.environ[target_key] = f"/download?{self._SENSITIVE_QUERY}"

    def assert_no_secrets_leaked(self, attrs):
        for key, value in attrs.items():
            if isinstance(value, str):
                self.assertNotIn("SUPERSECRET", value, f"leaked via {key}")
                self.assertNotIn("AKIA123", value, f"leaked via {key}")

    def test_request_attributes_redacts_query_old_semconv(self):
        self._setup_sensitive_request()

        attrs = otel_wsgi.collect_request_attributes(self.environ)

        self.assertEqual(attrs[HTTP_TARGET], f"/download?{self._REDACTED_QUERY}")
        self.assertIsInstance(attrs[HTTP_TARGET], str)
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_redacts_query_new_semconv(self):
        self._setup_sensitive_request()

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP,
        )

        self.assertEqual(attrs[URL_QUERY], self._REDACTED_QUERY)
        self.assertIsInstance(attrs[URL_QUERY], str)
        self.assertEqual(attrs[URL_PATH], "/download")
        self.assertIsInstance(attrs[URL_PATH], str)
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_redacts_query_both_semconv(self):
        self._setup_sensitive_request()

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP_DUP,
        )

        self.assertEqual(attrs[HTTP_TARGET], f"/download?{self._REDACTED_QUERY}")
        self.assertEqual(attrs[URL_QUERY], self._REDACTED_QUERY)
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_redacts_query_from_request_uri(self):
        # uWSGI reports the raw target as REQUEST_URI rather than RAW_URI.
        self._setup_sensitive_request(target_key="REQUEST_URI")

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP,
        )

        self.assertEqual(attrs[URL_QUERY], self._REDACTED_QUERY)
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_preserves_query_without_sensitive_params(self):
        # Nothing to redact must round-trip byte for byte, including params
        # with no value and percent-encoded values.
        query = "flag&a=&b=1%20x&file=a.txt"
        self.environ["PATH_INFO"] = "/download"
        self.environ["QUERY_STRING"] = query
        self.environ["RAW_URI"] = f"/download?{query}"

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP_DUP,
        )

        self.assertEqual(attrs[URL_QUERY], query)
        self.assertEqual(attrs[HTTP_TARGET], f"/download?{query}")

    def test_request_attributes_redacts_query_with_unparsable_target(self):
        # The raw target is attacker controlled and may not be a valid URL.
        # Redaction must still apply and must not raise.
        self.environ["REQUEST_URI"] = f"http://example.com[invalid?{self._SENSITIVE_QUERY}"
        self.environ["PATH_INFO"] = "/safe/path"
        self.environ["QUERY_STRING"] = self._SENSITIVE_QUERY

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP_DUP,
        )

        self.assertEqual(attrs[URL_QUERY], self._REDACTED_QUERY)
        self.assertEqual(attrs[URL_PATH], "/safe/path")
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_redacts_target_with_several_question_marks(self):
        # Only the first `?` delimits the query, so a later one stays inside
        # the query and must not stop the real `Signature` being redacted.
        query = "next=/x?y=1&Signature=SUPERSECRET"
        self.environ["PATH_INFO"] = "/download"
        self.environ["QUERY_STRING"] = query
        self.environ["RAW_URI"] = f"/download?{query}"

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP_DUP,
        )

        self.assertEqual(attrs[HTTP_TARGET], "/download?next=/x?y=1&Signature=REDACTED")
        self.assertEqual(attrs[URL_QUERY], "next=/x?y=1&Signature=REDACTED")
        self.assertEqual(attrs[URL_PATH], "/download")
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_redacts_target_without_query_string(self):
        # PEP 3333 does not oblige a server to supply QUERY_STRING, so the
        # target must be redacted from its own query rather than from it.
        self.environ["PATH_INFO"] = "/download"
        self.environ["RAW_URI"] = f"/download?{self._SENSITIVE_QUERY}"
        self.environ.pop("QUERY_STRING", None)

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP_DUP,
        )

        self.assertEqual(attrs[HTTP_TARGET], f"/download?{self._REDACTED_QUERY}")
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_redacts_percent_encoded_param_name(self):
        self.environ["PATH_INFO"] = "/download"
        self.environ["QUERY_STRING"] = "%53ignature=SUPERSECRET"
        self.environ["RAW_URI"] = "/download?%53ignature=SUPERSECRET"

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP_DUP,
        )

        self.assertEqual(attrs[URL_QUERY], "%53ignature=REDACTED")
        self.assertEqual(attrs[HTTP_TARGET], "/download?%53ignature=REDACTED")
        self.assert_no_secrets_leaked(attrs)

    def test_request_attributes_path_keeps_wsgi_decoding(self):
        # PATH_INFO is already url-decoded by the server; redacting the raw
        # target must not change which value url.path reports.
        self.environ["PATH_INFO"] = "/a b/c"
        self.environ["QUERY_STRING"] = self._SENSITIVE_QUERY
        self.environ["RAW_URI"] = f"/a%20b/c?{self._SENSITIVE_QUERY}"

        attrs = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP,
        )

        self.assertEqual(attrs[URL_PATH], "/a b/c")
        self.assertEqual(attrs[URL_QUERY], self._REDACTED_QUERY)

    def validate_url(
        self,
        expected_url,
        raw=False,
        has_host=True,
        old_semconv=True,
        new_semconv=False,
    ):
        parts = urlsplit(expected_url)
        expected_old = {
            HTTP_SCHEME: parts.scheme,
            NET_HOST_PORT: parts.port or (80 if parts.scheme == "http" else 443),
            HTTP_SERVER_NAME: parts.hostname,  # Not true in the general case, but for all tests.
        }
        expected_new = {
            SERVER_PORT: parts.port or (80 if parts.scheme == "http" else 443),
            SERVER_ADDRESS: parts.hostname,
            URL_PATH: parts.path,
            URL_QUERY: parts.query,
        }
        if old_semconv:
            if raw:
                expected_old[HTTP_TARGET] = expected_url.split(parts.netloc, 1)[1]
            else:
                expected_old[HTTP_URL] = expected_url
            if has_host:
                expected_old[HTTP_HOST] = parts.hostname
        if new_semconv:
            if raw:
                expected_new[URL_PATH] = expected_url.split(parts.path, 1)[1]
                if parts.query:
                    expected_new[URL_QUERY] = expected_url.split(parts.query, 1)[1]
            else:
                expected_new[URL_FULL] = expected_url
            if has_host:
                expected_new[SERVER_ADDRESS] = parts.hostname

        attrs = otel_wsgi.collect_request_attributes(self.environ)
        self.assertGreaterEqual(attrs.items(), expected_old.items(), expected_url + " expected.")

    def test_request_attributes_with_partial_raw_uri(self):
        self.environ["RAW_URI"] = "/?foo=bar/#top"
        self.validate_url("http://127.0.0.1/?foo=bar/#top", raw=True)
        self.validate_url(
            "http://127.0.0.1/?foo=bar/#top",
            raw=True,
            old_semconv=False,
            new_semconv=True,
        )
        self.validate_url(
            "http://127.0.0.1/?foo=bar/#top",
            raw=True,
            old_semconv=True,
            new_semconv=True,
        )

    def test_request_attributes_with_partial_raw_uri_and_nonstandard_port(
        self,
    ):
        self.environ["RAW_URI"] = "/?"
        del self.environ["HTTP_HOST"]
        self.environ["SERVER_PORT"] = "8080"
        self.validate_url("http://127.0.0.1:8080/?", raw=True, has_host=False)
        self.validate_url(
            "http://127.0.0.1:8080/?",
            raw=True,
            has_host=False,
            old_semconv=False,
            new_semconv=True,
        )
        self.validate_url(
            "http://127.0.0.1:8080/?",
            raw=True,
            has_host=False,
            old_semconv=True,
            new_semconv=True,
        )

    def test_https_uri_port(self):
        del self.environ["HTTP_HOST"]
        self.environ["SERVER_PORT"] = "443"
        self.environ["wsgi.url_scheme"] = "https"
        self.validate_url("https://127.0.0.1/", has_host=False)
        self.validate_url(
            "https://127.0.0.1/",
            has_host=False,
            old_semconv=False,
            new_semconv=True,
        )
        self.validate_url(
            "https://127.0.0.1/",
            has_host=False,
            old_semconv=True,
            new_semconv=True,
        )

        self.environ["SERVER_PORT"] = "8080"
        self.validate_url("https://127.0.0.1:8080/", has_host=False)
        self.validate_url(
            "https://127.0.0.1:8080/",
            has_host=False,
            old_semconv=False,
            new_semconv=True,
        )
        self.validate_url(
            "https://127.0.0.1:8080/",
            has_host=False,
            old_semconv=True,
            new_semconv=True,
        )

        self.environ["SERVER_PORT"] = "80"
        self.validate_url("https://127.0.0.1:80/", has_host=False)
        self.validate_url(
            "https://127.0.0.1:80/",
            has_host=False,
            old_semconv=False,
            new_semconv=True,
        )
        self.validate_url(
            "https://127.0.0.1:80/",
            has_host=False,
            old_semconv=True,
            new_semconv=True,
        )

    def test_http_uri_port(self):
        del self.environ["HTTP_HOST"]
        self.environ["SERVER_PORT"] = "80"
        self.environ["wsgi.url_scheme"] = "http"
        self.validate_url("http://127.0.0.1/", has_host=False)

        self.environ["SERVER_PORT"] = "8080"
        self.validate_url("http://127.0.0.1:8080/", has_host=False)

        self.environ["SERVER_PORT"] = "443"
        self.validate_url("http://127.0.0.1:443/", has_host=False)

    def test_request_attributes_with_nonstandard_port_and_no_host(self):
        del self.environ["HTTP_HOST"]
        self.environ["SERVER_PORT"] = "8080"
        self.validate_url("http://127.0.0.1:8080/", has_host=False)

        self.environ["SERVER_PORT"] = "443"
        self.validate_url("http://127.0.0.1:443/", has_host=False)

    def test_request_attributes_with_conflicting_nonstandard_port(self):
        self.environ["HTTP_HOST"] += ":8080"  # Note that we do not correct SERVER_PORT
        expected = {
            HTTP_HOST: "127.0.0.1:8080",
            HTTP_URL: "http://127.0.0.1:8080/",
            NET_HOST_PORT: 80,
        }
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(self.environ).items(),
            expected.items(),
        )

    def test_request_attributes_with_faux_scheme_relative_raw_uri(self):
        self.environ["RAW_URI"] = "//127.0.0.1/?"
        self.validate_url("http://127.0.0.1//127.0.0.1/?", raw=True)

    def test_request_attributes_pathless(self):
        self.environ["RAW_URI"] = ""
        self.assertIsNone(otel_wsgi.collect_request_attributes(self.environ).get(HTTP_TARGET))

    def test_request_attributes_with_full_request_uri(self):
        self.environ["HTTP_HOST"] = "127.0.0.1:8080"
        self.environ["REQUEST_METHOD"] = "CONNECT"
        self.environ["REQUEST_URI"] = (
            "http://docs.python.org:80/3/library/urllib.parse.html?highlight=params#url-parsing"  # Might happen in a CONNECT request
        )
        self.environ["PATH_INFO"] = "/3/library/urllib.parse.html"
        self.environ["QUERY_STRING"] = "highlight=params"
        expected_old = {
            HTTP_HOST: "127.0.0.1:8080",
            HTTP_TARGET: "http://docs.python.org:80/3/library/urllib.parse.html?highlight=params#url-parsing",
        }
        expected_new = {
            URL_PATH: "/3/library/urllib.parse.html",
            URL_QUERY: "highlight=params",
        }
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(self.environ).items(),
            expected_old.items(),
        )
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(
                self.environ,
                _StabilityMode.HTTP,
            ).items(),
            expected_new.items(),
        )

    def test_request_attributes_with_invalid_request_uri_uses_wsgi_environ(
        self,
    ):
        # Previously raised ValueError when REQUEST_URI was parsed.
        self.environ["REQUEST_URI"] = "http://example.com[invalid"
        self.environ["PATH_INFO"] = "/safe/path"
        self.environ["QUERY_STRING"] = "a=b"

        expected_old = {
            HTTP_TARGET: self.environ["REQUEST_URI"],
        }
        expected_new = {
            URL_PATH: "/safe/path",
            URL_QUERY: "a=b",
        }

        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(self.environ).items(),
            expected_old.items(),
        )
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(
                self.environ,
                _StabilityMode.HTTP,
            ).items(),
            expected_new.items(),
        )

    def test_http_user_agent_attribute(self):
        self.environ["HTTP_USER_AGENT"] = "test-useragent"
        expected = {HTTP_USER_AGENT: "test-useragent"}
        expected_new = {USER_AGENT_ORIGINAL: "test-useragent"}
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(self.environ).items(),
            expected.items(),
        )
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(
                self.environ,
                _StabilityMode.HTTP,
            ).items(),
            expected_new.items(),
        )

    def test_http_user_agent_bytes_like_attribute(self):
        self.environ["HTTP_USER_AGENT"] = b"AlwaysOn-Monitor/1.0"
        attributes = otel_wsgi.collect_request_attributes(self.environ)

        self.assertEqual(attributes[HTTP_USER_AGENT], "AlwaysOn-Monitor/1.0")
        self.assertEqual(attributes[USER_AGENT_SYNTHETIC_TYPE], "test")

    def test_http_user_agent_synthetic_bot_detection(self):
        """Test that bot user agents are detected as synthetic with type 'bot'"""
        test_cases = [
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
            "googlebot/1.0",
            "bingbot/1.0",
        ]

        for user_agent in test_cases:
            with self.subTest(user_agent=user_agent):
                self.environ["HTTP_USER_AGENT"] = user_agent
                attributes = otel_wsgi.collect_request_attributes(self.environ)

                # Should have both the original user agent and synthetic type
                self.assertIn(HTTP_USER_AGENT, attributes)
                self.assertEqual(attributes[HTTP_USER_AGENT], user_agent)
                self.assertIn(USER_AGENT_SYNTHETIC_TYPE, attributes)
                self.assertEqual(attributes[USER_AGENT_SYNTHETIC_TYPE], "bot")

    def test_http_user_agent_synthetic_test_detection(self):
        """Test that test user agents are detected as synthetic with type 'test'"""
        test_cases = [
            "alwayson/1.0",
            "AlwaysOn/2.0",
            "test-alwayson-client",
        ]

        for user_agent in test_cases:
            with self.subTest(user_agent=user_agent):
                self.environ["HTTP_USER_AGENT"] = user_agent
                attributes = otel_wsgi.collect_request_attributes(self.environ)

                # Should have both the original user agent and synthetic type
                self.assertIn(HTTP_USER_AGENT, attributes)
                self.assertEqual(attributes[HTTP_USER_AGENT], user_agent)
                self.assertIn(USER_AGENT_SYNTHETIC_TYPE, attributes)
                self.assertEqual(attributes[USER_AGENT_SYNTHETIC_TYPE], "test")

    def test_http_user_agent_non_synthetic(self):
        """Test that normal user agents are not marked as synthetic"""
        test_cases = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/14.1.1 Safari/605.1.15",
            "PostmanRuntime/7.28.4",
            "curl/7.68.0",
        ]

        for user_agent in test_cases:
            with self.subTest(user_agent=user_agent):
                self.environ["HTTP_USER_AGENT"] = user_agent
                attributes = otel_wsgi.collect_request_attributes(self.environ)

                # Should have the original user agent but no synthetic type
                self.assertIn(HTTP_USER_AGENT, attributes)
                self.assertEqual(attributes[HTTP_USER_AGENT], user_agent)
                self.assertNotIn(USER_AGENT_SYNTHETIC_TYPE, attributes)

    def test_http_user_agent_synthetic_new_semconv(self):
        """Test synthetic user agent detection with new semantic conventions"""
        self.environ["HTTP_USER_AGENT"] = "Mozilla/5.0 (compatible; Googlebot/2.1)"
        attributes = otel_wsgi.collect_request_attributes(
            self.environ,
            _StabilityMode.HTTP,
        )

        # Should have both the new semconv user agent and synthetic type
        self.assertIn(USER_AGENT_ORIGINAL, attributes)
        self.assertEqual(
            attributes[USER_AGENT_ORIGINAL],
            "Mozilla/5.0 (compatible; Googlebot/2.1)",
        )
        self.assertIn(USER_AGENT_SYNTHETIC_TYPE, attributes)
        self.assertEqual(attributes[USER_AGENT_SYNTHETIC_TYPE], "bot")

    def test_response_attributes(self):
        otel_wsgi.add_response_attributes(self.span, "404 Not Found", {})
        otel_wsgi.add_response_attributes(
            self.span,
            "404 Not Found",
            {},
            sem_conv_opt_in_mode=_StabilityMode.HTTP,
        )
        expected = (mock.call(HTTP_STATUS_CODE, 404),)
        expected_new = (mock.call(HTTP_RESPONSE_STATUS_CODE, 404),)
        self.assertEqual(self.span.set_attribute.call_count, 2)
        self.span.set_attribute.assert_has_calls(expected, any_order=True)
        self.span.set_attribute.assert_has_calls(expected_new, any_order=True)

    def test_response_attributes_noop(self):
        mock_span = mock.Mock()
        mock_span.is_recording.return_value = False

        attrs = {}
        otel_wsgi.add_response_attributes(mock_span, "404 Not Found", {}, duration_attrs=attrs)

        self.assertEqual(mock_span.set_attribute.call_count, 0)
        self.assertEqual(mock_span.is_recording.call_count, 2)
        self.assertEqual(attrs[HTTP_STATUS_CODE], 404)

    def test_remove_sensitive_params(self):
        self.environ["HTTP_HOST"] = "username:password@mock"
        self.environ["PATH_INFO"] = "/status/200"
        self.environ["QUERY_STRING"] = "sig=secret"
        expected = {
            HTTP_URL: "http://REDACTED:REDACTED@mock/status/200?sig=REDACTED",
            NET_HOST_PORT: 80,
        }
        self.assertGreaterEqual(
            otel_wsgi.collect_request_attributes(self.environ).items(),
            expected.items(),
        )


class TestWsgiMiddlewareWithTracerProvider(WsgiTestBase):
    def validate_response(
        self,
        response,
        exporter,
        error=None,
        span_name="GET /",
        http_method="GET",
    ):
        while True:
            try:
                value = next(response)
                self.assertEqual(value, b"*")
            except StopIteration:
                break

        span_list = exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, span_name)
        self.assertEqual(span_list[0].kind, trace_api.SpanKind.SERVER)
        self.assertEqual(span_list[0].resource.attributes["service-key"], "service-value")

    def test_basic_wsgi_call(self):
        resource = Resource.create({"service-key": "service-value"})
        result = TestBase.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result

        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
        response = app(self.environ, self.start_response)
        self.validate_response(response, exporter)

    def test_no_op_tracer_provider(self):
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=trace_api.NoOpTracerProvider())

        response = app(self.environ, self.start_response)
        while True:
            try:
                value = next(response)
                self.assertEqual(value, b"*")
            except StopIteration:
                break
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)


class TestWsgiMiddlewareWrappedWithAnotherFramework(WsgiTestBase):
    def test_mark_span_internal_in_presence_of_span_from_other_framework(self):
        tracer_provider, exporter = TestBase.create_tracer_provider()
        tracer = tracer_provider.get_tracer(__name__)

        with tracer.start_as_current_span("test", kind=trace_api.SpanKind.SERVER) as parent_span:
            app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
            response = app(self.environ, self.start_response)
            while True:
                try:
                    value = next(response)
                    self.assertEqual(value, b"*")
                except StopIteration:
                    break

            span_list = exporter.get_finished_spans()

            self.assertEqual(trace_api.SpanKind.INTERNAL, span_list[0].kind)
            self.assertEqual(trace_api.SpanKind.SERVER, parent_span.kind)

            # internal span should be child of the parent span we have provided
            self.assertEqual(parent_span.context.span_id, span_list[0].parent.span_id)


_CUSTOM_REQUEST_HEADER = f"{HTTP_REQUEST_HEADER_TEMPLATE}.custom_test_header_1"


class TestAdditionOfCustomRequestResponseHeaders(WsgiTestBase):
    def setUp(self):
        super().setUp()
        self.tracer = self.tracer_provider.get_tracer(__name__)

    def iterate_response(self, response):
        while True:
            try:
                value = next(response)
                self.assertEqual(value, b"*")
            except StopIteration:
                break

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,My-Secret-Header",
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: "My-Secret-Header",
        },
    )
    def test_request_attributes_capture_custom_headers_only_when_enabled(self) -> None:
        self.environ.update(
            {
                "HTTP_CUSTOM_TEST_HEADER_1": "Test Value 1",
                "HTTP_MY_SECRET_HEADER": "My Secret Value",
                "HTTP_UNCAPTURED_HEADER": "Uncaptured Value",
            }
        )
        for mode in (_StabilityMode.DEFAULT, _StabilityMode.HTTP, _StabilityMode.HTTP_DUP):
            with self.subTest(mode=mode):
                environ = mock.MagicMock(wraps=self.environ)
                environ.__getitem__.side_effect = self.environ.__getitem__
                attributes = otel_wsgi.collect_request_attributes(environ, mode)
                self.assertFalse(any(key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.") for key in attributes))
                environ.items.assert_not_called()

                attributes = otel_wsgi.collect_request_attributes(self.environ, mode, capture_custom_headers=True)
                self.assertEqual(
                    {
                        key: value
                        for key, value in attributes.items()
                        if key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.")
                    },
                    {
                        _CUSTOM_REQUEST_HEADER: ["Test Value 1"],
                        f"{HTTP_REQUEST_HEADER_TEMPLATE}.my_secret_header": ["[REDACTED]"],
                    },
                )

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        },
    )
    def test_custom_request_headers_non_recording_span(self):
        try:
            tracer_provider = trace_api.NoOpTracerProvider()
            self.environ.update(
                {
                    "HTTP_CUSTOM_TEST_HEADER_1": "Test Value 2",
                    "HTTP_CUSTOM_TEST_HEADER_2": "TestValue2,TestValue3",
                    "HTTP_REGEX_TEST_HEADER_1": "Regex Test Value 1",
                    "HTTP_REGEX_TEST_HEADER_2": "RegexTestValue2,RegexTestValue3",
                    "HTTP_MY_SECRET_HEADER": "My Secret Value",
                }
            )
            app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
            response = app(self.environ, self.start_response)
            self.iterate_response(response)
        except Exception as exc:  # pylint: disable=W0703
            self.fail(f"Exception raised with NonRecordingSpan {exc}")

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        },
    )
    def test_custom_request_headers_added_in_server_span(self) -> None:
        self.environ.update(
            {
                "HTTP_CUSTOM_TEST_HEADER_1": "Test Value 1",
                "HTTP_CUSTOM_TEST_HEADER_2": "TestValue2,TestValue3",
                "HTTP_REGEX_TEST_HEADER_1": "Regex Test Value 1",
                "HTTP_REGEX_TEST_HEADER_2": "RegexTestValue2,RegexTestValue3",
                "HTTP_MY_SECRET_HEADER": "My Secret Value",
                "HTTP_UNCAPTURED_HEADER": "Uncaptured Value",
            }
        )
        expected = {
            "http.request.header.custom_test_header_1": ("Test Value 1",),
            "http.request.header.custom_test_header_2": ("TestValue2,TestValue3",),
            "http.request.header.regex_test_header_1": ("Regex Test Value 1",),
            "http.request.header.regex_test_header_2": ("RegexTestValue2,RegexTestValue3",),
            "http.request.header.my_secret_header": ("[REDACTED]",),
        }
        for remote_parent in (False, True):
            with self.subTest(remote_parent=remote_parent):
                if remote_parent:
                    self.environ["HTTP_TRACEPARENT"] = "00-11111111111111111111111111111111-2222222222222222-01"
                sampler = CapturingSampler()
                tracer_provider, exporter = TestBase.create_tracer_provider(sampler=sampler)
                self.addCleanup(tracer_provider.shutdown)
                app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
                response = app(self.environ, self.start_response)
                self.iterate_response(response)
                self.assertEqual(sampler.kind, trace_api.SpanKind.SERVER)
                self.assertEqual(
                    {
                        key: value
                        for key, value in sampler.attributes.items()
                        if key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.")
                    },
                    {key: list(value) for key, value in expected.items()},
                )
                spans = exporter.get_finished_spans()
                self.assertEqual(len(spans), 1)
                self.assertEqual(spans[0].kind, trace_api.SpanKind.SERVER)
                if remote_parent:
                    self.assertEqual(spans[0].parent.span_id, 0x2222222222222222)
                    self.assertTrue(spans[0].parent.is_remote)
                else:
                    self.assertIsNone(spans[0].parent)
                self.assertEqual(
                    {
                        key: value
                        for key, value in spans[0].attributes.items()
                        if key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.")
                    },
                    expected,
                )
                metrics = self.get_sorted_metrics(SCOPE)
                self.assertTrue(metrics)
                for metric in metrics:
                    for point in metric.data.data_points:
                        self.assertTrue(set(expected).isdisjoint(point.attributes))

    @mock.patch.dict(
        "os.environ",
        {OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Content-Type,Content-Length"},
    )
    def test_custom_request_headers_content_type_and_length(self) -> None:
        self.environ.update(
            {
                "CONTENT_TYPE": "application/json",
                "CONTENT_LENGTH": "7",
                "HTTP_CONTENT_TYPE": "text/html",
            }
        )
        self.assertEqual(
            otel_wsgi.collect_custom_request_headers_attributes(self.environ),
            {
                "http.request.header.content_type": ["application/json"],
                "http.request.header.content_length": ["7"],
            },
        )
        self.environ["CONTENT_LENGTH"] = ""
        self.assertEqual(
            otel_wsgi.collect_custom_request_headers_attributes(self.environ),
            {"http.request.header.content_type": ["application/json"]},
        )

    @mock.patch.dict(
        "os.environ",
        {OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1"},
    )
    def test_custom_request_headers_not_added_in_internal_span(self) -> None:
        self.environ.update(
            {
                "HTTP_CUSTOM_TEST_HEADER_1": "Test Value 1",
            }
        )

        sampler = CapturingSampler()
        tracer_provider, exporter = TestBase.create_tracer_provider(sampler=sampler)
        self.addCleanup(tracer_provider.shutdown)
        with self.tracer.start_as_current_span("test", kind=trace_api.SpanKind.SERVER) as parent_span:
            app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
            response = app(self.environ, self.start_response)
            self.iterate_response(response)
            span = exporter.get_finished_spans()[0]
            self.assertEqual(sampler.kind, trace_api.SpanKind.INTERNAL)
            self.assertEqual(span.kind, trace_api.SpanKind.INTERNAL)
            self.assertEqual(span.parent.span_id, parent_span.get_span_context().span_id)
            not_expected = {
                "http.request.header.custom_test_header_1": ("Test Value 1",),
            }
            for key, _ in not_expected.items():
                self.assertNotIn(key, sampler.attributes)
                self.assertNotIn(key, span.attributes)

    @mock.patch.dict(
        "os.environ",
        {OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: ""},
    )
    def test_custom_request_headers_not_captured_without_configuration(self) -> None:
        self.environ["HTTP_CUSTOM_TEST_HEADER_1"] = "Test Value 1"
        sampler = CapturingSampler()
        tracer_provider, exporter = TestBase.create_tracer_provider(sampler=sampler)
        self.addCleanup(tracer_provider.shutdown)
        app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
        self.iterate_response(app(self.environ, self.start_response))
        self.assertNotIn(_CUSTOM_REQUEST_HEADER, sampler.attributes)
        self.assertNotIn(_CUSTOM_REQUEST_HEADER, exporter.get_finished_spans()[0].attributes)

    def test_custom_request_headers_skip_environ_without_configuration(self) -> None:
        for configuration in ({}, {OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: ""}):
            with (
                self.subTest(configuration=configuration),
                mock.patch.dict("os.environ", configuration, clear=True),
            ):
                environ = mock.Mock(wraps=self.environ)
                self.assertEqual(otel_wsgi.collect_custom_request_headers_attributes(environ), {})
                environ.items.assert_not_called()

    @mock.patch.dict(
        "os.environ",
        {OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1"},
    )
    def test_custom_request_headers_control_sampling(self) -> None:
        for value, expected_count in (("sample", 1), ("drop", 0)):
            with self.subTest(value=value):
                self.environ["HTTP_CUSTOM_TEST_HEADER_1"] = value
                sampler = CapturingSampler(required_attributes={_CUSTOM_REQUEST_HEADER: ["sample"]})
                tracer_provider, exporter = TestBase.create_tracer_provider(sampler=sampler)
                self.addCleanup(tracer_provider.shutdown)
                app = otel_wsgi.OpenTelemetryMiddleware(simple_wsgi, tracer_provider=tracer_provider)
                self.iterate_response(app(self.environ, self.start_response))
                self.assertEqual(len(exporter.get_finished_spans()), expected_count)
                self.assertEqual(self.status, "200 OK")
                self.assertIsNone(self.exc_info)

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "content-type,content-length,my-custom-header,invalid-header,my-custom-regex-header-.*,invalid-regex-header-.*,.*my-secret.*",
        },
    )
    def test_custom_response_headers_added_in_server_span(self):
        app = otel_wsgi.OpenTelemetryMiddleware(wsgi_with_custom_response_headers)
        response = app(self.environ, self.start_response)
        self.iterate_response(response)
        span = self.memory_exporter.get_finished_spans()[0]
        expected = {
            "http.response.header.content_type": ("text/plain; charset=utf-8",),
            "http.response.header.content_length": ("100",),
            "http.response.header.my_custom_header": ("my-custom-value-1,my-custom-header-2",),
            "http.response.header.my_custom_regex_header_1": ("my-custom-regex-value-1,my-custom-regex-value-2",),
            "http.response.header.my_custom_regex_header_2": ("my-custom-regex-value-3,my-custom-regex-value-4",),
            "http.response.header.my_secret_header": ("[REDACTED]",),
        }
        self.assertSpanHasAttributes(span, expected)

    @mock.patch.dict(
        "os.environ",
        {OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "my-custom-header"},
    )
    def test_custom_response_headers_not_added_in_internal_span(self):
        with self.tracer.start_as_current_span("test", kind=trace_api.SpanKind.INTERNAL):
            app = otel_wsgi.OpenTelemetryMiddleware(wsgi_with_custom_response_headers)
            response = app(self.environ, self.start_response)
            self.iterate_response(response)
            span = self.memory_exporter.get_finished_spans()[0]
            not_expected = {
                "http.response.header.my_custom_header": ("my-custom-value-1,my-custom-header-2",),
            }
            for key, _ in not_expected.items():
                self.assertNotIn(key, span.attributes)

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "my-custom-header",
        },
    )
    def test_repeat_custom_response_headers_added_in_server_span(self):
        app = otel_wsgi.OpenTelemetryMiddleware(wsgi_with_repeat_custom_response_headers)
        response = app(self.environ, self.start_response)
        self.iterate_response(response)
        span = self.memory_exporter.get_finished_spans()[0]
        expected = {
            "http.response.header.my_custom_header": ("my-custom-value-1,my-custom-value-2",),
        }
        self.assertSpanHasAttributes(span, expected)


def read_body_wsgi(environ, start_response):
    environ["wsgi.input"].read()
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"*"]


def read_body_lazily_wsgi(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    environ["wsgi.input"].read()
    yield b"*"


def read_body_then_raise_wsgi(environ, start_response):
    environ["wsgi.input"].read()
    raise ValueError


class TestWsgiRequestBodyCapture(WsgiTestBase):
    def setUp(self):
        super().setUp()
        self.set_sem_conv_mode("default")
        self.environ["REQUEST_METHOD"] = "POST"
        self.set_body(b'{"hello": "world"}', "application/json")

    def tearDown(self):
        super().tearDown()
        _OpenTelemetrySemanticConventionStability._initialized = False

    def set_sem_conv_mode(self, mode):
        env_patch = mock.patch.dict("os.environ", {OTEL_SEMCONV_STABILITY_OPT_IN: mode})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        _OpenTelemetrySemanticConventionStability._initialized = False

    def set_body(self, body, content_type):
        self.environ["wsgi.input"] = io.BytesIO(body)
        self.environ["CONTENT_LENGTH"] = str(len(body))
        self.environ["CONTENT_TYPE"] = content_type

    def get_span(self, app, **kwargs):
        middleware = otel_wsgi.OpenTelemetryMiddleware(app, **kwargs)
        response = middleware(self.environ, self.start_response)
        self.assertEqual(list(response), [b"*"])
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        return span_list[0]

    def test_not_captured_by_default(self):
        original_input = self.environ["wsgi.input"]
        span = self.get_span(read_body_wsgi)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)
        self.assertIs(self.environ["wsgi.input"], original_input)

    def test_size_alone_does_not_enable_capture(self):
        original_input = self.environ["wsgi.input"]
        span = self.get_span(read_body_wsgi, captured_request_body_size=4)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)
        self.assertIs(self.environ["wsgi.input"], original_input)

    def test_non_positive_size_is_rejected(self):
        for capture_request_body in (True, False):
            for size in (0, -1):
                with self.subTest(capture_request_body=capture_request_body, size=size):
                    with self.assertRaises(ValueError):
                        otel_wsgi.OpenTelemetryMiddleware(
                            read_body_wsgi,
                            capture_request_body=capture_request_body,
                            captured_request_body_size=size,
                        )

    def test_default_size(self):
        self.set_body(b"a" * 2000, "text/plain")
        span = self.get_span(read_body_wsgi, capture_request_body=True)
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], "a" * 1024)

    def test_text_body_captured_as_string(self):
        span = self.get_span(read_body_wsgi, capture_request_body=True)
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')
        self.assertIsInstance(span.attributes[HTTP_REQUEST_BODY_CONTENT], str)

    def test_binary_body_captured_as_bytes(self):
        self.set_body(b"\x00\x01\xff", "application/octet-stream")
        span = self.get_span(read_body_wsgi, capture_request_body=True)
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], b"\x00\x01\xff")
        self.assertIsInstance(span.attributes[HTTP_REQUEST_BODY_CONTENT], bytes)

    def test_body_truncated_to_captured_request_body_size(self):
        span = self.get_span(read_body_wsgi, capture_request_body=True, captured_request_body_size=6)
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hell')

    def test_application_reads_full_body_past_limit(self):
        def app(environ, start_response):
            self.assertEqual(environ["wsgi.input"].read(), b'{"hello": "world"}')
            return read_body_wsgi(environ, start_response)

        span = self.get_span(app, capture_request_body=True, captured_request_body_size=6)
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hell')

    def test_unread_body_not_captured(self):
        span = self.get_span(simple_wsgi, capture_request_body=True)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)
        self.assertEqual(self.environ["wsgi.input"].tell(), 0)

    def test_body_read_while_iterating_response(self):
        span = self.get_span(read_body_lazily_wsgi, capture_request_body=True)
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_body_captured_when_application_raises(self):
        app = otel_wsgi.OpenTelemetryMiddleware(read_body_then_raise_wsgi, capture_request_body=True)
        with self.assertRaises(ValueError):
            app(self.environ, self.start_response)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_content_encoded_body_not_captured(self):
        self.environ["HTTP_CONTENT_ENCODING"] = "gzip"
        original_input = self.environ["wsgi.input"]
        span = self.get_span(read_body_wsgi, capture_request_body=True)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)
        self.assertIs(self.environ["wsgi.input"], original_input)

    def test_not_captured_on_internal_span(self):
        tracer = self.tracer_provider.get_tracer(__name__)
        original_input = self.environ["wsgi.input"]
        with tracer.start_as_current_span("test", kind=trace_api.SpanKind.SERVER):
            app = otel_wsgi.OpenTelemetryMiddleware(read_body_wsgi, capture_request_body=True)
            self.assertEqual(list(app(self.environ, self.start_response)), [b"*"])
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.kind, trace_api.SpanKind.INTERNAL)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)
        self.assertIs(self.environ["wsgi.input"], original_input)

    def test_not_captured_when_not_recording(self):
        original_input = self.environ["wsgi.input"]
        app = otel_wsgi.OpenTelemetryMiddleware(
            read_body_wsgi,
            tracer_provider=trace_api.NoOpTracerProvider(),
            capture_request_body=True,
        )
        self.assertEqual(list(app(self.environ, self.start_response)), [b"*"])
        self.assertIs(self.environ["wsgi.input"], original_input)

    def test_sem_conv_modes(self):
        for mode in ("http", "http/dup"):
            with self.subTest(mode=mode):
                self.memory_exporter.clear()
                self.set_sem_conv_mode(mode)
                self.set_body(b"hello", "text/plain")
                span = self.get_span(read_body_wsgi, capture_request_body=True)
                self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], "hello")


if __name__ == "__main__":
    unittest.main()
