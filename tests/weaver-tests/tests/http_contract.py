# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

CONTENT_TYPE = "application/json"
REQUEST_TIMEOUT_SECONDS = 10
USER_AGENT = "otel-http-conformance/1"
USER_PATH = "/users/123"
NOT_FOUND_PATH = "/not-found"
SERVER_ERROR_PATH = "/status/500"


class Exchange(NamedTuple):
    method: str
    path: str
    body: str | None
    status: int
    response_body: str | None
    readiness: bool = False


EXCHANGES: Sequence[Exchange] = (
    Exchange("GET", "/health", None, 200, '{"ok": true}', True),
    Exchange(
        "GET",
        USER_PATH,
        None,
        200,
        '{"id": 123, "name": "Alice"}',
    ),
    Exchange(
        "GET",
        f"{USER_PATH}?fields=name&verbose=true",
        None,
        200,
        '{"id": 123, "name": "Alice"}',
    ),
    Exchange(
        "POST",
        "/items",
        '{"name": "widget"}',
        201,
        '{"created": true, "payload": ${requestBody}}',
    ),
    Exchange(
        "GET",
        NOT_FOUND_PATH,
        None,
        404,
        None,  # The response body comes from the framework's default 404 handler.
    ),
    Exchange(
        "GET",
        SERVER_ERROR_PATH,
        None,
        500,
        '{"message": "status 500"}',
    ),
)
REQUESTS = tuple(exchange for exchange in EXCHANGES if not exchange.readiness)


def client_headers(body: str | None) -> dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    if body is not None:
        headers["Content-Type"] = CONTENT_TYPE
    return headers


def respond(method: str, path: str, body: str | None = None) -> tuple[int, str]:
    path = path.split("?", 1)[0]
    exchange = next(
        (
            candidate
            for candidate in EXCHANGES
            if candidate.method == method and candidate.path.split("?", 1)[0] == path
        ),
        None,
    )
    if exchange is None or exchange.response_body is None:
        return 404, '{"message": "no such route"}'
    return exchange.status, exchange.response_body.replace("${requestBody}", body or "{}")


def request(method: str, url: str, body: str | None = None) -> tuple[int, str]:
    prepared = urllib.request.Request(
        url,
        data=None if body is None else body.encode(),
        method=method,
        headers=client_headers(body),
    )
    try:
        with urllib.request.urlopen(prepared, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def drive(
    base_url: str,
    send: Callable[[str, str, str | None], tuple[int, str]] = request,
    *,
    exchanges: Sequence[Exchange] = REQUESTS,
) -> None:
    for exchange in exchanges:
        status, payload = send(
            exchange.method,
            f"{base_url}{exchange.path}",
            exchange.body,
        )
        verify(exchange, status, payload)


async def drive_async(
    base_url: str,
    send: Callable[[str, str, str | None], Awaitable[tuple[int, str]]],
) -> None:
    for exchange in REQUESTS:
        status, payload = await send(
            exchange.method,
            f"{base_url}{exchange.path}",
            exchange.body,
        )
        verify(exchange, status, payload)


def verify(exchange: Exchange, status: int, payload: str) -> None:
    assert status == exchange.status
    if exchange.response_body is None:
        return
    expected = exchange.response_body.replace("${requestBody}", exchange.body or "{}")
    assert json.loads(payload) == json.loads(expected)


def mock_server_url() -> str:
    return os.environ["MOCK_SERVER_URL"]


class ContractRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self._answer()

    def do_POST(self) -> None:
        self._answer()

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode() if length else None
        status, payload = respond(self.command, self.path, body)
        encoded = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", CONTENT_TYPE)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        del format, args


def create_mock_server(port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), ContractRequestHandler)
