# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import asyncio
import gzip
from types import SimpleNamespace
from unittest import mock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.http_exceptions import LineTooLong

from opentelemetry import trace
from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.aiohttp_server import (
    AioHttpServerInstrumentor,
    create_aiohttp_middleware,
)
from opentelemetry.instrumentation.aiohttp_server._body_capture import (
    CapturingStreamReader,
)
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_REQUEST_BODY_CONTENT,
)
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind
from opentelemetry.util.http._body_capture import BodyBuffer

_JSON_BODY = b'{"hello": "world"}'


@pytest.fixture(name="test_base")
def fixture_test_base():
    test_base = TestBase()
    test_base.setUp()
    _OpenTelemetrySemanticConventionStability._initialized = False
    try:
        yield test_base
    finally:
        AioHttpServerInstrumentor().uninstrument()
        _OpenTelemetrySemanticConventionStability._initialized = False
        test_base.tearDown()


async def read_handler(request):
    return web.Response(body=await request.read())


async def ignore_body_handler(_request):
    return web.Response(body=b"*")


def get_server_span(test_base):
    spans = [span for span in test_base.get_finished_spans() if span.kind == SpanKind.SERVER]
    assert len(spans) == 1
    return spans[0]


async def post(aiohttp_client, handler, body, content_type="application/json", headers=None, **kwargs):
    AioHttpServerInstrumentor().instrument(**kwargs)
    app = web.Application()
    app.router.add_post("/", handler)
    client = await aiohttp_client(app)
    all_headers = {"Content-Type": content_type}
    all_headers.update(headers or {})
    response = await client.post("/", data=body, headers=all_headers)
    return response.status, await response.read()


@pytest.mark.asyncio
async def test_not_captured_by_default(test_base, aiohttp_client):
    _, response_body = await post(aiohttp_client, read_handler, _JSON_BODY)
    assert response_body == _JSON_BODY
    assert HTTP_REQUEST_BODY_CONTENT not in get_server_span(test_base).attributes


@pytest.mark.asyncio
async def test_size_alone_does_not_enable_capture(test_base, aiohttp_client):
    await post(aiohttp_client, read_handler, _JSON_BODY, captured_request_body_size=4)
    assert HTTP_REQUEST_BODY_CONTENT not in get_server_span(test_base).attributes


@pytest.mark.parametrize("capture_request_body", [True, False])
@pytest.mark.parametrize("size", [0, -1])
def test_non_positive_size_is_rejected(test_base, capture_request_body, size):
    original_application = web.Application
    with pytest.raises(ValueError):
        AioHttpServerInstrumentor().instrument(
            capture_request_body=capture_request_body,
            captured_request_body_size=size,
        )
    assert not AioHttpServerInstrumentor().is_instrumented_by_opentelemetry
    assert web.Application is original_application
    with pytest.raises(ValueError):
        create_aiohttp_middleware(
            capture_request_body=capture_request_body,
            captured_request_body_size=size,
        )


@pytest.mark.asyncio
async def test_default_size(test_base, aiohttp_client):
    await post(aiohttp_client, read_handler, b"a" * 2000, content_type="text/plain", capture_request_body=True)
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == "a" * 1024


@pytest.mark.asyncio
async def test_text_body_captured_as_string(test_base, aiohttp_client):
    async def handler(request):
        return web.json_response(await request.json())

    _, response_body = await post(aiohttp_client, handler, _JSON_BODY, capture_request_body=True)
    assert response_body == _JSON_BODY
    body = get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT]
    assert body == '{"hello": "world"}'
    assert isinstance(body, str)


@pytest.mark.asyncio
async def test_binary_body_captured_as_bytes(test_base, aiohttp_client):
    await post(
        aiohttp_client,
        read_handler,
        b"\x00\x01\xff",
        content_type="application/octet-stream",
        capture_request_body=True,
    )
    body = get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT]
    assert body == b"\x00\x01\xff"
    assert isinstance(body, bytes)


