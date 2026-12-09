# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from utils import (
    InstrumentedServer,
    assert_http_weaver_report,
    exercise_server,
    run_instrumented_client,
)

from opentelemetry.test.weaver_live_check import WeaverLiveCheck

TESTS_PATH = Path(__file__).resolve().parent

SERVER_APPLICATIONS = (
    (
        "wsgi",
        "wsgi",
        ("waitress-serve", "--listen=127.0.0.1:{port}", "app:application"),
    ),
    (
        "asgi",
        "asgi",
        ("uvicorn", "app:application", "--port", "{port}"),
    ),
    (
        "flask",
        "flask",
        ("flask", "--app", "app", "run", "--port", "{port}"),
    ),
    (
        "django",
        "django",
        (
            "waitress-serve",
            "--listen=127.0.0.1:{port}",
            "app:application",
        ),
    ),
    (
        "falcon",
        "falcon",
        ("waitress-serve", "--listen=127.0.0.1:{port}", "app:app"),
    ),
    (
        "pyramid",
        "pyramid",
        ("waitress-serve", "--listen=127.0.0.1:{port}", "app:app"),
    ),
    (
        "tornado",
        "tornado",
        (sys.executable, "app.py", "{port}"),
    ),
    (
        "starlette",
        "starlette",
        ("uvicorn", "app:app", "--port", "{port}"),
    ),
    (
        "fastapi",
        "fastapi",
        ("fastapi", "run", "main.py", "--port", "{port}"),
    ),
    (
        "aiohttp_server",
        "aiohttp-server",
        (sys.executable, "app.py", "{port}"),
    ),
)

CLIENT_APPLICATIONS = (
    ("requests", "requests"),
    ("httpx", "httpx"),
    ("urllib", "urllib"),
    ("urllib3", "urllib3"),
    ("aiohttp_client", "aiohttp-client"),
)


@pytest.mark.parametrize(
    ("directory", "instrumentation", "command"),
    SERVER_APPLICATIONS,
    ids=[application[0] for application in SERVER_APPLICATIONS],
)
def test_http_server(
    directory: str,
    instrumentation: str,
    command: tuple[str, ...],
    free_tcp_port: int,
) -> None:
    with WeaverLiveCheck() as weaver:
        with InstrumentedServer(
            otlp_endpoint=weaver.otlp_endpoint,
            instrumentation=instrumentation,
            application_path=TESTS_PATH / directory,
            command=command,
            port=free_tcp_port,
        ) as server:
            exercise_server(server.port)
        report = weaver.end()

    assert_http_weaver_report(report, "server", instrumentation, free_tcp_port)


@pytest.mark.parametrize(
    ("directory", "instrumentation"),
    CLIENT_APPLICATIONS,
    ids=[application[0] for application in CLIENT_APPLICATIONS],
)
def test_http_client(
    directory: str,
    instrumentation: str,
    free_tcp_port: int,
) -> None:
    with WeaverLiveCheck() as weaver:
        run_instrumented_client(
            otlp_endpoint=weaver.otlp_endpoint,
            instrumentation=instrumentation,
            application_path=TESTS_PATH / directory,
            port=free_tcp_port,
        )
        report = weaver.end()

    assert_http_weaver_report(report, "client", instrumentation, free_tcp_port)
