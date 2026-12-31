# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=E0611

import asyncio
from sys import modules
from unittest.mock import Mock, patch

import pytest
from django import VERSION, conf
from django.http import HttpRequest, HttpResponse
from django.test import SimpleTestCase
from django.test.utils import (
    override_settings,
    setup_test_environment,
    teardown_test_environment,
)

from opentelemetry import trace as trace_api
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.django import (
    DjangoInstrumentor,
    _DjangoMiddleware,
)
from opentelemetry.instrumentation.propagators import (
    TraceResponsePropagator,
    set_global_response_propagator,
)
from opentelemetry.sdk import resources
from opentelemetry.sdk.trace import Span
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_METHOD,
    HTTP_SCHEME,
    HTTP_STATUS_CODE,
    HTTP_URL,
)
from opentelemetry.semconv.attributes.client_attributes import CLIENT_ADDRESS
from opentelemetry.semconv.attributes.code_attributes import (
    CODE_FILE_PATH,
    CODE_FUNCTION_NAME,
    CODE_LINE_NUMBER,
)
from opentelemetry.semconv.attributes.exception_attributes import (
    EXCEPTION_MESSAGE,
    EXCEPTION_TYPE,
)
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_HEADER_TEMPLATE,
    HTTP_REQUEST_METHOD,
    HTTP_REQUEST_METHOD_ORIGINAL,
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
)
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PROTOCOL_VERSION,
)
from opentelemetry.semconv.attributes.server_attributes import SERVER_PORT
from opentelemetry.semconv.attributes.url_attributes import URL_SCHEME
from opentelemetry.test.samplertestutil import CapturingSampler
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import (
    SpanKind,
    StatusCode,
    format_span_id,
    format_trace_id,
)
from opentelemetry.util.http import (
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE,
    get_excluded_urls,
    get_traced_request_attrs,
)

# pylint: disable=import-error
from .views import (
    async_error,
    async_excluded,
    async_excluded_noarg,
    async_excluded_noarg2,
    async_route_span_name,
    async_traced,
    async_traced_decorated_partial,
    async_traced_template,
    async_with_custom_header,
)

DJANGO_2_0 = VERSION >= (2, 0)
DJANGO_3_1 = VERSION >= (3, 1)

if DJANGO_2_0:
    from django.urls import re_path
else:
    from django.conf.urls import url as re_path

urlpatterns = [
    re_path(r"^traced/", async_traced),
    re_path(r"^traced_decorated_partial/", async_traced_decorated_partial),
    re_path(r"^traced_custom_header/", async_with_custom_header),
    re_path(r"^route/(?P<year>[0-9]{4})/template/$", async_traced_template),
    re_path(r"^error/", async_error),
    re_path(r"^excluded_arg/", async_excluded),
    re_path(r"^excluded_noarg/", async_excluded_noarg),
    re_path(r"^excluded_noarg2/", async_excluded_noarg2),
    re_path(r"^span_name/([0-9]{4})/$", async_route_span_name),
]
_django_instrumentor = DjangoInstrumentor()

SCOPE = "opentelemetry.instrumentation.django"

_CUSTOM_REQUEST_HEADER_ATTRIBUTE = f"{HTTP_REQUEST_HEADER_TEMPLATE}.custom_test_header_1"


def _request_header_attributes(attributes):
    return {
        key: value for key, value in (attributes or {}).items() if key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.")
    }


