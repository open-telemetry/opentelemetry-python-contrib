# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from fastapi import FastAPI, Request, Response
from http_contract import CONTENT_TYPE, SERVER_ERROR_PATH, respond


async def answer(request: Request) -> Response:
    body = (await request.body()).decode() or None
    status, payload = respond(request.method, request.url.path, body)
    return Response(payload, status_code=status, media_type=CONTENT_TYPE)


app = FastAPI()
app.add_api_route("/health", answer, methods=["GET"])
app.add_api_route("/users/{user_id}", answer, methods=["GET"])
app.add_api_route("/items", answer, methods=["POST"])
app.add_api_route(SERVER_ERROR_PATH, answer, methods=["GET"])
