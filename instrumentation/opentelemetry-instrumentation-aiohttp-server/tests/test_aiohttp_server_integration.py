# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=too-many-lines

from enum import Enum
from http import HTTPStatus
from unittest.mock import patch

import aiohttp
import pytest
import pytest_asyncio
from multidict import CIMultiDict
from pytest_aiohttp.plugin import AiohttpClient

from opentelemetry import trace
from opentelemetry.instrumentation import aiohttp_server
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
from opentelemetry.instrumentation.aiohttp_server import (
    AioHttpServerInstrumentor,
    create_aiohttp_middleware,
    middleware,
)
from opentelemetry.instrumentation.utils import suppress_http_instrumentation
from opentelemetry.sdk.metrics.export import (
    HistogramDataPoint,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_FLAVOR,
    HTTP_METHOD,
    HTTP_ROUTE,
    HTTP_SCHEME,
    HTTP_STATUS_CODE,
    HTTP_TARGET,
    HTTP_URL,
    HTTP_USER_AGENT,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_HOST_NAME,
    NET_HOST_PORT,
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
    URL_PATH,
    URL_QUERY,
    URL_SCHEME,
)
from opentelemetry.semconv.attributes.user_agent_attributes import (
    USER_AGENT_ORIGINAL,
)
from opentelemetry.semconv.metrics import MetricInstruments
from opentelemetry.test.globals_test import reset_trace_globals
from opentelemetry.test.samplertestutil import CapturingSampler
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.util._importlib_metadata import entry_points
from opentelemetry.util.http import (
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE,
)


class HTTPMethod(Enum):
    """HTTP methods and descriptions"""

    def __repr__(self):
        return f"{self.value}"

    CONNECT = "CONNECT"
    DELETE = "DELETE"
    GET = "GET"
    HEAD = "HEAD"
    OPTIONS = "OPTIONS"
    PATCH = "PATCH"
    POST = "POST"
    PUT = "PUT"
    TRACE = "TRACE"


SCOPE = "opentelemetry.instrumentation.aiohttp_server"

_CUSTOM_REQUEST_HEADER_ATTRIBUTE = f"{HTTP_REQUEST_HEADER_TEMPLATE}.custom_test_header_1"


def _request_header_attributes(attributes):
    return {
        key: value for key, value in (attributes or {}).items() if key.startswith(f"{HTTP_REQUEST_HEADER_TEMPLATE}.")
    }


@pytest.fixture(name="test_base", scope="function")
def fixture_test_base():
    test_base = TestBase()
    test_base.setUp()
    _OpenTelemetrySemanticConventionStability._initialized = False
    try:
        yield test_base
    finally:
        # Reset semconv stability state otherwise tests can interfere with each other
        _OpenTelemetrySemanticConventionStability._initialized = False
        test_base.tearDown()


@pytest.fixture(name="tracer", scope="function")
def fixture_tracer(test_base: TestBase):
    return test_base.tracer_provider, test_base.memory_exporter


@pytest.fixture(name="meter", scope="function")
def fixture_meter(test_base: TestBase):
    return test_base.meter_provider, test_base.memory_metrics_reader


async def default_handler(request, status=200):
    return aiohttp.web.Response(status=status)


@pytest.fixture(name="suppress")
def fixture_suppress():
    return False


@pytest_asyncio.fixture(name="server_fixture")
async def fixture_server_fixture(tracer, aiohttp_server, suppress):
    tracer_provider, _ = tracer

    AioHttpServerInstrumentor().instrument(tracer_provider=tracer_provider)

    app = aiohttp.web.Application()
    app.add_routes(
        [
            aiohttp.web.get("/test-path", default_handler),
            aiohttp.web.get("/test-path/{url_param}", default_handler),
            aiohttp.web.get("/object/{object_id}/action/{another_param}", default_handler),
        ]
    )
    if suppress:
        with suppress_http_instrumentation():
            server = await aiohttp_server(app)
    else:
        server = await aiohttp_server(app)

    yield server, app

    AioHttpServerInstrumentor().uninstrument()


def test_checking_instrumentor_pkg_installed():
    (instrumentor_entrypoint,) = entry_points(group="opentelemetry_instrumentor", name="aiohttp-server")
    instrumentor = instrumentor_entrypoint.load()()
    assert isinstance(instrumentor, AioHttpServerInstrumentor)


@pytest.mark.asyncio
async def test_legacy_middleware(test_base: TestBase, aiohttp_client: AiohttpClient) -> None:
    app = aiohttp.web.Application(middlewares=[middleware])
    app.router.add_get("/test-path", default_handler)

    AioHttpServerInstrumentor().instrument()
    try:
        client = await aiohttp_client(app)
        response = await client.get("/test-path")

        assert response.status == HTTPStatus.OK
        spans = test_base.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "GET /test-path"
        assert spans[0].kind == trace.SpanKind.SERVER
        assert spans[0].attributes[HTTP_METHOD] == "GET"
        assert spans[0].attributes[HTTP_STATUS_CODE] == HTTPStatus.OK
        assert isinstance(spans[0].attributes[HTTP_STATUS_CODE], int)
        metrics = test_base.get_sorted_metrics(SCOPE)
        assert len(metrics) == 2
        assert metrics[0].name == MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS
        assert metrics[0].data.data_points[0].value == 0
        assert metrics[1].name == MetricInstruments.HTTP_SERVER_DURATION
        assert metrics[1].data.data_points[0].count == 1
    finally:
        AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
