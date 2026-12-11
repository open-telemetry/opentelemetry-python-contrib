# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=too-many-lines

import gc as _gc
import logging
import unittest
import weakref as _weakref
from contextlib import ExitStack
from timeit import default_timer
from typing import Any, Final, cast
from unittest.mock import Mock, call, patch

import fastapi
import pytest
from fastapi.background import BackgroundTasks
from fastapi.middleware.asyncexitstack import AsyncExitStackMiddleware
from fastapi.middleware.httpsredirect import HTTPSRedirectMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.background import BackgroundTask
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Receive, Scope, Send

import opentelemetry.instrumentation.fastapi as otel_fastapi
from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
    _server_active_requests_count_attrs_new,
    _server_active_requests_count_attrs_old,
    _server_duration_attrs_new,
    _server_duration_attrs_old,
)
from opentelemetry.instrumentation.asgi import (
    OTEL_PYTHON_ASGI_EXCLUDE_SPANS,
    OpenTelemetryMiddleware,
)
from opentelemetry.instrumentation.auto_instrumentation._load import (
    _load_instrumentors,
)
from opentelemetry.instrumentation.dependencies import DependencyConflict
from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
    NumberDataPoint,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_FLAVOR,
    HTTP_HOST,
    HTTP_METHOD,
    HTTP_SCHEME,
    HTTP_SERVER_NAME,
    HTTP_STATUS_CODE,
    HTTP_TARGET,
    HTTP_URL,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_HOST_PORT,
)
from opentelemetry.semconv.attributes.exception_attributes import (
    EXCEPTION_TYPE,
)
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
)
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PROTOCOL_VERSION,
)
from opentelemetry.semconv.attributes.url_attributes import URL_SCHEME
from opentelemetry.test.globals_test import reset_trace_globals
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace.status import StatusCode
from opentelemetry.util._importlib_metadata import entry_points
from opentelemetry.util.http import (
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE,
    get_excluded_urls,
)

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
    "http.server.duration": {
        *_server_duration_attrs_old,
        HTTP_TARGET,
    },
    "http.server.response.size": {
        *_server_duration_attrs_old,
        HTTP_TARGET,
    },
    "http.server.request.size": {
        *_server_duration_attrs_old,
        HTTP_TARGET,
    },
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


class CustomMiddleware:
    def __init__(self, app: fastapi.FastAPI) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope["nonstandard_field"] = "here"
        await self.app(scope, receive, send)


class CustomRoute(APIRoute):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        assert "nonstandard_field" in scope
        return super().matches(scope)


SCOPE = "opentelemetry.instrumentation.fastapi"


class TestBaseFastAPI(TestBase):
    def _create_app(self):
        app = self._create_fastapi_app()
        self._instrumentor.instrument_app(
            app=app,
            server_request_hook=getattr(self, "server_request_hook", None),
            client_request_hook=getattr(self, "client_request_hook", None),
            client_response_hook=getattr(self, "client_response_hook", None),
        )
        return app

    def _create_app_explicit_excluded_urls(self):
        app = self._create_fastapi_app()
        to_exclude = "/user/123,/foobar"
        self._instrumentor.instrument_app(
            app,
            excluded_urls=to_exclude,
            server_request_hook=getattr(self, "server_request_hook", None),
            client_request_hook=getattr(self, "client_request_hook", None),
            client_response_hook=getattr(self, "client_response_hook", None),
        )
        return app

    @classmethod
    def setUpClass(cls):
        if cls is TestBaseFastAPI:
            raise unittest.SkipTest(f"{cls.__name__} is an abstract base class")

        super().setUpClass()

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
                "OTEL_PYTHON_FASTAPI_EXCLUDED_URLS": "/exclude/123,healthzz",
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )
        _OpenTelemetrySemanticConventionStability._initialized = False
        self.env_patch.start()
        self.exclude_patch = patch(
            "opentelemetry.instrumentation.fastapi._excluded_urls_from_env",
            get_excluded_urls("FASTAPI"),
        )
        self.exclude_patch.start()
        self._instrumentor = otel_fastapi.FastAPIInstrumentor()
        self._app = self._create_app()
        self._app.add_middleware(HTTPSRedirectMiddleware)
        self._app.add_middleware(CustomMiddleware)
        self._client = TestClient(self._app, base_url="https://testserver:443")
        # run the lifespan, initialize the middleware stack
        # this is more in-line with what happens in a real application when the server starts up
        self._exit_stack = ExitStack()
        self._exit_stack.enter_context(self._client)

    def tearDown(self):
        self._exit_stack.close()
        super().tearDown()
        self.env_patch.stop()
        self.exclude_patch.stop()
        with self.disable_logging():
            self._instrumentor.uninstrument()
            self._instrumentor.uninstrument_app(self._app)

    @staticmethod
    def _create_fastapi_app():
        app = fastapi.FastAPI()
        sub_app = fastapi.FastAPI()
        custom_router = fastapi.APIRouter(route_class=CustomRoute)

        @sub_app.get("/home")
        async def _home():
            return {"message": "sub hi"}

        @app.get("/foobar")
        async def _foobar():
            return {"message": "hello world"}

        @app.get("/user/{username}")
        async def _user(username: str):
            return {"message": username}

        @app.get("/exclude/{param}")
        async def _exclude(param: str):
            return {"message": param}

        @app.get("/healthzz")
        async def _health():
            return {"message": "ok"}

        @app.get("/error")
        async def _error():
            raise UnhandledException("This is an unhandled exception")

        @custom_router.get("/success")
        async def _():
            return None

        app.include_router(custom_router, prefix="/custom-router")

        app.mount("/sub", app=sub_app)
        app.host("testserver2", sub_app)

        return app


class UnhandledException(Exception):
    pass


class TestBaseManualFastAPI(TestBaseFastAPI):
    @classmethod
    def setUpClass(cls):
        if cls is TestBaseManualFastAPI:
            raise unittest.SkipTest(f"{cls.__name__} is an abstract base class")

        super().setUpClass()

    def test_fastapi_unhandled_exception(self):
        """If the application has an unhandled error the instrumentation should capture that a 500 response is returned."""
        try:
            resp = self._client.get("/error")
            assert resp.status_code == 500, (
                resp.content
            )  # pragma: no cover, for debugging this test if an exception is _not_ raised
        except UnhandledException:
            pass
        else:
            self.fail("Expected UnhandledException")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        span = spans[0]
        assert span.name == "GET /error http send"
        assert span.attributes[HTTP_STATUS_CODE] == 500
        span = spans[2]
        assert span.name == "GET /error"
        assert span.attributes[HTTP_TARGET] == "/error"

    def test_sub_app_fastapi_call(self):
        """
        This test is to ensure that a span in case of a sub app targeted contains the correct server url

        As this test case covers manual instrumentation, we won't see any additional spans for the sub app.
        In this case all generated spans might suffice the requirements for the attributes already
        (as the testcase is not setting a root_path for the outer app here)
        """

        self._client.get("/sub/home")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            # As we are only looking to the "outer" app, we would see only the "GET /sub" spans
            self.assertIn("GET /sub", span.name)

        # We now want to specifically test all spans including the
        # - HTTP_TARGET
        # - HTTP_URL
        # attributes to be populated with the expected values
        spans_with_http_attributes = [
            span for span in spans if (HTTP_URL in span.attributes or HTTP_TARGET in span.attributes)
        ]

        # We expect only one span to have the HTTP attributes set (the SERVER span from the app itself)
        # the sub app is not instrumented with manual instrumentation tests.
        self.assertEqual(1, len(spans_with_http_attributes))

        for span in spans_with_http_attributes:
            self.assertEqual("/sub/home", span.attributes[HTTP_TARGET])
        self.assertEqual(
            "https://testserver/sub/home",
            span.attributes[HTTP_URL],
        )

    def test_custom_api_router(self):
        """
        This test is to ensure that custom API routers the OpenTelemetryMiddleware does not cause issues with
        custom API routers that depend on non-standard fields on the ASGI scope.
        """
        resp: Final = self._client.get("/custom-router/success")
        spans: Final = self.memory_exporter.get_finished_spans()
        spans_with_http_attributes = [
            span for span in spans if (HTTP_URL in span.attributes or HTTP_TARGET in span.attributes)
        ]
        self.assertEqual(200, resp.status_code)
        for span in spans_with_http_attributes:
            self.assertEqual("/custom-router/success", span.attributes[HTTP_TARGET])
            self.assertEqual(
                "https://testserver/custom-router/success",
                span.attributes[HTTP_URL],
            )

    def test_included_router_route_details(self):
        """
        Regression test for
        https://github.com/open-telemetry/opentelemetry-python-contrib/issues/4699

        FastAPI 0.137 added intermediate ``_IncludedRouter`` objects to
        ``app.routes`` that do not expose a ``path`` attribute. Resolving the
        route details for a request to an ``include_router``-added route must
        not raise ``AttributeError`` and must still report the templated route.
        """
        app = fastapi.FastAPI()
        router = fastapi.APIRouter()

        @router.get("/items/{item_id}")
        async def _read_item(item_id: str):
            return {"item_id": item_id}

        app.include_router(router, prefix="/api")
        self._instrumentor.instrument_app(app)
        try:
            client = TestClient(app)
            resp = client.get("/api/items/123")
            self.assertEqual(200, resp.status_code)
            spans = self.memory_exporter.get_finished_spans()
            self.assertTrue(spans)
            server_span = spans[-1]
            self.assertEqual("/api/items/{item_id}", server_span.attributes[HTTP_ROUTE])
            self.assertIn("GET /api/items/{item_id}", server_span.name)
        finally:
            self._instrumentor.uninstrument_app(app)

    def test_custom_route_preserves_templated_path(self):
        class CustomPathRoute(BaseRoute):
            path = "/widgets/{widget_id}"

            def matches(self, scope: Scope) -> tuple[Match, Scope]:
                return Match.FULL, scope

            def url_path_for(self, name: str, /, **path_params: Any) -> Any:
                raise NotImplementedError()

            async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
                raise NotImplementedError()

        app = fastapi.FastAPI()
        app.router.routes = [CustomPathRoute()]
        scope = cast(
            Scope,
            {"type": "http", "app": app, "path": "/widgets/42"},
        )

        with patch.object(otel_fastapi, "iter_route_contexts", None):
            self.assertEqual("/widgets/{widget_id}", otel_fastapi._get_route_details(scope))

    def test_host_fastapi_call(self):
        client = TestClient(self._app, base_url="https://testserver2:443")
        client.get("/")
        spans = self.memory_exporter.get_finished_spans()

        spans_with_http_attributes = [
            span for span in spans if (HTTP_URL in span.attributes or HTTP_TARGET in span.attributes)
        ]

        self.assertEqual(1, len(spans_with_http_attributes))

        for span in spans_with_http_attributes:
            self.assertEqual("/", span.attributes[HTTP_TARGET])
            self.assertEqual(
                "https://testserver2/",
                span.attributes[HTTP_URL],
            )


