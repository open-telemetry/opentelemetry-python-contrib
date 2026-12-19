# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0


from platform import python_implementation
from timeit import default_timer
from unittest.mock import patch
from urllib import request
from urllib.parse import urlencode

from mocket import Mocketizer
from mocket.mocks.mockhttp import Entry
from pytest import mark

from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.urllib import (  # pylint: disable=no-name-in-module,import-error
    URLLibInstrumentor,
)
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_URL,
)
from opentelemetry.semconv._incubating.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_BODY_SIZE,
    HTTP_CLIENT_RESPONSE_BODY_SIZE,
)
from opentelemetry.semconv.metrics import MetricInstruments
from opentelemetry.semconv.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_DURATION,
)
from opentelemetry.test.test_base import TestBase

SCOPE = "opentelemetry.instrumentation.urllib"


class TestUrllibMetricsInstrumentation(TestBase):
    URL = "http://mock/status/200"
    URL_POST = "http://mock/post"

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
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )
        _OpenTelemetrySemanticConventionStability._initialized = False
        self.env_patch.start()
        URLLibInstrumentor().instrument()
        self.mocketizer = Mocketizer(strict_mode=True)
        self.mocketizer.enter()
        Entry.single_register(Entry.GET, self.URL, body=b"Hello!")
        Entry.single_register(Entry.POST, self.URL_POST, body=b"Hello World!")

    def tearDown(self):
        super().tearDown()
        URLLibInstrumentor().uninstrument()
        self.mocketizer.exit()

    # Return Sequence with one histogram
    def create_histogram_data_points(self, sum_data_point, attributes, explicit_bounds=None):
        return [
            self.create_histogram_data_point(
                sum_data_point,
                1,
                sum_data_point,
                sum_data_point,
                attributes,
                explicit_bounds=explicit_bounds,
            )
        ]

    def test_basic_metric(self):
        start_time = default_timer()
        with request.urlopen(self.URL) as result:
            client_duration_estimated = (default_timer() - start_time) * 1000

            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 3)

            (
                client_duration,
                client_request_size,
                client_response_size,
            ) = metrics[:3]

            self.assertEqual(client_duration.name, MetricInstruments.HTTP_CLIENT_DURATION)

            self.assert_metric_expected(
                client_duration,
                self.create_histogram_data_points(
                    client_duration_estimated,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
                est_value_delta=40,
            )

            self.assertEqual(
                client_request_size.name,
                MetricInstruments.HTTP_CLIENT_REQUEST_SIZE,
            )
            self.assert_metric_expected(
                client_request_size,
                self.create_histogram_data_points(
                    0,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
            )

            self.assertEqual(
                client_response_size.name,
                MetricInstruments.HTTP_CLIENT_RESPONSE_SIZE,
            )
            self.assert_metric_expected(
                client_response_size,
                self.create_histogram_data_points(
                    result.length,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
            )

    def test_basic_metric_new_semconv(self):
        start_time = default_timer()
        with request.urlopen(self.URL) as result:
            duration_s = default_timer() - start_time

            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 3)

            (
                client_request_body_size,
                client_request_duration,
                client_response_body_size,
            ) = metrics[:3]

            self.assertEqual(client_request_duration.name, HTTP_CLIENT_REQUEST_DURATION)

            self.assert_metric_expected(
                client_request_duration,
                self.create_histogram_data_points(
                    duration_s,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 80,
                    },
                    explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                ),
                est_value_delta=40,
            )

            self.assertEqual(
                client_request_body_size.name,
                HTTP_CLIENT_REQUEST_BODY_SIZE,
            )
            self.assert_metric_expected(
                client_request_body_size,
                self.create_histogram_data_points(
                    0,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 80,
                    },
                ),
            )

            self.assertEqual(
                client_response_body_size.name,
                HTTP_CLIENT_RESPONSE_BODY_SIZE,
            )
            self.assert_metric_expected(
                client_response_body_size,
                self.create_histogram_data_points(
                    result.length,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 80,
                    },
                ),
            )

    def test_basic_metric_both_semconv(self):
        start_time = default_timer()
        with request.urlopen(self.URL) as result:
            duration_s = default_timer() - start_time
            duration = max(round(duration_s * 1000), 0)

            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 6)

            (
                client_duration,
                client_request_body_size,
                client_request_duration,
                client_request_size,
                client_response_body_size,
                client_response_size,
            ) = metrics[:6]

            self.assertEqual(client_duration.name, MetricInstruments.HTTP_CLIENT_DURATION)

            self.assert_metric_expected(
                client_duration,
                self.create_histogram_data_points(
                    duration,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
                est_value_delta=40,
            )

            self.assertEqual(
                client_request_size.name,
                MetricInstruments.HTTP_CLIENT_REQUEST_SIZE,
            )
            self.assert_metric_expected(
                client_request_size,
                self.create_histogram_data_points(
                    0,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
            )

            self.assertEqual(
                client_response_size.name,
                MetricInstruments.HTTP_CLIENT_RESPONSE_SIZE,
            )
            self.assert_metric_expected(
                client_response_size,
                self.create_histogram_data_points(
                    result.length,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
            )

            self.assertEqual(client_request_duration.name, HTTP_CLIENT_REQUEST_DURATION)

            self.assert_metric_expected(
                client_request_duration,
                self.create_histogram_data_points(
                    duration_s,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 80,
                    },
                    explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                ),
                est_value_delta=40,
            )

            self.assertEqual(
                client_request_body_size.name,
                HTTP_CLIENT_REQUEST_BODY_SIZE,
            )
            self.assert_metric_expected(
                client_request_body_size,
                self.create_histogram_data_points(
                    0,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 80,
                    },
                ),
            )

            self.assertEqual(
                client_response_body_size.name,
                HTTP_CLIENT_RESPONSE_BODY_SIZE,
            )
            self.assert_metric_expected(
                client_response_body_size,
                self.create_histogram_data_points(
                    result.length,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 80,
                    },
                ),
            )

    def test_basic_metric_request_not_empty(self):
        data = {"header1": "value1", "header2": "value2"}
        data_encoded = urlencode(data).encode()

        start_time = default_timer()
        with request.urlopen(self.URL_POST, data=data_encoded) as result:
            client_duration_estimated = (default_timer() - start_time) * 1000

            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 3)

            (
                client_duration,
                client_request_size,
                client_response_size,
            ) = metrics[:3]

            self.assertEqual(client_duration.name, MetricInstruments.HTTP_CLIENT_DURATION)
            self.assert_metric_expected(
                client_duration,
                self.create_histogram_data_points(
                    client_duration_estimated,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "POST",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
                est_value_delta=40,
            )

            self.assertEqual(
                client_request_size.name,
                MetricInstruments.HTTP_CLIENT_REQUEST_SIZE,
            )
            self.assert_metric_expected(
                client_request_size,
                self.create_histogram_data_points(
                    len(data_encoded),
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "POST",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
            )

            self.assertEqual(
                client_response_size.name,
                MetricInstruments.HTTP_CLIENT_RESPONSE_SIZE,
            )
            self.assert_metric_expected(
                client_response_size,
                self.create_histogram_data_points(
                    result.length,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "POST",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 80,
                    },
                ),
            )

    def test_basic_metric_with_port_both_semconv(self):
        url = "http://mock:8080/status/200"
        Entry.single_register(Entry.GET, url, body=b"Hello!")

        start_time = default_timer()
        with request.urlopen(url) as result:
            duration_s = default_timer() - start_time
            duration = max(round(duration_s * 1000), 0)

            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 6)

            (
                client_duration,
                _client_request_body_size,
                client_request_duration,
                _client_request_size,
                _client_response_body_size,
                _client_response_size,
            ) = metrics[:6]

            self.assertEqual(client_duration.name, MetricInstruments.HTTP_CLIENT_DURATION)
            self.assert_metric_expected(
                client_duration,
                self.create_histogram_data_points(
                    duration,
                    attributes={
                        "http.status_code": int(result.code),
                        "http.method": "GET",
                        "http.url": str(result.url),
                        "http.flavor": "1.1",
                        "http.scheme": "http",
                        "http.host": "mock",
                        "net.peer.name": "mock",
                        "net.peer.port": 8080,
                    },
                ),
                est_value_delta=40,
            )

            self.assertEqual(client_request_duration.name, HTTP_CLIENT_REQUEST_DURATION)
            self.assert_metric_expected(
                client_request_duration,
                self.create_histogram_data_points(
                    duration_s,
                    attributes={
                        "http.response.status_code": int(result.code),
                        "http.request.method": "GET",
                        "network.protocol.version": "1.1",
                        "server.address": "mock",
                        "server.port": 8080,
                    },
                    explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                ),
                est_value_delta=40,
            )

        # The network attributes are server-side span attributes: they belong on
        # the metric labels only and must not leak onto the client span.
        [span] = self.get_finished_spans()
        self.assertNotIn("http.host", span.attributes)
        self.assertNotIn("net.peer.name", span.attributes)
        self.assertNotIn("server.address", span.attributes)
        self.assertNotIn("server.port", span.attributes)

    @mark.skipif(python_implementation() == "PyPy", reason="Fails randomly in pypy")
    def test_metric_uninstrument(self):
        with request.urlopen(self.URL):
            metrics = self.get_sorted_metrics(SCOPE)
            self.assertEqual(len(metrics), 3)

            (
                client_duration,
                client_request_size,
                client_response_size,
            ) = metrics[:3]

            self.assertEqual(
                sum(client_duration.data.data_points[0].bucket_counts),
                1,
            )

            self.assertEqual(
                sum(client_request_size.data.data_points[0].bucket_counts),
                1,
            )
            self.assertEqual(
                sum(client_response_size.data.data_points[0].bucket_counts),
                1,
            )

        with request.urlopen(self.URL):
            metrics = self.get_sorted_metrics(SCOPE)

            self.assertEqual(len(metrics), 3)

            (
                client_duration,
                client_request_size,
                client_response_size,
            ) = metrics[:3]

            self.assertEqual(
                sum(client_duration.data.data_points[0].bucket_counts),
                2,
            )
            self.assertEqual(
                sum(client_request_size.data.data_points[0].bucket_counts),
                2,
            )
            self.assertEqual(
                sum(client_response_size.data.data_points[0].bucket_counts),
                2,
            )

        URLLibInstrumentor().uninstrument()

        with request.urlopen(self.URL):
            metrics = self.get_sorted_metrics(SCOPE)

            self.assertEqual(len(metrics), 3)

            (
                client_duration,
                client_request_size,
                client_response_size,
            ) = metrics[:3]

            self.assertEqual(len(metrics), 3)

            self.assertEqual(
                sum(client_duration.data.data_points[0].bucket_counts),
                2,
            )
            self.assertEqual(
                sum(client_request_size.data.data_points[0].bucket_counts),
                2,
            )

            self.assertEqual(
                sum(client_response_size.data.data_points[0].bucket_counts),
                2,
            )

    def test_content_length_repeated_and_invalid_values(self) -> None:
        cases = [
            ("repeated_identical", "http://mock/repeated", "5, 5", b"Hello", 5),
            ("repeated_whitespace", "http://mock/whitespace", " 5 , 5 ", b"Hello", 5),
            ("conflicting", "http://mock/conflicting", "5, 10", b"Hello", 0),
            ("invalid", "http://mock/invalid", "invalid", b"Hello", 0),
        ]
        for label, url, header_value, body, expected_size in cases:
            with self.subTest(case=label):
                Entry.single_register(
                    Entry.GET,
                    url,
                    body=body,
                    headers={"Content-Length": header_value},
                )
                with request.urlopen(url) as resp:
                    self.assertEqual(resp.getcode(), 200)
                    self.assertEqual(resp.read(), body)

                metrics = self.get_sorted_metrics(SCOPE)
                response_size_metric = next(
                    metric for metric in metrics if metric.name == MetricInstruments.HTTP_CLIENT_RESPONSE_SIZE
                )
                data_point = next(
                    dp for dp in response_size_metric.data.data_points if dp.attributes.get(HTTP_URL) == url
                )
                self.assertEqual(data_point.sum, expected_size)
