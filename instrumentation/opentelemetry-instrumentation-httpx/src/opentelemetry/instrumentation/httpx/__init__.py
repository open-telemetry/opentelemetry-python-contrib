# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# pylint: disable=too-many-lines
"""
Usage
-----

Instrumenting all clients
*************************

When using the instrumentor, all clients will automatically trace requests.

.. code-block:: python

    import httpx
    import asyncio
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    url = "https://example.com"
    HTTPXClientInstrumentor().instrument()

    with httpx.Client() as client:
        response = client.get(url)


    async def get(url):
        async with httpx.AsyncClient() as client:
            response = await client.get(url)


    asyncio.run(get(url))

When instrumenting ``httpx2`` clients, use ``HTTPX2ClientInstrumentor``:

.. code-block:: python

    import httpx2
    import asyncio
    from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor

    url = "https://example.com"
    HTTPX2ClientInstrumentor().instrument()

    with httpx2.Client() as client:
        response = client.get(url)


    async def get(url):
        async with httpx2.AsyncClient() as client:
            response = await client.get(url)


    asyncio.run(get(url))

Instrumenting single clients
****************************

If you only want to instrument requests for specific client instances, you can
use the `instrument_client` method.


.. code-block:: python

    import httpx
    import asyncio
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    url = "https://example.com"

    with httpx.Client() as client:
        HTTPXClientInstrumentor.instrument_client(client)
        response = client.get(url)


    async def get(url):
        async with httpx.AsyncClient() as client:
            HTTPXClientInstrumentor.instrument_client(client)
            response = await client.get(url)


    asyncio.run(get(url))

For ``httpx2`` clients, use ``HTTPX2ClientInstrumentor.instrument_client``:

.. code-block:: python

    import httpx2
    from opentelemetry.instrumentation.httpx import HTTPX2ClientInstrumentor

    with httpx2.Client() as client:
        HTTPX2ClientInstrumentor.instrument_client(client)
        response = client.get("https://example.com")

Uninstrument
************

If you need to uninstrument clients, there are two options available.

.. code-block:: python

    import httpx
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    HTTPXClientInstrumentor().instrument()
    client = httpx.Client()

    # Uninstrument a specific client
    HTTPXClientInstrumentor.uninstrument_client(client)

    # Uninstrument all clients
    HTTPXClientInstrumentor().uninstrument()


Using transports directly
*************************

If you don't want to use the instrumentor class, you can use the transport classes directly.


.. code-block:: python

    import httpx
    import asyncio
    from opentelemetry.instrumentation.httpx import (
        AsyncOpenTelemetryTransport,
        SyncOpenTelemetryTransport,
    )

    url = "https://example.com"
    transport = httpx.HTTPTransport()
    telemetry_transport = SyncOpenTelemetryTransport(transport)

    with httpx.Client(transport=telemetry_transport) as client:
        response = client.get(url)

    transport = httpx.AsyncHTTPTransport()
    telemetry_transport = AsyncOpenTelemetryTransport(transport)


    async def get(url):
        async with httpx.AsyncClient(transport=telemetry_transport) as client:
            response = await client.get(url)


    asyncio.run(get(url))

For ``httpx2`` transports, use ``SyncOpenTelemetryTransportHttpx2`` and
``AsyncOpenTelemetryTransportHttpx2``:

.. code-block:: python

    import httpx2
    from opentelemetry.instrumentation.httpx import (
        SyncOpenTelemetryTransportHttpx2,
    )

    transport = httpx2.HTTPTransport()
    telemetry_transport = SyncOpenTelemetryTransportHttpx2(transport)

    with httpx2.Client(transport=telemetry_transport) as client:
        response = client.get("https://example.com")

Request and response hooks
***************************

The instrumentation supports specifying request and response hooks. These are functions that get called back by the instrumentation right after a span is created for a request
and right before the span is finished while processing a response.

.. note::

    The request hook receives the raw arguments provided to the transport layer. The response hook receives the raw return values from the transport layer.

The hooks can be configured as follows:


.. code-block:: python

    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor


    def request_hook(span, request):
        # method, url, headers, stream, extensions = request
        pass


    def response_hook(span, request, response):
        # method, url, headers, stream, extensions = request
        # status_code, headers, stream, extensions = response
        pass


    async def async_request_hook(span, request):
        # method, url, headers, stream, extensions = request
        pass


    async def async_response_hook(span, request, response):
        # method, url, headers, stream, extensions = request
        # status_code, headers, stream, extensions = response
        pass


    HTTPXClientInstrumentor().instrument(
        request_hook=request_hook,
        response_hook=response_hook,
        async_request_hook=async_request_hook,
        async_response_hook=async_response_hook,
    )


Or if you are using the transport classes directly:


.. code-block:: python

    import httpx
    from opentelemetry.instrumentation.httpx import (
        SyncOpenTelemetryTransport,
        AsyncOpenTelemetryTransport,
    )


    def request_hook(span, request):
        # method, url, headers, stream, extensions = request
        pass


    def response_hook(span, request, response):
        # method, url, headers, stream, extensions = request
        # status_code, headers, stream, extensions = response
        pass


    async def async_request_hook(span, request):
        # method, url, headers, stream, extensions = request
        pass


    async def async_response_hook(span, request, response):
        # method, url, headers, stream, extensions = request
        # status_code, headers, stream, extensions = response
        pass


    transport = httpx.HTTPTransport()
    telemetry_transport = SyncOpenTelemetryTransport(transport, request_hook=request_hook, response_hook=response_hook)

    async_transport = httpx.AsyncHTTPTransport()
    async_telemetry_transport = AsyncOpenTelemetryTransport(
        async_transport,
        request_hook=async_request_hook,
        response_hook=async_response_hook,
    )


Logging request and response payloads
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Inside ``response_hook``, ``request`` is a :class:`RequestInfo` and ``response`` is a
:class:`ResponseInfo`.

For standard requests (such as ``content=``, ``data=``, or ``json=``), ``request.stream`` is
an :class:`httpx.ByteStream` and can be read without exhausting it. However, ``response.stream``
is a single-use transport stream—reading it directly inside ``response_hook`` will exhaust the
stream before the caller reads the response body. (Similarly, avoid iterating ``request.stream``
if your application passes a one-shot generator stream.)

To log or capture the response payload without exhausting the stream, wrap the underlying
``httpx`` transport so chunks are recorded as the caller consumes the response:

.. code-block:: python

    import logging
    import httpx
    from opentelemetry.instrumentation.httpx import SyncOpenTelemetryTransport

    logger = logging.getLogger(__name__)


    class _TeeSyncStream(httpx.SyncByteStream):
        def __init__(self, stream: httpx.SyncByteStream, on_chunk):
            self._stream = stream
            self._on_chunk = on_chunk

        def __iter__(self):
            for chunk in self._stream:
                self._on_chunk(chunk)
                yield chunk

        def close(self):
            self._stream.close()


    class LoggingTransport(httpx.BaseTransport):
        def __init__(self, transport: httpx.BaseTransport):
            self._transport = transport

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            response = self._transport.handle_request(request)
            chunks = []

            def on_chunk(chunk: bytes) -> None:
                chunks.append(chunk)
                logger.debug("Response chunk: %s", chunk)

            return httpx.Response(
                status_code=response.status_code,
                headers=response.headers,
                stream=_TeeSyncStream(response.stream, on_chunk),
                extensions=response.extensions,
            )


    def response_hook(span, request, response):
        if isinstance(request.stream, httpx.ByteStream):
            req_body = b"".join(request.stream).decode("utf-8", errors="replace")
            span.set_attribute("http.request.body", req_body)
        span.set_attribute("http.response.status_code", response.status_code)


    transport = LoggingTransport(httpx.HTTPTransport())
    telemetry_transport = SyncOpenTelemetryTransport(transport, response_hook=response_hook)

    with httpx.Client(transport=telemetry_transport) as client:
        response = client.post("https://example.com", json={"hello": "world"})
        print(response.text)


Configuration
-------------

Exclude lists
*************
To exclude certain URLs from tracking, set the environment variable ``OTEL_PYTHON_HTTPX_EXCLUDED_URLS``
(or ``OTEL_PYTHON_EXCLUDED_URLS`` to cover all instrumentations) to a string of comma delimited regexes that match the
URLs.

For example,

::

    export OTEL_PYTHON_HTTPX_EXCLUDED_URLS="client/.*/info,healthcheck"

will exclude requests such as ``https://site/client/123/info`` and ``https://site/xyz/healthcheck``.

Capture HTTP request and response headers
*****************************************
You can configure the agent to capture specified HTTP headers as span attributes, according to the
`semantic conventions <https://opentelemetry.io/docs/specs/semconv/http/http-spans/#http-client-span>`_.

Request headers
***************
To capture HTTP request headers as span attributes, set the environment variable
``OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST`` to a comma delimited list of HTTP header names.

For example using the environment variable,
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST="content-type,custom_request_header"

will extract ``content-type`` and ``custom_request_header`` from the request headers and add them as span attributes.

Request header names in HttpX are case-insensitive. So, giving the header name as ``CUStom-Header`` in the environment
variable will capture the header named ``custom-header``.

Regular expressions may also be used to match multiple headers that correspond to the given pattern.  For example:
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST="Accept.*,X-.*"

Would match all request headers that start with ``Accept`` and ``X-``.

To capture all request headers, set ``OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST`` to ``".*"``.
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST=".*"

The name of the added span attribute will follow the format ``http.request.header.<header_name>`` where ``<header_name>``
is the normalized HTTP header name (lowercase, with ``-`` replaced by ``_``). The value of the attribute will be a
single item list containing all the header values.

For example:
``http.request.header.custom_request_header = ["<value1>", "<value2>"]``

Response headers
****************
To capture HTTP response headers as span attributes, set the environment variable
``OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE`` to a comma delimited list of HTTP header names.

For example using the environment variable,
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE="content-type,custom_response_header"

will extract ``content-type`` and ``custom_response_header`` from the response headers and add them as span attributes.

Response header names in HttpX are case-insensitive. So, giving the header name as ``CUStom-Header`` in the environment
variable will capture the header named ``custom-header``.

Regular expressions may also be used to match multiple headers that correspond to the given pattern.  For example:
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE="Content.*,X-.*"

Would match all response headers that start with ``Content`` and ``X-``.

To capture all response headers, set ``OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE`` to ``".*"``.
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE=".*"

The name of the added span attribute will follow the format ``http.response.header.<header_name>`` where ``<header_name>``
is the normalized HTTP header name (lowercase, with ``-`` replaced by ``_``). The value of the attribute will be a
list containing the header values.

For example:
``http.response.header.custom_response_header = ["<value1>", "<value2>"]``

Sanitizing headers
******************
In order to prevent storing sensitive data such as personally identifiable information (PII), session keys, passwords,
etc, set the environment variable ``OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS``
to a comma delimited list of HTTP header names to be sanitized.

Regexes may be used, and all header names will be matched in a case-insensitive manner.

For example using the environment variable,
::

    export OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS=".*session.*,set-cookie"

will replace the value of headers such as ``session-id`` and ``set-cookie`` with ``[REDACTED]`` in the span.

Note:
    The environment variable names used to capture HTTP headers are still experimental, and thus are subject to change.

.. include:: /_includes/http-semconv.rst

API
---
"""