class TestBaseAutoFastAPI(TestBaseFastAPI):
    @classmethod
    def setUpClass(cls):
        if cls is TestBaseAutoFastAPI:
            raise unittest.SkipTest(f"{cls.__name__} is an abstract base class")

        super().setUpClass()

    def test_sub_app_fastapi_call(self):
        """
        This test is to ensure that a span in case of a sub app targeted contains the correct server url

        As this test case covers auto instrumentation, we will see additional spans for the sub app.
        In this case all generated spans might suffice the requirements for the attributes already
        (as the testcase is not setting a root_path for the outer app here)
        """

        self._client.get("/sub/home")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 6)

        for span in spans:
            # As we are only looking to the "outer" app, we would see only the "GET /sub" spans
            #   -> the outer app is not aware of the sub_apps internal routes
            sub_in = "GET /sub" in span.name
            # The sub app spans are named GET /home as from the sub app perspective the request targets /home
            #   -> the sub app is technically not aware of the /sub prefix
            home_in = "GET /home" in span.name

            # We expect the spans to be either from the outer app or the sub app
            self.assertTrue(
                sub_in or home_in,
                f"Span {span.name} does not have /sub or /home in its name",
            )

        # We now want to specifically test all spans including the
        # - HTTP_TARGET
        # - HTTP_URL
        # attributes to be populated with the expected values
        spans_with_http_attributes = [
            span for span in spans if (HTTP_URL in span.attributes or HTTP_TARGET in span.attributes)
        ]

        # We now expect spans with attributes from both the app and its sub app
        self.assertEqual(2, len(spans_with_http_attributes))

        for span in spans_with_http_attributes:
            self.assertEqual("/sub/home", span.attributes[HTTP_TARGET])
        self.assertEqual(
            "https://testserver/sub/home",
            span.attributes[HTTP_URL],
        )


