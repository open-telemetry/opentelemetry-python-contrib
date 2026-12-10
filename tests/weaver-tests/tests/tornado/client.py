# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio

from http_contract import (
    REQUEST_TIMEOUT_SECONDS,
    client_headers,
    drive_async,
    mock_server_url,
)
from tornado.httpclient import AsyncHTTPClient


async def main() -> None:
    client = AsyncHTTPClient()
    try:

        async def send(method: str, url: str, body: str | None) -> tuple[int, str]:
            response = await client.fetch(
                url,
                method=method,
                body=body,
                headers=client_headers(body),
                request_timeout=REQUEST_TIMEOUT_SECONDS,
                raise_error=False,
            )
            return response.code, response.body.decode()

        await drive_async(mock_server_url(), send)
    finally:
        client.close()


asyncio.run(main())