from __future__ import annotations

import logging
import typing
from collections import defaultdict
from collections.abc import MutableMapping
from functools import partial
from importlib import import_module
from inspect import iscoroutinefunction
from timeit import default_timer
from types import TracebackType

from wrapt import wrap_function_wrapper

from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
    HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
    _client_duration_attrs_new,
    _client_duration_attrs_old,
    _filter_semconv_duration_attrs,
    _get_schema_url,
    _OpenTelemetrySemanticConventionStability,
    _OpenTelemetryStabilitySignalType,
    _report_new,
    _report_old,
    _set_http_host_client,
    _set_http_method,
    _set_http_net_peer_name_client,
    _set_http_network_protocol_version,
    _set_http_peer_port_client,
    _set_http_scheme,
    _set_http_status_code,
    _set_http_url,
    _set_status,
    _StabilityMode,
)
from opentelemetry.instrumentation.httpx.package import (
    _instruments_httpx,
    _instruments_httpx2,
)
from opentelemetry.instrumentation.httpx.version import __version__
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import (
    http_status_to_status_code,
    is_http_instrumentation_enabled,
    unwrap,
)
from opentelemetry.metrics import Histogram, MeterProvider, get_meter
from opentelemetry.propagate import inject
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_PEER_ADDRESS,
    NETWORK_PEER_PORT,
)
from opentelemetry.semconv.metrics import (
    MetricInstruments,  # pyright: ignore[reportDeprecated]
)
from opentelemetry.semconv.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_DURATION,
)
from opentelemetry.trace import SpanKind, Tracer, TracerProvider, get_tracer
from opentelemetry.trace.span import Span
from opentelemetry.trace.status import StatusCode
from opentelemetry.util.http import (
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE,
    OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS,
    ExcludeList,
    get_custom_header_attributes,
    get_custom_headers,
    get_excluded_urls,
    normalise_request_header_name,
    normalise_response_header_name,
    redact_url,
    sanitize_method,
)
from opentelemetry.util.types import AttributeValue

if typing.TYPE_CHECKING:
    import httpx
    import httpx2
    from typing_extensions import Self, TypeIs

    class _HTTPXModule(typing.Protocol):
        Request: type[httpx.Request]
        Response: type[httpx.Response]
        Headers: type[httpx.Headers]
        # Declared as a callable rather than type[httpx.URL] because the
        # URL constructor of httpx < 0.20.0 additionally accepts the raw
        # URL tuple its transport API passes around.
        URL: typing.Callable[
            [str | httpx.URL | tuple[bytes, bytes, int | None, bytes]],
            httpx.URL,
        ]
        BaseTransport: type[httpx.BaseTransport]
        AsyncBaseTransport: type[httpx.AsyncBaseTransport]
        HTTPTransport: type[httpx.HTTPTransport]
        AsyncHTTPTransport: type[httpx.AsyncHTTPTransport]

    _HttpxClient: typing.TypeAlias = httpx.Client | httpx.AsyncClient
    _Httpx2Client: typing.TypeAlias = httpx2.Client | httpx2.AsyncClient
    _HttpxSyncTransport: typing.TypeAlias = httpx.BaseTransport
    _Httpx2SyncTransport: typing.TypeAlias = httpx2.BaseTransport
    _HttpxAsyncTransport: typing.TypeAlias = httpx.AsyncBaseTransport
    _Httpx2AsyncTransport: typing.TypeAlias = httpx2.AsyncBaseTransport