# pylint: disable=too-many-public-methods
class TestFastAPIManualInstrumentation(TestBaseManualFastAPI):
    def test_instrument_app_with_instrument(self):
        if not isinstance(self, TestAutoInstrumentation):
            self._instrumentor.instrument()
        self._client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertIn("GET /foobar", span.name)
            self.assertEqual(
                span.instrumentation_scope.name,
                SCOPE,
            )

    def test_uninstrument_app(self):
        self._client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)

        self._instrumentor.uninstrument_app(self._app)
        self.assertFalse(isinstance(self._app.user_middleware[0].cls, OpenTelemetryMiddleware))
        self._client = TestClient(self._app)
        resp = self._client.get("/foobar")
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

    def test_uninstrument_app_after_instrument(self):
        if not isinstance(self, TestAutoInstrumentation):
            self._instrumentor.instrument()
        self._instrumentor.uninstrument_app(self._app)
        self._client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)

    def test_basic_fastapi_call(self):
        self._client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertIn("GET /foobar", span.name)

    def test_background_task_span_parents_inner_spans(self):
        """Regression test for #4251: spans created inside a FastAPI
        BackgroundTask must be children of a dedicated background-task span
        instead of the already-closed request span."""
        self.memory_exporter.clear()
        app = fastapi.FastAPI()
        self._instrumentor.instrument_app(app)
        tracer = self.tracer_provider.get_tracer(__name__)

        async def background_notify():
            with tracer.start_as_current_span("inside-background-task"):
                pass

        @app.post("/checkout")
        async def checkout(background_tasks: BackgroundTasks):
            background_tasks.add_task(background_notify)
            return {"status": "processing"}

        with TestClient(app) as client:
            response = client.post("/checkout")
        self.assertEqual(200, response.status_code)
        spans = self.memory_exporter.get_finished_spans()
        request_span = next(span for span in spans if span.name == "POST /checkout")
        background_span = next(span for span in spans if span.name == "BackgroundTask background_notify")
        inner_span = next(span for span in spans if span.name == "inside-background-task")
        self.assertIsNotNone(background_span.parent)
        self.assertEqual(
            background_span.parent.span_id,
            request_span.context.span_id,
        )
        self.assertIsNotNone(inner_span.parent)
        self.assertEqual(
            inner_span.parent.span_id,
            background_span.context.span_id,
        )
        otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_fastapi_route_attribute_added(self):
        """Ensure that fastapi routes are used as the span name."""
        self._client.get("/user/123")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertIn("GET /user/{username}", span.name)
        self.assertEqual(spans[-1].attributes[HTTP_ROUTE], "/user/{username}")
        # ensure that at least one attribute that is populated by
        # the asgi instrumentation is successfully feeding though.
        self.assertEqual(spans[-1].attributes[HTTP_FLAVOR], "1.1")

    def test_fastapi_excluded_urls(self):
        """Ensure that given fastapi routes are excluded."""
        self._client.get("/exclude/123")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)
        self._client.get("/healthzz")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)

    def test_fastapi_excluded_urls_not_env(self):
        """Ensure that given fastapi routes are excluded when passed explicitly (not in the environment)"""
        app = self._create_app_explicit_excluded_urls()
        client = TestClient(app)
        client.get("/user/123")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)
        client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)

    def test_fastapi_metrics(self):
        self._client.get("/foobar")
        self._client.get("/foobar")
        self._client.get("/foobar")
        number_data_point_seen = False
        histogram_data_point_seen = False
        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) == 3)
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

    def test_fastapi_metrics_new_semconv(self):
        self._client.get("/foobar")
        self._client.get("/foobar")
        self._client.get("/foobar")
        number_data_point_seen = False
        histogram_data_point_seen = False
        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) == 3)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_new)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(attr, _recommended_attrs_new[metric.name])
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    def test_fastapi_metrics_both_semconv(self):
        self._client.get("/foobar")
        self._client.get("/foobar")
        self._client.get("/foobar")
        number_data_point_seen = False
        histogram_data_point_seen = False
        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(len(metrics) == 5)
        for metric in metrics:
            self.assertIn(metric.name, _expected_metric_names_both)
            data_points = list(metric.data.data_points)
            self.assertEqual(len(data_points), 1)
            for point in data_points:
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 3)
                    histogram_data_point_seen = True
                if isinstance(point, NumberDataPoint):
                    number_data_point_seen = True
                for attr in point.attributes:
                    self.assertIn(attr, _recommended_attrs_both[metric.name])
        self.assertTrue(number_data_point_seen and histogram_data_point_seen)

    def test_basic_metric_success(self):
        start = default_timer()
        self._client.get("/foobar")
        duration = max(round((default_timer() - start) * 1000), 0)
        expected_duration_attributes = {
            HTTP_METHOD: "GET",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
            NET_HOST_PORT: 443,
            HTTP_STATUS_CODE: 200,
            HTTP_TARGET: "/foobar",
        }
        expected_requests_count_attributes = {
            HTTP_METHOD: "GET",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.count, 1)
                    self.assertAlmostEqual(duration, point.sum, delta=350)
                if isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_metric_success_new_semconv(self):
        start = default_timer()
        self._client.get("/foobar")
        duration_s = max(default_timer() - start, 0)
        expected_duration_attributes = {
            HTTP_REQUEST_METHOD: "GET",
            URL_SCHEME: "https",
            NETWORK_PROTOCOL_VERSION: "1.1",
            HTTP_RESPONSE_STATUS_CODE: 200,
            HTTP_ROUTE: "/foobar",
        }
        expected_requests_count_attributes = {
            HTTP_REQUEST_METHOD: "GET",
            URL_SCHEME: "https",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s * 0.1, point.sum, places=1)
                    elif metric.name in (
                        "http.server.response.body.size",
                        "http.server.request.body.size",
                    ):
                        self.assertEqual(25, point.sum)
                if isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_metric_success_both_semconv(self):
        start = default_timer()
        self._client.get("/foobar")
        duration = max(round((default_timer() - start) * 1000), 0)
        duration_s = max(default_timer() - start, 0)
        expected_duration_attributes_old = {
            HTTP_METHOD: "GET",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
            NET_HOST_PORT: 443,
            HTTP_STATUS_CODE: 200,
            HTTP_TARGET: "/foobar",
        }
        expected_duration_attributes_new = {
            HTTP_REQUEST_METHOD: "GET",
            URL_SCHEME: "https",
            NETWORK_PROTOCOL_VERSION: "1.1",
            HTTP_RESPONSE_STATUS_CODE: 200,
            HTTP_ROUTE: "/foobar",
        }
        expected_requests_count_attributes = {
            HTTP_METHOD: "GET",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
            HTTP_REQUEST_METHOD: "GET",
            URL_SCHEME: "https",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    self.assertAlmostEqual(duration, point.sum, delta=350)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s * 0.1, point.sum, places=1)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name in (
                        "http.server.response.body.size",
                        "http.server.request.body.size",
                    ):
                        self.assertEqual(25, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.duration":
                        self.assertAlmostEqual(duration, point.sum, delta=350)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                    elif metric.name in (
                        "http.server.response.size",
                        "http.server.request.size",
                    ):
                        self.assertEqual(25, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                if isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_metric_nonstandard_http_method_success(self):
        start = default_timer()
        self._client.request("NONSTANDARD", "/foobar")
        duration = max(round((default_timer() - start) * 1000), 0)
        expected_duration_attributes = {
            HTTP_METHOD: "_OTHER",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
            NET_HOST_PORT: 443,
            HTTP_STATUS_CODE: 405,
            HTTP_TARGET: "/foobar",
        }
        expected_requests_count_attributes = {
            HTTP_METHOD: "_OTHER",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.count, 1)
                    self.assertAlmostEqual(duration, point.sum, delta=350)
                if isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_metric_nonstandard_http_method_success_new_semconv(self):
        start = default_timer()
        self._client.request("NONSTANDARD", "/foobar")
        duration_s = max(default_timer() - start, 0)
        expected_duration_attributes = {
            HTTP_REQUEST_METHOD: "_OTHER",
            URL_SCHEME: "https",
            NETWORK_PROTOCOL_VERSION: "1.1",
            HTTP_RESPONSE_STATUS_CODE: 405,
            HTTP_ROUTE: "/foobar",
        }
        expected_requests_count_attributes = {
            HTTP_REQUEST_METHOD: "_OTHER",
            URL_SCHEME: "https",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertDictEqual(
                        expected_duration_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s * 0.1, point.sum, places=1)
                    elif metric.name == "http.server.response.body.size":
                        self.assertEqual(31, point.sum)
                    elif metric.name == "http.server.request.body.size":
                        self.assertEqual(25, point.sum)
                if isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_metric_nonstandard_http_method_success_both_semconv(self):
        start = default_timer()
        self._client.request("NONSTANDARD", "/foobar")
        duration = max(round((default_timer() - start) * 1000), 0)
        duration_s = max(default_timer() - start, 0)
        expected_duration_attributes_old = {
            HTTP_METHOD: "_OTHER",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
            NET_HOST_PORT: 443,
            HTTP_STATUS_CODE: 405,
            HTTP_TARGET: "/foobar",
        }
        expected_duration_attributes_new = {
            HTTP_REQUEST_METHOD: "_OTHER",
            URL_SCHEME: "https",
            NETWORK_PROTOCOL_VERSION: "1.1",
            HTTP_RESPONSE_STATUS_CODE: 405,
            HTTP_ROUTE: "/foobar",
        }
        expected_requests_count_attributes = {
            HTTP_METHOD: "_OTHER",
            HTTP_HOST: "testserver:443",
            HTTP_SCHEME: "https",
            HTTP_FLAVOR: "1.1",
            HTTP_SERVER_NAME: "testserver",
            HTTP_REQUEST_METHOD: "_OTHER",
            URL_SCHEME: "https",
        }
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s * 0.1, point.sum, places=1)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.response.body.size":
                        self.assertEqual(31, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.request.body.size":
                        self.assertEqual(25, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_new,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.duration":
                        self.assertAlmostEqual(duration, point.sum, delta=350)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.response.size":
                        self.assertEqual(31, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                    elif metric.name == "http.server.request.size":
                        self.assertEqual(25, point.sum)
                        self.assertDictEqual(
                            expected_duration_attributes_old,
                            dict(point.attributes),
                        )
                if isinstance(point, NumberDataPoint):
                    self.assertDictEqual(
                        expected_requests_count_attributes,
                        dict(point.attributes),
                    )
                    self.assertEqual(point.value, 0)

    def test_basic_post_request_metric_success(self):
        start = default_timer()
        response = self._client.post(
            "/foobar",
            json={"foo": "bar"},
        )
        duration = max(round((default_timer() - start) * 1000), 0)
        response_size = int(response.headers.get("content-length"))
        request_size = int(response.request.headers.get("content-length"))
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.duration":
                        self.assertAlmostEqual(duration, point.sum, delta=350)
                    elif metric.name == "http.server.response.size":
                        self.assertEqual(response_size, point.sum)
                    elif metric.name == "http.server.request.size":
                        self.assertEqual(request_size, point.sum)
                if isinstance(point, NumberDataPoint):
                    self.assertEqual(point.value, 0)

    def test_basic_post_request_metric_success_new_semconv(self):
        start = default_timer()
        response = self._client.post(
            "/foobar",
            json={"foo": "bar"},
        )
        duration_s = max(default_timer() - start, 0)
        response_size = int(response.headers.get("content-length"))
        request_size = int(response.request.headers.get("content-length"))
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s * 0.1, point.sum, places=1)
                    elif metric.name == "http.server.response.body.size":
                        self.assertEqual(response_size, point.sum)
                    elif metric.name == "http.server.request.body.size":
                        self.assertEqual(request_size, point.sum)
                if isinstance(point, NumberDataPoint):
                    self.assertEqual(point.value, 0)

    def test_basic_post_request_metric_success_both_semconv(self):
        start = default_timer()
        response = self._client.post(
            "/foobar",
            json={"foo": "bar"},
        )
        duration = max(round((default_timer() - start) * 1000), 0)
        duration_s = max(default_timer() - start, 0)
        response_size = int(response.headers.get("content-length"))
        request_size = int(response.request.headers.get("content-length"))
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                    if metric.name == "http.server.request.duration":
                        self.assertAlmostEqual(duration_s * 0.1, point.sum, places=1)
                    elif metric.name == "http.server.response.body.size":
                        self.assertEqual(response_size, point.sum)
                    elif metric.name == "http.server.request.body.size":
                        self.assertEqual(request_size, point.sum)
                    elif metric.name == "http.server.duration":
                        self.assertAlmostEqual(duration, point.sum, delta=350)
                    elif metric.name == "http.server.response.size":
                        self.assertEqual(response_size, point.sum)
                    elif metric.name == "http.server.request.size":
                        self.assertEqual(request_size, point.sum)
                if isinstance(point, NumberDataPoint):
                    self.assertEqual(point.value, 0)

    def test_uninstrument_app_restores_background_task_call(self):
        """Regression test for #4251: uninstrumentation must restore the
        original BackgroundTask.__call__ after FastAPI patches it."""
        self.assertTrue(hasattr(BackgroundTask, "_otel_original_call"))
        self._instrumentor.uninstrument_app(self._app)
        self.assertFalse(hasattr(BackgroundTask, "_otel_original_call"))

    def test_background_task_span_not_duplicated_on_double_instrument_app(
        self,
    ):
        """Regression test for #4251: repeated instrument_app calls must not
        wrap BackgroundTask.__call__ multiple times or duplicate spans."""
        self.memory_exporter.clear()
        app = fastapi.FastAPI()
        self._instrumentor.instrument_app(app)
        self._instrumentor.instrument_app(app)
        tracer = self.tracer_provider.get_tracer(__name__)

        async def background_notify():
            with tracer.start_as_current_span("inside-background-task"):
                pass

        @app.post("/checkout")
        async def checkout(background_tasks: BackgroundTasks):
            background_tasks.add_task(background_notify)
            return {"status": "processing"}

        with TestClient(app) as client:
            response = client.post("/checkout")
        self.assertEqual(200, response.status_code)
        spans = self.memory_exporter.get_finished_spans()
        background_spans = [span for span in spans if span.name == "BackgroundTask background_notify"]
        inner_spans = [span for span in spans if span.name == "inside-background-task"]
        self.assertEqual(len(background_spans), 1)
        self.assertEqual(len(inner_spans), 1)
        otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_metric_uninstrument_app(self):
        self._client.get("/foobar")
        self._instrumentor.uninstrument_app(self._app)
        self._client.get("/foobar")
        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                if isinstance(point, NumberDataPoint):
                    self.assertEqual(point.value, 0)

    def test_metric_uninstrument(self):
        if not isinstance(self, TestAutoInstrumentation):
            self._instrumentor.instrument()
        self._client.get("/foobar")
        self._instrumentor.uninstrument()
        self._client.get("/foobar")

        metrics = self.get_sorted_metrics(SCOPE)
        for metric in metrics:
            for point in list(metric.data.data_points):
                if isinstance(point, HistogramDataPoint):
                    self.assertEqual(point.count, 1)
                if isinstance(point, NumberDataPoint):
                    self.assertEqual(point.value, 0)

    @staticmethod
    def _create_fastapi_app():
        app = fastapi.FastAPI()
        sub_app = fastapi.FastAPI()
        custom_router = fastapi.APIRouter(route_class=CustomRoute)

        @sub_app.get("/home")
        async def _home():
            return {"message": "sub hi"}

        @app.get("/foobar")
        async def _foobar():
            return {"message": "hello world"}

        @app.get("/user/{username}")
        async def _user(username: str):
            return {"message": username}

        @app.get("/exclude/{param}")
        async def _exclude(param: str):
            return {"message": param}

        @app.get("/healthzz")
        async def _health():
            return {"message": "ok"}

        @app.get("/error")
        async def _error():
            raise UnhandledException("This is an unhandled exception")

        @custom_router.get("/success")
        async def _():
            return None

        app.include_router(custom_router, prefix="/custom-router")

        app.mount("/sub", app=sub_app)

        return app


class TestFastAPIManualInstrumentationHooks(TestBaseFastAPI):
    def _create_app(self):
        def server_request_hook(span: trace.Span, scope: dict[str, Any]):
            span.update_name("name from server hook")

        def client_request_hook(
            receive_span: trace.Span,
            scope: dict[str, Any],
            message: dict[str, Any],
        ):
            receive_span.update_name("name from client hook")
            receive_span.set_attribute("attr-from-request-hook", "set")

        def client_response_hook(
            send_span: trace.Span,
            scope: dict[str, Any],
            message: dict[str, Any],
        ):
            send_span.update_name("name from response hook")
            send_span.set_attribute("attr-from-response-hook", "value")

        self._instrumentor.instrument(
            server_request_hook=server_request_hook,
            client_request_hook=client_request_hook,
            client_response_hook=client_response_hook,
        )

        app = self._create_fastapi_app()

        return app

    def test_hooks(self):
        self._client.get("/foobar")

        spans = cast(
            list[ReadableSpan],
            self.sorted_spans(self.memory_exporter.get_finished_spans()),
        )
        self.assertEqual(len(spans), 3)

        server_span = spans[2]
        self.assertEqual(server_span.name, "name from server hook")

        response_spans = spans[:2]
        for span in response_spans:
            self.assertEqual(span.name, "name from response hook")
            self.assertSpanHasAttributes(span, {"attr-from-response-hook": "value"})


class TestAutoInstrumentation(TestBaseAutoFastAPI):
    """Test the auto-instrumented variant

    Extending the manual instrumentation as most test cases apply
    to both.
    """

    def test_entry_point_exists(self):
        (ep,) = entry_points(group="opentelemetry_instrumentor")
        self.assertEqual(ep.name, "fastapi")

    @staticmethod
    def _instrumentation_loaded_successfully_call():
        return call("Instrumented %s", "fastapi")

    @staticmethod
    def _instrumentation_failed_to_load_call(dependency_conflict):
        return call(dependency_conflict._format_message("fastapi"))

    @patch("opentelemetry.instrumentation.auto_instrumentation._load._logger")
    def test_instruments_with_fastapi_installed(self, mock_logger):
        mock_distro = Mock()
        mock_distro.load_instrumentor.return_value = None
        _load_instrumentors(mock_distro)
        self.assertEqual(len(mock_distro.load_instrumentor.call_args_list), 1)
        (ep,) = mock_distro.load_instrumentor.call_args.args
        self.assertEqual(ep.name, "fastapi")
        mock_logger.debug.assert_has_calls([self._instrumentation_loaded_successfully_call()])

    @patch("opentelemetry.instrumentation.auto_instrumentation._load.get_dist_dependency_conflicts")
    @patch("opentelemetry.instrumentation.auto_instrumentation._load._logger")
    def test_instruments_with_old_fastapi_installed(self, mock_logger, mock_dep):  # pylint: disable=no-self-use
        dependency_conflict = DependencyConflict("0.58", "0.57")
        mock_distro = Mock()
        mock_dep.return_value = dependency_conflict
        _load_instrumentors(mock_distro)
        mock_distro.load_instrumentor.assert_not_called()
        mock_logger.error.assert_has_calls([self._instrumentation_failed_to_load_call(dependency_conflict)])

    @patch("opentelemetry.instrumentation.auto_instrumentation._load.get_dist_dependency_conflicts")
    @patch("opentelemetry.instrumentation.auto_instrumentation._load._logger")
    def test_instruments_without_fastapi_installed(self, mock_logger, mock_dep):  # pylint: disable=no-self-use
        dependency_conflict = DependencyConflict("0.58", None)
        mock_distro = Mock()
        mock_dep.return_value = dependency_conflict
        _load_instrumentors(mock_distro)
        mock_distro.load_instrumentor.assert_not_called()
        mock_logger.debug.assert_has_calls([self._instrumentation_failed_to_load_call(dependency_conflict)])

    def _create_app(self):
        # instrumentation is handled by the instrument call
        resource = Resource.create({"key1": "value1", "key2": "value2"})
        result = self.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result
        self.memory_exporter = exporter

        self._instrumentor.instrument(tracer_provider=tracer_provider)
        return self._create_fastapi_app()

    def _create_app_explicit_excluded_urls(self):
        resource = Resource.create({"key1": "value1", "key2": "value2"})
        tracer_provider, exporter = self.create_tracer_provider(resource=resource)
        self.memory_exporter = exporter

        to_exclude = "/user/123,/foobar"
        self._instrumentor.uninstrument()  # Disable previous instrumentation (setUp)
        self._instrumentor.instrument(
            tracer_provider=tracer_provider,
            excluded_urls=to_exclude,
        )
        return self._create_fastapi_app()

    def test_exclude_spans_from_env(self):
        with patch.dict("os.environ", {OTEL_PYTHON_ASGI_EXCLUDE_SPANS: "receive,send"}):
            TestClient(self._create_fastapi_app()).get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual([span.name for span in spans], ["GET /foobar"])

    def test_request(self):
        self._client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertEqual(span.resource.attributes["key1"], "value1")
            self.assertEqual(span.resource.attributes["key2"], "value2")

    def test_mulitple_way_instrumentation(self):
        self._instrumentor.instrument_app(self._app)
        count = 0
        app = self._app.middleware_stack
        while app is not None:
            if isinstance(app, OpenTelemetryMiddleware):
                count += 1
            app = getattr(app, "app", None)
        self.assertEqual(count, 1)

    def test_uninstrument_after_instrument(self):
        app = self._create_fastapi_app()
        client = TestClient(app)
        client.get("/foobar")
        self._instrumentor.uninstrument()
        client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)

    def test_no_op_tracer_provider(self):
        self._instrumentor.uninstrument()
        self._instrumentor.instrument(tracer_provider=trace.NoOpTracerProvider())

        app = self._create_fastapi_app()
        client = TestClient(app)
        client.get("/foobar")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)

    def tearDown(self):
        self._instrumentor.uninstrument()
        super().tearDown()

    def test_sub_app_fastapi_call(self):
        """
        !!! Attention: we need to override this testcase for the auto-instrumented variant
            The reason is, that with auto instrumentation, the sub app is instrumented as well
            and therefore we would see the spans for the sub app as well

        This test is to ensure that a span in case of a sub app targeted contains the correct server url
        """

        self._client.get("/sub/home")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 6)

        for span in spans:
            # As we are only looking to the "outer" app, we would see only the "GET /sub" spans
            #   -> the outer app is not aware of the sub_apps internal routes
            sub_in = "GET /sub" in span.name
            # The sub app spans are named GET /home as from the sub app perspective the request targets /home
            #   -> the sub app is technically not aware of the /sub prefix
            home_in = "GET /home" in span.name

            # We expect the spans to be either from the outer app or the sub app
            self.assertTrue(
                sub_in or home_in,
                f"Span {span.name} does not have /sub or /home in its name",
            )

        # We now want to specifically test all spans including the
        # - HTTP_TARGET
        # - HTTP_URL
        # attributes to be populated with the expected values
        spans_with_http_attributes = [
            span for span in spans if (HTTP_URL in span.attributes or HTTP_TARGET in span.attributes)
        ]

        # We now expect spans with attributes from both the app and its sub app
        self.assertEqual(2, len(spans_with_http_attributes))

        for span in spans_with_http_attributes:
            self.assertEqual("/sub/home", span.attributes[HTTP_TARGET])
        self.assertEqual(
            "https://testserver/sub/home",
            span.attributes[HTTP_URL],
        )


class TestAutoInstrumentationHooks(TestBaseAutoFastAPI):
    """
    Test the auto-instrumented variant for request and response hooks

    Extending the manual instrumentation to inherit defined hooks and since most test cases apply
    to both.
    """

    def _create_app(self):
        # instrumentation is handled by the instrument call
        self._instrumentor.instrument(
            server_request_hook=getattr(self, "server_request_hook", None),
            client_request_hook=getattr(self, "client_request_hook", None),
            client_response_hook=getattr(self, "client_response_hook", None),
        )

        return self._create_fastapi_app()

    def _create_app_explicit_excluded_urls(self):
        resource = Resource.create({"key1": "value1", "key2": "value2"})
        tracer_provider, exporter = self.create_tracer_provider(resource=resource)
        self.memory_exporter = exporter

        to_exclude = "/user/123,/foobar"
        self._instrumentor.uninstrument()  # Disable previous instrumentation (setUp)
        self._instrumentor.instrument(
            tracer_provider=tracer_provider,
            excluded_urls=to_exclude,
            server_request_hook=getattr(self, "server_request_hook", None),
            client_request_hook=getattr(self, "client_request_hook", None),
            client_response_hook=getattr(self, "client_response_hook", None),
        )
        return self._create_fastapi_app()

    def tearDown(self):
        self._instrumentor.uninstrument()
        super().tearDown()

    def test_sub_app_fastapi_call(self):
        """
        !!! Attention: we need to override this testcase for the auto-instrumented variant
            The reason is, that with auto instrumentation, the sub app is instrumented as well
            and therefore we would see the spans for the sub app as well

        This test is to ensure that a span in case of a sub app targeted contains the correct server url
        """

        self._client.get("/sub/home")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 6)

        for span in spans:
            # As we are only looking to the "outer" app, we would see only the "GET /sub" spans
            #   -> the outer app is not aware of the sub_apps internal routes
            sub_in = "GET /sub" in span.name
            # The sub app spans are named GET /home as from the sub app perspective the request targets /home
            #   -> the sub app is technically not aware of the /sub prefix
            home_in = "GET /home" in span.name

            # We expect the spans to be either from the outer app or the sub app
            self.assertTrue(
                sub_in or home_in,
                f"Span {span.name} does not have /sub or /home in its name",
            )

        # We now want to specifically test all spans including the
        # - HTTP_TARGET
        # - HTTP_URL
        # attributes to be populated with the expected values
        spans_with_http_attributes = [
            span for span in spans if (HTTP_URL in span.attributes or HTTP_TARGET in span.attributes)
        ]

        # We now expect spans with attributes from both the app and its sub app
        self.assertEqual(2, len(spans_with_http_attributes))

        for span in spans_with_http_attributes:
            self.assertEqual("/sub/home", span.attributes[HTTP_TARGET])
        self.assertEqual(
            "https://testserver/sub/home",
            span.attributes[HTTP_URL],
        )