async def test_legacy_middleware_after_reinstrumenting(test_base: TestBase, aiohttp_client: AiohttpClient) -> None:
    app = aiohttp.web.Application(middlewares=[middleware])
    app.router.add_get("/test-path", default_handler)
    provider, exporter = TestBase.create_tracer_provider()

    AioHttpServerInstrumentor().instrument()
    try:
        client = await aiohttp_client(app)
        assert (await client.get("/test-path")).status == HTTPStatus.OK
        assert len(test_base.get_finished_spans()) == 1

        AioHttpServerInstrumentor().uninstrument()
        reset_trace_globals()
        trace.set_tracer_provider(provider)
        AioHttpServerInstrumentor().instrument()

        assert (await client.get("/test-path")).status == HTTPStatus.OK
        assert len(test_base.get_finished_spans()) == 1
        assert len(exporter.get_finished_spans()) == 1
    finally:
        AioHttpServerInstrumentor().uninstrument()
        provider.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_provider", [False, True])
async def test_middleware_factory_keeps_tracer_provider(
    test_base: TestBase, aiohttp_client: AiohttpClient, explicit_provider: bool
) -> None:
    provider, exporter = TestBase.create_tracer_provider()
    AioHttpServerInstrumentor().instrument()
    selected_provider = provider if explicit_provider else None
    bound_middleware = create_aiohttp_middleware(tracer_provider=selected_provider)
    AioHttpServerInstrumentor().uninstrument()

    app = aiohttp.web.Application(middlewares=[bound_middleware])
    app.router.add_get("/test-path", default_handler)
    reset_trace_globals()
    trace.set_tracer_provider(trace.NoOpTracerProvider())
    AioHttpServerInstrumentor().instrument()
    try:
        client = await aiohttp_client(app)
        assert (await client.get("/test-path")).status == HTTPStatus.OK
        assert len(exporter.get_finished_spans()) == int(explicit_provider)
        assert len(test_base.get_finished_spans()) == int(not explicit_provider)
    finally:
        AioHttpServerInstrumentor().uninstrument()
        provider.shutdown()


@pytest.mark.asyncio
async def test_legacy_middleware_without_sdk(test_base: TestBase, aiohttp_client: AiohttpClient) -> None:
    app = aiohttp.web.Application(middlewares=[middleware])
    app.router.add_get("/test-path", default_handler)
    reset_trace_globals()

    AioHttpServerInstrumentor().instrument()
    try:
        client = await aiohttp_client(app)
        assert (await client.get("/test-path")).status == HTTPStatus.OK
        assert len(test_base.get_finished_spans()) == 0
    finally:
        AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
async def test_suppressed_legacy_middleware_without_instrumenting(
    test_base: TestBase, aiohttp_client: AiohttpClient
) -> None:
    app = aiohttp.web.Application(middlewares=[middleware])
    app.router.add_get("/test-path", default_handler)
    with suppress_http_instrumentation():
        client = await aiohttp_client(app)

    assert (await client.get("/test-path")).status == HTTPStatus.OK
    assert len(test_base.get_finished_spans()) == 0
    assert len(test_base.get_sorted_metrics(SCOPE)) == 0


@pytest.mark.asyncio
async def test_create_aiohttp_middleware_without_instrumenting(
    test_base: TestBase, aiohttp_client: AiohttpClient
) -> None:
    provider, exporter = TestBase.create_tracer_provider()
    try:
        app = aiohttp.web.Application(middlewares=[create_aiohttp_middleware(tracer_provider=provider)])
        app.router.add_get("/test-path", default_handler)
        client = await aiohttp_client(app)

        response = await client.get("/test-path")
        assert response.status == HTTPStatus.OK

        spans = exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].name == "GET /test-path"
        assert spans[0].kind == trace.SpanKind.SERVER
        assert spans[0].attributes[HTTP_METHOD] == "GET"
        assert spans[0].attributes[HTTP_STATUS_CODE] == HTTPStatus.OK

        metrics = test_base.get_sorted_metrics(SCOPE)
        assert len(metrics) == 2
        assert metrics[0].name == MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS
        assert metrics[0].data.data_points[0].value == 0
        assert metrics[1].name == MetricInstruments.HTTP_SERVER_DURATION
        assert metrics[1].data.data_points[0].count == 1
    finally:
        provider.shutdown()


@pytest.mark.asyncio
async def test_create_aiohttp_middleware_default_provider_without_instrumenting(
    test_base: TestBase, aiohttp_client: AiohttpClient
) -> None:
    app = aiohttp.web.Application(middlewares=[create_aiohttp_middleware()])
    app.router.add_get("/test-path", default_handler)
    client = await aiohttp_client(app)

    response = await client.get("/test-path")
    assert response.status == HTTPStatus.OK

    spans = test_base.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "GET /test-path"

    metrics = test_base.get_sorted_metrics(SCOPE)
    assert len(metrics) == 2
    assert metrics[0].name == MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS
    assert metrics[0].data.data_points[0].value == 0
    assert metrics[1].name == MetricInstruments.HTTP_SERVER_DURATION
    assert metrics[1].data.data_points[0].count == 1


