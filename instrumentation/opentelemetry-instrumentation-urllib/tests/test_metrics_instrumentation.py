# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0


from platform import python_implementation
from timeit import default_timer
from unittest.mock import patch
from urllib import request
from urllib.parse import urlencode

from mocket import Mocket, Mocketizer
from mocket.mocks.mockhttp import Entry, Response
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
from opentelemetry.semconv._incubating.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_BODY_SIZE,
    HTTP_CLIENT_RESPONSE_BODY_SIZE,
)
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
from opentelemetry.semconv.metrics import MetricInstruments
from opentelemetry.semconv.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_DURATION,
)
from opentelemetry.test.test_base import TestBase

SCOPE = "opentelemetry.instrumentation.urllib"


class _Http10Response(Response):
    def get_protocol_data(self, str_format_fun_name: str = "capitalize") -> bytes:
        return super().get_protocol_data(str_format_fun_name).replace(b"HTTP/1.1 ", b"HTTP/1.0 ", 1)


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

    def test_http10_protocol_version_both_semconv(self) -> None:
        url = "http://mock:8080/http10"
        Mocket.register(Entry(url, Entry.GET, responses=[_Http10Response(body=b"Hello!", status=200)]))

        start_time = default_timer()
        with request.urlopen(url) as result:
            duration_s = default_timer() - start_time
            duration_ms = max(round(duration_s * 1000), 0)
            self.assertEqual(result.version, 10)

            metrics = self.get_sorted_metrics(SCOPE)
            client_duration = next(m for m in metrics if m.name == MetricInstruments.HTTP_CLIENT_DURATION)
            client_request_duration = next(m for m in metrics if m.name == HTTP_CLIENT_REQUEST_DURATION)

            old_point = client_duration.data.data_points[0]
            new_point = client_request_duration.data.data_points[0]
            self.assertIsInstance(old_point.attributes[HTTP_FLAVOR], str)
            self.assertIsInstance(new_point.attributes[NETWORK_PROTOCOL_VERSION], str)

            self.assert_metric_expected(
                client_duration,
                self.create_histogram_data_points(
                    duration_ms,
                    attributes={
                        HTTP_STATUS_CODE: int(result.code),
                        HTTP_METHOD: "GET",
                        HTTP_URL: str(result.url),
                        HTTP_FLAVOR: "1.0",
                        HTTP_SCHEME: "http",
                        HTTP_HOST: "mock",
                        NET_PEER_NAME: "mock",
                        NET_PEER_PORT: 8080,
                    },
                ),
                est_value_delta=40,
            )
            self.assert_metric_expected(
                client_request_duration,
                self.create_histogram_data_points(
                    duration_s,
                    attributes={
                        HTTP_RESPONSE_STATUS_CODE: int(result.code),
                        HTTP_REQUEST_METHOD: "GET",
                        NETWORK_PROTOCOL_VERSION: "1.0",
                        SERVER_ADDRESS: "mock",
                        SERVER_PORT: 8080,
                    },
                    explicit_bounds=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
                ),
                est_value_delta=40,
            )
