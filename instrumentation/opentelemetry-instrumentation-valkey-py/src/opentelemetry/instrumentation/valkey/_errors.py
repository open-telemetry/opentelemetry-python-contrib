# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe a failed operation without exposing its error message."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

from typing import TYPE_CHECKING

from valkey.exceptions import ResponseError

from opentelemetry.instrumentation.valkey._protocol import ERROR_CODES
from opentelemetry.semconv.attributes.db_attributes import DB_RESPONSE_STATUS_CODE
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE

if TYPE_CHECKING:
    from opentelemetry.util.types import AttributeValue


def _get_error_status_code(exception: BaseException) -> str | None:
    """Return ``db.response.status_code``, i.e. the Valkey server error code."""
    if not isinstance(exception, ResponseError):
        return None
    message = str(exception).split(maxsplit=1)
    if message and message[0] in ERROR_CODES:
        return message[0]
    return None


def _get_error_attributes(error_type: str, status_code: str | None) -> dict[str, AttributeValue]:
    """Return the error attributes shared by the span and the duration metric."""
    attributes: dict[str, AttributeValue] = {ERROR_TYPE: error_type}
    if status_code is not None:
        attributes[DB_RESPONSE_STATUS_CODE] = status_code
    return attributes
