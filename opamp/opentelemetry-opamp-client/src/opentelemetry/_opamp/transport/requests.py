# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from datetime import timezone
from email.utils import parsedate_to_datetime
from time import time

import requests

from opentelemetry._opamp import messages
from opentelemetry._opamp.transport.base import HttpTransport, base_headers
from opentelemetry._opamp.transport.exceptions import OpAMPException, OpAMPThrottledException

logger = logging.getLogger(__name__)


def _retry_after_delay(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdigit():
            delay = float(value)
        else:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            delay = retry_at.timestamp() - time()
    except (ValueError, TypeError, OverflowError):
        return None
    return max(0.0, delay) if math.isfinite(delay) else None


class RequestsTransport(HttpTransport):
    def __init__(self, session: requests.Session | None = None):
        self.session = requests.Session() if session is None else session

    def send(
        self,
        *,
        url: str,
        headers: Mapping[str, str],
        data: bytes,
        timeout_millis: int,
        tls_certificate: str | bool,
        tls_client_certificate: str | None = None,
        tls_client_key: str | None = None,
    ):
        headers = {**base_headers, **headers}
        timeout: float = timeout_millis / 1e3
        client_cert = (
            (tls_client_certificate, tls_client_key)
            if tls_client_certificate and tls_client_key
            else tls_client_certificate
        )
        try:
            response = self.session.post(
                url,
                headers=headers,
                data=data,
                timeout=timeout,
                verify=tls_certificate,
                cert=client_cert,
            )
            response.raise_for_status()
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (429, 503):
                retry_after = _retry_after_delay(exc.response.headers.get("Retry-After"))
                if retry_after is not None:
                    raise OpAMPThrottledException(str(exc), retry_after) from exc
            raise OpAMPException(str(exc)) from exc
        except Exception as exc:
            raise OpAMPException(str(exc)) from exc

        message = messages.decode_message(response.content)

        return message
