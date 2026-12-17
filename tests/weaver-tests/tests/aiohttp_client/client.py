# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio

import aiohttp
from http_contract import (
    REQUEST_TIMEOUT_SECONDS,
    client_headers,
    drive_async,
    mock_server_url,
)


async def main() -> None:
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
        trust_env=False,
    ) as session:

        async def send(method: str, url: str, body: str | None) -> tuple[int, str]:
            async with session.request(
                method,
                url,
                data=body,
                headers=client_headers(body),
            ) as response:
                return response.status, await response.text()

        await drive_async(mock_server_url(), send)


asyncio.run(main())