class TestAutoInstrumentationLogic(unittest.TestCase):
    def test_instrumentation(self):
        """Verify that instrumentation methods are instrumenting and
        removing as expected.
        """
        instrumentor = otel_fastapi.FastAPIInstrumentor()
        original = fastapi.FastAPI
        instrumentor.instrument()
        try:
            instrumented = fastapi.FastAPI
            self.assertIsNot(original, instrumented)
        finally:
            instrumentor.uninstrument()

        should_be_original = fastapi.FastAPI
        self.assertIs(original, should_be_original)


class TestWrappedApplication(TestBase):
    def setUp(self):
        super().setUp()

        self.app = fastapi.FastAPI()

        @self.app.get("/foobar")
        async def _():
            return {"message": "hello world"}

        otel_fastapi.FastAPIInstrumentor().instrument_app(self.app)
        self.client = TestClient(self.app)
        self.tracer = self.tracer_provider.get_tracer(__name__)

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            otel_fastapi.FastAPIInstrumentor().uninstrument_app(self.app)

    def test_mark_span_internal_in_presence_of_span_from_other_framework(self):
        with self.tracer.start_as_current_span("test", kind=trace.SpanKind.SERVER) as parent_span:
            resp = self.client.get("/foobar")
            self.assertEqual(200, resp.status_code)

        span_list = self.memory_exporter.get_finished_spans()
        for span in span_list:
            print(str(span.__class__) + ": " + str(span.__dict__))

        # there should be 4 spans - single SERVER "test" and three INTERNAL "FastAPI"
        self.assertEqual(trace.SpanKind.INTERNAL, span_list[0].kind)
        self.assertEqual(trace.SpanKind.INTERNAL, span_list[1].kind)
        # main INTERNAL span - child of test
        self.assertEqual(trace.SpanKind.INTERNAL, span_list[2].kind)
        self.assertEqual(parent_span.context.span_id, span_list[2].parent.span_id)
        # SERVER "test"
        self.assertEqual(trace.SpanKind.SERVER, span_list[3].kind)
        self.assertEqual(parent_span.context.span_id, span_list[3].context.span_id)


