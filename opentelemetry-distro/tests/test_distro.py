# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# type: ignore

import os
from unittest import TestCase, mock

from opentelemetry.distro import OpenTelemetryConfigurator, OpenTelemetryDistro
from opentelemetry.environment_variables import (
    OTEL_LOGS_EXPORTER,
    OTEL_METRICS_EXPORTER,
    OTEL_TRACES_EXPORTER,
)
from opentelemetry.instrumentation import auto_instrumentation
from opentelemetry.sdk._configuration import _OTelSDKConfigurator
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_PROTOCOL
from opentelemetry.util._importlib_metadata import (
    PackageNotFoundError,
    version,
)


class TestDistribution(TestCase):
    def test_package_available(self):
        try:
            version("opentelemetry-distro")
        except PackageNotFoundError:
            self.fail("opentelemetry-distro not installed")

    @mock.patch.dict("os.environ", {}, clear=True)
    def test_default_configuration(self):
        distro = OpenTelemetryDistro()
        distro.configure()
        self.assertEqual("otlp", os.environ.get(OTEL_TRACES_EXPORTER))
        self.assertEqual("otlp", os.environ.get(OTEL_METRICS_EXPORTER))
        self.assertEqual("otlp", os.environ.get(OTEL_LOGS_EXPORTER))
        self.assertEqual("grpc", os.environ.get(OTEL_EXPORTER_OTLP_PROTOCOL))

    def test_configurator_marks_instrumented_for_declarative_config(self):
        configurator = OpenTelemetryConfigurator()
        with mock.patch.object(_OTelSDKConfigurator, "_configure") as super_configure:
            with mock.patch.dict("os.environ", {"OTEL_CONFIG_FILE": "/tmp/otel-config.yaml"}, clear=True):
                configurator.configure(auto_instrumentation_version="0.1")
                super_configure.assert_called_once_with(auto_instrumentation_version="0.1")
                self.assertTrue(configurator._is_instrumented)

            with mock.patch.dict("os.environ", {}, clear=True):
                configurator.configure(auto_instrumentation_version="0.1")
                self.assertFalse(configurator._is_instrumented)

            with mock.patch.dict("os.environ", {"OTEL_CONFIG_FILE": "   "}, clear=True):
                configurator.configure(auto_instrumentation_version="0.1")
                self.assertFalse(configurator._is_instrumented)

    def test_configurator_does_not_mark_instrumented_on_error(self):
        configurator = OpenTelemetryConfigurator()
        with (
            mock.patch.object(
                _OTelSDKConfigurator,
                "_configure",
                side_effect=RuntimeError("bad config"),
            ),
            mock.patch.dict("os.environ", {"OTEL_CONFIG_FILE": "/tmp/otel-config.yaml"}, clear=True),
        ):
            with self.assertRaises(RuntimeError):
                configurator.configure()
            self.assertFalse(configurator._is_instrumented)

    # pylint: disable=no-self-use
    def test_initialize_skips_instrumentors_with_declarative_config(self):
        with (
            mock.patch.object(_OTelSDKConfigurator, "_configure") as super_configure,
            mock.patch("opentelemetry.instrumentation.auto_instrumentation._load_instrumentors") as load_instrumentors,
            mock.patch.dict("os.environ", {"OTEL_CONFIG_FILE": "/tmp/otel-config.yaml"}, clear=True),
        ):
            auto_instrumentation.initialize()
            super_configure.assert_called_once()
            load_instrumentors.assert_not_called()

        with (
            mock.patch.object(_OTelSDKConfigurator, "_configure") as super_configure,
            mock.patch("opentelemetry.instrumentation.auto_instrumentation._load_instrumentors") as load_instrumentors,
            mock.patch.dict("os.environ", {}, clear=True),
        ):
            auto_instrumentation.initialize()
            super_configure.assert_called_once()
            load_instrumentors.assert_called_once()