@pytest.mark.asyncio
async def test_create_aiohttp_middleware_excluded_urls_without_instrumenting(
    test_base: TestBase, aiohttp_client: AiohttpClient, monkeypatch
) -> None:
    monkeypatch.setenv("OTEL_PYTHON_AIOHTTP_SERVER_EXCLUDED_URLS", "/excluded")
    provider, exporter = TestBase.create_tracer_provider()
    try:
        app = aiohttp.web.Application(middlewares=[create_aiohttp_middleware(tracer_provider=provider)])
        app.router.add_get("/excluded", default_handler)
        app.router.add_get("/included", default_handler)
        client = await aiohttp_client(app)

        assert (await client.get("/excluded")).status == HTTPStatus.OK
        assert len(exporter.get_finished_spans()) == 0
        assert len(test_base.get_sorted_metrics(SCOPE)) == 0

        assert (await client.get("/included")).status == HTTPStatus.OK
        assert len(exporter.get_finished_spans()) == 1
        assert len(test_base.get_sorted_metrics(SCOPE)) == 2
    finally:
        provider.shutdown()


@pytest.mark.asyncio
async def test_legacy_middleware_without_instrumenting(
    test_base: TestBase, aiohttp_client: AiohttpClient, monkeypatch
) -> None:
    monkeypatch.setattr(aiohttp_server, "_uninstrumented", False)
    monkeypatch.setattr(aiohttp_server, "_legacy_fallback_state", None)
    monkeypatch.setattr(aiohttp_server, "_legacy_fallback_providers", None)

    app = aiohttp.web.Application(middlewares=[middleware])
    app.router.add_get("/test-path", default_handler)
    client = await aiohttp_client(app)

    with (
        patch.object(
            aiohttp_server,
            "get_excluded_urls",
            wraps=aiohttp_server.get_excluded_urls,
        ) as mock_excluded_urls,
        patch.object(
            aiohttp_server,
            "_create_metrics",
            wraps=aiohttp_server._create_metrics,
        ) as mock_create_metrics,
    ):
        assert (await client.get("/test-path")).status == HTTPStatus.OK
        assert (await client.get("/test-path")).status == HTTPStatus.OK

    assert mock_excluded_urls.call_count == 1
    assert mock_create_metrics.call_count == 1

    spans = test_base.get_finished_spans()
    assert len(spans) == 2
    assert spans[0].name == "GET /test-path"

    metrics = test_base.get_sorted_metrics(SCOPE)
    assert len(metrics) == 2
    assert metrics[0].name == MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS
    assert metrics[0].data.data_points[0].value == 0
    assert metrics[1].name == MetricInstruments.HTTP_SERVER_DURATION
    assert metrics[1].data.data_points[0].count == 2


@pytest.mark.asyncio
async def test_legacy_middleware_after_uninstrumenting(test_base: TestBase, aiohttp_client: AiohttpClient) -> None:
    app = aiohttp.web.Application(middlewares=[middleware])
    app.router.add_get("/test-path", default_handler)

    AioHttpServerInstrumentor().instrument()
    try:
        client = await aiohttp_client(app)
        assert (await client.get("/test-path")).status == HTTPStatus.OK
        assert len(test_base.get_finished_spans()) == 1
    finally:
        AioHttpServerInstrumentor().uninstrument()

    test_base.memory_exporter.clear()
    assert (await client.get("/test-path")).status == HTTPStatus.OK
    assert len(test_base.get_finished_spans()) == 0
    metrics = test_base.get_sorted_metrics(SCOPE)
    assert len(metrics) == 2
    assert metrics[1].name == MetricInstruments.HTTP_SERVER_DURATION
    assert metrics[1].data.data_points[0].count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url, expected_method, expected_status_code, expected_route",
    [
        ("/test-path", HTTPMethod.GET, HTTPStatus.OK, "/test-path"),
        ("/not-found", HTTPMethod.GET, HTTPStatus.NOT_FOUND, None),
    ],
)
async def test_status_code_instrumentation(
    test_base: TestBase,
    server_fixture,
    aiohttp_client,
    url: str,
    expected_method: HTTPMethod,
    expected_status_code: HTTPStatus,
    expected_route: str | None,
) -> None:
    server, _ = server_fixture

    assert len(test_base.get_finished_spans()) == 0
    metrics = test_base.get_sorted_metrics(SCOPE)
    assert len(metrics) == 0

    client = await aiohttp_client(server)
    await client.get(url)

    assert len(test_base.get_finished_spans()) == 1
    metrics = test_base.get_sorted_metrics(SCOPE)
    assert len(metrics) == 2

    [span] = test_base.get_finished_spans()
    assert expected_method.value == span.attributes[HTTP_METHOD]
    assert expected_status_code == span.attributes[HTTP_STATUS_CODE]
    assert url == span.attributes[HTTP_TARGET]

    if expected_route is None:
        assert HTTP_ROUTE not in span.attributes
    else:
        assert span.attributes[HTTP_ROUTE] == expected_route


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "span_name, example_paths",
    [
        (
            "GET /test-path/{url_param}",
            (
                "/test-path/foo",
                "/test-path/bar",
            ),
        ),
        (
            "GET /object/{object_id}/action/{another_param}",
            (
                "/object/1/action/bar",
                "/object/234/action/baz",
            ),
        ),
        (
            "GET",
            (
                "/i/dont/exist",
                "/me-neither",
            ),
        ),
    ],
)
async def test_url_params_instrumentation(
    tracer,
    server_fixture,
    aiohttp_client,
    span_name,
    example_paths,
):
    _, memory_exporter = tracer
    server, _ = server_fixture

    assert len(memory_exporter.get_finished_spans()) == 0

    client = await aiohttp_client(server)
    for path in example_paths:
        await client.get(path)

    assert len(memory_exporter.get_finished_spans()) == 2

    for request_path, span in zip(example_paths, memory_exporter.get_finished_spans()):
        assert span_name == span.name
        assert request_path == span.attributes[HTTP_TARGET]
        full_url = f"http://{server.host}:{server.port}{request_path}"
        assert full_url == span.attributes[HTTP_URL]


