# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Sequence
from http import HTTPStatus
from pathlib import Path
from types import TracebackType
from typing import Any, Literal
from urllib.error import HTTPError

from http_contract import EXCHANGES, NOT_FOUND_PATH, REQUESTS, USER_PATH, create_mock_server, drive

from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_REQUEST_METHOD,
    HTTP_RESPONSE_STATUS_CODE,
    HTTP_ROUTE,
)
from opentelemetry.semconv.attributes.url_attributes import URL_FULL, URL_PATH, URL_QUERY
from opentelemetry.semconv.metrics import MetricInstruments
from opentelemetry.semconv.metrics.http_metrics import (
    HTTP_CLIENT_REQUEST_DURATION,
    HTTP_SERVER_REQUEST_DURATION,
)
from opentelemetry.test.weaver_live_check import LiveCheckReport

STARTUP_TIMEOUT_SECONDS = 5
SHUTDOWN_TIMEOUT_SECONDS = 10

_TESTS_PATH = Path(__file__).resolve().parent

_USER_ROUTE_TEMPLATES = {
    "aiohttp-server": "/users/{user_id}",
    "django": "users/<str:user_id>",
    "falcon": "/users/{user_id}",
    "fastapi": "/users/{user_id}",
    "flask": "/users/<user_id>",
    "pyramid": "/users/{user_id}",
    "starlette": "/users/{user_id}",
}

# These instrumentations still fall back to the request path on an unmatched route.
_UNMATCHED_PATH_SPAN_NAMES = {"asgi", "flask", "pyramid", "wsgi"}

# These instrumentations emit private span attributes outside the Weaver registry.
_PRIVATE_SPAN_ATTRIBUTES = {
    "asgi": "asgi.event.type",
    "falcon": "falcon.resource",
    "fastapi": "asgi.event.type",
    "starlette": "asgi.event.type",
    "tornado": "tornado.handler",
}

_INSTRUMENTATIONS = {
    "aiohttp-client",
    "aiohttp-server",
    "django",
    "falcon",
    "fastapi",
    "flask",
    "httpx",
    "httpx2",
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
        **{key: value for key, value in os.environ.items() if not key.upper().startswith("OTEL_")},
        "OTEL_EXPORTER_OTLP_ENDPOINT": otlp_endpoint,
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_PYTHON_DISABLED_INSTRUMENTATIONS": ",".join(["system_metrics", *disabled]),
        "OTEL_SEMCONV_STABILITY_OPT_IN": "http",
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
            _wait_for_port("127.0.0.1", self.port, STARTUP_TIMEOUT_SECONDS, self.handler)
        except TimeoutError:
            self.handler.kill()
            self.handler.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS)
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        returncode = self.handler.poll()
        if returncode is not None:
            if exc_type is None:
                raise RuntimeError(f"{self.command} exited before shutdown with status {returncode}")
            return

        # Interrupt the server so Python runs the SDK shutdown hooks and exports pending telemetry.
        self.handler.send_signal(signal.SIGINT)
        try:
            returncode = self.handler.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            self.handler.kill()
            self.handler.wait(timeout=SHUTDOWN_TIMEOUT_SECONDS)
            if exc_type is None:
                raise
            return

        if exc_type is None and returncode not in (0, -signal.SIGINT):
            raise subprocess.CalledProcessError(returncode, self.command)


