# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=W0223,R0201
import asyncio
import time

import tornado.web
import tornado.websocket
from tornado import gen


class AsyncHandler(tornado.web.RequestHandler):
    async def get(self):
        with self.application.tracer.start_as_current_span("sub-task-wrapper"):
            await self.do_something1()
            await self.do_something2()
            self.set_status(201)
            self.write("{}")

    async def do_something1(self):
        with self.application.tracer.start_as_current_span("sub-task-1"):
            tornado.gen.sleep(0.1)

    async def do_something2(self):
        with self.application.tracer.start_as_current_span("sub-task-2"):
            tornado.gen.sleep(0.1)


class CoroutineHandler(tornado.web.RequestHandler):
    @gen.coroutine
    def get(self):
        with self.application.tracer.start_as_current_span("sub-task-wrapper"):
            yield self.do_something1()
            yield self.do_something2()
            self.set_status(201)
            self.write("{}")

    @gen.coroutine
    def do_something1(self):
        with self.application.tracer.start_as_current_span("sub-task-1"):
            tornado.gen.sleep(0.1)

    @gen.coroutine
    def do_something2(self):
        with self.application.tracer.start_as_current_span("sub-task-2"):
            tornado.gen.sleep(0.1)


class MainHandler(tornado.web.RequestHandler):
    def _handler(self):
        with self.application.tracer.start_as_current_span("manual"):
            self.write("Hello, world")
            self.set_status(201)

    def get(self):
        return self._handler()

    def post(self):
        return self._handler()

    def patch(self):
        return self._handler()

    def delete(self):
        return self._handler()

    def put(self):
        return self._handler()

    def head(self):
        return self._handler()

    def options(self):
        return self._handler()


class BadHandler(tornado.web.RequestHandler):
    def get(self):
        raise NameError("some random name error")


class DynamicHandler(tornado.web.RequestHandler):
    def get(self):
        self.set_status(202)


class FinishedHandler(tornado.web.RequestHandler):
    def on_finish(self):
        with self.application.tracer.start_as_current_span("audit_task"):
            time.sleep(0.05)

    def get(self):
        self.write("Test can finish")
        self.set_status(200)


class HealthCheckHandler(tornado.web.RequestHandler):
    def get(self):
        self.set_status(200)


class CustomResponseHeaderHandler(tornado.web.RequestHandler):
    def get(self):
        self.set_header("content-type", "text/plain; charset=utf-8")
        self.set_header("content-length", "0")
        self.set_header("my-custom-header", "my-custom-value-1,my-custom-header-2")
        self.set_header("dont-capture-me", "test-value")
        self.set_header("my-custom-regex-header-1", "my-custom-regex-value-1,my-custom-regex-value-2")
        self.set_header("My-Custom-Regex-Header-2", "my-custom-regex-value-3,my-custom-regex-value-4")
        self.set_header("my-secret-header", "my-secret-value")
        self.set_status(200)


class SlowHandler(tornado.web.RequestHandler):
    async def get(self):
        with self.application.tracer.start_as_current_span("slow"):
            duration = float(self.get_argument("duration", "1.0"))
            await asyncio.sleep(duration)


class RaiseHTTPErrorHandler(tornado.web.RequestHandler):
    def get(self):
        raise tornado.web.HTTPError(403)


class RaiseAfterFinishHandler(tornado.web.RequestHandler):
    def get(self):
        self.finish("done")
        raise ValueError("raised after finish")


class RaiseAfterPartialFlushHandler(tornado.web.RequestHandler):
    on_finish_called: bool = False

    def get(self) -> None:
        self.set_header("Content-Length", "8")
        self.write("part")
        self.flush()
        raise ValueError("raised after partial flush")

    def on_finish(self) -> None:
        type(self).on_finish_called = True


class RaiseHTTPErrorAfterFlushHandler(tornado.web.RequestHandler):
    def get(self) -> None:
        self.set_header("Content-Length", "4")
        self.write("done")
        self.flush()
        raise tornado.web.HTTPError(403)


class ParametrizedHandler(tornado.web.RequestHandler):
    async def get(self, message: str):
        self.write(message)
        self.set_status(200)


class NoGroupHandler(tornado.web.RequestHandler):
    async def get(self):
        self.set_status(200)


class EchoWebSocketHandler(tornado.websocket.WebSocketHandler):
    async def on_message(self, message):
        with self.application.tracer.start_as_current_span("audit_message"):
            self.write_message(f"hello {message}")

    def on_close(self):
        with self.application.tracer.start_as_current_span("audit_on_close"):
            time.sleep(0.05)


class RejectWebSocketHandler(tornado.websocket.WebSocketHandler):
    def prepare(self) -> None:
        raise tornado.web.HTTPError(403)


class EchoBodyHandler(tornado.web.RequestHandler):
    def post(self) -> None:
        self.write(self.request.body)


@tornado.web.stream_request_body
class StreamBodyHandler(tornado.web.RequestHandler):
    def prepare(self) -> None:
        self.chunks: list[bytes] = []

    def data_received(self, chunk: bytes) -> None:
        self.chunks.append(chunk)

    def post(self) -> None:
        self.write(b"".join(self.chunks))


class RaiseAfterBodyHandler(tornado.web.RequestHandler):
    def post(self) -> None:
        raise ValueError(self.request.body)


def make_app(tracer):
    app = tornado.web.Application(
        [
            (r"/", MainHandler),
            (r"/error", BadHandler),
            (r"/cor", CoroutineHandler),
            (r"/async", AsyncHandler),
            (r"/on_finish", FinishedHandler),
            (r"/healthz", HealthCheckHandler),
            (r"/ping", HealthCheckHandler),
            (r"/test_custom_response_headers", CustomResponseHeaderHandler),
            (r"/raise_403", RaiseHTTPErrorHandler),
            (r"/raise_after_finish", RaiseAfterFinishHandler),
            (r"/raise_after_partial_flush", RaiseAfterPartialFlushHandler),
            (r"/raise_403_after_flush", RaiseHTTPErrorAfterFlushHandler),
            (r"/slow", SlowHandler),
            (r"/echo_socket", EchoWebSocketHandler),
            (r"/ws_reject", RejectWebSocketHandler),
            (r"/parametrized/(.*)/", ParametrizedHandler),
            (r"/nogroup/[0-9]/", NoGroupHandler),
            (r"/echo_body", EchoBodyHandler),
            (r"/stream_body", StreamBodyHandler),
            (r"/raise_after_body", RaiseAfterBodyHandler),
        ]
    )
    app.tracer = tracer
    return app