@pytest.mark.asyncio
async def test_span_name_handler_unknown_method(
    tracer,
    server_fixture,
):
    _, memory_exporter = tracer
    server, _ = server_fixture

    assert len(memory_exporter.get_finished_spans()) == 0

    async with aiohttp.ClientSession(base_url=f"http://{server.host}:{server.port}") as session:
        # PURGE is accepted by aiohttp but not recognized by sanitize_method.
        async with session.request("PURGE", "/test-path") as response:
            assert response.status == HTTPStatus.METHOD_NOT_ALLOWED

    spans = memory_exporter.get_finished_spans()
    assert len(spans) == 1

    assert "_OTHER" == spans[0].attributes[HTTP_METHOD]
    assert "HTTP" == spans[0].name


@pytest.mark.asyncio
@pytest.mark.parametrize("suppress", [True])
async def test_suppress_instrumentation(test_base: TestBase, server_fixture, aiohttp_client):
    server, _ = server_fixture
    assert len(test_base.get_finished_spans()) == 0

    client = await aiohttp_client(server)
    await client.get("/test-path")

    assert len(test_base.get_finished_spans()) == 0


@pytest.mark.asyncio
async def test_remove_sensitive_params(test_base: TestBase, aiohttp_server, monkeypatch):
    """Test that sensitive information in URLs is properly redacted."""
    # Use old semconv to test HTTP_URL redaction
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.DEFAULT.value)

    # Set up instrumentation
    AioHttpServerInstrumentor().instrument()

    # Create app with test route
    app = aiohttp.web.Application()

    async def handler(request):
        return aiohttp.web.Response(text="hello")

    app.router.add_get("/status/200", handler)

    # Start the server
    server = await aiohttp_server(app)

    # Make request with sensitive data in URL
    url = f"http://username:password@{server.host}:{server.port}/status/200?Signature=secret"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 200
            assert await response.text() == "hello"

    # Verify redaction in span attributes
    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes[HTTP_METHOD] == "GET"
    assert span.attributes[HTTP_STATUS_CODE] == 200
    assert span.attributes[HTTP_URL] == f"http://{server.host}:{server.port}/status/200?Signature=REDACTED"

    # Clean up
    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
async def test_remove_sensitive_params_new(test_base: TestBase, aiohttp_server, monkeypatch):
    """Test URL handling with new semantic conventions (no redaction for URL_PATH/URL_QUERY)."""
    # Use new semconv
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.HTTP.value)

    # Set up instrumentation
    AioHttpServerInstrumentor().instrument()

    # Create app with test route
    app = aiohttp.web.Application()

    async def handler(request):
        return aiohttp.web.Response(text="hello")

    app.router.add_get("/status/200", handler)

    # Start the server
    server = await aiohttp_server(app)

    # Make request with sensitive data in URL
    url = f"http://username:password@{server.host}:{server.port}/status/200?Signature=secret"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 200
            assert await response.text() == "hello"

    # Verify span attributes with new semconv
    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes[HTTP_REQUEST_METHOD] == "GET"
    assert span.attributes[HTTP_RESPONSE_STATUS_CODE] == 200
    assert span.attributes[URL_PATH] == "/status/200"
    assert span.attributes[URL_QUERY] == "Signature=REDACTED"
    assert HTTP_URL not in span.attributes

    # Clean up
    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_var",
    ["OTEL_PYTHON_AIOHTTP_SERVER_EXCLUDED_URLS", "OTEL_PYTHON_EXCLUDED_URLS"],
)
async def test_excluded_urls(test_base: TestBase, aiohttp_server, monkeypatch, env_var):
    """Test that excluded env vars are taken into account."""
    monkeypatch.setenv(env_var, "/status/200")
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        return aiohttp.web.Response(text="hello")

    app.router.add_get("/status/200", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/status/200"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 200
            assert await response.text() == "hello"

    spans = test_base.get_finished_spans()
    assert len(spans) == 0

    metrics = test_base.get_sorted_metrics(SCOPE)
    assert len(metrics) == 0

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tracer",
    [TestBase().create_tracer_provider(sampler=ParentBased(TraceIdRatioBased(0.05)))],
)
async def test_non_global_tracer_provider(
    tracer,
    server_fixture,
    aiohttp_client,
):
    n_requests = 1000
    collection_ratio = 0.05
    n_expected_trace_ids = n_requests * collection_ratio

    _, memory_exporter = tracer
    server, _ = server_fixture

    assert len(memory_exporter.get_finished_spans()) == 0

    client = await aiohttp_client(server)
    for _ in range(n_requests):
        await client.get("/test-path")

    trace_ids = {span.context.trace_id for span in memory_exporter.get_finished_spans() if span.context is not None}
    assert 0.5 * n_expected_trace_ids <= len(trace_ids) <= 1.5 * n_expected_trace_ids


