# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio

import httpx2
from http_contract import (
    REQUEST_TIMEOUT_SECONDS,
    client_headers,
    drive_async,
    mock_server_url,
)


async def main() -> None:
    async with httpx2.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, trust_env=False) as client:

        async def send(method: str, url: str, body: str | None) -> tuple[int, str]:
            response = await client.request(
                method,
                url,
                content=body,
                headers=client_headers(body),
            )
            return response.status_code, response.text

        await drive_async(mock_server_url(), send)


asyncio.run(main())