else:
    _HttpxClient = object
    _Httpx2Client = object
    _HttpxSyncTransport = object
    _Httpx2SyncTransport = object
    _HttpxAsyncTransport = object
    _Httpx2AsyncTransport = object


_logger = logging.getLogger(__name__)

# The old HTTP semantic conventions use a metric name that is only available
# from the deprecated ``MetricInstruments`` class.
_HTTP_CLIENT_DURATION_OLD = (
    MetricInstruments.HTTP_CLIENT_DURATION  # pyright: ignore[reportDeprecated]
)


class _SyncTransport(typing.Protocol):
    def handle_request(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any: ...

    def close(self) -> None: ...

    def __enter__(self) -> typing.Any: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None: ...


class _AsyncTransport(typing.Protocol):
    async def handle_async_request(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any: ...

    async def aclose(self) -> None: ...

    async def __aenter__(self) -> typing.Any: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None: ...


class _InstrumentableClient(typing.Protocol):
    _transport: typing.Any
    _mounts: typing.Any


_SyncTransportT = typing.TypeVar("_SyncTransportT", bound=_SyncTransport)
_AsyncTransportT = typing.TypeVar("_AsyncTransportT", bound=_AsyncTransport)
_ClientT = typing.TypeVar("_ClientT", bound=_InstrumentableClient)


def _try_import(name: str) -> _HTTPXModule | None:
    try:
        return typing.cast("_HTTPXModule", import_module(name))
    except ImportError:
        return None


_httpx_module = _try_import("httpx")
_httpx2_module = _try_import("httpx2")

RequestHook = typing.Callable[[Span, "RequestInfo"], None]
ResponseHook = typing.Callable[[Span, "RequestInfo", "ResponseInfo"], None]
AsyncRequestHook = typing.Callable[[Span, "RequestInfo"], typing.Awaitable[typing.Any]]
AsyncResponseHook = typing.Callable[[Span, "RequestInfo", "ResponseInfo"], typing.Awaitable[typing.Any]]


def _is_async_request_hook(
    hook: RequestHook | AsyncRequestHook | None,
) -> TypeIs[AsyncRequestHook]:
    return iscoroutinefunction(hook)


def _is_sync_request_hook(
    hook: RequestHook | AsyncRequestHook | None,
) -> TypeIs[RequestHook]:
    return callable(hook) and not iscoroutinefunction(hook)


def _is_async_response_hook(
    hook: ResponseHook | AsyncResponseHook | None,
) -> TypeIs[AsyncResponseHook]:
    return iscoroutinefunction(hook)


def _is_sync_response_hook(
    hook: ResponseHook | AsyncResponseHook | None,
) -> TypeIs[ResponseHook]:
    return callable(hook) and not iscoroutinefunction(hook)


class RequestInfo(typing.NamedTuple):
    method: bytes
    url: httpx.URL | tuple[bytes, bytes, int | None, bytes]
    headers: httpx.Headers | None
    stream: httpx.SyncByteStream | httpx.AsyncByteStream | None
    extensions: MutableMapping[str, typing.Any] | None


class ResponseInfo(typing.NamedTuple):
    status_code: int
    headers: httpx.Headers | None
    stream: httpx.SyncByteStream | httpx.AsyncByteStream
    extensions: MutableMapping[str, typing.Any] | None


def _get_default_span_name(method: str) -> str:
    method = sanitize_method(method.strip())
    if method == "_OTHER":
        method = "HTTP"

    return method


def _prepare_headers(headers: httpx.Headers | None, module: _HTTPXModule) -> httpx.Headers:
    return module.Headers(headers)


def _extract_parameters(
    args: tuple[typing.Any, ...],
    kwargs: dict[str, typing.Any],
    module: _HTTPXModule,
) -> tuple[
    bytes,
    httpx.URL | tuple[bytes, bytes, int | None, bytes],
    httpx.Headers | None,
    httpx.SyncByteStream | httpx.AsyncByteStream | None,
    MutableMapping[str, typing.Any] | None,
]:
    if isinstance(args[0], module.Request):
        # In httpx >= 0.20.0, handle_request receives a Request object
        request = args[0]
        method = request.method.encode()
        url = module.URL(str(request.url))
        headers = request.headers
        stream = request.stream
        extensions = request.extensions
    else:
        # In httpx < 0.20.0, handle_request receives the parameters separately
        method = args[0]
        url = args[1]
        headers = kwargs.get("headers", args[2] if len(args) > 2 else None)
        stream = kwargs.get("stream", args[3] if len(args) > 3 else None)
        extensions = kwargs.get("extensions", args[4] if len(args) > 4 else None)

    return method, url, headers, stream, extensions


def _normalize_url(
    url: httpx.URL | tuple[bytes, bytes, int | None, bytes],
) -> str:
    if isinstance(url, tuple):
        scheme, host, port, path = [part.decode() if isinstance(part, bytes) else part for part in url]
        return f"{scheme}://{host}:{port}{path}" if port else f"{scheme}://{host}{path}"

    return str(url)


def _inject_propagation_headers(
    headers: httpx.Headers | None,
    args: tuple[typing.Any, ...],
    kwargs: dict[str, typing.Any],
    module: _HTTPXModule,
) -> None:
    _headers = _prepare_headers(headers, module)
    inject(_headers)
    if isinstance(args[0], module.Request):
        request = args[0]
        request.headers = _headers
    else:
        kwargs["headers"] = _headers.raw


def _normalize_headers(
    headers: httpx.Headers | dict[str, list[str] | str] | list[tuple[bytes, bytes]] | None,
    module: _HTTPXModule,
) -> dict[str, list[str]]:
    normalized_headers: defaultdict[str, list[str]] = defaultdict(list)
    if isinstance(headers, module.Headers):
        for key in headers.keys():
            normalized_headers[key.lower()].extend(headers.get_list(key, split_commas=True))
    elif isinstance(headers, dict):
        for key, value in headers.items():
            if isinstance(value, list):
                normalized_headers[key.lower()].extend(value)
            else:
                normalized_headers[key.lower()].append(value)
    elif isinstance(headers, list):
        for key, value in headers:
            normalized_headers[key.decode("latin-1").lower()].append(value.decode("latin-1"))
    return dict(normalized_headers)


def _extract_response(
    response: httpx.Response | tuple[typing.Any, ...],
) -> tuple[
    int,
    httpx.Headers,
    httpx.SyncByteStream | httpx.AsyncByteStream,
    MutableMapping[str, typing.Any],
    str,
]:
    if isinstance(response, tuple):
        # In httpx < 0.20.0, handle_request returns
        # (status_code, headers, stream, extensions)
        status_code, headers, stream, extensions = response
        http_version = extensions.get("http_version", b"HTTP/1.1").decode("ascii", errors="ignore")
    else:
        status_code = response.status_code
        headers = response.headers
        stream = response.stream
        extensions = response.extensions
        http_version = response.http_version

    return (status_code, headers, stream, extensions, http_version)


def _apply_request_client_attributes_to_span(
    span_attributes: dict[str, AttributeValue],
    metric_attributes: dict[str, AttributeValue],
    url: str | httpx.URL | tuple[bytes, bytes, int | None, bytes],
    method_original: str,
    semconv: _StabilityMode,
    module: _HTTPXModule,
    headers: httpx.Headers | dict[str, list[str] | str] | None = None,
    captured_headers: list[str] | None = None,
    sensitive_headers: list[str] | None = None,
) -> None:
    url = module.URL(url)
    # http semconv transition: http.method -> http.request.method
    _set_http_method(
        span_attributes,
        method_original,
        sanitize_method(method_original),
        semconv,
    )

    # http semconv transition: http.url -> url.full
    _set_http_url(span_attributes, redact_url(str(url)), semconv)

    # Set HTTP method in metric labels
    _set_http_method(
        metric_attributes,
        method_original,
        sanitize_method(method_original),
        semconv,
    )

    span_attributes.update(
        get_custom_header_attributes(
            _normalize_headers(headers, module),
            captured_headers,
            sensitive_headers,
            normalise_request_header_name,
        )
    )

    if _report_old(semconv):
        # TODO: Support opt-in for url.scheme in new semconv
        _set_http_scheme(metric_attributes, url.scheme, semconv)

    if _report_new(semconv):
        if url.host:
            # http semconv transition: http.host -> server.address
            _set_http_host_client(span_attributes, url.host, semconv)
            # Add metric labels
            _set_http_host_client(metric_attributes, url.host, semconv)
            _set_http_net_peer_name_client(metric_attributes, url.host, semconv)
            # http semconv transition: net.sock.peer.addr -> network.peer.address
            span_attributes[NETWORK_PEER_ADDRESS] = url.host
        if url.port:
            # http semconv transition: net.sock.peer.port -> network.peer.port
            _set_http_peer_port_client(span_attributes, url.port, semconv)
            span_attributes[NETWORK_PEER_PORT] = url.port
            # Add metric labels
            _set_http_peer_port_client(metric_attributes, url.port, semconv)


def _apply_response_client_attributes_to_span(
    span: Span,
    status_code: int,
    http_version: str,
    semconv: _StabilityMode,
    module: _HTTPXModule,
    headers: httpx.Headers | dict[str, list[str] | str] | None = None,
    captured_headers: list[str] | None = None,
    sensitive_headers: list[str] | None = None,
) -> None:
    # http semconv transition: http.status_code -> http.response.status_code
    # TODO: use _set_status when it's stable for http clients
    span_attributes: dict[str, AttributeValue] = {}
    _set_http_status_code(
        span_attributes,
        status_code,
        semconv,
    )
    http_status_code = http_status_to_status_code(status_code)
    span.set_status(http_status_code)

    span.set_attributes(
        get_custom_header_attributes(
            _normalize_headers(headers, module),
            captured_headers,
            sensitive_headers,
            normalise_response_header_name,
        )
    )

    if http_status_code == StatusCode.ERROR and _report_new(semconv):
        # http semconv transition: new error.type
        span_attributes[ERROR_TYPE] = str(status_code)

    if http_version and _report_new(semconv):
        # http semconv transition: http.flavor -> network.protocol.version
        _set_http_network_protocol_version(
            span_attributes,
            http_version.replace("HTTP/", ""),
            semconv,
        )

    span.set_attributes(span_attributes)


def _apply_response_client_attributes_to_metrics(
    span: Span,
    metric_attributes: dict[str, AttributeValue],
    status_code: int,
    http_version: str,
    semconv: _StabilityMode,
) -> None:
    """Apply response attributes to metric attributes."""
    # Set HTTP status code in metric attributes
    _set_status(
        span,
        metric_attributes,
        status_code,
        str(status_code),
        server_span=False,
        sem_conv_opt_in_mode=semconv,
    )

    if http_version and _report_new(semconv):
        _set_http_network_protocol_version(
            metric_attributes,
            http_version.replace("HTTP/", ""),
            semconv,
        )


class _SyncOpenTelemetryTransportBase(typing.Generic[_SyncTransportT]):
    """Sync transport class that will trace all requests made with a client.

    Args:
        transport: SyncHTTPTransport instance to wrap
        tracer_provider: Tracer provider to use
        meter_provider: Meter provider to use
        request_hook: A hook that receives the span and request that is called
            right after the span is created
        response_hook: A hook that receives the span, request, and response
            that is called right before the span ends
    """

    _module: _HTTPXModule
    _transport: _SyncTransportT

    def __init__(
        self,
        transport: _SyncTransportT,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        request_hook: RequestHook | None = None,
        response_hook: ResponseHook | None = None,
    ):
        _OpenTelemetrySemanticConventionStability._initialize()
        self._sem_conv_opt_in_mode = _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
            _OpenTelemetryStabilitySignalType.HTTP,
        )
        schema_url = _get_schema_url(self._sem_conv_opt_in_mode)

        self._transport = transport
        self._tracer = get_tracer(
            __name__,
            instrumenting_library_version=__version__,
            tracer_provider=tracer_provider,
            schema_url=schema_url,
        )
        meter = get_meter(
            __name__,
            __version__,
            meter_provider,
            schema_url,
        )

        self._duration_histogram_old = None
        if _report_old(self._sem_conv_opt_in_mode):
            self._duration_histogram_old = meter.create_histogram(
                name=_HTTP_CLIENT_DURATION_OLD,
                unit="ms",
                description="measures the duration of the outbound HTTP request",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
            )
        self._duration_histogram_new = None
        if _report_new(self._sem_conv_opt_in_mode):
            self._duration_histogram_new = meter.create_histogram(
                name=HTTP_CLIENT_REQUEST_DURATION,
                unit="s",
                description="Duration of HTTP client requests.",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
            )
        self._request_hook = request_hook
        self._response_hook = response_hook
        self._excluded_urls = get_excluded_urls("HTTPX")
        self._captured_request_headers = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST)
        self._captured_response_headers = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE)
        self._sensitive_headers = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS)

    def __enter__(self) -> Self:
        self._transport.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        self._transport.__exit__(exc_type, exc_value, traceback)

    # pylint: disable=R0912,R0914
    def handle_request(
        self,
        *args: typing.Any,
        **kwargs: typing.Any,
    ) -> typing.Any:
        """Add request info to span."""
        if not is_http_instrumentation_enabled():
            return self._transport.handle_request(*args, **kwargs)

        method, url, headers, stream, extensions = _extract_parameters(args, kwargs, self._module)

        if self._excluded_urls and self._excluded_urls.url_disabled(_normalize_url(url)):
            return self._transport.handle_request(*args, **kwargs)

        method_original = method.decode()
        span_name = _get_default_span_name(method_original)
        span_attributes: dict[str, AttributeValue] = {}
        metric_attributes: dict[str, AttributeValue] = {}
        # apply http client response attributes according to semconv
        _apply_request_client_attributes_to_span(
            span_attributes,
            metric_attributes,
            url,
            method_original,
            self._sem_conv_opt_in_mode,
            self._module,
            headers,
            self._captured_request_headers,
            self._sensitive_headers,
        )

        request_info = RequestInfo(method, url, headers, stream, extensions)

        with self._tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT, attributes=span_attributes) as span:
            exception = None
            response: httpx.Response | tuple[typing.Any, ...] | None = None
            if callable(self._request_hook):
                self._request_hook(span, request_info)

            _inject_propagation_headers(headers, args, kwargs, self._module)

            start_time = default_timer()

            try:
                response = self._transport.handle_request(*args, **kwargs)
            except Exception as exc:  # pylint: disable=W0703
                exception = exc
                response = getattr(exc, "response", None)
            finally:
                elapsed_time = max(default_timer() - start_time, 0)

            if isinstance(response, (self._module.Response, tuple)):
                status_code, headers, stream, extensions, http_version = _extract_response(response)

                # Always apply response attributes to metrics
                _apply_response_client_attributes_to_metrics(
                    span,
                    metric_attributes,
                    status_code,
                    http_version,
                    self._sem_conv_opt_in_mode,
                )

                if span.is_recording():
                    # apply http client response attributes according to semconv
                    _apply_response_client_attributes_to_span(
                        span,
                        status_code,
                        http_version,
                        self._sem_conv_opt_in_mode,
                        self._module,
                        headers,
                        self._captured_response_headers,
                        self._sensitive_headers,
                    )
                if callable(self._response_hook):
                    self._response_hook(
                        span,
                        request_info,
                        ResponseInfo(status_code, headers, stream, extensions),
                    )

            if exception and _report_new(self._sem_conv_opt_in_mode):
                if span.is_recording():
                    span.set_attribute(ERROR_TYPE, type(exception).__qualname__)
                metric_attributes[ERROR_TYPE] = type(exception).__qualname__

            if self._duration_histogram_old is not None:
                duration_attrs_old = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.DEFAULT,
                )
                self._duration_histogram_old.record(
                    max(round(elapsed_time * 1000), 0),
                    attributes=duration_attrs_old,
                )
            if self._duration_histogram_new is not None:
                duration_attrs_new = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.HTTP,
                )
                self._duration_histogram_new.record(elapsed_time, attributes=duration_attrs_new)

            if exception:
                raise exception.with_traceback(exception.__traceback__)

        # ``response`` can only be ``None`` when the wrapped transport raised,
        # in which case the exception was re-raised above; the tuple form is
        # only produced by httpx < 0.20.0, whose transport API expects it.
        return typing.cast("httpx.Response", response)

    def close(self) -> None:
        self._transport.close()


