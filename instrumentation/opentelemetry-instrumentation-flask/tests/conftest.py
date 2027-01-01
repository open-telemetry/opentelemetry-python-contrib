# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

import pytest

_CONFORMANCE_DIR = Path(__file__).parent / "semconv_conformance"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if type(item).__name__ == "ConformanceItem" and item.path.parent == _CONFORMANCE_DIR:
            item.add_marker(
                pytest.mark.xfail(
                    reason="url.path is missing until "
                    "https://github.com/open-telemetry/opentelemetry-python-contrib/pull/5529 is merged",
                    strict=True,
                )
            )
