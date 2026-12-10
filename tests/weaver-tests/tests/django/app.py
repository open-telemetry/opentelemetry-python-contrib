# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from django.core.wsgi import get_wsgi_application
from django.http import HttpRequest, HttpResponse
from django.urls import path
from http_contract import CONTENT_TYPE, SERVER_ERROR_PATH, respond


def answer(request: HttpRequest, **parameters: str) -> HttpResponse:
    del parameters
    body = request.body.decode() or None
    status, payload = respond(request.method, request.path, body)
    return HttpResponse(payload, status=status, content_type=CONTENT_TYPE)


urlpatterns = [
    path("health", answer),
    path("users/<str:user_id>", answer),
    path("items", answer),
    path(SERVER_ERROR_PATH.removeprefix("/"), answer),
]

application = get_wsgi_application()