@pytest.mark.asyncio
async def test_custom_request_headers(test_base: TestBase, aiohttp_server, monkeypatch):
    # pylint: disable=too-many-locals
    monkeypatch.setenv(
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
        ".*my-secret.*",
    )
    monkeypatch.setenv(
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
        "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,Regex-Test-Header-.*,Regex-Invalid-Test-Header-.*,.*my-secret.*",
    )
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        return aiohttp.web.Response(text="hello")

    app.router.add_get("/status/200", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/status/200"
    async with aiohttp.ClientSession() as session:
        headers = {
            "custom-test-header-1": "test-header-value-1",
            "custom-test-header-2": "test-header-value-2",
            "Regex-Test-Header-1": "Regex Test Value 1",
            "regex-test-header-2": "RegexTestValue2,RegexTestValue3",
            "My-Secret-Header": "My Secret Value",
        }
        async with session.get(url, headers=headers) as response:
            assert response.status == 200
            assert await response.text() == "hello"

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    expected = {
        "http.request.header.custom_test_header_1": ("test-header-value-1",),
        "http.request.header.custom_test_header_2": ("test-header-value-2",),
        "http.request.header.regex_test_header_1": ("Regex Test Value 1",),
        "http.request.header.regex_test_header_2": ("RegexTestValue2,RegexTestValue3",),
        "http.request.header.my_secret_header": ("[REDACTED]",),
    }

    for attribute, value in expected.items():
        assert span.attributes.get(attribute) == value

    assert "http.request.header.custom_test_header_3" not in span.attributes

    AioHttpServerInstrumentor().uninstrument()


async def _create_server_with_sampler(aiohttp_server, monkeypatch, sampler):
    monkeypatch.setenv(
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
        ".*my-secret.*",
    )
    monkeypatch.setenv(
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_REQUEST,
        "Custom-Test-Header-1,Regex-Test-Header-.*,.*my-secret.*",
    )
    tracer_provider, exporter = TestBase.create_tracer_provider(sampler=sampler)
    AioHttpServerInstrumentor().instrument(tracer_provider=tracer_provider)

    app = aiohttp.web.Application()
    app.router.add_get("/status/200", default_handler)
    server = await aiohttp_server(app)
    return server, exporter


@pytest.mark.asyncio
async def test_custom_request_headers_passed_to_sampler(test_base: TestBase, aiohttp_server, monkeypatch):
    expected = {
        "http.request.header.custom_test_header_1": ["test-header-value-1"],
        "http.request.header.regex_test_header_1": ["Regex Test Value 1"],
        "http.request.header.my_secret_header": ["[REDACTED]"],
    }
    sampler = CapturingSampler()
    server, exporter = await _create_server_with_sampler(aiohttp_server, monkeypatch, sampler)

    try:
        url = f"http://{server.host}:{server.port}/status/200"
        async with aiohttp.ClientSession() as session:
            headers = {
                "custom-test-header-1": "test-header-value-1",
                "Regex-Test-Header-1": "Regex Test Value 1",
                "My-Secret-Header": "My Secret Value",
                "Uncaptured-Header": "Uncaptured Value",
            }
            async with session.get(url, headers=headers) as response:
                assert response.status == 200
    finally:
        AioHttpServerInstrumentor().uninstrument()

    assert sampler.kind == SpanKind.SERVER
    assert _request_header_attributes(sampler.attributes) == expected

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].kind == SpanKind.SERVER
    assert _request_header_attributes(spans[0].attributes) == {key: tuple(value) for key, value in expected.items()}

    metrics = test_base.get_sorted_metrics(SCOPE)
    assert metrics
    for metric in metrics:
        for point in metric.data.data_points:
            assert _request_header_attributes(point.attributes) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("value, expected_span_count", [("sample", 1), ("drop", 0)])
async def test_custom_request_headers_control_sampling(
    test_base: TestBase, aiohttp_server, monkeypatch, value, expected_span_count
):
    sampler = CapturingSampler(required_attributes={_CUSTOM_REQUEST_HEADER_ATTRIBUTE: ["sample"]})
    server, exporter = await _create_server_with_sampler(aiohttp_server, monkeypatch, sampler)

    try:
        url = f"http://{server.host}:{server.port}/status/200"
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers={"custom-test-header-1": value}) as response:
                assert response.status == 200
    finally:
        AioHttpServerInstrumentor().uninstrument()

    assert len(exporter.get_finished_spans()) == expected_span_count


