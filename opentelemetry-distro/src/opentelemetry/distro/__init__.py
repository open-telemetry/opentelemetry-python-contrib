# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import os

from opentelemetry.environment_variables import (
    OTEL_LOGS_EXPORTER,
    OTEL_METRICS_EXPORTER,
    OTEL_TRACES_EXPORTER,
)
from opentelemetry.instrumentation.distro import BaseDistro
from opentelemetry.sdk._configuration import _OTelSDKConfigurator
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_PROTOCOL

try:
    from opentelemetry.sdk.environment_variables import (
        OTEL_CONFIG_FILE,
        parse_string_env_var,
    )
except ImportError:
    OTEL_CONFIG_FILE = None  # type: ignore[assignment]
    parse_string_env_var = None  # type: ignore[assignment]


class OpenTelemetryConfigurator(_OTelSDKConfigurator):
    def _configure(self, **kwargs):
        self._is_instrumented = False
        super()._configure(**kwargs)
        if OTEL_CONFIG_FILE is not None and parse_string_env_var is not None and parse_string_env_var(OTEL_CONFIG_FILE):
            self._is_instrumented = True


class OpenTelemetryDistro(BaseDistro):
    """
    The OpenTelemetry provided Distro configures a default set of
    configuration out of the box.
    """

    # pylint: disable=no-self-use
    def _configure(self, **kwargs):
        os.environ.setdefault(OTEL_TRACES_EXPORTER, "otlp")
        os.environ.setdefault(OTEL_METRICS_EXPORTER, "otlp")
        os.environ.setdefault(OTEL_LOGS_EXPORTER, "otlp")
        os.environ.setdefault(OTEL_EXPORTER_OTLP_PROTOCOL, "grpc")
