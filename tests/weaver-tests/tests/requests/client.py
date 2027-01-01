# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import requests
from http_contract import (
    REQUEST_TIMEOUT_SECONDS,
    client_headers,
    drive,
    mock_server_url,
)

with requests.Session() as session:

    def send(method: str, url: str, body: str | None) -> tuple[int, str]:
        response = session.request(
            method,
            url,
            data=body,
            headers=client_headers(body),
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        return response.status_code, response.text

    drive(mock_server_url(), send)