@pytest.mark.asyncio
async def test_custom_response_headers(test_base: TestBase, aiohttp_server, monkeypatch):
    monkeypatch.setenv(
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
        ".*my-secret.*",
    )
    monkeypatch.setenv(
        OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SERVER_RESPONSE,
        "Custom-Test-Header-1,Custom-Test-Header-2,Custom-Test-Header-3,my-custom-regex-header-.*,invalid-regex-header-.*,.*my-secret.*",
    )
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        headers = CIMultiDict(
            **{
                "custom-test-header-1": "test-header-value-1",
                "custom-test-header-2": "test-header-value-2",
                "my-custom-regex-header-1": "my-custom-regex-value-1,my-custom-regex-value-2",
                "My-Custom-Regex-Header-2": "my-custom-regex-value-3,my-custom-regex-value-4",
                "My-Secret-Header": "My Secret Value",
            }
        )
        return aiohttp.web.Response(text="hello", headers=headers)

    app.router.add_get("/status/200", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/status/200"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 200
            assert await response.text() == "hello"

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    expected = {
        "http.response.header.custom_test_header_1": ("test-header-value-1",),
        "http.response.header.custom_test_header_2": ("test-header-value-2",),
        "http.response.header.my_custom_regex_header_1": ("my-custom-regex-value-1,my-custom-regex-value-2",),
        "http.response.header.my_custom_regex_header_2": ("my-custom-regex-value-3,my-custom-regex-value-4",),
        "http.response.header.my_secret_header": ("[REDACTED]",),
    }

    for attribute, value in expected.items():
        assert span.attributes.get(attribute) == value

    assert "http.response.header.custom_test_header_3" not in span.attributes

    AioHttpServerInstrumentor().uninstrument()


# pylint: disable=too-many-locals
@pytest.mark.asyncio
async def test_semantic_conventions_metrics_old_default(test_base: TestBase, aiohttp_server, monkeypatch):
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.DEFAULT.value)

    AioHttpServerInstrumentor().instrument()
    app = aiohttp.web.Application()
    app.router.add_get("/test-path/{param}", default_handler)
    server = await aiohttp_server(app)
    client_session = aiohttp.ClientSession()
    try:
        url = f"http://{server.host}:{server.port}/test-path/test-param?query=test"
        async with client_session.get(  # pylint: disable=not-async-context-manager
            url, headers={"User-Agent": "test-agent"}
        ) as response:
            assert response.status == 200
        spans = test_base.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]

        # Verify old semconv schema URL
        assert span.instrumentation_scope.schema_url == "https://opentelemetry.io/schemas/1.11.0"

        # Old semconv span attributes present
        assert span.attributes.get(HTTP_METHOD) == "GET"
        assert span.attributes.get(HTTP_SCHEME) == "http"
        assert span.attributes.get(NET_HOST_NAME) == server.host
        assert span.attributes.get(NET_HOST_PORT) == server.port
        assert span.attributes.get(HTTP_TARGET) == "/test-path/test-param?query=test"
        assert span.attributes.get(HTTP_USER_AGENT) == "test-agent"
        assert span.attributes.get(HTTP_FLAVOR) == "1.1"
        assert span.attributes.get(HTTP_STATUS_CODE) == 200
        assert span.attributes.get(HTTP_ROUTE) == "/test-path/{param}"
        # New semconv span attributes NOT present
        assert HTTP_REQUEST_METHOD not in span.attributes
        assert URL_SCHEME not in span.attributes
        assert SERVER_ADDRESS not in span.attributes
        assert SERVER_PORT not in span.attributes
        assert URL_PATH not in span.attributes
        assert URL_QUERY not in span.attributes
        assert USER_AGENT_ORIGINAL not in span.attributes
        assert NETWORK_PROTOCOL_VERSION not in span.attributes
        assert HTTP_RESPONSE_STATUS_CODE not in span.attributes

        metrics = test_base.get_sorted_metrics(SCOPE)
        expected_metric_names = [
            "http.server.active_requests",
            "http.server.duration",
        ]
        recommended_metrics_attrs = {
            "http.server.active_requests": _server_active_requests_count_attrs_old,
            "http.server.duration": _server_duration_attrs_old,
        }
        for metric in metrics:
            assert metric.name in expected_metric_names
            if metric.name == "http.server.duration":
                assert metric.unit == "ms"
            for point in metric.data.data_points:
                for attr in point.attributes:
                    assert attr in recommended_metrics_attrs[metric.name]

    finally:
        await client_session.close()
        AioHttpServerInstrumentor().uninstrument()


