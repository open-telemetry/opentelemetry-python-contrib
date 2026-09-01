# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from http_contract import create_mock_server, drive, request

from opentelemetry.semconv.metrics import MetricInstruments
from opentelemetry.semconv.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_DURATION,
    HTTP_SERVER_REQUEST_DURATION,
)

METRIC_EXPORT_INTERVAL_MILLIS = 1000
METRIC_EXPORT_INTERVAL_SECONDS = METRIC_EXPORT_INTERVAL_MILLIS / 1000
METRIC_EXPORT_GRACE_SECONDS = 0.2
STARTUP_TIMEOUT_SECONDS = 5

_TESTS_PATH = Path(__file__).resolve().parent

_INSTRUMENTATIONS = {
    "aiohttp-client",
    "aiohttp-server",
    "django",
    "falcon",
    "fastapi",
    "flask",
    "httpx",
    "pyramid",
    "requests",
    "starlette",
    "tornado",
    "urllib",
    "urllib3",
}


def _telemetry_environment(otlp_endpoint: str, instrumentation: str) -> dict[str, str]:
    disabled = sorted(_INSTRUMENTATIONS - {instrumentation})
    python_path = os.pathsep.join(
        filter(
            None,
            (str(_TESTS_PATH), os.environ.get("PYTHONPATH")),
        )
    )
    environment = {
        **os.environ,
        "OTEL_EXPORTER_OTLP_ENDPOINT": otlp_endpoint,
        "OTEL_PYTHON_DISABLED_INSTRUMENTATIONS": ",".join(["system_metrics", *disabled]),
        "OTEL_SEMCONV_STABILITY_OPT_IN": "http",
        "OTEL_METRIC_EXPORT_INTERVAL": str(METRIC_EXPORT_INTERVAL_MILLIS),
        "PYTHONPATH": python_path,
    }
    if instrumentation == "django":
        environment["DJANGO_SETTINGS_MODULE"] = "settings"
    return environment


class InstrumentedServer:
    def __init__(
        self,
        otlp_endpoint: str,
        instrumentation: str,
        application_path: Path,
        command: Sequence[str],
        port: int,
    ) -> None:
        self.port = port
        self.application_path = application_path
        self.command = [
            _opentelemetry_instrument(),
            *[argument.format(port=port) for argument in command],
        ]
        self.environment = _telemetry_environment(otlp_endpoint, instrumentation)

    def __enter__(self) -> InstrumentedServer:
        self.handler = subprocess.Popen(
            self.command,
            cwd=self.application_path,
            env=self.environment,
        )
        try:
            _wait_for_port("127.0.0.1", self.port, STARTUP_TIMEOUT_SECONDS)
        except TimeoutError:
            self._terminate()
            raise
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback) -> None:
        time.sleep(METRIC_EXPORT_INTERVAL_SECONDS + METRIC_EXPORT_GRACE_SECONDS)
        self._terminate()

    def _terminate(self) -> None:
        self.handler.terminate()
        try:
            self.handler.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.handler.kill()
            self.handler.wait(timeout=5)


def run_instrumented_client(
    otlp_endpoint: str,
    instrumentation: str,
    application_path: Path,
    port: int,
) -> None:
    server = create_mock_server(port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [_opentelemetry_instrument(), sys.executable, "client.py"],
            cwd=application_path,
            env={
                **_telemetry_environment(otlp_endpoint, instrumentation),
                "MOCK_SERVER_URL": f"http://127.0.0.1:{port}",
            },
            check=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def exercise_server(port: int) -> None:
    base_url = f"http://127.0.0.1:{port}"
    status, payload = request("GET", f"{base_url}/health")
    assert status == 200
    assert payload == '{"ok": true}'
    drive(base_url)


def assert_weaver_report(report: dict, signal: str, instrumentation: str) -> None:
    assert [violation for violation in report.violations if not _is_known_violation(violation, instrumentation)] == []
    seen_metrics = report["statistics"]["seen_registry_metrics"]
    duration_metric = HTTP_SERVER_REQUEST_DURATION if signal == "server" else HTTP_CLIENT_REQUEST_DURATION
    assert seen_metrics.get(duration_metric, 0) > 0
    if signal == "server":
        assert seen_metrics.get(MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS, 0) > 0
    seen_attributes = report["statistics"]["seen_registry_attributes"]
    assert sum(seen_attributes.values()) > 0


def _opentelemetry_instrument() -> str:
    wrapper = shutil.which("opentelemetry-instrument")
    if wrapper is None:
        raise RuntimeError("opentelemetry-instrument is not installed")
    return wrapper


def _wait_for_port(host: str, port: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex((host, port)) == 0:
                return
        time.sleep(0.1)

    raise TimeoutError(f"Timed out waiting for {host}:{port}")


def _is_known_auto_instrumentation_violation(violation: dict) -> bool:
    context = violation.get("context") or {}

    return (
        violation.get("id") == "missing_attribute"
        and violation.get("signal_type") == "resource"
        and (context.get("attribute_key") or context.get("attribute_name")) == "telemetry.auto.version"
    )


def _is_known_violation(violation: dict, instrumentation: str) -> bool:
    if _is_known_auto_instrumentation_violation(violation):
        return True

    context = violation.get("context") or {}
    if instrumentation in {"falcon", "tornado"}:
        return (
            violation.get("id") == "unit_mismatch"
            and violation.get("signal_name") == MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS
            and context.get("unit") == "requests"
        )

    if instrumentation != "urllib":
        return False

    attribute_key = context.get("attribute_key")
    return (
        violation.get("id") == "required_attribute_not_present"
        and violation.get("signal_type") == "metric"
        and attribute_key in {"server.address", "server.port"}
    ) or (violation.get("id") in {"deprecated", "type_mismatch"} and attribute_key == "exception.escaped")
