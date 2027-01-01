# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from http_contract import CONTENT_TYPE, respond

from opentelemetry.instrumentation.asgi import OpenTelemetryMiddleware


async def _application(scope, receive, send) -> None:
    if scope["type"] != "http":
        return
    chunks = []
    more_body = True
    while more_body:
        message = await receive()
        chunks.append(message.get("body", b""))
        more_body = message.get("more_body", False)
    body = b"".join(chunks).decode() or None
    status, payload = respond(scope["method"], scope["path"], body)
    encoded = payload.encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", CONTENT_TYPE.encode()),
                (b"content-length", str(len(encoded)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": encoded})


application = OpenTelemetryMiddleware(_application)
