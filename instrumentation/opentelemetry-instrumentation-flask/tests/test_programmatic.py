# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=too-many-lines
from timeit import default_timer
from unittest.mock import Mock, patch

from flask import Flask, request

from opentelemetry import baggage, trace
from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
    _server_active_requests_count_attrs_new,
    _server_active_requests_count_attrs_old,
    _server_duration_attrs_new,
    _server_duration_attrs_old,
)
from opentelemetry.instrumentation.flask import FlaskInstrumentor
from opentelemetry.instrumentation.propagators import (
    TraceResponsePropagator,
    get_global_response_propagator,
    set_global_response_propagator,
)
from opentelemetry.instrumentation.wsgi import OpenTelemetryMiddleware
from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
    NumberDataPoint,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_FLAVOR,
    HTTP_HOST,
    HTTP_METHOD,
    HTTP_REQUEST_BODY_CONTENT,
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
    HTTP_SCHEME,
    HTTP_SERVER_NAME,
    HTTP_STATUS_CODE,
    HTTP_TARGET,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_HOST_NAME,
    NET_HOST_PORT,
)
from opentelemetry.semconv._incubating.attributes.network_attributes import (
    NETWORK_PROTOCOL_VERSION,
)
from opentelemetry.semconv._incubating.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.semconv._incubating.attributes.url_attributes import (
    URL_PATH,
    URL_SCHEME,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_HEADER_TEMPLATE,
)
from opentelemetry.test.samplertestutil import CapturingSampler
from opentelemetry.test.wsgitestutil import WsgiTestBase
from opentelemetry.util.http import (
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE,
    OTEL_PYTHON_INSTRUMENTATION_HTTP_CAPTURE_ALL_METHODS,
    get_excluded_urls,
)
from opentelemetry.util.http._body_capture import CapturingStream

# pylint: disable=import-error
from .base_test import InstrumentationTest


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
    }
    for key, val in override_attributes.items():
        default_attributes[key] = val
    return default_attributes


def expected_attributes_new(override_attributes):
    default_attributes = {
        HTTP_REQUEST_METHOD: "GET",
        SERVER_PORT: 80,
        SERVER_ADDRESS: "localhost",
        URL_PATH: "/hello/123",
        NETWORK_PROTOCOL_VERSION: "1.1",
        HTTP_RESPONSE_STATUS_CODE: 200,
    }
    for key, val in override_attributes.items():
        default_attributes[key] = val
    return default_attributes


_server_duration_attrs_old_copy = _server_duration_attrs_old.copy()
_server_duration_attrs_old_copy.append("http.target")

_server_duration_attrs_new_copy = _server_duration_attrs_new.copy()
_server_duration_attrs_new_copy.append("http.route")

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
    "http.server.duration": _server_duration_attrs_old_copy,
}
_recommended_metrics_attrs_new = {
    "http.server.active_requests": _server_active_requests_count_attrs_new,
    "http.server.request.duration": _server_duration_attrs_new_copy,
}
_server_active_requests_count_attrs_both = _server_active_requests_count_attrs_old
_server_active_requests_count_attrs_both.extend(_server_active_requests_count_attrs_new)
_recommended_metrics_attrs_both = {
    "http.server.active_requests": _server_active_requests_count_attrs_both,
    "http.server.duration": _server_duration_attrs_old_copy,
    "http.server.request.duration": _server_duration_attrs_new_copy,
}

SCOPE = "opentelemetry.instrumentation.flask"

_CUSTOM_REQUEST_HEADER_ATTRIBUTE = f"{HTTP_REQUEST_HEADER_TEMPLATE}.custom_test_header_1"


def _request_header_attributes(attributes):
    return {
        key: value for key, value in (attributes or {}).items() if key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.")
    }


