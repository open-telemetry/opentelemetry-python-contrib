# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import fastapi
import pytest
from fastapi.testclient import TestClient

from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.fastapi.version import __version__
from opentelemetry.metrics import Meter
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import Tracer

_SCOPE = ("opentelemetry.instrumentation.fastapi", __version__)


def _make_app():
    app = fastapi.FastAPI()

    @app.get("/foobar")
    async def foobar():
        return {"message": "hello world"}

    return app


def _span_scopes(exporter):
    return {
        (span.instrumentation_scope.name, span.instrumentation_scope.version)
        for span in exporter.get_finished_spans()
    }


def _metric_scopes(reader):
    data = reader.get_metrics_data()
    if data is None:
        return set()
    return {
        (scope_metrics.scope.name, scope_metrics.scope.version)
        for resource_metrics in data.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
    }


class TestFastAPISerialization(TestBase):
    def _instrument(self, app, **kwargs):
        FastAPIInstrumentor.instrument_app(app, **kwargs)
        self.addCleanup(FastAPIInstrumentor.uninstrument_app, app)

    def test_build_middleware_stack_does_not_capture_tracer_or_meter(self):
        app = _make_app()
        self._instrument(app)

        closure = app.build_middleware_stack.__closure__ or ()
        captured = [cell.cell_contents for cell in closure]
        self.assertFalse(
            any(isinstance(value, (Tracer, Meter)) for value in captured),
            "build_middleware_stack closure must not capture Tracer or Meter instances",
        )

    def test_instrumented_app_survives_cloudpickle(self):
        cloudpickle = pytest.importorskip("cloudpickle")

        # Baseline: the app can be serialized before instrumentation.
        self.assertGreater(len(cloudpickle.dumps(_make_app())), 0)

        app = _make_app()
        self._instrument(app)

        # Plain pickle would not catch this: it stores the bound method by
        # name and restores the uninstrumented class method.
        serialized = cloudpickle.dumps(app)
        self.assertGreater(len(serialized), 0)

        response = TestClient(app).get("/foobar")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "GET /foobar",
            [span.name for span in self.memory_exporter.get_finished_spans()],
        )
        self.assertIn(_SCOPE, _span_scopes(self.memory_exporter))
        self.assertIn(_SCOPE, _metric_scopes(self.memory_metrics_reader))

    def test_explicit_providers_are_used(self):
        tracer_provider, exporter = self.create_tracer_provider()
        meter_provider, reader = self.create_meter_provider()
        app = _make_app()
        self._instrument(
            app,
            tracer_provider=tracer_provider,
            meter_provider=meter_provider,
        )

        response = TestClient(app).get("/foobar")

        self.assertEqual(response.status_code, 200)
        self.assertIn(_SCOPE, _span_scopes(exporter))
        self.assertIn(_SCOPE, _metric_scopes(reader))