@pytest.mark.skipif(not DJANGO_3_1, reason="AsyncClient implemented since Django 3.1")
# pylint: disable=too-many-public-methods
class TestMiddlewareAsgi(SimpleTestCase, TestBase):
    @classmethod
    def setUpClass(cls):
        conf.settings.configure(ROOT_URLCONF=modules[__name__])
        super().setUpClass()

    def setUp(self):
        super().setUp()
        setup_test_environment()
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
                "OTEL_PYTHON_DJANGO_EXCLUDED_URLS": "http://testserver/excluded_arg/123,excluded_noarg",
                "OTEL_PYTHON_DJANGO_TRACED_REQUEST_ATTRS": "path_info,content_type,non_existing_variable",
                OTEL_SEMCONV_STABILITY_OPT_IN: sem_conv_mode,
            },
        )
        _OpenTelemetrySemanticConventionStability._initialized = False
        self.env_patch.start()
        _django_instrumentor.instrument()
        self.exclude_patch = patch(
            "opentelemetry.instrumentation.django.middleware.otel_middleware._DjangoMiddleware._excluded_urls",
            get_excluded_urls("DJANGO"),
        )
        self.traced_patch = patch(
            "opentelemetry.instrumentation.django.middleware.otel_middleware._DjangoMiddleware._traced_request_attrs",
            get_traced_request_attrs("DJANGO"),
        )
        self.exclude_patch.start()
        self.traced_patch.start()

    def tearDown(self):
        super().tearDown()
        self.env_patch.stop()
        self.exclude_patch.stop()
        self.traced_patch.stop()
        teardown_test_environment()
        _django_instrumentor.uninstrument()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        conf.settings = conf.LazySettings()

    async def test_templated_route_get(self):
        await self.async_client.get("/route/2020/template/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^route/(?P<year>[0-9]{4})/template/$")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_METHOD], "GET")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/route/2020/template/",
        )
        self.assertEqual(
            span.attributes[HTTP_ROUTE],
            "^route/(?P<year>[0-9]{4})/template/$",
        )
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 200)

    async def test_templated_route_get_new_semconv(self):
        await self.async_client.get("/route/2020/template/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^route/(?P<year>[0-9]{4})/template/$")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "GET")
        self.assertEqual(span.attributes[SERVER_PORT], 80)
        self.assertEqual(span.attributes[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(span.attributes[NETWORK_PROTOCOL_VERSION], "1.1")
        self.assertEqual(
            span.attributes[HTTP_ROUTE],
            "^route/(?P<year>[0-9]{4})/template/$",
        )
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 200)

    async def test_templated_route_get_both_semconv(self):
        await self.async_client.get("/route/2020/template/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^route/(?P<year>[0-9]{4})/template/$")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_METHOD], "GET")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/route/2020/template/",
        )
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 200)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "GET")
        self.assertEqual(span.attributes[SERVER_PORT], 80)
        self.assertEqual(span.attributes[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(span.attributes[NETWORK_PROTOCOL_VERSION], "1.1")
        self.assertEqual(
            span.attributes[HTTP_ROUTE],
            "^route/(?P<year>[0-9]{4})/template/$",
        )
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 200)

    async def test_traced_get(self):
        await self.async_client.get("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^traced/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_METHOD], "GET")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/traced/",
        )
        self.assertEqual(span.attributes[HTTP_ROUTE], "^traced/")
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 200)

    async def test_code_attributes_async_view(self):
        _django_instrumentor.uninstrument()
        with patch.dict("os.environ", {"OTEL_PYTHON_DJANGO_CODE_ATTRIBUTES": "true"}):
            _django_instrumentor.instrument()
        # override_settings mutates the settings object Django internals
        # hold a reference to; the plain settings.configure() done in
        # setUpClass is not visible to the URL resolver when another test
        # module configured settings first in the same process.
        with override_settings(ROOT_URLCONF=modules[__name__]):
            await self.async_client.get("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]
        self.assertIs(type(span.attributes[CODE_FUNCTION_NAME]), str)
        self.assertIs(type(span.attributes[CODE_FILE_PATH]), str)
        self.assertIs(type(span.attributes[CODE_LINE_NUMBER]), int)
        self.assertEqual(
            span.attributes[CODE_FUNCTION_NAME],
            f"{async_traced.__module__}.async_traced",
        )
        self.assertEqual(
            span.attributes[CODE_FILE_PATH],
            async_traced.__code__.co_filename,
        )
        self.assertEqual(
            span.attributes[CODE_LINE_NUMBER],
            async_traced.__code__.co_firstlineno,
        )

    async def test_code_attributes_async_decorated_partial_view(self) -> None:
        _django_instrumentor.uninstrument()
        with patch.dict("os.environ", {"OTEL_PYTHON_DJANGO_CODE_ATTRIBUTES": "true"}):
            _django_instrumentor.instrument()
        with override_settings(ROOT_URLCONF=modules[__name__]):
            response = await self.async_client.get("/traced_decorated_partial/")
        self.assertEqual(response.status_code, 200)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        attributes = spans[0].attributes
        self.assertEqual(
            {key: attributes.get(key) for key in (CODE_FUNCTION_NAME, CODE_FILE_PATH, CODE_LINE_NUMBER)},
            {
                CODE_FUNCTION_NAME: f"{async_traced.__module__}.{async_traced.__qualname__}",
                CODE_FILE_PATH: async_traced.__code__.co_filename,
                CODE_LINE_NUMBER: async_traced.__code__.co_firstlineno,
            },
        )
        self.assertIs(type(attributes[CODE_FUNCTION_NAME]), str)
        self.assertIs(type(attributes[CODE_FILE_PATH]), str)
        self.assertIs(type(attributes[CODE_LINE_NUMBER]), int)

    async def test_code_attributes_async_view_new_semconv(self):
        await self.test_code_attributes_async_view()

    async def test_code_attributes_async_view_both_semconv(self):
        await self.test_code_attributes_async_view()

    async def test_code_attributes_disabled(self):
        _django_instrumentor.uninstrument()
        with patch.dict("os.environ", {"OTEL_PYTHON_DJANGO_CODE_ATTRIBUTES": "false"}):
            _django_instrumentor.instrument()
        with (
            override_settings(ROOT_URLCONF=modules[__name__]),
            patch(
                "opentelemetry.instrumentation.django.middleware.otel_middleware._collect_code_attributes"
            ) as collect,
        ):
            await self.async_client.get("/traced/")
        collect.assert_not_called()
        span = self.memory_exporter.get_finished_spans()[0]
        for key in (CODE_FUNCTION_NAME, CODE_FILE_PATH, CODE_LINE_NUMBER):
            self.assertNotIn(key, span.attributes)

    async def test_traced_get_new_semconv(self):
        await self.async_client.get("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^traced/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "GET")
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[SERVER_PORT], 80)
        self.assertEqual(span.attributes[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(span.attributes[NETWORK_PROTOCOL_VERSION], "1.1")
        self.assertEqual(span.attributes[HTTP_ROUTE], "^traced/")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 200)

    async def test_traced_get_both_semconv(self):
        await self.async_client.get("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^traced/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_METHOD], "GET")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/traced/",
        )
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 200)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "GET")
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[SERVER_PORT], 80)
        self.assertEqual(span.attributes[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(span.attributes[NETWORK_PROTOCOL_VERSION], "1.1")
        self.assertEqual(span.attributes[HTTP_ROUTE], "^traced/")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 200)

    async def test_not_recording(self):
        mock_tracer = Mock()
        mock_span = Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_span.return_value = mock_span
        with patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            await self.async_client.get("/traced/")
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

    async def test_traced_post(self):
        await self.async_client.post("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "POST ^traced/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_METHOD], "POST")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/traced/",
        )
        self.assertEqual(span.attributes[HTTP_ROUTE], "^traced/")
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 200)

    async def test_traced_post_new_semconv(self):
        await self.async_client.post("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "POST ^traced/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "POST")
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[SERVER_PORT], 80)
        self.assertEqual(span.attributes[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(span.attributes[NETWORK_PROTOCOL_VERSION], "1.1")
        self.assertEqual(span.attributes[HTTP_ROUTE], "^traced/")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 200)

    async def test_traced_post_both_semconv(self):
        await self.async_client.post("/traced/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "POST ^traced/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)
        self.assertEqual(span.attributes[HTTP_METHOD], "POST")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/traced/",
        )
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 200)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "POST")
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[SERVER_PORT], 80)
        self.assertEqual(span.attributes[CLIENT_ADDRESS], "127.0.0.1")
        self.assertEqual(span.attributes[NETWORK_PROTOCOL_VERSION], "1.1")
        self.assertEqual(span.attributes[HTTP_ROUTE], "^traced/")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 200)

    async def test_error(self):
        with self.assertRaises(ValueError):
            await self.async_client.get("/error/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^error/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[HTTP_METHOD], "GET")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/error/",
        )
        self.assertEqual(span.attributes[HTTP_ROUTE], "^error/")
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 500)

        self.assertEqual(len(span.events), 1)
        event = span.events[0]
        self.assertEqual(event.name, "exception")
        self.assertEqual(event.attributes[EXCEPTION_TYPE], "ValueError")
        self.assertEqual(event.attributes[EXCEPTION_MESSAGE], "error")

    async def test_error_new_semconv(self):
        with self.assertRaises(ValueError):
            await self.async_client.get("/error/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^error/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "GET")
        self.assertEqual(span.attributes[HTTP_ROUTE], "^error/")
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 500)

        self.assertEqual(len(span.events), 1)
        event = span.events[0]
        self.assertEqual(event.name, "exception")
        self.assertEqual(event.attributes[EXCEPTION_TYPE], "ValueError")
        self.assertEqual(event.attributes[EXCEPTION_MESSAGE], "error")

    async def test_error_both_semconv(self):
        with self.assertRaises(ValueError):
            await self.async_client.get("/error/")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.name, "GET ^error/")
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[HTTP_METHOD], "GET")
        self.assertEqual(
            span.attributes[HTTP_URL],
            "http://testserver/error/",
        )
        self.assertEqual(span.attributes[HTTP_ROUTE], "^error/")
        self.assertEqual(span.attributes[HTTP_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_STATUS_CODE], 500)
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "GET")
        self.assertEqual(span.attributes[HTTP_ROUTE], "^error/")
        self.assertEqual(span.attributes[URL_SCHEME], "http")
        self.assertEqual(span.attributes[HTTP_RESPONSE_STATUS_CODE], 500)

        self.assertEqual(len(span.events), 1)
        event = span.events[0]
        self.assertEqual(event.name, "exception")
        self.assertEqual(event.attributes[EXCEPTION_TYPE], "ValueError")
        self.assertEqual(event.attributes[EXCEPTION_MESSAGE], "error")

    async def test_exclude_lists(self):
        await self.async_client.get("/excluded_arg/123")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 0)

        await self.async_client.get("/excluded_arg/125")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        await self.async_client.get("/excluded_noarg/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        await self.async_client.get("/excluded_noarg2/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

    async def test_span_name(self):
        # test no query_string
        await self.async_client.get("/span_name/1234/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "GET ^span_name/([0-9]{4})/$")

    async def test_span_name_for_query_string(self):
        """
        request not have query string
        """
        await self.async_client.get("/span_name/1234/?query=test")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "GET ^span_name/([0-9]{4})/$")

    async def test_span_name_with_root_path(self):
        # the app is mounted under a prefix: Django resolves the route from
        # path_info, not from the path that includes the root path
        await self.async_client.request(method="GET", path="/prefix/span_name/1234/", root_path="/prefix")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "GET ^span_name/([0-9]{4})/$")

    async def test_span_name_404(self):
        await self.async_client.get("/span_name/1234567890/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "GET")

    async def test_nonstandard_http_method_span_name(self):
        await self.async_client.request(method="NONSTANDARD", path="/span_name/1234/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "HTTP")

    async def test_nonstandard_http_method_span_name_new_semconv(self):
        await self.async_client.request(method="NONSTANDARD", path="/span_name/1234/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "HTTP")
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "_OTHER")
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD_ORIGINAL], "NONSTANDARD")

    async def test_nonstandard_http_method_span_name_both_semconv(self):
        await self.async_client.request(method="NONSTANDARD", path="/span_name/1234/")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.name, "HTTP")
        self.assertEqual(span.attributes[HTTP_METHOD], "_OTHER")
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD], "_OTHER")
        self.assertEqual(span.attributes[HTTP_REQUEST_METHOD_ORIGINAL], "NONSTANDARD")

    async def test_traced_request_attrs(self):
        await self.async_client.get("/span_name/1234/", CONTENT_TYPE="test/ct")
        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)

        span = span_list[0]
        self.assertEqual(span.attributes["path_info"], "/span_name/1234/")
        self.assertEqual(span.attributes["content_type"], "test/ct")
        self.assertNotIn("non_existing_variable", span.attributes)

    async def test_hooks(self):
        request_hook_args = ()
        response_hook_args = ()

        def request_hook(span, request):
            nonlocal request_hook_args
            request_hook_args = (span, request)

        def response_hook(span, request, response):
            nonlocal response_hook_args
            response_hook_args = (span, request, response)
            response["hook-header"] = "set by hook"

        _DjangoMiddleware._otel_request_hook = request_hook
        _DjangoMiddleware._otel_response_hook = response_hook

        response = await self.async_client.get("/span_name/1234/")
        _DjangoMiddleware._otel_request_hook = _DjangoMiddleware._otel_response_hook = None

        self.assertEqual(response["hook-header"], "set by hook")

        span_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(span_list), 1)
        span = span_list[0]
        self.assertEqual(span.attributes["path_info"], "/span_name/1234/")

        self.assertEqual(len(request_hook_args), 2)
        self.assertEqual(request_hook_args[0].name, span.name)
        self.assertIsInstance(request_hook_args[0], Span)
        self.assertIsInstance(request_hook_args[1], HttpRequest)

        self.assertEqual(len(response_hook_args), 3)
        self.assertEqual(request_hook_args[0], response_hook_args[0])
        self.assertIsInstance(response_hook_args[1], HttpRequest)
        self.assertIsInstance(response_hook_args[2], HttpResponse)
        self.assertEqual(response_hook_args[2], response)

    async def test_trace_parent(self):
        id_generator = RandomIdGenerator()
        trace_id = format_trace_id(id_generator.generate_trace_id())
        span_id = format_span_id(id_generator.generate_span_id())
        traceparent_value = f"00-{trace_id}-{span_id}-01"

        await self.async_client.get(
            "/span_name/1234/",
            traceparent=traceparent_value,
        )
        span = self.memory_exporter.get_finished_spans()[0]

        self.assertEqual(
            trace_id,
            format_trace_id(span.get_span_context().trace_id),
        )
        self.assertIsNotNone(span.parent)
        self.assertEqual(
            trace_id,
            format_trace_id(span.parent.trace_id),
        )
        self.assertEqual(
            span_id,
            format_span_id(span.parent.span_id),
        )
        self.memory_exporter.clear()

    async def test_trace_response_headers(self):
        response = await self.async_client.get("/span_name/1234/")

        self.assertFalse(response.has_header("Server-Timing"))
        self.memory_exporter.clear()

        set_global_response_propagator(TraceResponsePropagator())

        response = await self.async_client.get("/span_name/1234/")
        span = self.memory_exporter.get_finished_spans()[0]

        self.assertTrue(response.has_header("traceresponse"))
        self.assertEqual(
            response["Access-Control-Expose-Headers"],
            "traceresponse",
        )
        trace_id = format_trace_id(span.get_span_context().trace_id)
        span_id = format_span_id(span.get_span_context().span_id)
        trace_flags = span.get_span_context().trace_flags
        self.assertEqual(
            response["traceresponse"],
            f"00-{trace_id}-{span_id}-{trace_flags:02x}",
        )
        self.memory_exporter.clear()


