# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from http_contract import CONTENT_TYPE, SERVER_ERROR_PATH, respond
from pyramid.config import Configurator
from pyramid.request import Request
from pyramid.response import Response


def answer(request: Request) -> Response:
    body = request.body.decode() or None
    status, payload = respond(request.method, request.path, body)
    return Response(text=payload, status=status, content_type=CONTENT_TYPE)


config = Configurator()
config.add_route("health", "/health")
config.add_route("user", "/users/{user_id}")
config.add_route("items", "/items")
config.add_route("status", SERVER_ERROR_PATH)
config.add_view(answer, route_name="health", request_method="GET")
config.add_view(answer, route_name="user", request_method="GET")
config.add_view(answer, route_name="items", request_method="POST")
config.add_view(answer, route_name="status", request_method="GET")
app = config.make_wsgi_app()