# pylint: disable=too-many-locals
@pytest.mark.asyncio
async def test_semantic_conventions_metrics_new(test_base: TestBase, meter, aiohttp_server, monkeypatch):
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.HTTP.value)

    AioHttpServerInstrumentor().instrument()
    app = aiohttp.web.Application()
    app.router.add_get("/test-path/{param}", default_handler)
    server = await aiohttp_server(app)
    client_session = aiohttp.ClientSession()
    try:
        url = f"http://{server.host}:{server.port}/test-path/test-param?query=test"
        async with client_session.get(  # pylint: disable=not-async-context-manager
            url, headers={"User-Agent": "test-agent"}
        ) as response:
            assert response.status == 200
        spans = test_base.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]

        # Verify new semconv schema URL
        assert span.instrumentation_scope.schema_url == "https://opentelemetry.io/schemas/1.21.0"

        # New semconv span attributes present
        assert span.attributes.get(HTTP_REQUEST_METHOD) == "GET"
        assert span.attributes.get(URL_SCHEME) == "http"
        assert span.attributes.get(SERVER_ADDRESS) == server.host
        assert span.attributes.get(SERVER_PORT) == server.port
        assert span.attributes.get(URL_PATH) == "/test-path/test-param"
        assert span.attributes.get(URL_QUERY) == "query=test"
        assert span.attributes.get(USER_AGENT_ORIGINAL) == "test-agent"
        assert span.attributes.get(NETWORK_PROTOCOL_VERSION) == "1.1"
        assert span.attributes.get(HTTP_RESPONSE_STATUS_CODE) == 200
        assert span.attributes.get(HTTP_ROUTE) == "/test-path/{param}"
        # Old semconv span attributes NOT present
        assert HTTP_METHOD not in span.attributes
        assert HTTP_SCHEME not in span.attributes
        assert NET_HOST_NAME not in span.attributes
        assert NET_HOST_PORT not in span.attributes
        assert HTTP_TARGET not in span.attributes
        assert HTTP_USER_AGENT not in span.attributes
        assert HTTP_FLAVOR not in span.attributes
        assert HTTP_STATUS_CODE not in span.attributes

        metrics = test_base.get_sorted_metrics(SCOPE)
        expected_metric_names = [
            "http.server.active_requests",
            "http.server.request.duration",
        ]
        recommended_metrics_attrs = {
            "http.server.active_requests": _server_active_requests_count_attrs_new,
            "http.server.request.duration": _server_duration_attrs_new,
        }
        for metric in metrics:
            assert metric.name in expected_metric_names
            if metric.name == "http.server.request.duration":
                assert metric.unit == "s"
            for point in metric.data.data_points:
                if isinstance(point, HistogramDataPoint) and metric.name == "http.server.request.duration":
                    assert point.explicit_bounds == HTTP_DURATION_HISTOGRAM_BUCKETS_NEW
                for attr in point.attributes:
                    assert attr in recommended_metrics_attrs[metric.name]

    finally:
        await client_session.close()
        AioHttpServerInstrumentor().uninstrument()


