# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable
from functools import partial
from typing import Any

import pytest

from opentelemetry.instrumentation.grpc._client import _safe_invoke

from ._hooks import RecordingHook


@pytest.mark.parametrize(
    "wrapper", [lambda hook: hook, RecordingHook, partial], ids=["function", "callable", "partial"]
)
@pytest.mark.parametrize("raises", [False, True])
def test_safe_invoke(
    wrapper: Callable[[Callable[..., None]], Callable[..., None]], raises: bool, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[tuple[Any, ...]] = []
    error = RuntimeError("hook failed")

    def hook(*args: Any) -> None:
        calls.append(args)
        if raises:
            raise error

    callback = wrapper(hook)
    span, message = object(), object()
    _safe_invoke(callback, span, message)

    assert calls == [(span, message)]
    if raises:
        assert len(caplog.records) == 1
        record = caplog.records[0]
        assert record.exc_info[1] is error
        assert record.args == (getattr(callback, "__name__", "<unknown>"),)
    else:
        assert not caplog.records
