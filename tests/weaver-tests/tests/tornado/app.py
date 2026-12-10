# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import signal
import sys

import tornado.web
from http_contract import CONTENT_TYPE, respond


class BaseHandler(tornado.web.RequestHandler):
    def _answer(self) -> None:
        body = self.request.body.decode() or None
        status, payload = respond(self.request.method, self.request.path, body)
        self.set_status(status)
        self.set_header("Content-Type", CONTENT_TYPE)
        self.finish(payload)


class HealthHandler(BaseHandler):
    def get(self) -> None:
        self._answer()


class UserHandler(BaseHandler):
    def get(self, user_id: str) -> None:
        del user_id
        self._answer()


class ItemsHandler(BaseHandler):
    def post(self) -> None:
        self._answer()


class StatusHandler(BaseHandler):
    def get(self, code: str) -> None:
        del code
        self._answer()


app = tornado.web.Application(
    [
        (r"/health", HealthHandler),
        (r"/users/([^/]+)", UserHandler),
        (r"/items", ItemsHandler),
        (r"/status/([^/]+)", StatusHandler),
    ]
)


async def serve(port: int) -> None:
    stopping = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGINT, stopping.set)
    server = app.listen(port, address="127.0.0.1")
    await stopping.wait()
    server.stop()
    await server.close_all_connections()


if __name__ == "__main__":
    asyncio.run(serve(int(sys.argv[1])))