@pytest.mark.asyncio
async def test_body_truncated_to_captured_request_body_size(test_base, aiohttp_client):
    _, response_body = await post(
        aiohttp_client,
        read_handler,
        _JSON_BODY,
        capture_request_body=True,
        captured_request_body_size=6,
    )
    assert response_body == _JSON_BODY
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == '{"hell'


@pytest.mark.asyncio
async def test_unread_body_not_captured(test_base, aiohttp_client):
    await post(aiohttp_client, ignore_body_handler, _JSON_BODY, capture_request_body=True)
    assert HTTP_REQUEST_BODY_CONTENT not in get_server_span(test_base).attributes


@pytest.mark.asyncio
async def test_empty_body_stream_not_replaced(test_base, aiohttp_client):
    async def handler(request):
        assert not request.body_exists
        assert not isinstance(request.content, CapturingStreamReader)
        return web.Response(body=b"*")

    AioHttpServerInstrumentor().instrument(capture_request_body=True)
    app = web.Application()
    app.router.add_get("/", handler)
    client = await aiohttp_client(app)
    response = await client.get("/")
    assert response.status == 200
    assert HTTP_REQUEST_BODY_CONTENT not in get_server_span(test_base).attributes


async def read_chunked(request):
    return b"".join([chunk async for chunk in request.content.iter_chunked(4)])


async def read_any(request):
    return b"".join([chunk async for chunk in request.content.iter_any()])


async def read_chunks(request):
    return b"".join([chunk async for chunk, _ in request.content.iter_chunks()])


async def read_lines(request):
    return b"".join([line async for line in request.content])


async def read_exactly(request):
    return await request.content.readexactly(5) + await request.content.read()


async def read_until(request):
    return await request.content.readuntil(b",") + await request.content.read()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read_body",
    [read_chunked, read_any, read_chunks, read_lines, read_exactly, read_until],
)
async def test_stream_reads_captured(test_base, aiohttp_client, read_body):
    body = b'{"a": 1,\n"b": 2}\n'

    async def handler(request):
        return web.Response(body=await read_body(request))

    _, response_body = await post(aiohttp_client, handler, body, capture_request_body=True)
    assert response_body == body
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == body.decode()


@pytest.mark.asyncio
async def test_urlencoded_form_captured(test_base, aiohttp_client):
    async def handler(request):
        form = await request.post()
        return web.Response(text=form["name"])

    _, response_body = await post(
        aiohttp_client,
        handler,
        b"name=value&other=1",
        content_type="application/x-www-form-urlencoded",
        capture_request_body=True,
    )
    assert response_body == b"value"
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == "name=value&other=1"


@pytest.mark.asyncio
async def test_multipart_form_captured(test_base, aiohttp_client):
    body = (
        b"--boundary\r\n"
        b'Content-Disposition: form-data; name="name"\r\n'
        b"\r\n"
        b"value\r\n"
        b"--boundary\r\n"
        b'Content-Disposition: form-data; name="other"\r\n'
        b"\r\n"
        b"1\r\n"
        b"--boundary--\r\n"
    )

    async def handler(request):
        form = await request.post()
        return web.Response(text=f"{form['name']},{form['other']}")

    _, response_body = await post(
        aiohttp_client,
        handler,
        body,
        content_type="multipart/form-data; boundary=boundary",
        capture_request_body=True,
    )
    assert response_body == b"value,1"
    # Parsing a multipart body puts some bytes it read back into the stream to
    # read them again, which must not record them twice.
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == body


@pytest.mark.asyncio
async def test_body_captured_when_handler_raises(test_base, aiohttp_client):
    async def handler(request):
        await request.read()
        raise ValueError("failed")

    status, _ = await post(aiohttp_client, handler, _JSON_BODY, capture_request_body=True)
    assert status == 500
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == '{"hello": "world"}'


@pytest.mark.asyncio
async def test_body_captured_when_handler_raises_http_exception(test_base, aiohttp_client):
    async def handler(request):
        await request.read()
        raise web.HTTPBadRequest()

    status, _ = await post(aiohttp_client, handler, _JSON_BODY, capture_request_body=True)
    assert status == 400
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == '{"hello": "world"}'