class _AsyncOpenTelemetryTransportBase(typing.Generic[_AsyncTransportT]):
    """Async transport class that will trace all requests made with a client.

    Args:
        transport: AsyncHTTPTransport instance to wrap
        tracer_provider: Tracer provider to use
        meter_provider: Meter provider to use
        request_hook: A hook that receives the span and request that is called
            right after the span is created
        response_hook: A hook that receives the span, request, and response
            that is called right before the span ends
    """

    _module: _HTTPXModule
    _transport: _AsyncTransportT

    def __init__(
        self,
        transport: _AsyncTransportT,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        request_hook: AsyncRequestHook | None = None,
        response_hook: AsyncResponseHook | None = None,
    ):
        _OpenTelemetrySemanticConventionStability._initialize()
        self._sem_conv_opt_in_mode = _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
            _OpenTelemetryStabilitySignalType.HTTP,
        )
        schema_url = _get_schema_url(self._sem_conv_opt_in_mode)

        self._transport = transport
        self._tracer = get_tracer(
            __name__,
            instrumenting_library_version=__version__,
            tracer_provider=tracer_provider,
            schema_url=schema_url,
        )

        meter = get_meter(
            __name__,
            __version__,
            meter_provider,
            schema_url,
        )

        self._duration_histogram_old = None
        if _report_old(self._sem_conv_opt_in_mode):
            self._duration_histogram_old = meter.create_histogram(
                name=_HTTP_CLIENT_DURATION_OLD,
                unit="ms",
                description="measures the duration of the outbound HTTP request",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
            )
        self._duration_histogram_new = None
        if _report_new(self._sem_conv_opt_in_mode):
            self._duration_histogram_new = meter.create_histogram(
                name=HTTP_CLIENT_REQUEST_DURATION,
                unit="s",
                description="Duration of HTTP client requests.",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
            )

        self._request_hook = request_hook
        self._response_hook = response_hook
        self._excluded_urls = get_excluded_urls("HTTPX")
        self._captured_request_headers = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST)
        self._captured_response_headers = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE)
        self._sensitive_headers = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS)

    async def __aenter__(self) -> Self:
        await self._transport.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self._transport.__aexit__(exc_type, exc_value, traceback)

    # pylint: disable=R0912,R0914
    async def handle_async_request(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        """Add request info to span."""
        if not is_http_instrumentation_enabled():
            return await self._transport.handle_async_request(*args, **kwargs)

        method, url, headers, stream, extensions = _extract_parameters(args, kwargs, self._module)

        if self._excluded_urls and self._excluded_urls.url_disabled(_normalize_url(url)):
            return await self._transport.handle_async_request(*args, **kwargs)

        method_original = method.decode()
        span_name = _get_default_span_name(method_original)
        span_attributes: dict[str, AttributeValue] = {}
        metric_attributes: dict[str, AttributeValue] = {}
        # apply http client response attributes according to semconv
        _apply_request_client_attributes_to_span(
            span_attributes,
            metric_attributes,
            url,
            method_original,
            self._sem_conv_opt_in_mode,
            self._module,
            headers,
            self._captured_request_headers,
            self._sensitive_headers,
        )

        request_info = RequestInfo(method, url, headers, stream, extensions)

        with self._tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT, attributes=span_attributes) as span:
            exception = None
            response: httpx.Response | tuple[typing.Any, ...] | None = None
            if callable(self._request_hook):
                await self._request_hook(span, request_info)

            _inject_propagation_headers(headers, args, kwargs, self._module)

            start_time = default_timer()

            try:
                response = await self._transport.handle_async_request(*args, **kwargs)
            except Exception as exc:  # pylint: disable=W0703
                exception = exc
                response = getattr(exc, "response", None)
            finally:
                elapsed_time = max(default_timer() - start_time, 0)

            if isinstance(response, (self._module.Response, tuple)):
                status_code, headers, stream, extensions, http_version = _extract_response(response)

                # Always apply response attributes to metrics
                _apply_response_client_attributes_to_metrics(
                    span,
                    metric_attributes,
                    status_code,
                    http_version,
                    self._sem_conv_opt_in_mode,
                )

                if span.is_recording():
                    # apply http client response attributes according to semconv
                    _apply_response_client_attributes_to_span(
                        span,
                        status_code,
                        http_version,
                        self._sem_conv_opt_in_mode,
                        self._module,
                        headers,
                        self._captured_response_headers,
                        self._sensitive_headers,
                    )

                if callable(self._response_hook):
                    await self._response_hook(
                        span,
                        request_info,
                        ResponseInfo(status_code, headers, stream, extensions),
                    )

            if exception and _report_new(self._sem_conv_opt_in_mode):
                if span.is_recording():
                    span.set_attribute(ERROR_TYPE, type(exception).__qualname__)
                metric_attributes[ERROR_TYPE] = type(exception).__qualname__

            if self._duration_histogram_old is not None:
                duration_attrs_old = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.DEFAULT,
                )
                self._duration_histogram_old.record(
                    max(round(elapsed_time * 1000), 0),
                    attributes=duration_attrs_old,
                )
            if self._duration_histogram_new is not None:
                duration_attrs_new = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.HTTP,
                )
                self._duration_histogram_new.record(elapsed_time, attributes=duration_attrs_new)

            if exception:
                raise exception.with_traceback(exception.__traceback__)

        # ``response`` can only be ``None`` when the wrapped transport raised,
        # in which case the exception was re-raised above; the tuple form is
        # only produced by httpx < 0.20.0, whose transport API expects it.
        return typing.cast("httpx.Response", response)

    async def aclose(self) -> None:
        await self._transport.aclose()


