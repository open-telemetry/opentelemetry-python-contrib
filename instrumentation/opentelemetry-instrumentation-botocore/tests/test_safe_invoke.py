# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable
from functools import partial
from typing import Any
from unittest.mock import Mock

import pytest

from opentelemetry.instrumentation.botocore.utils import _safe_invoke


@pytest.mark.parametrize("wrapper", [lambda hook: hook, partial, lambda hook: Mock(spec=[], side_effect=hook)])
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
    _safe_invoke(callback, "span", "service", "operation", {})
    assert calls == [("span", "service", "operation", {})]
    if raises:
        assert len(caplog.records) == 1
        assert caplog.records[0].exc_info[1] is error
    else:
        assert not caplog.records
