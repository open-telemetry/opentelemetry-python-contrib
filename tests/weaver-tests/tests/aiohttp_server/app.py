# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import sys

from aiohttp import web
from http_contract import CONTENT_TYPE, SERVER_ERROR_PATH, respond


async def answer(request: web.Request) -> web.Response:
    body = await request.text() or None
    status, payload = respond(request.method, request.path, body)
    return web.Response(text=payload, status=status, content_type=CONTENT_TYPE)


app = web.Application()
app.router.add_get("/health", answer)
app.router.add_get("/users/{user_id}", answer)
app.router.add_post("/items", answer)
app.router.add_get(SERVER_ERROR_PATH, answer)

if __name__ == "__main__":
    web.run_app(app, host="127.0.0.1", port=int(sys.argv[1]))