# pylint: disable=too-many-public-methods
class TestProgrammatic(InstrumentationTest, WsgiTestBase):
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

        self.env_patch = patch.dict(
            "os.environ",
            {
                "OTEL_PYTHON_FLASK_EXCLUDED_URLS": "http://localhost/env_excluded_arg/123,env_excluded_noarg,env_excluded_arg/789",
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )
        _OpenTelemetrySemanticConventionStability._initialized = False
        self.env_patch.start()

        self.exclude_patch = patch(
            "opentelemetry.instrumentation.flask._excluded_urls_from_env",
            get_excluded_urls("FLASK"),
        )
        self.exclude_patch.start()

        self.app = Flask(__name__)
        FlaskInstrumentor().instrument_app(self.app)

        self._common_initialization()

    def tearDown(self):
        super().tearDown()
        self.env_patch.stop()
        self.exclude_patch.stop()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument_app(self.app)

    def test_instrument_app_and_instrument(self):
        FlaskInstrumentor().instrument()
        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        FlaskInstrumentor().uninstrument()

    def test_uninstrument_app(self):
        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        FlaskInstrumentor().uninstrument_app(self.app)

        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

    def test_uninstrument_app_after_instrument(self):
        FlaskInstrumentor().instrument()
        FlaskInstrumentor().uninstrument_app(self.app)
        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        self.assertEqual([b"Hello: 123"], list(resp.response))
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)
        FlaskInstrumentor().uninstrument()

    # pylint: disable=no-member
    def test_only_strings_in_environ(self):
        """
        Some WSGI servers (such as Gunicorn) expect keys in the environ object
        to be strings

        OpenTelemetry should adhere to this convention.
        """
        nonstring_keys = set()

        def assert_environ():
            for key in request.environ:
                if not isinstance(key, str):
                    nonstring_keys.add(key)
            return "hi"

        self.app.route("/assert_environ")(assert_environ)
        self.client.get("/assert_environ")
        self.assertEqual(nonstring_keys, set())

    def test_simple(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/123",
                HTTP_ROUTE: "/hello/<int:helloid>",
            }
        )
        self.client.get("/hello/123")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/<int:helloid>")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_simple_new_semconv(self):
        expected_attrs = expected_attributes_new(
            {
                HTTP_ROUTE: "/hello/<int:helloid>",
                URL_SCHEME: "http",
            }
        )
        self.client.get("/hello/123")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/<int:helloid>")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_simple_both_semconv(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/123",
                HTTP_ROUTE: "/hello/<int:helloid>",
            }
        )
        expected_attrs.update(
            expected_attributes_new(
                {
                    HTTP_ROUTE: "/hello/<int:helloid>",
                    URL_SCHEME: "http",
                }
            )
        )
        self.client.get("/hello/123")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/<int:helloid>")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_baggage_extracted_and_active_in_handler(self):
        resp = self.client.get(
            "/baggage",
            headers={"baggage": "key1=value1,key2=value2,key3=1%2F3"},
        )
        self.assertEqual(200, resp.status_code)
        self.assertEqual(
            resp.get_json(),
            {"key1": "value1", "key2": "value2", "key3": "1/3"},
        )
        # the baggage context is detached once the request has ended
        self.assertEqual(dict(baggage.get_all()), {})

    def test_trace_response(self):
        orig = get_global_response_propagator()

        set_global_response_propagator(TraceResponsePropagator())
        response = self.client.get("/hello/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        self.assertTraceResponseHeaderMatchesSpan(
            response.headers,
            span_list[0],
        )

        set_global_response_propagator(orig)

    def test_not_recording(self):
        mock_tracer = Mock()
        mock_span = Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_span.return_value = mock_span
        with patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            self.client.get("/hello/123")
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

    def test_404_new_semconv(self):
        expected_attrs = expected_attributes_new(
            {
                HTTP_REQUEST_METHOD: "POST",
                HTTP_RESPONSE_STATUS_CODE: 404,
                URL_PATH: "/bye",
                URL_SCHEME: "http",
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

    def test_404_both_semconv(self):
        expected_attrs = expected_attributes(
            {
                HTTP_METHOD: "POST",
                HTTP_TARGET: "/bye",
                HTTP_STATUS_CODE: 404,
            }
        )
        expected_attrs.update(
            expected_attributes_new(
                {
                    HTTP_REQUEST_METHOD: "POST",
                    HTTP_RESPONSE_STATUS_CODE: 404,
                    URL_PATH: "/bye",
                    URL_SCHEME: "http",
                }
            )
        )

        resp = self.client.post("/bye")
        self.assertEqual(404, resp.status_code)
        resp.close()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "POST /bye")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_internal_error(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/500",
                HTTP_ROUTE: "/hello/<int:helloid>",
                HTTP_STATUS_CODE: 500,
            }
        )
        resp = self.client.get("/hello/500")
        self.assertEqual(500, resp.status_code)
        resp.close()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/<int:helloid>")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_internal_error_new_semconv(self):
        expected_attrs = expected_attributes_new(
            {
                URL_PATH: "/hello/500",
                HTTP_ROUTE: "/hello/<int:helloid>",
                HTTP_RESPONSE_STATUS_CODE: 500,
                ERROR_TYPE: "500",
                URL_SCHEME: "http",
            }
        )
        resp = self.client.get("/hello/500")
        self.assertEqual(500, resp.status_code)
        resp.close()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/<int:helloid>")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_internal_error_both_semconv(self):
        expected_attrs = expected_attributes(
            {
                HTTP_TARGET: "/hello/500",
                HTTP_ROUTE: "/hello/<int:helloid>",
                HTTP_STATUS_CODE: 500,
            }
        )
        expected_attrs.update(
            expected_attributes_new(
                {
                    URL_PATH: "/hello/500",
                    HTTP_RESPONSE_STATUS_CODE: 500,
                    ERROR_TYPE: "500",
                    URL_SCHEME: "http",
                }
            )
        )
        resp = self.client.get("/hello/500")
        self.assertEqual(500, resp.status_code)
        resp.close()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "GET /hello/<int:helloid>")
        self.assertEqual(span_list[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(span_list[0].attributes, expected_attrs)

    def test_exclude_lists_from_env(self):
        self.client.get("/env_excluded_arg/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

        self.client.get("/env_excluded_arg/125")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        self.client.get("/env_excluded_noarg")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        self.client.get("/env_excluded_noarg2")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

    def test_exclude_lists_from_explicit(self):
        excluded_urls = "http://localhost/explicit_excluded_arg/123,explicit_excluded_noarg"
        app = Flask(__name__)
        FlaskInstrumentor().instrument_app(app, excluded_urls=excluded_urls)
        client = app.test_client()

        client.get("/explicit_excluded_arg/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

        client.get("/explicit_excluded_arg/125")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        client.get("/explicit_excluded_noarg")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        client.get("/explicit_excluded_noarg2")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

    def test_flask_metrics(self):
        start = default_timer()
        self.client.get("/hello/123")
        self.client.get("/hello/321")
        self.client.get("/hello/756")
        duration = max(round((default_timer() - start) * 1000), 0)
        metrics = self.get_sorted_metrics(SCOPE)
        number_data_point_seen = False
        histogram_data_point_seen = False
        self.assertTrue(len(metrics) != 0)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_old)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    self.assertAlmostEqual(duration, point.sum, delta=10)
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(
                        attr,
                        _recommended_metrics_attrs_old[metric.name],
                    )
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    def test_flask_metrics_new_semconv(self):
        start = default_timer()
        self.client.get("/hello/123")
        self.client.get("/hello/321")
        self.client.get("/hello/756")
        duration_s = max(default_timer() - start, 0)
        metrics = self.get_sorted_metrics(SCOPE)
        number_data_point_seen = False
        histogram_data_point_seen = False
        self.assertTrue(len(metrics) != 0)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_new)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    self.assertAlmostEqual(duration_s, point.sum, places=1)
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

    def test_flask_metric_values(self):
        start = default_timer()
        self.client.post("/hello/756")
        self.client.post("/hello/756")
        self.client.post("/hello/756")
        duration = max(round((default_timer() - start) * 1000), 0)
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    self.assertAlmostEqual(duration, point.sum, delta=10)
                if isinstance(point, NumberDataPoint):
                    self.assertEqual(point.value, 0)

    def _assert_basic_metric(
        self,
        expected_duration_attributes,
        expected_requests_count_attributes,
        expected_histogram_explicit_bounds=None,
    ):
        # pylint: disable=too-many-nested-blocks
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    if expected_histogram_explicit_bounds is not None:
                        self.assertEqual(
                            expected_histogram_explicit_bounds,
                            point.explicit_bounds,
                        )
                    self.assertEqual(point.count, 1)
                elif isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_metric_success(self):
        self.client.get("/hello/756")
        expected_duration_attributes = {
            "http.method": "GET",
            "http.target": "/hello/<int:helloid>",
            "http.host": "localhost",
            "http.scheme": "http",
            "http.flavor": "1.1",
            "http.server_name": "localhost",
            "net.host.port": 80,
            "http.status_code": 200,
            "net.host.name": "localhost",
        }
        expected_requests_count_attributes = {
            "http.method": "GET",
            "http.host": "localhost",
            "http.scheme": "http",
            "http.flavor": "1.1",
            "http.server_name": "localhost",
        }
        self._assert_basic_metric(
            expected_duration_attributes,
            expected_requests_count_attributes,
        )

    def test_basic_metric_success_new_semconv(self):
        self.client.get("/hello/756")
        expected_duration_attributes = {
            "http.request.method": "GET",
            "url.scheme": "http",
            "http.route": "/hello/<int:helloid>",
            "network.protocol.version": "1.1",
            "http.response.status_code": 200,
        }
        expected_requests_count_attributes = {
            "http.request.method": "GET",
            "url.scheme": "http",
        }
        self._assert_basic_metric(
            expected_duration_attributes,
            expected_requests_count_attributes,
            expected_histogram_explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
        )

    def test_basic_metric_nonstandard_http_method_success(self):
        self.client.open("/hello/756", method="NONSTANDARD")
        expected_duration_attributes = {
            "http.method": "_OTHER",
            "http.host": "localhost",
            "http.scheme": "http",
            "http.flavor": "1.1",
            "http.server_name": "localhost",
            "net.host.port": 80,
            "http.status_code": 405,
            "net.host.name": "localhost",
        }
        expected_requests_count_attributes = {
            "http.method": "_OTHER",
            "http.host": "localhost",
            "http.scheme": "http",
            "http.flavor": "1.1",
            "http.server_name": "localhost",
        }
        self._assert_basic_metric(
            expected_duration_attributes,
            expected_requests_count_attributes,
        )

    def test_basic_metric_nonstandard_http_method_success_new_semconv(self):
        self.client.open("/hello/756", method="NONSTANDARD")
        expected_duration_attributes = {
            "http.request.method": "_OTHER",
            "url.scheme": "http",
            "network.protocol.version": "1.1",
            "http.response.status_code": 405,
        }
        expected_requests_count_attributes = {
            "http.request.method": "_OTHER",
            "url.scheme": "http",
        }
        self._assert_basic_metric(
            expected_duration_attributes,
            expected_requests_count_attributes,
            expected_histogram_explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
        )

    @patch.dict(
        "os.environ",
        {
            OTEL_PYTHON_INSTRUMENTATION_HTTP_CAPTURE_ALL_METHODS: "1",
        },
    )
    def test_basic_metric_nonstandard_http_method_allowed_success_new_semconv(
        self,
    ):
        self.client.open("/hello/756", method="NONSTANDARD")
        expected_duration_attributes = {
            "http.request.method": "NONSTANDARD",
            "url.scheme": "http",
            "network.protocol.version": "1.1",
            "http.response.status_code": 405,
        }
        expected_requests_count_attributes = {
            "http.request.method": "NONSTANDARD",
            "url.scheme": "http",
        }
        self._assert_basic_metric(
            expected_duration_attributes,
            expected_requests_count_attributes,
            expected_histogram_explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
        )

    def test_metric_uninstrument(self):
        self.client.delete("/hello/756")
        FlaskInstrumentor().uninstrument_app(self.app)
        self.client.delete("/hello/756")
        metrics_list = self.memory_metrics_reader.get_metrics_data()
        for resource_metric in metrics_list.resource_metrics:
            for scope_metric in resource_metric.scope_metrics:
                for metric in scope_metric.metrics:
                    for point in list(metric.data.data_points):
                        if isinstance(point, HistogramDataPoint):
                            self.assertEqual(point.count, 1)

    def test_flask_metrics_excluded_urls(self):
        start = default_timer()
        self.client.get("/env_excluded_arg/123")
        self.client.get("/env_excluded_noarg")
        self.client.get("/env_excluded_arg/789")
        duration = max(round((default_timer() - start) * 1000), 0)
        metrics_list = self.memory_metrics_reader.get_metrics_data()
        number_data_point_seen = False
        histogram_data_point_seen = False
        self.assertTrue(len(metrics_list.resource_metrics) != 0)
        for resource_metric in metrics_list.resource_metrics:
            self.assertTrue(len(resource_metric.scope_metrics) != 0)
            for scope_metric in resource_metric.scope_metrics:
                self.assertTrue(len(scope_metric.metrics) != 0)
                for metric in scope_metric.metrics:
                    self.assertIn(metric.name, _expected_metric_names_old)
                    data_points = list(metric.data.data_points)
                    self.assertEqual(len(data_points), 1)
                    for point in data_points:
                        if isinstance(point, HistogramDataPoint):
                            self.assertEqual(point.count, 0)
                            self.assertAlmostEqual(duration, point.sum, delta=10)
                            histogram_data_point_seen = True
                        if isinstance(point, NumberDataPoint):
                            number_data_point_seen = True
                        for attr in point.attributes:
                            self.assertIn(
                                attr,
                                _recommended_metrics_attrs_old[metric.name],
                            )
        self.assertTrue(number_data_point_seen)
        self.assertFalse(histogram_data_point_seen)

    def test_flask_metrics_excluded_urls_new_semconv(self):
        start = default_timer()
        self.client.get("/env_excluded_arg/123")
        self.client.get("/env_excluded_noarg")
        self.client.get("/env_excluded_arg/789")
        duration_s = max(default_timer() - start, 0)
        metrics_list = self.memory_metrics_reader.get_metrics_data()
        number_data_point_seen = False
        histogram_data_point_seen = False
        self.assertTrue(len(metrics_list.resource_metrics) != 0)
        for resource_metric in metrics_list.resource_metrics:
            self.assertTrue(len(resource_metric.scope_metrics) != 0)
            for scope_metric in resource_metric.scope_metrics:
                self.assertTrue(len(scope_metric.metrics) != 0)
                for metric in scope_metric.metrics:
                    self.assertIn(metric.name, _expected_metric_names_new)
                    data_points = list(metric.data.data_points)
                    self.assertEqual(len(data_points), 1)
                    for point in data_points:
                        if isinstance(point, HistogramDataPoint):
                            self.assertEqual(point.count, 0)
                            self.assertAlmostEqual(duration_s, point.sum, places=1)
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
        self.assertTrue(number_data_point_seen)
        self.assertFalse(histogram_data_point_seen)

    def test_duration_histogram_old_record_with_context(self):
        with patch("opentelemetry.trace.set_span_in_context") as mock_set_span:
            self.client.get("/hello/123")

            # Verify that trace.set_span_in_context was called for metrics exemplar context
            # with same trace, span ID as trace
            mock_set_span.assert_called()
            call_args = mock_set_span.call_args
            self.assertEqual(len(call_args[0]), 1)
            span_arg = call_args[0][0]
            self.assertIsNotNone(span_arg)
            finished_spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(finished_spans), 1)
            finished_span = finished_spans[0]
            self.assertEqual(span_arg.context.trace_id, finished_span.context.trace_id)
            self.assertEqual(span_arg.context.span_id, finished_span.context.span_id)

    def test_duration_histogram_new_record_with_context_new_semconv(self):
        with patch("opentelemetry.trace.set_span_in_context") as mock_set_span:
            self.client.get("/hello/123")

            # Verify that trace.set_span_in_context was called for metrics exemplar context
            # with same trace, span ID as trace
            mock_set_span.assert_called()
            call_args = mock_set_span.call_args
            self.assertEqual(len(call_args[0]), 1)
            span_arg = call_args[0][0]
            self.assertIsNotNone(span_arg)
            finished_spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(len(finished_spans), 1)
            finished_span = finished_spans[0]
            self.assertEqual(span_arg.context.trace_id, finished_span.context.trace_id)
            self.assertEqual(span_arg.context.span_id, finished_span.context.span_id)

    def test_active_requests_counter_decremented_on_error(self):
        """Regression test for https://github.com/open-telemetry/opentelemetry-python-contrib/issues/4431.
        http.server.active_requests must be decremented even when the view
        raises an exception, so it does not permanently leak.
        """
        self.client.get("/hello/123")

        resp = self.client.get("/hello/500")
        self.assertEqual(500, resp.status_code)

        metrics_list = self.memory_metrics_reader.get_metrics_data()
        active_requests_value = None
        for resource_metric in metrics_list.resource_metrics:
            for scope_metric in resource_metric.scope_metrics:
                for metric in scope_metric.metrics:
                    if metric.name != "http.server.active_requests":
                        continue
                    points = [p.value for p in metric.data.data_points if isinstance(p, NumberDataPoint)]
                    if points:
                        active_requests_value = points[-1]

        self.assertIsNotNone(
            active_requests_value,
            "http.server.active_requests metric not found",
        )
        self.assertEqual(
            0,
            active_requests_value,
            f"active_requests counter leaked: expected 0 but got {active_requests_value}",
        )


class TestProgrammaticHooks(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()

        hook_headers = (
            "hook_attr",
            "hello otel",
        )

        def request_hook_test(span, environ):
            span.update_name("name from hook")

        def response_hook_test(span, environ, response_headers):
            span.set_attribute("hook_attr", "hello world")
            response_headers.append(hook_headers)

        self.app = Flask(__name__)

        FlaskInstrumentor().instrument_app(
            self.app,
            request_hook=request_hook_test,
            response_hook=response_hook_test,
        )

        self._common_initialization()

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument_app(self.app)

    def test_hooks(self):
        expected_attrs = expected_attributes(
            {
                "http.target": "/hello/123",
                "http.route": "/hello/<int:helloid>",
                "hook_attr": "hello world",
            }
        )

        resp = self.client.get("/hello/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "name from hook")
        self.assertEqual(span_list[0].attributes, expected_attrs)
        self.assertEqual(resp.headers["hook_attr"], "hello otel")


class TestProgrammaticHooksWithoutApp(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()

        hook_headers = (
            "hook_attr",
            "hello otel without app",
        )

        def request_hook_test(span, environ):
            span.update_name("without app")

        def response_hook_test(span, environ, response_headers):
            span.set_attribute("hook_attr", "hello world without app")
            response_headers.append(hook_headers)

        FlaskInstrumentor().instrument(request_hook=request_hook_test, response_hook=response_hook_test)
        # pylint: disable=import-outside-toplevel,reimported,redefined-outer-name
        from flask import Flask  # noqa: PLC0415

        self.app = Flask(__name__)

        self._common_initialization()

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument()

    def test_no_app_hooks(self):
        expected_attrs = expected_attributes(
            {
                "http.target": "/hello/123",
                "http.route": "/hello/<int:helloid>",
                "hook_attr": "hello world without app",
            }
        )
        resp = self.client.get("/hello/123")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].name, "without app")
        self.assertEqual(span_list[0].attributes, expected_attrs)
        self.assertEqual(resp.headers["hook_attr"], "hello otel without app")


class TestProgrammaticCustomTracerProvider(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()
        resource = Resource.create({"service.name": "flask-api"})
        result = self.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result
        self.memory_exporter = exporter

        self.app = Flask(__name__)

        FlaskInstrumentor().instrument_app(self.app, tracer_provider=tracer_provider)
        self._common_initialization()

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument_app(self.app)

    def test_custom_span_name(self):
        self.client.get("/hello/123")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(span_list[0].resource.attributes["service.name"], "flask-api")


class TestProgrammaticCustomTracerProviderWithoutApp(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()
        resource = Resource.create({"service.name": "flask-api-no-app"})
        result = self.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result
        self.memory_exporter = exporter

        FlaskInstrumentor().instrument(tracer_provider=tracer_provider)
        # pylint: disable=import-outside-toplevel,reimported,redefined-outer-name
        from flask import Flask  # noqa: PLC0415

        self.app = Flask(__name__)

        self._common_initialization()

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument()

    def test_custom_span_name(self):
        self.client.get("/hello/123")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        self.assertEqual(
            span_list[0].resource.attributes["service.name"],
            "flask-api-no-app",
        )


class TestProgrammaticWrappedWithOtherFramework(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()

        self.app = Flask(__name__)
        self.app.wsgi_app = OpenTelemetryMiddleware(self.app.wsgi_app)
        FlaskInstrumentor().instrument_app(self.app)
        self._common_initialization()

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument_app(self.app)

    def test_mark_span_internal_in_presence_of_span_from_other_framework(self):
        resp = self.client.get("/hello/123")
        self.assertEqual(200, resp.status_code)
        resp.get_data()
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(trace.SpanKind.INTERNAL, span_list[0].kind)
        self.assertEqual(trace.SpanKind.SERVER, span_list[1].kind)
        self.assertEqual(span_list[0].parent.span_id, span_list[1].context.span_id)


@patch.dict(
    "os.environ",
    {
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "content-type,content-length,my-custom-header,invalid-header,my-custom-regex-header-.*,invalid-regex-header-.*,.*my-secret.*",
    },
)
class TestCustomRequestResponseHeaders(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()

        self.app = Flask(__name__)
        FlaskInstrumentor().instrument_app(self.app)

        self._common_initialization()

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument_app(self.app)

    def test_custom_request_header_added_in_server_span(self):
        headers = {
            "Custom-Test-Header-1": "Test Value 1",
            "Custom-Test-Header-2": "TestValue2,TestValue3",
            "Regex-Test-Header-1": "Regex Test Value 1",
            "regex-test-header-2": "RegexTestValue2,RegexTestValue3",
            "My-Secret-Header": "My Secret Value",
        }
        resp = self.client.get("/hello/123", headers=headers)
        self.assertEqual(200, resp.status_code)
        span = self.memory_exporter.get_finished_spans()[0]
        expected = {
            "http.request.header.custom_test_header_1": ("Test Value 1",),
            "http.request.header.custom_test_header_2": ("TestValue2,TestValue3",),
            "http.request.header.regex_test_header_1": ("Regex Test Value 1",),
            "http.request.header.regex_test_header_2": ("RegexTestValue2,RegexTestValue3",),
            "http.request.header.my_secret_header": ("[REDACTED]",),
        }
        self.assertEqual(span.kind, trace.SpanKind.SERVER)
        self.assertSpanHasAttributes(span, expected)

    def test_repeat_custom_request_header_added_in_server_span(self):
        headers = [
            ("Custom-Test-Header-1", "Test Value 1"),
            ("Custom-Test-Header-1", "Test Value 2"),
        ]
        resp = self.client.get("/hello/123", headers=headers)
        self.assertEqual(200, resp.status_code)
        span = self.memory_exporter.get_finished_spans()[0]
        expected = {
            "http.request.header.custom_test_header_1": ("Test Value 1, Test Value 2",),
        }
        self.assertEqual(span.kind, trace.SpanKind.SERVER)
        self.assertSpanHasAttributes(span, expected)

    def test_custom_request_header_not_added_in_internal_span(self):
        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span("test", kind=trace.SpanKind.SERVER):
            headers = {
                "Custom-Test-Header-1": "Test Value 1",
                "Custom-Test-Header-2": "TestValue2,TestValue3",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "regex-test-header-2": "RegexTestValue2,RegexTestValue3",
                "My-Secret-Header": "My Secret Value",
            }
            resp = self.client.get("/hello/123", headers=headers)
            self.assertEqual(200, resp.status_code)
            span = self.memory_exporter.get_finished_spans()[0]
            not_expected = {
                "http.request.header.custom_test_header_1": ("Test Value 1",),
                "http.request.header.custom_test_header_2": ("TestValue2,TestValue3",),
                "http.request.header.regex_test_header_1": ("Regex Test Value 1",),
                "http.request.header.regex_test_header_2": ("RegexTestValue2,RegexTestValue3",),
                "http.request.header.my_secret_header": ("[REDACTED]",),
            }
            self.assertEqual(span.kind, trace.SpanKind.INTERNAL)
            for key, _ in not_expected.items():
                self.assertNotIn(key, span.attributes)

    def _instrument_with_sampler(self, sampler):
        FlaskInstrumentor().uninstrument_app(self.app)
        tracer_provider, exporter = self.create_tracer_provider(sampler=sampler)
        self.addCleanup(tracer_provider.shutdown)
        self.app = Flask(__name__)
        FlaskInstrumentor().instrument_app(self.app, tracer_provider=tracer_provider)
        self._common_initialization()
        return tracer_provider, exporter

    def test_http_custom_request_headers_passed_to_sampler(self):
        expected = {
            "http.request.header.custom_test_header_1": ["test-header-value-1"],
            "http.request.header.regex_test_header_1": ["Regex Test Value 1"],
            "http.request.header.my_secret_header": ["[REDACTED]"],
        }
        sampler = CapturingSampler()
        _, exporter = self._instrument_with_sampler(sampler)

        response = self.client.get(
            "/hello/123",
            headers={
                "Custom-Test-Header-1": "test-header-value-1",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "My-Secret-Header": "My Secret Value",
                "Uncaptured-Header": "Uncaptured Value",
            },
        )
        self.assertEqual(response.status_code, 200)

        self.assertEqual(sampler.kind, trace.SpanKind.SERVER)
        self.assertEqual(_request_header_attributes(sampler.attributes), expected)

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].kind, trace.SpanKind.SERVER)
        self.assertEqual(
            _request_header_attributes(spans[0].attributes),
            {key: tuple(value) for key, value in expected.items()},
        )

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(metrics)
        for metric in metrics:
            for point in metric.data.data_points:
                self.assertEqual(_request_header_attributes(point.attributes), {})

    def test_http_custom_request_headers_control_sampling(self):
        for value, expected_span_count in (("sample", 1), ("drop", 0)):
            with self.subTest(value=value):
                sampler = CapturingSampler(required_attributes={_CUSTOM_REQUEST_HEADER_ATTRIBUTE: ["sample"]})
                _, exporter = self._instrument_with_sampler(sampler)

                response = self.client.get("/hello/123", headers={"Custom-Test-Header-1": value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(exporter.get_finished_spans()), expected_span_count)

    def test_http_custom_request_headers_not_passed_to_sampler_for_internal_span(self):
        sampler = CapturingSampler()
        tracer_provider, exporter = self._instrument_with_sampler(sampler)
        tracer = tracer_provider.get_tracer(__name__)

        with tracer.start_as_current_span("test", kind=trace.SpanKind.SERVER) as parent_span:
            self.client.get("/hello/123", headers={"Custom-Test-Header-1": "test-header-value-1"})

        self.assertEqual(sampler.kind, trace.SpanKind.INTERNAL)
        self.assertNotIn(_CUSTOM_REQUEST_HEADER_ATTRIBUTE, sampler.attributes)

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        span = spans[0]
        self.assertEqual(span.kind, trace.SpanKind.INTERNAL)
        self.assertEqual(span.parent.span_id, parent_span.get_span_context().span_id)
        self.assertNotIn(_CUSTOM_REQUEST_HEADER_ATTRIBUTE, span.attributes)

    def test_custom_response_header_added_in_server_span(self):
        resp = self.client.get("/test_custom_response_headers")
        self.assertEqual(resp.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        expected = {
            "http.response.header.content_type": ("text/plain; charset=utf-8",),
            "http.response.header.content_length": ("13",),
            "http.response.header.my_custom_header": ("my-custom-value-1,my-custom-header-2",),
            "http.response.header.my_custom_regex_header_1": ("my-custom-regex-value-1,my-custom-regex-value-2",),
            "http.response.header.my_custom_regex_header_2": ("my-custom-regex-value-3,my-custom-regex-value-4",),
            "http.response.header.my_secret_header": ("[REDACTED]",),
        }
        self.assertEqual(span.kind, trace.SpanKind.SERVER)
        self.assertSpanHasAttributes(span, expected)

    def test_repeat_custom_response_header_added_in_server_span(self):
        resp = self.client.get("/test_repeat_custom_response_headers")
        self.assertEqual(resp.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        expected = {
            "http.response.header.content_type": ("text/plain; charset=utf-8",),
            "http.response.header.my_custom_header": ("my-custom-value-1,my-custom-header-2",),
        }
        self.assertEqual(span.kind, trace.SpanKind.SERVER)
        self.assertSpanHasAttributes(span, expected)

    def test_custom_response_header_not_added_in_internal_span(self):
        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span("test", kind=trace.SpanKind.SERVER):
            resp = self.client.get("/test_custom_response_headers")
            self.assertEqual(resp.status_code, 200)
            span = self.memory_exporter.get_finished_spans()[0]
            not_expected = {
                "http.response.header.content_type": ("text/plain; charset=utf-8",),
                "http.response.header.content_length": ("13",),
                "http.response.header.my_custom_header": ("my-custom-value-1,my-custom-header-2",),
                "http.response.header.my_custom_regex_header_1": ("my-custom-regex-value-1,my-custom-regex-value-2",),
                "http.response.header.my_custom_regex_header_2": ("my-custom-regex-value-3,my-custom-regex-value-4",),
                "http.response.header.my_secret_header": ("[REDACTED]",),
            }
            self.assertEqual(span.kind, trace.SpanKind.INTERNAL)
            for key, _ in not_expected.items():
                self.assertNotIn(key, span.attributes)


class TestProgrammaticRequestBodyCapture(InstrumentationTest, WsgiTestBase):
    @staticmethod
    def _echo_endpoint():
        return request.get_data()

    @staticmethod
    def _ignore_endpoint():
        return "ok"

    @staticmethod
    def _error_endpoint():
        request.get_data()
        raise ValueError(":-(")

    def setUp(self):
        super().setUp()
        self.app = Flask(__name__)
        FlaskInstrumentor().instrument_app(
            self.app,
            capture_request_body=True,
            captured_request_body_size=1024,
        )
        self._common_initialization()
        self.app.route("/echo", methods=["POST"])(self._echo_endpoint)
        self.app.route("/ignore", methods=["POST"])(self._ignore_endpoint)
        self.app.route("/error", methods=["POST"])(self._error_endpoint)

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument_app(self.app)

    def _instrumented_client(self, capture_request_body=True, captured_request_body_size=1024):
        app = Flask(__name__)
        FlaskInstrumentor().instrument_app(
            app,
            capture_request_body=capture_request_body,
            captured_request_body_size=captured_request_body_size,
        )
        app.route("/echo", methods=["POST"])(self._echo_endpoint)
        self.addCleanup(FlaskInstrumentor().uninstrument_app, app)
        return app.test_client()

    def test_request_body_captured(self):
        response = self.client.post("/echo", data=b'{"hello": "world"}', content_type="application/json")
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')
        self.assertIsInstance(span.attributes[HTTP_REQUEST_BODY_CONTENT], str)

    def test_request_body_captured_when_read_in_before_request_hook(self):
        self.memory_exporter.clear()
        app = Flask(__name__)

        @app.before_request
        def _log_request():
            request.get_data()

        FlaskInstrumentor().instrument_app(app, capture_request_body=True)
        self.addCleanup(FlaskInstrumentor().uninstrument_app, app)
        app.route("/echo", methods=["POST"])(self._echo_endpoint)
        response = app.test_client().post(
            "/echo",
            data=b'{"hello": "world"}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_request_body_not_captured_by_default(self):
        self.memory_exporter.clear()
        app = Flask(__name__)
        FlaskInstrumentor().instrument_app(app)
        app.route("/echo", methods=["POST"])(self._echo_endpoint)
        self.addCleanup(FlaskInstrumentor().uninstrument_app, app)
        response = app.test_client().post("/echo", data=b'{"hello": "world"}', content_type="application/json")
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)

    def test_binary_request_body_captured_as_bytes(self):
        response = self.client.post("/echo", data=b"\x00\x01\xff", content_type="application/octet-stream")
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], b"\x00\x01\xff")
        self.assertIsInstance(span.attributes[HTTP_REQUEST_BODY_CONTENT], bytes)

    def test_request_body_truncated_to_captured_request_body_size(self):
        self.memory_exporter.clear()
        client = self._instrumented_client(captured_request_body_size=6)
        response = client.post("/echo", data=b'{"hello": "world"}', content_type="application/json")
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hell')

    def test_encoded_request_body_not_captured(self):
        response = self.client.post(
            "/echo",
            data=b"hello",
            content_type="text/plain",
            headers={"Content-Encoding": "gzip"},
        )
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)

    def test_unread_request_body_not_captured(self):
        response = self.client.post("/ignore", data=b"hello", content_type="text/plain")
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, span.attributes)

    def test_request_body_captured_when_handler_raises(self):
        response = self.client.post("/error", data=b'{"hello": "world"}', content_type="application/json")
        self.assertEqual(response.status_code, 500)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hello": "world"}')

    def test_invalid_captured_request_body_size_raises(self):
        with self.assertRaises(ValueError):
            FlaskInstrumentor().instrument_app(Flask(__name__), captured_request_body_size=0)

    def test_request_body_not_captured_on_internal_span(self):
        streams = []

        @self.app.route("/echo_stream", methods=["POST"])
        def _echo_stream_endpoint():
            streams.append(request.environ["wsgi.input"])
            return request.get_data()

        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span("test", kind=trace.SpanKind.SERVER):
            response = self.client.post("/echo_stream", data=b'{"hello": "world"}', content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertNotIsInstance(streams[0], CapturingStream)
        spans = self.memory_exporter.get_finished_spans()
        internal_span = next(span for span in spans if span.kind == trace.SpanKind.INTERNAL)
        self.assertNotIn(HTTP_REQUEST_BODY_CONTENT, internal_span.attributes)

    def test_request_body_not_captured_for_excluded_urls(self):
        app = Flask(__name__)
        FlaskInstrumentor().instrument_app(
            app,
            capture_request_body=True,
            excluded_urls="/excluded",
        )
        self.addCleanup(FlaskInstrumentor().uninstrument_app, app)
        streams = []

        @app.route("/excluded", methods=["POST"])
        def _excluded_endpoint():
            streams.append(request.environ["wsgi.input"])
            return request.get_data()

        response = app.test_client().post("/excluded", data=b"hello", content_type="text/plain")
        self.assertEqual(response.status_code, 200)
        self.assertNotIsInstance(streams[0], CapturingStream)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    def test_request_body_not_captured_for_non_recording_span(self):
        tracer_provider, exporter = self.create_tracer_provider(sampler=ALWAYS_OFF)
        self.addCleanup(tracer_provider.shutdown)
        app = Flask(__name__)
        FlaskInstrumentor().instrument_app(
            app,
            capture_request_body=True,
            tracer_provider=tracer_provider,
        )
        self.addCleanup(FlaskInstrumentor().uninstrument_app, app)
        streams = []

        @app.route("/echo", methods=["POST"])
        def _echo_endpoint():
            streams.append(request.environ["wsgi.input"])
            return request.get_data()

        response = app.test_client().post("/echo", data=b"hello", content_type="text/plain")
        self.assertEqual(response.status_code, 200)
        self.assertNotIsInstance(streams[0], CapturingStream)
        self.assertEqual(len(exporter.get_finished_spans()), 0)


class TestProgrammaticRequestBodyCaptureWithoutApp(InstrumentationTest, WsgiTestBase):
    def setUp(self):
        super().setUp()
        FlaskInstrumentor().instrument(capture_request_body=True, captured_request_body_size=6)
        # pylint: disable=import-outside-toplevel,reimported,redefined-outer-name
        from flask import Flask  # noqa: PLC0415

        self.app = Flask(__name__)
        self._common_initialization()
        self.app.route("/echo", methods=["POST"])(self._echo_endpoint)

    def tearDown(self):
        super().tearDown()
        with self.disable_logging():
            FlaskInstrumentor().uninstrument()

    @staticmethod
    def _echo_endpoint():
        return request.get_data()

    def test_request_body_captured_with_global_instrumentation(self):
        response = self.client.post("/echo", data=b'{"hello": "world"}', content_type="application/json")
        self.assertEqual(response.status_code, 200)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[HTTP_REQUEST_BODY_CONTENT], '{"hell')
