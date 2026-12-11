# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from http_contract import CONTENT_TYPE, SERVER_ERROR_PATH, respond
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


async def answer(request: Request) -> Response:
    body = (await request.body()).decode() or None
    status, payload = respond(request.method, request.url.path, body)
    return Response(payload, status_code=status, media_type=CONTENT_TYPE)


app = Starlette(
    routes=[
        Route("/health", answer, methods=["GET"]),
        Route("/users/{user_id}", answer, methods=["GET"]),
        Route("/items", answer, methods=["POST"]),
        Route(SERVER_ERROR_PATH, answer, methods=["GET"]),
    ]
)