class TestFastAPIGarbageCollection(unittest.TestCase):
    def test_fastapi_app_is_collected_after_instrument(self):
        app = fastapi.FastAPI()
        otel_fastapi.FastAPIInstrumentor().instrument_app(app)
        app_ref = _weakref.ref(app)
        del app
        _gc.collect()
        self.assertIsNone(app_ref())


@patch.dict(
    "os.environ",
    {
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,my-custom-regex-header-.*,invalid-regex-header-.*,.*my-secret.*",
    },
)
class TestHTTPAppWithCustomHeaders(TestBase):
    def setUp(self):
        super().setUp()
        self.app = self._create_app()
        otel_fastapi.FastAPIInstrumentor().instrument_app(self.app)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            otel_fastapi.FastAPIInstrumentor().uninstrument_app(self.app)

    @staticmethod
    def _create_app():
        app = fastapi.FastAPI()

        @app.get("/foobar")
        async def _():
            headers = {
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
                "my-custom-regex-header-1": "my-custom-regex-value-1,my-custom-regex-value-2",
                "My-Custom-Regex-Header-2": "my-custom-regex-value-3,my-custom-regex-value-4",
                "My-Secret-Header": "My Secret Value",
            }
            content = {"message": "hello world"}
            return JSONResponse(content=content, headers=headers)

        return app

    def test_http_custom_request_headers_in_span_attributes(self):
        expected = {
            "http.request.header.custom_test_header_1": ("test-header-value-1",),
            "http.request.header.custom_test_header_2": ("test-header-value-2",),
            "http.request.header.regex_test_header_1": ("Regex Test Value 1",),
            "http.request.header.regex_test_header_2": ("RegexTestValue2,RegexTestValue3",),
            "http.request.header.my_secret_header": ("[REDACTED]",),
        }
        resp = self.client.get(
            "/foobar",
            headers={
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "regex-test-header-2": "RegexTestValue2,RegexTestValue3",
                "My-Secret-Header": "My Secret Value",
            },
        )
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        self.assertSpanHasAttributes(server_span, expected)

    def test_http_custom_request_headers_not_in_span_attributes(self):
        not_expected = {
            "http.request.header.custom_test_header_3": ("test-header-value-3",),
        }
        resp = self.client.get(
            "/foobar",
            headers={
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "regex-test-header-2": "RegexTestValue2,RegexTestValue3",
                "My-Secret-Header": "My Secret Value",
            },
        )
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        for key, _ in not_expected.items():
            self.assertNotIn(key, server_span.attributes)

    def test_http_custom_response_headers_in_span_attributes(self):
        expected = {
            "http.response.header.custom_test_header_1": ("test-header-value-1",),
            "http.response.header.custom_test_header_2": ("test-header-value-2",),
            "http.response.header.my_custom_regex_header_1": ("my-custom-regex-value-1,my-custom-regex-value-2",),
            "http.response.header.my_custom_regex_header_2": ("my-custom-regex-value-3,my-custom-regex-value-4",),
            "http.response.header.my_secret_header": ("[REDACTED]",),
        }
        resp = self.client.get("/foobar")
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]
        self.assertSpanHasAttributes(server_span, expected)

    def test_http_custom_response_headers_not_in_span_attributes(self):
        not_expected = {
            "http.response.header.custom_test_header_3": ("test-header-value-3",),
        }
        resp = self.client.get("/foobar")
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        for key, _ in not_expected.items():
            self.assertNotIn(key, server_span.attributes)


class TestHTTPAppWithCustomHeadersParameters(TestBase):
    """Minimal tests here since the behavior of this logic is tested above and in the ASGI tests."""

    def setUp(self):
        super().setUp()
        self.instrumentor = otel_fastapi.FastAPIInstrumentor()
        self.kwargs = {
            "http_capture_headers_server_request": ["a.*", "b.*"],
            "http_capture_headers_server_response": ["c.*", "d.*"],
            "http_capture_headers_sanitize_fields": [".*secret.*"],
        }
        self.app = None

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            if self.app:
                self.instrumentor.uninstrument_app(self.app)
            else:
                self.instrumentor.uninstrument()

    @staticmethod
    def _create_app():
        app = fastapi.FastAPI()

        @app.get("/foobar")
        async def _():
            headers = {
                "carrot": "bar",
                "date-secret": "yellow",
                "egg": "ham",
            }
            content = {"message": "hello world"}
            return JSONResponse(content=content, headers=headers)

        return app

    def test_http_custom_request_headers_in_span_attributes_app(self):
        self.app = self._create_app()
        self.instrumentor.instrument_app(self.app, **self.kwargs)

        resp = TestClient(self.app).get(
            "/foobar",
            headers={
                "apple": "red",
                "banana-secret": "yellow",
                "fig": "green",
            },
        )
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        expected = {
            # apple should be included because it starts with a
            "http.request.header.apple": ("red",),
            # same with banana because it starts with b,
            # redacted because it contains "secret"
            "http.request.header.banana_secret": ("[REDACTED]",),
        }
        self.assertSpanHasAttributes(server_span, expected)
        self.assertNotIn("http.request.header.fig", server_span.attributes)

    def test_http_custom_request_headers_in_span_attributes_instr(self):
        """As above, but use instrument(), not instrument_app()."""
        self.instrumentor.instrument(**self.kwargs)

        resp = TestClient(self._create_app()).get(
            "/foobar",
            headers={
                "apple": "red",
                "banana-secret": "yellow",
                "fig": "green",
            },
        )
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        expected = {
            # apple should be included because it starts with a
            "http.request.header.apple": ("red",),
            # same with banana because it starts with b,
            # redacted because it contains "secret"
            "http.request.header.banana_secret": ("[REDACTED]",),
        }
        self.assertSpanHasAttributes(server_span, expected)
        self.assertNotIn("http.request.header.fig", server_span.attributes)

    def test_http_custom_response_headers_in_span_attributes_app(self):
        self.app = self._create_app()
        self.instrumentor.instrument_app(self.app, **self.kwargs)
        resp = TestClient(self.app).get("/foobar")
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        expected = {
            "http.response.header.carrot": ("bar",),
            "http.response.header.date_secret": ("[REDACTED]",),
        }
        self.assertSpanHasAttributes(server_span, expected)
        self.assertNotIn("http.response.header.egg", server_span.attributes)

    def test_http_custom_response_headers_in_span_attributes_inst(self):
        """As above, but use instrument(), not instrument_app()."""
        self.instrumentor.instrument(**self.kwargs)

        resp = TestClient(self._create_app()).get("/foobar")
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 3)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        expected = {
            "http.response.header.carrot": ("bar",),
            "http.response.header.date_secret": ("[REDACTED]",),
        }
        self.assertSpanHasAttributes(server_span, expected)
        self.assertNotIn("http.response.header.egg", server_span.attributes)


