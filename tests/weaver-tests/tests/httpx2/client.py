# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import httpx2
from http_contract import (
    REQUEST_TIMEOUT_SECONDS,
    client_headers,
    drive,
    mock_server_url,
)

with httpx2.Client(timeout=REQUEST_TIMEOUT_SECONDS, trust_env=False) as client:

    def send(method: str, url: str, body: str | None) -> tuple[int, str]:
        response = client.request(
            method,
            url,
            content=body,
            headers=client_headers(body),
        )
        return response.status_code, response.text

    drive(mock_server_url(), send)