@pytest.mark.asyncio
async def test_content_encoded_body_not_captured(test_base, aiohttp_client):
    # aiohttp decompresses the body for the application, but the request still
    # has the Content-Encoding header, so the body is not captured.
    _, response_body = await post(
        aiohttp_client,
        read_handler,
        gzip.compress(_JSON_BODY),
        headers={"Content-Encoding": "gzip"},
        capture_request_body=True,
    )
    assert response_body == _JSON_BODY
    assert HTTP_REQUEST_BODY_CONTENT not in get_server_span(test_base).attributes


@pytest.mark.asyncio
async def test_not_captured_when_not_recording(test_base, aiohttp_client):
    async def handler(request):
        assert not isinstance(request.content, CapturingStreamReader)
        return web.Response(body=await request.read())

    _, response_body = await post(
        aiohttp_client,
        handler,
        _JSON_BODY,
        tracer_provider=trace.NoOpTracerProvider(),
        capture_request_body=True,
    )
    assert response_body == _JSON_BODY
    assert len(test_base.get_finished_spans()) == 0


@pytest.mark.asyncio
async def test_manually_added_middleware(test_base, aiohttp_client):
    app = web.Application(
        middlewares=[
            create_aiohttp_middleware(
                tracer_provider=test_base.tracer_provider,
                capture_request_body=True,
            )
        ]
    )
    app.router.add_post("/", read_handler)
    # The middleware uses the instruments the instrumentor creates, while the
    # application above was created before it patched web.Application.
    AioHttpServerInstrumentor().instrument()
    client = await aiohttp_client(app)
    response = await client.post("/", data=_JSON_BODY, headers={"Content-Type": "application/json"})
    assert await response.read() == _JSON_BODY
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == '{"hello": "world"}'


@pytest.mark.asyncio
async def test_captured_when_content_accessed_before_middleware(test_base, aiohttp_client):
    @web.middleware
    async def access_content(request, handler):
        assert not request.content.at_eof()
        return await handler(request)

    async def handler(request):
        return web.Response(body=b"".join([chunk async for chunk in request.content.iter_any()]))

    app = web.Application(
        middlewares=[
            access_content,
            create_aiohttp_middleware(
                tracer_provider=test_base.tracer_provider,
                capture_request_body=True,
            ),
        ]
    )
    app.router.add_post("/", handler)
    AioHttpServerInstrumentor().instrument()
    client = await aiohttp_client(app)
    response = await client.post("/", data=_JSON_BODY, headers={"Content-Type": "application/json"})
    assert await response.read() == _JSON_BODY
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == '{"hello": "world"}'


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["http", "http/dup"])
async def test_sem_conv_modes(test_base, aiohttp_client, mode):
    with mock.patch.dict("os.environ", {OTEL_SEMCONV_STABILITY_OPT_IN: mode}):
        await post(aiohttp_client, read_handler, b"hello", content_type="text/plain", capture_request_body=True)
    assert get_server_span(test_base).attributes[HTTP_REQUEST_BODY_CONTENT] == "hello"


def make_stream(data, eof=True):
    stream = aiohttp.StreamReader(mock.Mock(_reading_paused=False), 2**16, loop=asyncio.get_running_loop())
    stream.feed_data(data)
    if eof:
        stream.feed_eof()
    buffer = BodyBuffer(1024, "text/plain")
    return CapturingStreamReader(stream, buffer), buffer


@pytest.mark.asyncio
async def test_unread_data_not_captured_twice():
    stream, buffer = make_stream(b"hello world")
    assert await stream.read(8) == b"hello wo"
    with pytest.warns(DeprecationWarning):
        stream.unread_data(b"wo")
    assert await stream.read() == b"world"
    assert buffer.to_attribute_value() == "hello world"


