# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import urllib3
from http_contract import (
    REQUEST_TIMEOUT_SECONDS,
    client_headers,
    drive,
    mock_server_url,
)

with urllib3.PoolManager(timeout=REQUEST_TIMEOUT_SECONDS) as pool:

    def send(method: str, url: str, body: str | None) -> tuple[int, str]:
        response = pool.request(
            method,
            url,
            body=body,
            headers=client_headers(body),
        )
        return response.status, response.data.decode()

    drive(mock_server_url(), send)
