# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from collections.abc import Callable
from typing import Any


class RecordingHook:
    def __init__(self, hook: Callable[..., None]) -> None:
        self.hook = hook
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any) -> None:
        self.calls.append(args)
        self.hook(*args)