class TestMiddlewareAsgiWithTracerProvider(SimpleTestCase, TestBase):
    @classmethod
    def setUpClass(cls):
        conf.settings.configure(ROOT_URLCONF=modules[__name__])
        super().setUpClass()

    def setUp(self):
        super().setUp()
        setup_test_environment()
        resource = resources.Resource.create({"resource-key": "resource-value"})
        result = self.create_tracer_provider(resource=resource)
        tracer_provider, exporter = result
        self.exporter = exporter
        _django_instrumentor.instrument(tracer_provider=tracer_provider)

    def tearDown(self):
        super().tearDown()
        teardown_test_environment()
        _django_instrumentor.uninstrument()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        conf.settings = conf.LazySettings()

    async def test_tracer_provider_traced(self):
        await self.async_client.post("/traced/")

        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]

        self.assertEqual(span.resource.attributes["resource-key"], "resource-value")

    async def test_no_op_tracer_provider(self):
        _django_instrumentor.uninstrument()
        _django_instrumentor.instrument(tracer_provider=trace_api.NoOpTracerProvider())

        await self.async_client.post("/traced/")
        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 0)


@patch.dict(
    "os.environ",
    {
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS: ".*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE: "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,my-custom-regex-header-.*,invalid-regex-header-.*,.*my-secret.*",
    },
)
class TestMiddlewareAsgiWithCustomHeaders(SimpleTestCase, TestBase):
    @classmethod
    def setUpClass(cls):
        conf.settings.configure(ROOT_URLCONF=modules[__name__])
        super().setUpClass()

    def setUp(self):
        super().setUp()
        setup_test_environment()

        tracer_provider, exporter = self.create_tracer_provider()
        self.exporter = exporter
        _django_instrumentor.instrument(tracer_provider=tracer_provider)

    def tearDown(self):
        super().tearDown()
        teardown_test_environment()
        _django_instrumentor.uninstrument()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        conf.settings = conf.LazySettings()

    async def test_http_custom_request_headers_in_span_attributes(self):
        expected = {
            "http.request.header.custom_test_header_1": ("test-header-value-1",),
            "http.request.header.custom_test_header_2": ("test-header-value-2",),
            "http.request.header.regex_test_header_1": ("Regex Test Value 1",),
            "http.request.header.regex_test_header_2": ("RegexTestValue2,RegexTestValue3",),
            "http.request.header.my_secret_header": ("[REDACTED]",),
        }
        await self.async_client.get(
            "/traced/",
            **{
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "regex-test-header-2": "RegexTestValue2,RegexTestValue3",
                "My-Secret-Header": "My Secret Value",
            },
        )
        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertSpanHasAttributes(span, expected)
        self.memory_exporter.clear()

    async def test_http_custom_request_headers_not_in_span_attributes(self):
        not_expected = {
            "http.request.header.custom_test_header_2": ("test-header-value-2",),
        }
        await self.async_client.get(
            "/traced/",
            **{
                "custom-test-header-1": "test-header-value-1",
            },
        )
        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]
        self.assertEqual(span.kind, SpanKind.SERVER)
        for key, _ in not_expected.items():
            self.assertNotIn(key, span.attributes)
        self.memory_exporter.clear()

    def _instrument_with_sampler(self, sampler):
        _django_instrumentor.uninstrument()
        tracer_provider, exporter = self.create_tracer_provider(sampler=sampler)
        self.addCleanup(tracer_provider.shutdown)
        _django_instrumentor.instrument(tracer_provider=tracer_provider)
        return tracer_provider, exporter

    async def test_http_custom_request_headers_passed_to_sampler(self):
        expected = {
            "http.request.header.custom_test_header_1": ["test-header-value-1"],
            "http.request.header.regex_test_header_1": ["Regex Test Value 1"],
            "http.request.header.my_secret_header": ["[REDACTED]"],
        }
        sampler = CapturingSampler()
        _, exporter = self._instrument_with_sampler(sampler)

        response = await self.async_client.get(
            "/traced/",
            **{
                "custom-test-header-1": "test-header-value-1",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "My-Secret-Header": "My Secret Value",
                "Uncaptured-Header": "Uncaptured Value",
            },
        )
        self.assertEqual(response.status_code, 200)

        self.assertEqual(sampler.kind, SpanKind.SERVER)
        self.assertEqual(_request_header_attributes(sampler.attributes), expected)

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].kind, SpanKind.SERVER)
        self.assertEqual(
            _request_header_attributes(spans[0].attributes),
            {key: tuple(value) for key, value in expected.items()},
        )

        metrics = self.get_sorted_metrics(SCOPE)
        self.assertTrue(metrics)
        for metric in metrics:
            for point in metric.data.data_points:
                self.assertEqual(_request_header_attributes(point.attributes), {})

    async def test_http_custom_request_headers_control_sampling(self):
        for value, expected_span_count in (("sample", 1), ("drop", 0)):
            with self.subTest(value=value):
                sampler = CapturingSampler(required_attributes={_CUSTOM_REQUEST_HEADER_ATTRIBUTE: ["sample"]})
                _, exporter = self._instrument_with_sampler(sampler)

                response = await self.async_client.get("/traced/", **{"custom-test-header-1": value})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(exporter.get_finished_spans()), expected_span_count)

    async def test_http_custom_request_headers_not_passed_to_sampler_for_internal_span(self):
        sampler = CapturingSampler()
        tracer_provider, exporter = self._instrument_with_sampler(sampler)
        tracer = tracer_provider.get_tracer(__name__)

        with tracer.start_as_current_span("test", kind=SpanKind.SERVER) as parent_span:
            await self.async_client.get("/traced/", **{"custom-test-header-1": "test-header-value-1"})

        self.assertEqual(sampler.kind, SpanKind.INTERNAL)
        self.assertNotIn(_CUSTOM_REQUEST_HEADER_ATTRIBUTE, sampler.attributes)

        spans = exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        span = spans[0]
        self.assertEqual(span.kind, SpanKind.INTERNAL)
        self.assertEqual(span.parent.span_id, parent_span.get_span_context().span_id)
        self.assertNotIn(_CUSTOM_REQUEST_HEADER_ATTRIBUTE, span.attributes)

    async def test_http_custom_response_headers_in_span_attributes(self):
        expected = {
            "http.response.header.custom_test_header_1": ("test-header-value-1",),
            "http.response.header.custom_test_header_2": ("test-header-value-2",),
            "http.response.header.my_custom_regex_header_1": ("my-custom-regex-value-1,my-custom-regex-value-2",),
            "http.response.header.my_custom_regex_header_2": ("my-custom-regex-value-3,my-custom-regex-value-4",),
            "http.response.header.my_secret_header": ("[REDACTED]",),
        }
        await self.async_client.get("/traced_custom_header/")
        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertSpanHasAttributes(span, expected)
        self.memory_exporter.clear()

    async def test_http_custom_response_headers_not_in_span_attributes(self):
        not_expected = {
            "http.response.header.custom_test_header_3": ("test-header-value-3",),
        }
        await self.async_client.get("/traced_custom_header/")
        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)

        span = spans[0]
        self.assertEqual(span.kind, SpanKind.SERVER)
        for key, _ in not_expected.items():
            self.assertNotIn(key, span.attributes)
        self.memory_exporter.clear()

    async def test_cancelled_http_requests_clean_up_spans(self):
        """
        An ASGI request handling task can be cancelled by Django
        if it detects that a connection is closed.

        This manifests in an asyncio.CancelledError
        """
        # HACK unfortunately asyncio.CancelledError bubbles up to the top of the AsyncClient,
        # making a bit of a mess
        #
        # Django's ASGI runner will call task.cancel() in practice if it detects a closed
        # connection
        with self.assertRaises(asyncio.CancelledError):
            # simulate a cancellation while the request is in flight,
            # so get_response never returns and process_response never runs
            with patch(
                "opentelemetry.instrumentation.django.middleware.otel_middleware._DjangoMiddleware.process_view",
                side_effect=asyncio.CancelledError,
            ):
                await self.async_client.get("/traced/")

        spans = self.exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.kind, SpanKind.SERVER)
        self.assertEqual(span.name, "GET ^traced/")
        self.memory_exporter.clear()