@patch.dict(
    "os.environ",
    {
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,my-custom-regex-header-.*,invalid-regex-header-.*,.*my-secret.*",
    },
)
class TestWebSocketAppWithCustomHeaders(TestBase):
    def setUp(self):
        super().setUp()
        self.app = self._create_app()
        otel_fastapi.FastAPIInstrumentor().instrument_app(self.app)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            otel_fastapi.FastAPIInstrumentor().uninstrument_app(self.app)

    @staticmethod
    def _create_app():
        app = fastapi.FastAPI()

        @app.websocket("/foobar_web")
        async def _(websocket: fastapi.WebSocket):
            message = await websocket.receive()
            if message.get("type") == "websocket.connect":
                await websocket.send(
                    {
                        "type": "websocket.accept",
                        "headers": [
                            (b"custom-test-header-1", b"test-header-value-1"),
                            (b"custom-test-header-2", b"test-header-value-2"),
                            (b"Regex-Test-Header-1", b"Regex Test Value 1"),
                            (
                                b"regex-test-header-2",
                                b"RegexTestValue2,RegexTestValue3",
                            ),
                            (b"My-Secret-Header", b"My Secret Value"),
                        ],
                    }
                )
                await websocket.send_json({"message": "hello world"})
                await websocket.close()
            if message.get("type") == "websocket.disconnect":
                pass

        return app

    def test_web_socket_custom_request_headers_in_span_attributes(self):
        expected = {
            "http.request.header.custom_test_header_1": ("test-header-value-1",),
            "http.request.header.custom_test_header_2": ("test-header-value-2",),
        }

        with self.client.websocket_connect(
            "/foobar_web",
            headers={
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
            },
        ) as websocket:
            data = websocket.receive_json()
            self.assertEqual(data, {"message": "hello world"})

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 5)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        self.assertSpanHasAttributes(server_span, expected)

    @patch.dict(
        "os.environ",
        {
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        },
    )
    def test_web_socket_custom_request_headers_not_in_span_attributes(self):
        not_expected = {
            "http.request.header.custom_test_header_3": ("test-header-value-3",),
        }

        with self.client.websocket_connect(
            "/foobar_web",
            headers={
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
            },
        ) as websocket:
            data = websocket.receive_json()
            self.assertEqual(data, {"message": "hello world"})

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 5)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        for key, _ in not_expected.items():
            self.assertNotIn(key, server_span.attributes)

    def test_web_socket_custom_response_headers_in_span_attributes(self):
        expected = {
            "http.response.header.custom_test_header_1": ("test-header-value-1",),
            "http.response.header.custom_test_header_2": ("test-header-value-2",),
        }

        with self.client.websocket_connect("/foobar_web") as websocket:
            data = websocket.receive_json()
            self.assertEqual(data, {"message": "hello world"})

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 5)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        self.assertSpanHasAttributes(server_span, expected)

    def test_web_socket_custom_response_headers_not_in_span_attributes(self):
        not_expected = {
            "http.response.header.custom_test_header_3": ("test-header-value-3",),
        }

        with self.client.websocket_connect("/foobar_web") as websocket:
            data = websocket.receive_json()
            self.assertEqual(data, {"message": "hello world"})

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 5)

        server_span = [span for span in span_list if span.kind == trace.SpanKind.SERVER][0]

        for key, _ in not_expected.items():
            self.assertNotIn(key, server_span.attributes)


@patch.dict(
    "os.environ",
    {
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3",
    },
)
class TestNonRecordingSpanWithCustomHeaders(TestBase):
    def setUp(self):
        super().setUp()
        self.app = fastapi.FastAPI()

        @self.app.get("/foobar")
        async def _():
            return {"message": "hello world"}

        reset_trace_globals()
        tracer_provider = trace.NoOpTracerProvider()
        trace.set_tracer_provider(tracer_provider=tracer_provider)

        self._instrumentor = otel_fastapi.FastAPIInstrumentor()
        self._instrumentor.instrument_app(self.app)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            self._instrumentor.uninstrument_app(self.app)

    def test_custom_header_not_present_in_non_recording_span(self):
        resp = self.client.get(
            "/foobar",
            headers={
                "custom-test-header-1": "test-header-value-1",
            },
        )
        self.assertEqual(200, resp.status_code)
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)


class TestTraceableExceptionHandling(TestBase):
    """Tests to ensure FastAPI exception handlers are only executed once and with a valid context"""

    def setUp(self):
        super().setUp()

        self.app = fastapi.FastAPI()

        otel_fastapi.FastAPIInstrumentor().instrument_app(self.app, exclude_spans=["receive", "send"])
        self.client = TestClient(self.app)
        self.tracer = self.tracer_provider.get_tracer(__name__)
        self.executed = 0
        self.request_trace_id = None
        self.error_trace_id = None

    def tearDown(self) -> None:
        super().tearDown()
        with self.disable_logging():
            otel_fastapi.FastAPIInstrumentor().uninstrument_app(self.app)

    def test_error_handler_context(self):
        """OTEL tracing contexts must be available during error handler
        execution, and handlers must only be executed once"""

        status_code = 501

        @self.app.exception_handler(Exception)
        async def _(*_):
            self.error_trace_id = trace.get_current_span().get_span_context().trace_id
            self.executed += 1
            return PlainTextResponse("", status_code)

        @self.app.get("/foobar")
        async def _foobar():
            self.request_trace_id = trace.get_current_span().get_span_context().trace_id
            raise UnhandledException("Test Exception")

        try:
            self.client.get(
                "/foobar",
            )
        except UnhandledException:
            pass

        self.assertIsNotNone(self.request_trace_id)
        self.assertEqual(self.request_trace_id, self.error_trace_id)

        spans = self.memory_exporter.get_finished_spans()

        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "GET /foobar")
        self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), status_code)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(len(span.events), 1)
        event = span.events[0]
        self.assertEqual(event.name, "exception")
        assert event.attributes is not None
        self.assertEqual(
            event.attributes.get(EXCEPTION_TYPE),
            f"{__name__}.UnhandledException",
        )
        self.assertEqual(self.executed, 1)

    def test_exception_span_recording(self):
        """Exceptions are always recorded in the active span"""

        @self.app.get("/foobar")
        async def _():
            raise UnhandledException("Test Exception")

        try:
            self.client.get(
                "/foobar",
            )
        except UnhandledException:
            pass

        spans = self.memory_exporter.get_finished_spans()

        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "GET /foobar")
        self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), 500)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(len(span.events), 1)
        event = span.events[0]
        self.assertEqual(event.name, "exception")
        assert event.attributes is not None
        self.assertEqual(
            event.attributes.get(EXCEPTION_TYPE),
            f"{__name__}.UnhandledException",
        )

    def test_middleware_exceptions(self):
        """Exceptions from user middlewares are recorded in the active span"""

        @self.app.get("/foobar")
        async def _foobar():
            return PlainTextResponse("Hello World")

        @self.app.middleware("http")
        async def _(*_):
            raise UnhandledException("Test Exception")

        try:
            self.client.get(
                "/foobar",
            )
        except UnhandledException:
            pass

        spans = self.memory_exporter.get_finished_spans()

        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "GET /foobar")
        self.assertEqual(span.attributes.get(HTTP_STATUS_CODE), 500)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(len(span.events), 1)
        event = span.events[0]
        self.assertEqual(event.name, "exception")
        assert event.attributes is not None
        self.assertEqual(
            event.attributes.get(EXCEPTION_TYPE),
            f"{__name__}.UnhandledException",
        )


class TestFastAPIFallback(TestBaseFastAPI):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, caplog):
        self.caplog = caplog

    @staticmethod
    def _create_fastapi_app():
        app = TestBaseFastAPI._create_fastapi_app()

        def build_middleware_stack():
            # Return something that is NOT a ServerErrorMiddleware so the
            # instrumentation fallback path triggers, but still wrap the
            # router with AsyncExitStackMiddleware so that newer FastAPI
            # versions (which assert ``fastapi_middleware_astack`` exists in
            # the request scope) can service requests normally.
            return AsyncExitStackMiddleware(app.router)

        app.build_middleware_stack = build_middleware_stack
        return app

    def setUp(self):
        super().setUp()
        self.client = TestClient(self._app)

    def test_no_instrumentation(self):
        self.client.get(
            "/foobar",
        )

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)

        errors = [record for record in self.caplog.get_records("call") if record.levelno >= logging.ERROR]
        self.assertEqual(len(errors), 1)
        self.assertEqual(
            errors[0].getMessage(),
            "Skipping FastAPI instrumentation due to unexpected middleware stack: expected ServerErrorMiddleware, got <class 'fastapi.middleware.asyncexitstack.AsyncExitStackMiddleware'>",
        )


