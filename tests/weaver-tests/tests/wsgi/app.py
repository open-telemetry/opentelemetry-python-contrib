# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections.abc import Callable, Iterable
from http import HTTPStatus
from typing import BinaryIO, cast

from http_contract import CONTENT_TYPE, respond

from opentelemetry.instrumentation.wsgi import OpenTelemetryMiddleware


def _application(
    environ: dict[str, object],
    start_response: Callable[[str, list[tuple[str, str]]], object],
) -> Iterable[bytes]:
    method = str(environ["REQUEST_METHOD"])
    path = str(environ["PATH_INFO"])
    length = int(environ.get("CONTENT_LENGTH") or 0)
    stream = cast(BinaryIO, environ["wsgi.input"])
    body = stream.read(length).decode() if length else None
    status, payload = respond(method, path, body)
    encoded = payload.encode()
    start_response(
        f"{status} {HTTPStatus(status).phrase}",
        [
            ("Content-Type", CONTENT_TYPE),
            ("Content-Length", str(len(encoded))),
        ],
    )
    return [encoded]


application = OpenTelemetryMiddleware(_application)
