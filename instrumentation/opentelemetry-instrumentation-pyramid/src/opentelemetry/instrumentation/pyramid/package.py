# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from typing import Final

_instruments = ("pyramid >= 1.7",)

_instrumentation_name: Final[str] = "opentelemetry.instrumentation.pyramid"

_supports_metrics = True

_semconv_status = "migration"