class _OuterWrapperMiddleware:
    def __init__(self, app: ASGIApp, name: str = "outer", trace_order: list[str] | None = None) -> None:
        self.app = app
        self.name = name
        self.trace_order = trace_order
        self.call_count = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.call_count += 1
        if self.trace_order is not None:
            self.trace_order.append(self.name)

        async def send_with_header(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-outer-wrapper", self.name.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_header)


class _ReadOnlyAppMiddleware:
    __slots__ = ("_app", "call_count")

    def __init__(self, app: ASGIApp) -> None:
        self._app = app
        self.call_count = 0

    @property
    def app(self) -> ASGIApp:
        return self._app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.call_count += 1
        await self._app(scope, receive, send)


class _CyclicAppMiddleware:
    def __init__(self, target_app: ASGIApp) -> None:
        self._target_app = target_app
        self.app: Any = self

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._target_app(scope, receive, send)


class TestFastAPIWrappedMiddlewareStack(TestBase):
    @pytest.fixture(autouse=True)
    def inject_fixtures(self, caplog):
        self.caplog = caplog

    def test_wrapped_build_middleware_stack(self):
        app = fastapi.FastAPI()

        @app.get("/user/{username}")
        async def _user(username: str):
            return {"username": username}

        original_build = app.build_middleware_stack
        wrappers: list[_OuterWrapperMiddleware] = []

        def third_party_build_middleware_stack() -> ASGIApp:
            wrapper = _OuterWrapperMiddleware(original_build())
            wrappers.append(wrapper)
            return wrapper

        app.build_middleware_stack = third_party_build_middleware_stack
        otel_fastapi.FastAPIInstrumentor().instrument_app(app)
        try:
            client = TestClient(app)
            resp = client.get("/user/123")
            self.assertEqual(200, resp.status_code)
            self.assertEqual("outer", resp.headers.get("x-outer-wrapper"))
            self.assertEqual(1, len(wrappers))
            self.assertEqual(1, wrappers[0].call_count)

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(3, len(spans))
            server_span = next(span for span in spans if span.kind == trace.SpanKind.SERVER)
            self.assertEqual("GET /user/{username}", server_span.name)
            self.assertIsInstance(server_span.attributes[HTTP_ROUTE], str)
            self.assertEqual("/user/{username}", server_span.attributes[HTTP_ROUTE])
            self.assertIsInstance(server_span.attributes[HTTP_METHOD], str)
            self.assertEqual("GET", server_span.attributes[HTTP_METHOD])
            self.assertIsInstance(server_span.attributes[HTTP_STATUS_CODE], int)
            self.assertEqual(200, server_span.attributes[HTTP_STATUS_CODE])

            errors = [record for record in self.caplog.get_records("call") if record.levelno >= logging.ERROR]
            self.assertEqual([], errors)
        finally:
            with self.disable_logging():
                otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_nested_wrapped_build_middleware_stack(self):
        app = fastapi.FastAPI()

        @app.get("/foobar")
        async def _foobar():
            return {"message": "hello"}

        original_build = app.build_middleware_stack
        call_order: list[str] = []

        def nested_build_middleware_stack() -> ASGIApp:
            inner_outer = _OuterWrapperMiddleware(original_build(), name="inner", trace_order=call_order)
            return _OuterWrapperMiddleware(inner_outer, name="outermost", trace_order=call_order)

        app.build_middleware_stack = nested_build_middleware_stack
        otel_fastapi.FastAPIInstrumentor().instrument_app(app)
        try:
            client = TestClient(app)
            resp = client.get("/foobar")
            self.assertEqual(200, resp.status_code)
            self.assertEqual(["outermost", "inner"], call_order)

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(3, len(spans))
            server_span = next(span for span in spans if span.kind == trace.SpanKind.SERVER)
            self.assertEqual("GET /foobar", server_span.name)
            self.assertEqual("/foobar", server_span.attributes[HTTP_ROUTE])
        finally:
            with self.disable_logging():
                otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_wrapped_build_middleware_stack_exception_handler(self):
        app = fastapi.FastAPI()
        executed = 0
        request_trace_id = None
        error_trace_id = None
        status_code = 501

        @app.exception_handler(Exception)
        async def _(*_):
            nonlocal error_trace_id, executed
            error_trace_id = trace.get_current_span().get_span_context().trace_id
            executed += 1
            return PlainTextResponse("", status_code)

        @app.get("/foobar")
        async def _foobar():
            nonlocal request_trace_id
            request_trace_id = trace.get_current_span().get_span_context().trace_id
            raise UnhandledException("Test Exception")

        original_build = app.build_middleware_stack
        wrappers: list[_OuterWrapperMiddleware] = []

        def third_party_build_middleware_stack() -> ASGIApp:
            wrapper = _OuterWrapperMiddleware(original_build())
            wrappers.append(wrapper)
            return wrapper

        app.build_middleware_stack = third_party_build_middleware_stack
        otel_fastapi.FastAPIInstrumentor().instrument_app(app, exclude_spans=["receive", "send"])
        try:
            client = TestClient(app)
            try:
                client.get("/foobar")
            except UnhandledException:
                pass

            self.assertEqual(1, len(wrappers))
            self.assertEqual(1, wrappers[0].call_count)
            self.assertIsNotNone(request_trace_id)
            self.assertEqual(request_trace_id, error_trace_id)
            self.assertEqual(1, executed)

            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(1, len(spans))
            span = spans[0]
            self.assertEqual("GET /foobar", span.name)
            self.assertIsInstance(span.attributes.get(HTTP_STATUS_CODE), int)
            self.assertEqual(status_code, span.attributes.get(HTTP_STATUS_CODE))
            self.assertEqual(StatusCode.ERROR, span.status.status_code)
            self.assertEqual(1, len(span.events))
            event = span.events[0]
            self.assertEqual("exception", event.name)
            assert event.attributes is not None
            self.assertEqual(f"{__name__}.UnhandledException", event.attributes.get(EXCEPTION_TYPE))
        finally:
            with self.disable_logging():
                otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_wrapped_build_middleware_stack_unhandled_exception(self):
        app = fastapi.FastAPI()

        @app.get("/error")
        async def _error():
            raise UnhandledException("Test Exception")

        original_build = app.build_middleware_stack
        wrappers: list[_OuterWrapperMiddleware] = []

        def third_party_build_middleware_stack() -> ASGIApp:
            wrapper = _OuterWrapperMiddleware(original_build())
            wrappers.append(wrapper)
            return wrapper

        app.build_middleware_stack = third_party_build_middleware_stack
        otel_fastapi.FastAPIInstrumentor().instrument_app(app, exclude_spans=["receive", "send"])
        try:
            client = TestClient(app)
            with self.assertRaises(UnhandledException):
                client.get("/error")

            self.assertEqual(1, len(wrappers))
            self.assertEqual(1, wrappers[0].call_count)
            spans = self.memory_exporter.get_finished_spans()
            self.assertEqual(1, len(spans))
            span = spans[0]
            self.assertEqual("GET /error", span.name)
            self.assertEqual(500, span.attributes.get(HTTP_STATUS_CODE))
            self.assertEqual(StatusCode.ERROR, span.status.status_code)
            self.assertEqual(1, len(span.events))
        finally:
            with self.disable_logging():
                otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_wrapped_build_middleware_stack_auto_instrumentation(self):
        original_cls_build = fastapi.FastAPI.build_middleware_stack
        wrappers: list[_OuterWrapperMiddleware] = []

        def third_party_build_middleware_stack(self_app: fastapi.FastAPI) -> ASGIApp:
            wrapper = _OuterWrapperMiddleware(original_cls_build(self_app))
            wrappers.append(wrapper)
            return wrapper

        instrumentor = otel_fastapi.FastAPIInstrumentor()
        with patch.object(fastapi.FastAPI, "build_middleware_stack", third_party_build_middleware_stack):
            instrumentor.instrument()
            try:
                app = fastapi.FastAPI()

                @app.get("/foobar")
                async def _foobar():
                    return {"message": "hello"}

                client = TestClient(app)
                resp = client.get("/foobar")
                self.assertEqual(200, resp.status_code)
                self.assertEqual("outer", resp.headers.get("x-outer-wrapper"))
                self.assertEqual(1, len(wrappers))
                self.assertEqual(1, wrappers[0].call_count)

                spans = self.memory_exporter.get_finished_spans()
                self.assertEqual(3, len(spans))
                server_span = next(span for span in spans if span.kind == trace.SpanKind.SERVER)
                self.assertEqual("GET /foobar", server_span.name)
            finally:
                with self.disable_logging():
                    instrumentor.uninstrument()

    def test_wrapped_build_middleware_stack_uninstrument_preserves_outer_wrapper(self):
        app = fastapi.FastAPI()

        @app.get("/foobar")
        async def _foobar():
            return {"message": "hello"}

        original_build = app.build_middleware_stack
        wrappers: list[_OuterWrapperMiddleware] = []

        def third_party_build_middleware_stack() -> ASGIApp:
            wrapper = _OuterWrapperMiddleware(original_build())
            wrappers.append(wrapper)
            return wrapper

        app.build_middleware_stack = third_party_build_middleware_stack
        instrumentor = otel_fastapi.FastAPIInstrumentor()
        instrumentor.instrument_app(app)

        client = TestClient(app)
        resp1 = client.get("/foobar")
        self.assertEqual(200, resp1.status_code)
        self.assertEqual(3, len(self.memory_exporter.get_finished_spans()))
        self.assertEqual(1, wrappers[0].call_count)

        with self.disable_logging():
            instrumentor.uninstrument_app(app)

        self.memory_exporter.clear()
        resp2 = client.get("/foobar")
        self.assertEqual(200, resp2.status_code)
        self.assertEqual("outer", resp2.headers.get("x-outer-wrapper"))
        self.assertEqual(0, len(self.memory_exporter.get_finished_spans()))
        self.assertEqual(2, len(wrappers))
        self.assertEqual(1, wrappers[1].call_count)

    def test_wrapped_build_middleware_stack_non_writable_app_fallback(self):
        app = fastapi.FastAPI()

        @app.get("/foobar")
        async def _foobar():
            return {"message": "hello"}

        original_build = app.build_middleware_stack
        wrappers: list[_ReadOnlyAppMiddleware] = []

        def readonly_build_middleware_stack() -> ASGIApp:
            wrapper = _ReadOnlyAppMiddleware(original_build())
            wrappers.append(wrapper)
            return wrapper

        app.build_middleware_stack = readonly_build_middleware_stack
        otel_fastapi.FastAPIInstrumentor().instrument_app(app)
        try:
            client = TestClient(app)
            resp = client.get("/foobar")
            self.assertEqual(200, resp.status_code)
            self.assertEqual(1, len(wrappers))
            self.assertEqual(1, wrappers[0].call_count)
            self.assertEqual(0, len(self.memory_exporter.get_finished_spans()))

            errors = [record for record in self.caplog.get_records("call") if record.levelno >= logging.ERROR]
            self.assertEqual(1, len(errors))
            self.assertEqual(
                errors[0].getMessage(),
                f"Skipping FastAPI instrumentation due to non-writable middleware stack: expected mutable .app on {_ReadOnlyAppMiddleware}",
            )
        finally:
            with self.disable_logging():
                otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)

    def test_wrapped_build_middleware_stack_cycle_fallback(self):
        app = fastapi.FastAPI()

        @app.get("/foobar")
        async def _foobar():
            return {"message": "hello"}

        original_build = app.build_middleware_stack

        def cyclic_build_middleware_stack() -> ASGIApp:
            return _CyclicAppMiddleware(original_build())

        app.build_middleware_stack = cyclic_build_middleware_stack
        otel_fastapi.FastAPIInstrumentor().instrument_app(app)
        try:
            client = TestClient(app)
            resp = client.get("/foobar")
            self.assertEqual(200, resp.status_code)
            self.assertEqual(0, len(self.memory_exporter.get_finished_spans()))

            errors = [record for record in self.caplog.get_records("call") if record.levelno >= logging.ERROR]
            self.assertEqual(1, len(errors))
            self.assertEqual(
                errors[0].getMessage(),
                f"Skipping FastAPI instrumentation due to unexpected middleware stack: expected ServerErrorMiddleware, got {_CyclicAppMiddleware}",
            )
        finally:
            with self.disable_logging():
                otel_fastapi.FastAPIInstrumentor().uninstrument_app(app)