def run_instrumented_client(
    otlp_endpoint: str,
    instrumentation: str,
    script: Path,
    port: int,
) -> None:
    server = create_mock_server(port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(
            [_opentelemetry_instrument(), sys.executable, script.name],
            cwd=script.parent,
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
    drive(f"http://127.0.0.1:{port}", exchanges=EXCHANGES)


def assert_http_weaver_report(
    report: LiveCheckReport,
    kind: Literal["server", "client"],
    instrumentation: str,
    port: int,
) -> None:
    unexpected = [violation for violation in report.violations if not _is_known_violation(violation, instrumentation)]
    assert not unexpected, unexpected
    if kind == "server":
        seen_metrics = report["statistics"]["seen_registry_metrics"]
        assert seen_metrics.get(MetricInstruments.HTTP_SERVER_ACTIVE_REQUESTS, 0) > 0

    spans = [
        (sample["span"], _sample_attributes(sample["span"]))
        for sample in report["samples"]
        if "span" in sample and sample["span"]["kind"] == kind
    ]

    for exchange in REQUESTS:
        case = f"{instrumentation}: {exchange.method} {exchange.path}"
        path, _, query = exchange.path.partition("?")
        if kind == "server":
            target = {URL_PATH: path, URL_QUERY: query or None}
        else:
            target = {URL_FULL: f"http://127.0.0.1:{port}{exchange.path}"}
        matches = [
            (span, attributes)
            for span, attributes in spans
            if all(attributes.get(key) == value for key, value in target.items())
        ]
        assert len(matches) == 1, (
            f"{case}: expected one {kind} span sample with {target}, found {len(matches)}. "
            f"Observed targets: {[{key: attrs.get(key) for key in target} for _, attrs in spans]}"
        )
        span, attributes = matches[0]
        assert attributes.get(HTTP_REQUEST_METHOD) == exchange.method, case
        status = attributes.get(HTTP_RESPONSE_STATUS_CODE)
        assert type(status) is int and status == exchange.status, (case, status)

        is_error = exchange.status >= (500 if kind == "server" else 400)
        expected_status = "error" if is_error else "unset"
        assert span["status"]["code"] == expected_status, (case, span["status"])
        expected_error = None
        if is_error:
            expected_error = HTTPError.__name__ if instrumentation == "urllib" else str(exchange.status)
        assert attributes.get(ERROR_TYPE) == expected_error, (case, attributes.get(ERROR_TYPE))

        if kind == "server" and path == USER_PATH and instrumentation in _USER_ROUTE_TEMPLATES:
            assert attributes.get(HTTP_ROUTE) == _USER_ROUTE_TEMPLATES[instrumentation], (
                case,
                attributes.get(HTTP_ROUTE),
            )

        if kind == "server" and path == NOT_FOUND_PATH:
            assert HTTP_ROUTE not in attributes, (case, attributes[HTTP_ROUTE])
            expected_names = {exchange.method}
            if instrumentation in _UNMATCHED_PATH_SPAN_NAMES:
                expected_names.add(f"{exchange.method} {path}")
            assert span["name"] in expected_names, (case, span["name"])

    _assert_duration_metrics(report, kind, instrumentation)


def _assert_duration_metrics(report: LiveCheckReport, kind: Literal["server", "client"], instrumentation: str) -> None:
    metric_name = HTTP_SERVER_REQUEST_DURATION if kind == "server" else HTTP_CLIENT_REQUEST_DURATION
    # Server traffic includes the readiness exchange. The mock server is uninstrumented.
    exchanges = EXCHANGES if kind == "server" else REQUESTS
    expected = Counter((exchange.method, exchange.status) for exchange in exchanges)
    observed: Counter[tuple[str, int]] = Counter()
    for sample in report["samples"]:
        metric = sample.get("metric")
        if metric is None or metric["name"] != metric_name:
            continue

        counts: Counter[tuple[str, int]] = Counter()
        for point in metric["data_points"]:
            attributes = _sample_attributes(point)
            method = attributes.get(HTTP_REQUEST_METHOD)
            status = attributes.get(HTTP_RESPONSE_STATUS_CODE)
            assert isinstance(method, str) and type(status) is int, (instrumentation, metric_name, attributes)
            if kind == "server" and status == HTTPStatus.NOT_FOUND:
                assert HTTP_ROUTE not in attributes, (instrumentation, metric_name, attributes)
            counts[method, status] += point["count"]

        # Sum separate series within one export and take the maximum across cumulative exports.
        observed |= counts

    assert observed == expected, (
        f"{instrumentation}: {metric_name} observations by method and status: "
        f"expected {dict(expected)}, observed {dict(observed)}"
    )


def _sample_attributes(sample: dict[str, Any]) -> dict[str, Any]:
    return {entry["name"]: entry["value"] for entry in sample["attributes"]}


def _opentelemetry_instrument() -> str:
    wrapper = shutil.which("opentelemetry-instrument")
    if wrapper is None:
        raise RuntimeError("opentelemetry-instrument is not installed")
    return wrapper


def _wait_for_port(host: str, port: int, timeout: float, process: subprocess.Popen[bytes] | None = None) -> None:
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        if process is not None and (returncode := process.poll()) is not None:
            raise RuntimeError(f"{process.args} exited before listening on {host}:{port} with status {returncode}")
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
    attribute_key = context.get("attribute_key")
    if (
        violation.get("id") == "missing_attribute"
        and violation.get("signal_type") == "span"
        and instrumentation in _PRIVATE_SPAN_ATTRIBUTES
        and attribute_key == _PRIVATE_SPAN_ATTRIBUTES[instrumentation]
    ):
        return True

    # it's deprecated but we send it as str when it should be a bool
    return violation.get("id") in {"deprecated", "type_mismatch"} and attribute_key == "exception.escaped"