# pylint: disable=too-many-locals
# pylint: disable=too-many-statements
@pytest.mark.asyncio
async def test_semantic_conventions_metrics_both(test_base: TestBase, meter, aiohttp_server, monkeypatch):
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.HTTP_DUP.value)

    AioHttpServerInstrumentor().instrument()
    app = aiohttp.web.Application()
    app.router.add_get("/test-path", default_handler)
    server = await aiohttp_server(app)
    client_session = aiohttp.ClientSession()
    try:
        url = f"http://{server.host}:{server.port}/test-path?query=test"
        async with client_session.get(  # pylint: disable=not-async-context-manager
            url, headers={"User-Agent": "test-agent"}
        ) as response:
            assert response.status == 200
        spans = test_base.get_finished_spans()
        assert len(spans) == 1
        span = spans[0]

        # Verify new semconv schema URL (both mode uses new schema)
        assert span.instrumentation_scope.schema_url == "https://opentelemetry.io/schemas/1.21.0"

        # Both old and new semconv span attributes present
        assert span.attributes.get(HTTP_METHOD) == "GET"
        assert span.attributes.get(HTTP_REQUEST_METHOD) == "GET"
        assert span.attributes.get(HTTP_SCHEME) == "http"
        assert span.attributes.get(URL_SCHEME) == "http"
        assert span.attributes.get(NET_HOST_NAME) == server.host
        assert span.attributes.get(SERVER_ADDRESS) == server.host
        assert span.attributes.get(NET_HOST_PORT) == server.port
        assert span.attributes.get(SERVER_PORT) == server.port
        assert span.attributes.get(HTTP_TARGET) == "/test-path?query=test"
        assert span.attributes.get(URL_PATH) == "/test-path"
        assert span.attributes.get(URL_QUERY) == "query=test"
        assert span.attributes.get(HTTP_USER_AGENT) == "test-agent"
        assert span.attributes.get(USER_AGENT_ORIGINAL) == "test-agent"
        assert span.attributes.get(HTTP_FLAVOR) == "1.1"
        assert span.attributes.get(NETWORK_PROTOCOL_VERSION) == "1.1"
        assert span.attributes.get(HTTP_STATUS_CODE) == 200
        assert span.attributes.get(HTTP_RESPONSE_STATUS_CODE) == 200
        assert span.attributes.get(HTTP_ROUTE) == "/test-path"

        metrics = test_base.get_sorted_metrics(SCOPE)
        assert len(metrics) == 3  # Both duration metrics + active requests
        server_active_requests_count_attrs_both = list(_server_active_requests_count_attrs_old)
        server_active_requests_count_attrs_both.extend(_server_active_requests_count_attrs_new)
        recommended_metrics_attrs = {
            "http.server.active_requests": server_active_requests_count_attrs_both,
            "http.server.duration": _server_duration_attrs_old,
            "http.server.request.duration": _server_duration_attrs_new,
        }
        for metric in metrics:
            if metric.unit == "ms":
                assert metric.name == "http.server.duration"
            elif metric.unit == "s":
                assert metric.name == "http.server.request.duration"
            else:
                assert metric.name == "http.server.active_requests"

            for point in metric.data.data_points:
                if isinstance(point, HistogramDataPoint) and metric.name == "http.server.request.duration":
                    assert point.explicit_bounds == HTTP_DURATION_HISTOGRAM_BUCKETS_NEW
                for attr in point.attributes:
                    assert attr in recommended_metrics_attrs[metric.name]

    finally:
        await client_session.close()
        AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,expected_status",
    [
        (aiohttp.web.HTTPOk, 200),
        (aiohttp.web.HTTPCreated, 201),
    ],
)
async def test_http_successful_no_error(test_base: TestBase, aiohttp_server, exception_class, expected_status):
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class()

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == expected_status

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes.get(HTTP_STATUS_CODE) == expected_status
    assert span.status.status_code == StatusCode.UNSET
    assert len(span.events) == 0

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,expected_status,kwargs",
    [
        (aiohttp.web.HTTPMovedPermanently, 301, {"location": "/destination"}),
        (aiohttp.web.HTTPFound, 302, {"location": "/destination"}),
    ],
)
async def test_http_redirection_no_error(
    test_base: TestBase,
    aiohttp_server,
    exception_class,
    expected_status,
    kwargs,
):
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class(**kwargs)

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, allow_redirects=False) as response:
            assert response.status == expected_status

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes.get(HTTP_STATUS_CODE) == expected_status
    assert span.status.status_code == StatusCode.UNSET
    assert len(span.events) == 0

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,expected_status,kwargs",
    [
        (aiohttp.web.HTTPMovedPermanently, 301, {"location": "/destination"}),
        (aiohttp.web.HTTPFound, 302, {"location": "/destination"}),
    ],
)
async def test_http_redirection_no_error_new_semconv(
    test_base: TestBase,
    aiohttp_server,
    monkeypatch,
    exception_class,
    expected_status,
    kwargs,
):
    # Use new semconv
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.HTTP.value)
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class(**kwargs)

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, allow_redirects=False) as response:
            assert response.status == expected_status

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes.get(HTTP_RESPONSE_STATUS_CODE) == expected_status
    assert span.status.status_code == StatusCode.UNSET
    assert len(span.events) == 0

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,expected_status",
    [
        (aiohttp.web.HTTPBadRequest, 400),
        (aiohttp.web.HTTPNotFound, 404),
    ],
)
async def test_http_client_error_no_error(test_base: TestBase, aiohttp_server, exception_class, expected_status):
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class()

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == expected_status

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes.get(HTTP_STATUS_CODE) == expected_status
    assert span.status.status_code == StatusCode.UNSET
    assert len(span.events) == 0

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,expected_status",
    [
        (aiohttp.web.HTTPInternalServerError, 500),
        (aiohttp.web.HTTPBadGateway, 502),
    ],
)
async def test_http_server_error_records_error(test_base: TestBase, aiohttp_server, exception_class, expected_status):
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class()

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == expected_status

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    assert span.attributes.get(HTTP_STATUS_CODE) == expected_status
    assert span.status.status_code == StatusCode.ERROR
    assert len(span.events) == 1
    assert span.events[0].name == "exception"
    assert span.events[0].attributes["exception.type"] == f"aiohttp.web_exceptions.{exception_class.__name__}"

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,message",
    [
        (ValueError, "Something went wrong"),
        (RuntimeError, "Unexpected runtime error"),
    ],
)
async def test_generic_exception_records_error(test_base: TestBase, aiohttp_server, exception_class, message):
    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class(message)

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"

    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 500

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]

    assert span.status.status_code == StatusCode.ERROR
    assert len(span.events) == 1
    assert span.events[0].name == "exception"
    assert span.events[0].attributes["exception.type"] == exception_class.__qualname__
    assert span.events[0].attributes["exception.message"] == message

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,expected_status",
    [
        (aiohttp.web.HTTPInternalServerError, 500),
        (aiohttp.web.HTTPBadGateway, 502),
    ],
)
async def test_http_server_error_records_error_new_semconv(
    test_base: TestBase,
    aiohttp_server,
    monkeypatch,
    exception_class,
    expected_status,
):
    # Use new semconv
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.HTTP.value)

    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class()

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == expected_status

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]

    assert span.status.status_code == StatusCode.ERROR
    assert len(span.events) == 1
    assert span.attributes[ERROR_TYPE] == str(expected_status)
    assert span.events[0].name == "exception"
    assert span.events[0].attributes["exception.type"] == f"aiohttp.web_exceptions.{exception_class.__name__}"

    AioHttpServerInstrumentor().uninstrument()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exception_class,message",
    [
        (ValueError, "Something went wrong"),
        (RuntimeError, "Unexpected runtime error"),
    ],
)
async def test_generic_exception_records_error_new_semconv(
    test_base: TestBase, aiohttp_server, monkeypatch, exception_class, message
):
    # Use new semconv
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, _StabilityMode.HTTP.value)

    AioHttpServerInstrumentor().instrument()

    app = aiohttp.web.Application()

    async def handler(request):
        raise exception_class(message)

    app.router.add_get("/test", handler)

    server = await aiohttp_server(app)

    url = f"http://{server.host}:{server.port}/test"
    async with aiohttp.ClientSession() as session:
        async with session.get(url) as response:
            assert response.status == 500

    spans = test_base.get_finished_spans()
    assert len(spans) == 1

    span = spans[0]
    print(span.to_json())
    assert span.status.status_code == StatusCode.ERROR
    assert len(span.events) == 1
    assert span.attributes[ERROR_TYPE] == exception_class.__qualname__
    assert span.events[0].name == "exception"
    assert span.events[0].attributes["exception.type"] == exception_class.__qualname__

    AioHttpServerInstrumentor().uninstrument()