@pytest.mark.asyncio
async def test_unread_before_capture_start_stops_capture() -> None:
    stream, buffer = make_stream(b"hello" + b"x" * 1024)
    # Simulate an earlier middleware reading from the original stream.
    prefix = await stream.__wrapped__.read(5)
    with pytest.warns(DeprecationWarning):
        stream.unread_data(prefix)
    assert await stream.read() == b"hello" + b"x" * 1024
    assert buffer.to_attribute_value() is None


@pytest.mark.asyncio
async def test_read_nowait_captured():
    stream, buffer = make_stream(b"hello")
    assert stream.read_nowait() == b"hello"
    assert buffer.to_attribute_value() == "hello"


@pytest.mark.asyncio
async def test_unknown_method_stops_capture():
    stream, buffer = make_stream(b"hello world")
    assert await stream.read(6) == b"hello "
    # pylint: disable-next=protected-access
    assert stream._read_nowait(2) == b"wo"
    assert await stream.read() == b"rld"
    assert buffer.to_attribute_value() == "hello "


@pytest.mark.asyncio
async def test_incomplete_read_captured():
    stream, buffer = make_stream(b"hello world")
    assert await stream.readexactly(6) == b"hello "
    with pytest.raises(asyncio.IncompleteReadError) as exc_info:
        await stream.readexactly(10)
    assert exc_info.value.partial == b"world"
    assert buffer.to_attribute_value() == "hello world"


@pytest.mark.asyncio
async def test_failed_read_stops_capture():
    stream, buffer = make_stream(b"hello\n" + b"x" * (2**17 + 1) + b"\nworld")
    assert await stream.readline() == b"hello\n"
    # The exception for a line over the limit depends on the aiohttp version.
    with pytest.raises((ValueError, LineTooLong)):
        await stream.readline()
    assert (await stream.read()).endswith(b"world")
    assert buffer.to_attribute_value() == "hello\n"


@pytest.mark.asyncio
async def test_cancelled_read_stops_capture():
    stream, buffer = make_stream(b"hello ", eof=False)
    assert await stream.read(2) == b"he"
    read = asyncio.create_task(stream.read())
    await asyncio.sleep(0)
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    # The cancelled read already took the rest of the first chunk.
    stream.feed_data(b"world")
    stream.feed_eof()
    assert await stream.read() == b"world"
    assert buffer.to_attribute_value() == "he"


@pytest.mark.skipif(
    not hasattr(aiohttp.StreamReader, "set_read_chunk_size"),
    reason="set_read_chunk_size was added in aiohttp 3.14.0",
)
@pytest.mark.asyncio
async def test_non_consuming_methods_keep_capturing():
    stream, buffer = make_stream(b"hello")
    assert not stream.at_eof()
    stream.set_read_chunk_size(2)
    assert await stream.read() == b"hello"
    assert stream.at_eof()
    assert buffer.to_attribute_value() == "hello"


def test_version_specific_methods_follow_stream():
    # Stands in for a stream from an aiohttp version without these methods.
    stream = CapturingStreamReader(SimpleNamespace(read=None), BodyBuffer(1024, None))
    assert not hasattr(stream, "readuntil")
    assert not hasattr(stream, "unread_data")


@pytest.mark.asyncio
@pytest.mark.parametrize("read_body", [read_chunked, read_any, read_chunks, read_lines])
async def test_stream_reads_captured_in_subapp(test_base, aiohttp_client, read_body):
    body = b"first\nsecond\n"

    async def handler(request):
        return web.Response(body=await read_body(request))

    AioHttpServerInstrumentor().instrument(capture_request_body=True)
    app = web.Application()
    subapp = web.Application()
    subapp.router.add_post("/", handler)
    app.add_subapp("/sub", subapp)

    client = await aiohttp_client(app)
    response = await client.post("/sub/", data=body, headers={"Content-Type": "text/plain"})
    assert response.status == 200
    assert await response.read() == body

    spans = [span for span in test_base.get_finished_spans() if span.kind == SpanKind.SERVER]
    assert len(spans) == 2
    for span in spans:
        assert span.attributes[HTTP_REQUEST_BODY_CONTENT] == body.decode()