class TestFastAPIHostHeaderURL(TestBaseManualFastAPI):
    """Test suite for Host header URL functionality in FastAPI instrumentation."""

    def test_host_header_url_construction(self):
        """Test that URLs use Host header value instead of server IP when available."""
        # Test with a custom Host header - should use the domain name
        resp = self._client.get("/foobar?param=value", headers={"host": "api.mycompany.com"})
        self.assertEqual(200, resp.status_code)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)

        # Find the server span (the main span, not internal middleware spans)
        server_span = None
        for span in spans:
            if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes:
                server_span = span
                break

        self.assertIsNotNone(server_span, "Server span with HTTP_URL not found")

        # Verify the URL uses the Host header domain instead of testserver
        expected_url = "https://api.mycompany.com/foobar?param=value"
        actual_url = server_span.attributes[HTTP_URL]
        self.assertEqual(expected_url, actual_url)

        # Also verify that the server name attribute is set correctly
        self.assertEqual("api.mycompany.com", server_span.attributes.get("http.server_name"))

    def test_host_header_with_port_url_construction(self):
        """Test Host header URL construction when host includes port."""
        resp = self._client.get("/user/123", headers={"host": "staging.myapp.com:8443"})
        self.assertEqual(200, resp.status_code)

        spans = self.memory_exporter.get_finished_spans()
        server_span = next(
            (span for span in spans if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes),
            None,
        )
        self.assertIsNotNone(server_span)

        # Should use the host header value with non-standard port included
        expected_url = "https://staging.myapp.com:8443/user/123"
        actual_url = server_span.attributes[HTTP_URL]
        self.assertEqual(expected_url, actual_url)

    def test_no_host_header_fallback_behavior(self):
        """Test fallback to server name when no Host header is present."""
        # Make request without custom Host header - should use testserver (default TestClient base)
        resp = self._client.get("/foobar")
        self.assertEqual(200, resp.status_code)

        spans = self.memory_exporter.get_finished_spans()
        server_span = next(
            (span for span in spans if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes),
            None,
        )
        self.assertIsNotNone(server_span)

        # Should fallback to testserver (TestClient default, standard port stripped)
        expected_url = "https://testserver/foobar"
        actual_url = server_span.attributes[HTTP_URL]
        self.assertEqual(expected_url, actual_url)

    def test_production_scenario_host_header(self):
        """Test a realistic production scenario with Host header."""
        # Simulate a production request with public domain in Host header
        resp = self._client.get(
            "/foobar?limit=10&offset=20",
            headers={
                "host": "prod-api.example.com",
                "user-agent": "ProductionClient/1.0",
            },
        )
        self.assertEqual(200, resp.status_code)  # Valid route should return 200

        spans = self.memory_exporter.get_finished_spans()
        server_span = next(
            (span for span in spans if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes),
            None,
        )
        self.assertIsNotNone(server_span)

        # URL should use the production domain from Host header (AS-IS, no default port)
        expected_url = "https://prod-api.example.com/foobar?limit=10&offset=20"
        actual_url = server_span.attributes[HTTP_URL]
        self.assertEqual(expected_url, actual_url)

        # Verify other attributes are still correct
        self.assertEqual("GET", server_span.attributes[HTTP_METHOD])
        self.assertEqual("/foobar", server_span.attributes[HTTP_TARGET])
        self.assertEqual(
            "prod-api.example.com",
            server_span.attributes.get("http.server_name"),
        )

    def test_host_header_with_special_characters(self):
        """Test Host header handling with special characters and edge cases."""
        test_cases = [
            (
                "api-v2.test-domain.com",
                "https://api-v2.test-domain.com/foobar",
            ),
            ("localhost", "https://localhost/foobar"),
            (
                "192.168.1.100",
                "https://192.168.1.100/foobar",
            ),  # IP address as host
            (
                "test.domain.co.uk",
                "https://test.domain.co.uk/foobar",
            ),  # Multiple dots
        ]

        for host_value, expected_url in test_cases:
            with self.subTest(host=host_value):
                # Clear previous spans
                self.memory_exporter.clear()

                resp = self._client.get("/foobar", headers={"host": host_value})
                self.assertEqual(200, resp.status_code)

                spans = self.memory_exporter.get_finished_spans()
                server_span = next(
                    (span for span in spans if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes),
                    None,
                )
                self.assertIsNotNone(server_span)
                actual_url = server_span.attributes[HTTP_URL]
                self.assertEqual(expected_url, actual_url)

    def test_host_header_maintains_span_attributes(self):
        """Test that using Host header doesn't break other span attributes."""
        resp = self._client.get(
            "/user/testuser?debug=true",
            headers={
                "host": "api.testapp.com",
                "user-agent": "TestClient/1.0",
            },
        )
        self.assertEqual(200, resp.status_code)

        spans = self.memory_exporter.get_finished_spans()
        server_span = next(
            (span for span in spans if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes),
            None,
        )
        self.assertIsNotNone(server_span)

        # Verify URL uses Host header
        self.assertEqual(
            "https://api.testapp.com/user/testuser?debug=true",
            server_span.attributes[HTTP_URL],
        )

        # Verify all other attributes are still present and correct
        self.assertEqual("GET", server_span.attributes[HTTP_METHOD])
        self.assertEqual("/user/testuser", server_span.attributes[HTTP_TARGET])
        self.assertEqual("https", server_span.attributes[HTTP_SCHEME])
        self.assertEqual("api.testapp.com", server_span.attributes.get("http.server_name"))
        self.assertEqual(200, server_span.attributes[HTTP_STATUS_CODE])

        # Check that route attribute is still set correctly
        if HTTP_ROUTE in server_span.attributes:
            self.assertEqual("/user/{username}", server_span.attributes[HTTP_ROUTE])


class TestFastAPIHostHeaderURLNewSemconv(TestFastAPIHostHeaderURL):
    """Test Host header URL functionality with new semantic conventions."""

    def test_host_header_url_new_semconv(self):
        """Test Host header URL construction with new semantic conventions.

        Note: With new semantic conventions, the URL is split into components
        (url.scheme, server.address, url.path, etc.) rather than a single http.url.
        Host header support may work differently with new semantic conventions.
        """
        resp = self._client.get("/foobar?test=new_semconv", headers={"host": "newapi.example.com"})
        self.assertEqual(200, resp.status_code)

        spans = self.memory_exporter.get_finished_spans()
        # With new semantic conventions, look for the main HTTP span with route information
        server_span = next(
            (span for span in spans if span.kind == trace.SpanKind.SERVER and "http.route" in span.attributes),
            None,
        )
        self.assertIsNotNone(server_span)

        # Verify we have the new semantic convention attributes
        self.assertIn("url.scheme", server_span.attributes)
        self.assertIn("server.address", server_span.attributes)
        self.assertIn("url.path", server_span.attributes)
        self.assertEqual("https", server_span.attributes.get("url.scheme"))
        self.assertEqual("/foobar", server_span.attributes.get("url.path"))

        # Current behavior: Host header may not affect server.address in new semantic conventions
        # This test documents the current behavior rather than enforcing Host header usage
        server_address = server_span.attributes.get("server.address", "")
        self.assertIsNotNone(server_address, "testserver")  # Should have some value


class TestFastAPIHostHeaderURLBothSemconv(TestFastAPIHostHeaderURL):
    """Test Host header URL functionality with both old and new semantic conventions."""

    def test_host_header_url_both_semconv(self):
        """Test Host header URL construction with both semantic conventions enabled."""
        resp = self._client.get("/foobar?test=both_semconv", headers={"host": "dual.example.com"})
        self.assertEqual(200, resp.status_code)

        spans = self.memory_exporter.get_finished_spans()
        server_span = next(
            (span for span in spans if span.kind == trace.SpanKind.SERVER and HTTP_URL in span.attributes),
            None,
        )
        self.assertIsNotNone(server_span)

        # Should use Host header for URL construction regardless of semantic convention mode
        expected_url = "https://dual.example.com/foobar?test=both_semconv"
        actual_url = server_span.attributes[HTTP_URL]
        self.assertEqual(expected_url, actual_url)

    def test_fastapi_unhandled_exception(self):
        """Override inherited test - use the both_semconv version instead."""
        self.skipTest("Use test_fastapi_unhandled_exception_both_semconv instead")

    def test_fastapi_unhandled_exception_both_semconv(self):
        """If the application has an unhandled error the instrumentation should capture that a 500 response is returned."""
        try:
            resp = self._client.get("/error")
            assert resp.status_code == 500, (
                resp.content
            )  # pragma: no cover, for debugging this test if an exception is _not_ raised
        except UnhandledException:
            pass
        else:
            self.fail("Expected UnhandledException")

        spans = self.memory_exporter.get_finished_spans()
        # With both semantic conventions enabled, we expect 3 spans:
        # 1. Server span (main HTTP span)
        # 2. ASGI receive span
        # 3. ASGI send span (for error response)
        self.assertEqual(len(spans), 3)

        # Find the server span (it should have HTTP attributes)
        server_spans = [
            span
            for span in spans
            if span.kind == trace.SpanKind.SERVER
            and hasattr(span, "attributes")
            and span.attributes
            and HTTP_URL in span.attributes
        ]

        self.assertEqual(
            len(server_spans),
            1,
            "Expected exactly one server span with HTTP_URL",
        )
        server_span = server_spans[0]

        # Ensure server_span is not None
        assert server_span is not None

        self.assertEqual(server_span.name, "GET /error")