class _BaseHTTPXClientInstrumentor(BaseInstrumentor, typing.Generic[_ClientT]):
    # pylint: disable=protected-access
    """Base instrumentor for httpx API-compatible clients.

    See `BaseInstrumentor`
    """

    _module: typing.ClassVar[_HTTPXModule | None]
    _module_name: typing.ClassVar[str]
    _instrumentation_dependencies: typing.ClassVar[tuple[str, ...]]

    def instrumentation_dependencies(self) -> typing.Collection[str]:
        return self._instrumentation_dependencies

    # pylint: disable=too-many-locals
    def _instrument(self, **kwargs: typing.Any) -> None:
        """Instrument the configured httpx API-compatible clients.

        Args:
            **kwargs: Optional arguments
                ``tracer_provider``: a TracerProvider, defaults to global
                ``meter_provider``: a MeterProvider, defaults to global
                ``request_hook``: A ``httpx.Client`` or ``httpx2.Client`` hook
                    that receives the span and request that is called right
                    after the span is created.
                ``response_hook``: A ``httpx.Client`` or ``httpx2.Client`` hook
                    that receives the span, request, and response that is
                    called right before the span ends.
                ``async_request_hook``: Async request hook for
                    ``httpx.AsyncClient`` or ``httpx2.AsyncClient``.
                ``async_response_hook``: Async response hook for
                    ``httpx.AsyncClient`` or ``httpx2.AsyncClient``.
        """
        module = self._module
        if module is None:
            raise ModuleNotFoundError(f"{self._module_name} must be installed")

        tracer_provider = kwargs.get("tracer_provider")
        meter_provider = kwargs.get("meter_provider")
        request_hook = kwargs.get("request_hook")
        response_hook = kwargs.get("response_hook")
        async_request_hook = kwargs.get("async_request_hook")
        async_request_hook = async_request_hook if iscoroutinefunction(async_request_hook) else None
        async_response_hook = kwargs.get("async_response_hook")
        async_response_hook = async_response_hook if iscoroutinefunction(async_response_hook) else None
        excluded_urls = get_excluded_urls("HTTPX")
        captured_request_headers: list[str] = get_custom_headers(
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST
        )
        captured_response_headers: list[str] = get_custom_headers(
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE
        )
        sensitive_headers: list[str] = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS)

        _OpenTelemetrySemanticConventionStability._initialize()
        sem_conv_opt_in_mode = _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
            _OpenTelemetryStabilitySignalType.HTTP,
        )
        schema_url = _get_schema_url(sem_conv_opt_in_mode)

        tracer = get_tracer(
            __name__,
            instrumenting_library_version=__version__,
            tracer_provider=tracer_provider,
            schema_url=schema_url,
        )

        meter = get_meter(
            __name__,
            __version__,
            meter_provider,
            schema_url,
        )
        duration_histogram_old = None
        if _report_old(sem_conv_opt_in_mode):
            duration_histogram_old = meter.create_histogram(
                name=_HTTP_CLIENT_DURATION_OLD,
                unit="ms",
                description="measures the duration of the outbound HTTP request",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
            )
        duration_histogram_new = None
        if _report_new(sem_conv_opt_in_mode):
            duration_histogram_new = meter.create_histogram(
                name=HTTP_CLIENT_REQUEST_DURATION,
                unit="s",
                description="Duration of HTTP client requests.",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
            )

        wrap_function_wrapper(
            self._module_name,
            "HTTPTransport.handle_request",
            partial(
                self._handle_request_wrapper,
                module=module,
                tracer=tracer,
                duration_histogram_old=duration_histogram_old,
                duration_histogram_new=duration_histogram_new,
                sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                request_hook=request_hook,
                response_hook=response_hook,
                excluded_urls=excluded_urls,
                captured_request_headers=captured_request_headers,
                captured_response_headers=captured_response_headers,
                sensitive_headers=sensitive_headers,
            ),
        )
        wrap_function_wrapper(
            self._module_name,
            "AsyncHTTPTransport.handle_async_request",
            partial(
                self._handle_async_request_wrapper,
                module=module,
                tracer=tracer,
                duration_histogram_old=duration_histogram_old,
                duration_histogram_new=duration_histogram_new,
                sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                async_request_hook=async_request_hook,
                async_response_hook=async_response_hook,
                excluded_urls=excluded_urls,
                captured_request_headers=captured_request_headers,
                captured_response_headers=captured_response_headers,
                sensitive_headers=sensitive_headers,
            ),
        )

    def _uninstrument(self, **kwargs: typing.Any) -> None:
        module = self._module
        if module is None:
            raise ModuleNotFoundError(f"{self._module_name} must be installed")
        unwrap(module.HTTPTransport, "handle_request")
        unwrap(module.AsyncHTTPTransport, "handle_async_request")

    @staticmethod
    def _handle_request_wrapper(  # pylint: disable=too-many-branches,too-many-locals
        wrapped: typing.Callable[..., typing.Any],
        instance: httpx.HTTPTransport,
        args: tuple[typing.Any, ...],
        kwargs: dict[str, typing.Any],
        *,
        module: _HTTPXModule,
        tracer: Tracer,
        duration_histogram_old: Histogram | None,
        duration_histogram_new: Histogram | None,
        sem_conv_opt_in_mode: _StabilityMode,
        request_hook: RequestHook | None,
        response_hook: ResponseHook | None,
        excluded_urls: ExcludeList | None,
        captured_request_headers: list[str] | None = None,
        captured_response_headers: list[str] | None = None,
        sensitive_headers: list[str] | None = None,
    ) -> typing.Any:
        if not is_http_instrumentation_enabled():
            return wrapped(*args, **kwargs)

        method, url, headers, stream, extensions = _extract_parameters(args, kwargs, module)

        if excluded_urls and excluded_urls.url_disabled(_normalize_url(url)):
            return wrapped(*args, **kwargs)

        method_original = method.decode()
        span_name = _get_default_span_name(method_original)
        span_attributes: dict[str, AttributeValue] = {}
        metric_attributes: dict[str, AttributeValue] = {}
        # apply http client response attributes according to semconv
        _apply_request_client_attributes_to_span(
            span_attributes,
            metric_attributes,
            url,
            method_original,
            sem_conv_opt_in_mode,
            module,
            headers,
            captured_request_headers,
            sensitive_headers,
        )

        request_info = RequestInfo(method, url, headers, stream, extensions)

        with tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT, attributes=span_attributes) as span:
            exception = None
            response: httpx.Response | tuple[typing.Any, ...] | None = None
            if callable(request_hook):
                request_hook(span, request_info)

            _inject_propagation_headers(headers, args, kwargs, module)

            start_time = default_timer()

            try:
                response = wrapped(*args, **kwargs)
            except Exception as exc:  # pylint: disable=W0703
                exception = exc
                response = getattr(exc, "response", None)
            finally:
                elapsed_time = max(default_timer() - start_time, 0)

            if isinstance(response, (module.Response, tuple)):
                status_code, headers, stream, extensions, http_version = _extract_response(response)

                # Always apply response attributes to metrics
                _apply_response_client_attributes_to_metrics(
                    span,
                    metric_attributes,
                    status_code,
                    http_version,
                    sem_conv_opt_in_mode,
                )

                if span.is_recording():
                    # apply http client response attributes according to semconv
                    _apply_response_client_attributes_to_span(
                        span,
                        status_code,
                        http_version,
                        sem_conv_opt_in_mode,
                        module,
                        headers,
                        captured_response_headers,
                        sensitive_headers,
                    )

                if callable(response_hook):
                    response_hook(
                        span,
                        request_info,
                        ResponseInfo(status_code, headers, stream, extensions),
                    )

            if exception and _report_new(sem_conv_opt_in_mode):
                if span.is_recording():
                    span.set_attribute(ERROR_TYPE, type(exception).__qualname__)
                metric_attributes[ERROR_TYPE] = type(exception).__qualname__

            if duration_histogram_old is not None:
                duration_attrs_old = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.DEFAULT,
                )
                duration_histogram_old.record(
                    max(round(elapsed_time * 1000), 0),
                    attributes=duration_attrs_old,
                )
            if duration_histogram_new is not None:
                duration_attrs_new = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.HTTP,
                )
                duration_histogram_new.record(elapsed_time, attributes=duration_attrs_new)

            if exception:
                raise exception.with_traceback(exception.__traceback__)

        return response

    @staticmethod
    async def _handle_async_request_wrapper(  # pylint: disable=too-many-branches,too-many-locals
        wrapped: typing.Callable[..., typing.Awaitable[typing.Any]],
        instance: httpx.AsyncHTTPTransport,
        args: tuple[typing.Any, ...],
        kwargs: dict[str, typing.Any],
        *,
        module: _HTTPXModule,
        tracer: Tracer,
        duration_histogram_old: Histogram | None,
        duration_histogram_new: Histogram | None,
        sem_conv_opt_in_mode: _StabilityMode,
        async_request_hook: AsyncRequestHook | None,
        async_response_hook: AsyncResponseHook | None,
        excluded_urls: ExcludeList | None,
        captured_request_headers: list[str] | None = None,
        captured_response_headers: list[str] | None = None,
        sensitive_headers: list[str] | None = None,
    ) -> typing.Any:
        if not is_http_instrumentation_enabled():
            return await wrapped(*args, **kwargs)

        method, url, headers, stream, extensions = _extract_parameters(args, kwargs, module)

        if excluded_urls and excluded_urls.url_disabled(_normalize_url(url)):
            return await wrapped(*args, **kwargs)

        method_original = method.decode()
        span_name = _get_default_span_name(method_original)
        span_attributes: dict[str, AttributeValue] = {}
        metric_attributes: dict[str, AttributeValue] = {}
        # apply http client response attributes according to semconv
        _apply_request_client_attributes_to_span(
            span_attributes,
            metric_attributes,
            url,
            method_original,
            sem_conv_opt_in_mode,
            module,
            headers,
            captured_request_headers,
            sensitive_headers,
        )

        request_info = RequestInfo(method, url, headers, stream, extensions)

        with tracer.start_as_current_span(span_name, kind=SpanKind.CLIENT, attributes=span_attributes) as span:
            exception = None
            response: httpx.Response | tuple[typing.Any, ...] | None = None
            if callable(async_request_hook):
                await async_request_hook(span, request_info)

            _inject_propagation_headers(headers, args, kwargs, module)

            start_time = default_timer()

            try:
                response = await wrapped(*args, **kwargs)
            except Exception as exc:  # pylint: disable=W0703
                exception = exc
                response = getattr(exc, "response", None)
            finally:
                elapsed_time = max(default_timer() - start_time, 0)

            if isinstance(response, (module.Response, tuple)):
                status_code, headers, stream, extensions, http_version = _extract_response(response)

                # Always apply response attributes to metrics
                _apply_response_client_attributes_to_metrics(
                    span,
                    metric_attributes,
                    status_code,
                    http_version,
                    sem_conv_opt_in_mode,
                )

                if span.is_recording():
                    # apply http client response attributes according to semconv
                    _apply_response_client_attributes_to_span(
                        span,
                        status_code,
                        http_version,
                        sem_conv_opt_in_mode,
                        module,
                        headers,
                        captured_response_headers,
                        sensitive_headers,
                    )

                if callable(async_response_hook):
                    await async_response_hook(
                        span,
                        request_info,
                        ResponseInfo(status_code, headers, stream, extensions),
                    )

            if exception and _report_new(sem_conv_opt_in_mode):
                if span.is_recording():
                    span.set_attribute(ERROR_TYPE, type(exception).__qualname__)
                metric_attributes[ERROR_TYPE] = type(exception).__qualname__

            if duration_histogram_old is not None:
                duration_attrs_old = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.DEFAULT,
                )
                duration_histogram_old.record(
                    max(round(elapsed_time * 1000), 0),
                    attributes=duration_attrs_old,
                )
            if duration_histogram_new is not None:
                duration_attrs_new = _filter_semconv_duration_attrs(
                    metric_attributes,
                    _client_duration_attrs_old,
                    _client_duration_attrs_new,
                    _StabilityMode.HTTP,
                )
                duration_histogram_new.record(elapsed_time, attributes=duration_attrs_new)

            if exception:
                raise exception.with_traceback(exception.__traceback__)

        return response

    # pylint: disable=too-many-branches,too-many-locals
    @classmethod
    def instrument_client(
        cls,
        client: _ClientT,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
        request_hook: RequestHook | AsyncRequestHook | None = None,
        response_hook: ResponseHook | AsyncResponseHook | None = None,
    ) -> None:
        """Instrument an httpx API-compatible Client or AsyncClient.

        Args:
            client: The Client or AsyncClient instance
            tracer_provider: A TracerProvider, defaults to global
            meter_provider: A MeterProvider, defaults to global
            request_hook: A hook that receives the span and request that is called
                right after the span is created
            response_hook: A hook that receives the span, request, and response
                that is called right before the span ends
        """

        module = cls._module
        if module is None:
            raise ModuleNotFoundError(f"{cls._module_name} must be installed")

        if getattr(client, "_is_instrumented_by_opentelemetry", False):
            _logger.warning("Attempting to instrument Httpx client while already instrumented")
            return

        _OpenTelemetrySemanticConventionStability._initialize()
        sem_conv_opt_in_mode = _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
            _OpenTelemetryStabilitySignalType.HTTP,
        )
        schema_url = _get_schema_url(sem_conv_opt_in_mode)
        tracer = get_tracer(
            __name__,
            instrumenting_library_version=__version__,
            tracer_provider=tracer_provider,
            schema_url=schema_url,
        )
        meter = get_meter(
            __name__,
            __version__,
            meter_provider,
            schema_url,
        )
        duration_histogram_old = None
        if _report_old(sem_conv_opt_in_mode):
            duration_histogram_old = meter.create_histogram(
                name=_HTTP_CLIENT_DURATION_OLD,
                unit="ms",
                description="measures the duration of the outbound HTTP request",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_OLD,
            )
        duration_histogram_new = None
        if _report_new(sem_conv_opt_in_mode):
            duration_histogram_new = meter.create_histogram(
                name=HTTP_CLIENT_REQUEST_DURATION,
                unit="s",
                description="Duration of HTTP client requests.",
                explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
            )

        sync_request_hook: RequestHook | None = None
        async_request_hook: AsyncRequestHook | None = None
        if _is_async_request_hook(request_hook):
            async_request_hook = request_hook
        elif _is_sync_request_hook(request_hook):
            sync_request_hook = request_hook

        sync_response_hook: ResponseHook | None = None
        async_response_hook: AsyncResponseHook | None = None
        if _is_async_response_hook(response_hook):
            async_response_hook = response_hook
        elif _is_sync_response_hook(response_hook):
            sync_response_hook = response_hook

        excluded_urls = get_excluded_urls("HTTPX")
        captured_request_headers: list[str] = get_custom_headers(
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST
        )
        captured_response_headers: list[str] = get_custom_headers(
            OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_RESPONSE
        )
        sensitive_headers: list[str] = get_custom_headers(OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_SANITIZE_FIELDS)

        if hasattr(client._transport, "handle_request"):
            wrap_function_wrapper(
                client._transport,
                "handle_request",
                partial(
                    cls._handle_request_wrapper,
                    module=module,
                    tracer=tracer,
                    duration_histogram_old=duration_histogram_old,
                    duration_histogram_new=duration_histogram_new,
                    sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                    request_hook=sync_request_hook,
                    response_hook=sync_response_hook,
                    excluded_urls=excluded_urls,
                    captured_request_headers=captured_request_headers,
                    captured_response_headers=captured_response_headers,
                    sensitive_headers=sensitive_headers,
                ),
            )
            for transport in client._mounts.values():
                if hasattr(transport, "handle_request"):
                    wrap_function_wrapper(
                        transport,
                        "handle_request",
                        partial(
                            cls._handle_request_wrapper,
                            module=module,
                            tracer=tracer,
                            duration_histogram_old=duration_histogram_old,
                            duration_histogram_new=duration_histogram_new,
                            sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                            request_hook=sync_request_hook,
                            response_hook=sync_response_hook,
                            excluded_urls=excluded_urls,
                            captured_request_headers=captured_request_headers,
                            captured_response_headers=captured_response_headers,
                            sensitive_headers=sensitive_headers,
                        ),
                    )
            setattr(client, "_is_instrumented_by_opentelemetry", True)
        if hasattr(client._transport, "handle_async_request"):
            wrap_function_wrapper(
                client._transport,
                "handle_async_request",
                partial(
                    cls._handle_async_request_wrapper,
                    module=module,
                    tracer=tracer,
                    duration_histogram_old=duration_histogram_old,
                    duration_histogram_new=duration_histogram_new,
                    sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                    async_request_hook=async_request_hook,
                    async_response_hook=async_response_hook,
                    excluded_urls=excluded_urls,
                    captured_request_headers=captured_request_headers,
                    captured_response_headers=captured_response_headers,
                    sensitive_headers=sensitive_headers,
                ),
            )
            for transport in client._mounts.values():
                if hasattr(transport, "handle_async_request"):
                    wrap_function_wrapper(
                        transport,
                        "handle_async_request",
                        partial(
                            cls._handle_async_request_wrapper,
                            module=module,
                            tracer=tracer,
                            duration_histogram_old=duration_histogram_old,
                            duration_histogram_new=duration_histogram_new,
                            sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                            async_request_hook=async_request_hook,
                            async_response_hook=async_response_hook,
                            excluded_urls=excluded_urls,
                            captured_request_headers=captured_request_headers,
                            captured_response_headers=captured_response_headers,
                            sensitive_headers=sensitive_headers,
                        ),
                    )
            setattr(client, "_is_instrumented_by_opentelemetry", True)

    @staticmethod
    def uninstrument_client(client: _ClientT) -> None:
        """Disables instrumentation for the given client instance

        Args:
            client: The Client or AsyncClient instance
        """
        if hasattr(client._transport, "handle_request"):
            unwrap(client._transport, "handle_request")
            for transport in client._mounts.values():
                unwrap(transport, "handle_request")
            setattr(client, "_is_instrumented_by_opentelemetry", False)
        elif hasattr(client._transport, "handle_async_request"):
            unwrap(client._transport, "handle_async_request")
            for transport in client._mounts.values():
                unwrap(transport, "handle_async_request")
            setattr(client, "_is_instrumented_by_opentelemetry", False)


