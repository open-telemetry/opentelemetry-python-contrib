# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

from flask import Flask, Response, request
from http_contract import CONTENT_TYPE, SERVER_ERROR_PATH, respond


def create_app() -> Flask:
    application = Flask(__name__)

    application.add_url_rule("/health", view_func=_answer, endpoint="health")
    application.add_url_rule("/users/<user_id>", view_func=_answer, endpoint="user")
    application.add_url_rule("/items", view_func=_answer, endpoint="items", methods=["POST"])
    application.add_url_rule(SERVER_ERROR_PATH, view_func=_answer, endpoint="status")
    return application


def _answer(**parameters: str) -> Response:
    del parameters
    body = request.get_data(as_text=True) or None
    status, payload = respond(request.method, request.path, body)
    return Response(payload, status=status, content_type=CONTENT_TYPE)


app = create_app()
