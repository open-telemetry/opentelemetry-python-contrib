# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe a failed operation without exposing its error message."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from valkey import exceptions

from opentelemetry.instrumentation.valkey._protocol import ERROR_CODES
from opentelemetry.semconv.attributes.db_attributes import DB_RESPONSE_STATUS_CODE
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE

if TYPE_CHECKING:
    from opentelemetry.util.types import AttributeValue

# The code of each error reply that is still referenced. It is kept here rather
# than on the exception, which has to reach the caller unmodified.
_REPLY_CODES: WeakKeyDictionary[exceptions.ValkeyError, str] = WeakKeyDictionary()


def _get_leading_error_code(message: Any) -> str | None:
    """Return the first word of a message if it is a known Valkey error code."""
    words = message.split(maxsplit=1) if isinstance(message, str) else None
    return words[0] if words and words[0] in ERROR_CODES else None


def _remember_reply_code(exception: Any, reply: Any) -> None:
    """Keep the code of an error reply, which valkey-py drops from the message."""
    code = _get_leading_error_code(reply)
    if code is not None and isinstance(exception, exceptions.ValkeyError):
        _REPLY_CODES[exception] = code


def _get_failure(exception: BaseException, handled: BaseException | None) -> BaseException | None:
    """Return the exception to report, or None if the operation did not fail.

    A ``WatchError`` usually means that a watched key changed, which is the normal
    outcome of optimistic locking. valkey-py also raises it when the connection
    holding the watch is lost, in which case the original error is reported.

    ``handled`` is the exception the caller was already handling before the call.
    Python attaches it as context too, although it is unrelated.
    """
    if not isinstance(exception, exceptions.WatchError):
        return exception
    context = exception.__context__
    if context is not handled and isinstance(context, (exceptions.ConnectionError, exceptions.TimeoutError)):
        return context
    return None


def _get_error_type(exception: BaseException) -> str:
    """Return the qualified class name, leaving out the module of built-ins."""
    cls = type(exception)
    if cls.__module__ == "builtins":
        return cls.__qualname__
    return f"{cls.__module__}.{cls.__qualname__}"


def _get_error_status_code(exception: BaseException) -> str | None:
    """Return ``db.response.status_code``, i.e. the Valkey server error code."""
    # Built-in exceptions cannot be weakly referenced, so looking one up raises.
    if not isinstance(exception, exceptions.ValkeyError):
        return None
    code = _REPLY_CODES.get(exception)
    if code is None and isinstance(exception, exceptions.ResponseError):
        # The reply was not seen, e.g. because the connection was opened before
        # instrumenting. The code then only survives if valkey-py kept it.
        return _get_leading_error_code(str(exception))
    return code


def _get_error_attributes(exception: BaseException) -> dict[str, AttributeValue]:
    """Return the error attributes shared by the span and the duration metric."""
    attributes: dict[str, AttributeValue] = {ERROR_TYPE: _get_error_type(exception)}
    status_code = _get_error_status_code(exception)
    if status_code is not None:
        attributes[DB_RESPONSE_STATUS_CODE] = status_code
    return attributes