if typing.TYPE_CHECKING:

    class SyncOpenTelemetryTransport(
        _SyncOpenTelemetryTransportBase[_HttpxSyncTransport],
        httpx.BaseTransport,
    ):
        """Sync transport class that traces requests made with httpx."""

        def handle_request(  # pylint: disable=no-self-use
            self,
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> httpx.Response: ...

    class AsyncOpenTelemetryTransport(
        _AsyncOpenTelemetryTransportBase[_HttpxAsyncTransport],
        httpx.AsyncBaseTransport,
    ):
        """Async transport class that traces requests made with httpx."""

        async def handle_async_request(  # pylint: disable=no-self-use
            self,
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> httpx.Response: ...

    class SyncOpenTelemetryTransportHttpx2(
        _SyncOpenTelemetryTransportBase[_Httpx2SyncTransport],
        httpx2.BaseTransport,
    ):
        """Sync transport class that traces requests made with httpx2."""

        def handle_request(  # pylint: disable=no-self-use
            self,
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> httpx2.Response: ...

    class AsyncOpenTelemetryTransportHttpx2(
        _AsyncOpenTelemetryTransportBase[_Httpx2AsyncTransport],
        httpx2.AsyncBaseTransport,
    ):
        """Async transport class that traces requests made with httpx2."""

        async def handle_async_request(  # pylint: disable=no-self-use
            self,
            *args: typing.Any,
            **kwargs: typing.Any,
        ) -> httpx2.Response: ...

else:
    if _httpx_module is not None:

        class SyncOpenTelemetryTransport(_SyncOpenTelemetryTransportBase, _httpx_module.BaseTransport):
            """Sync transport class that traces requests made with httpx."""

            _module = _httpx_module

        class AsyncOpenTelemetryTransport(_AsyncOpenTelemetryTransportBase, _httpx_module.AsyncBaseTransport):
            """Async transport class that traces requests made with httpx."""

            _module = _httpx_module

    if _httpx2_module is not None:

        class SyncOpenTelemetryTransportHttpx2(_SyncOpenTelemetryTransportBase, _httpx2_module.BaseTransport):
            """Sync transport class that traces requests made with httpx2."""

            _module = _httpx2_module

        class AsyncOpenTelemetryTransportHttpx2(_AsyncOpenTelemetryTransportBase, _httpx2_module.AsyncBaseTransport):
            """Async transport class that traces requests made with httpx2."""

            _module = _httpx2_module


class HTTPXClientInstrumentor(_BaseHTTPXClientInstrumentor[_HttpxClient]):
    """An instrumentor for httpx Client and AsyncClient."""

    _module = _httpx_module
    _module_name = "httpx"
    _instrumentation_dependencies = _instruments_httpx


class HTTPX2ClientInstrumentor(_BaseHTTPXClientInstrumentor[_Httpx2Client]):
    """An instrumentor for httpx2 Client and AsyncClient."""

    _module = _httpx2_module
    _module_name = "httpx2"
    _instrumentation_dependencies = _instruments_httpx2
