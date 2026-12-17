# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import re
import sys
import time
from collections.abc import Iterator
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
SEMCONV_SCHEMA_VERSION = "1.44.0"

SERVER_APPLICATIONS = (
    pytest.param(
        "wsgi",
        "wsgi",
        ("waitress-serve", "--listen=127.0.0.1:{port}", "app:application"),
        id="wsgi",
    ),
    pytest.param(
        "asgi",
        "asgi",
        ("uvicorn", "app:application", "--port", "{port}"),
        id="asgi",
    ),
    pytest.param(
        "flask",
        "flask",
        ("flask", "--app", "app", "run", "--port", "{port}"),
        id="flask",
    ),
    pytest.param(
        "django",
        "django",
        (
            "waitress-serve",
            "--call",
            "--listen=127.0.0.1:{port}",
            "django.core.wsgi:get_wsgi_application",
        ),
        id="django",
    ),
    pytest.param(
        "django",
        "django",
        (
            "uvicorn",
            "--factory",
            "--lifespan",
            "off",
            "--port",
            "{port}",
            "django.core.asgi:get_asgi_application",
        ),
        id="django-asgi",
    ),
    pytest.param(
        "falcon",
        "falcon",
        ("waitress-serve", "--listen=127.0.0.1:{port}", "app:app"),
        id="falcon",
    ),
    pytest.param(
        "pyramid",
        "pyramid",
        ("waitress-serve", "--listen=127.0.0.1:{port}", "app:app"),
        id="pyramid",
    ),
    pytest.param(
        "tornado",
        "tornado",
        (sys.executable, "app.py", "{port}"),
        id="tornado",
    ),
    pytest.param(
        "starlette",
        "starlette",
        ("uvicorn", "app:app", "--port", "{port}"),
        id="starlette",
    ),
    pytest.param(
        "fastapi",
        "fastapi",
        ("fastapi", "run", "main.py", "--port", "{port}"),
        id="fastapi",
    ),
    pytest.param(
        "aiohttp_server",
        "aiohttp-server",
        (sys.executable, "app.py", "{port}"),
        id="aiohttp_server",
    ),
)

CLIENT_APPLICATIONS = (
    pytest.param("requests/client.py", "requests", id="requests"),
    pytest.param("httpx/client.py", "httpx", id="httpx"),
    pytest.param("httpx/async_client.py", "httpx", id="httpx-async"),
    pytest.param("httpx2/client.py", "httpx2", id="httpx2-sync"),
    pytest.param("httpx2/async_client.py", "httpx2", id="httpx2-async"),
    pytest.param("urllib/client.py", "urllib", id="urllib"),
    pytest.param("urllib3/client.py", "urllib3", id="urllib3"),
    pytest.param("aiohttp_client/client.py", "aiohttp-client", id="aiohttp_client"),
    pytest.param("tornado/client.py", "tornado", id="tornado"),
)


@pytest.fixture
def weaver_http() -> Iterator[tuple[WeaverLiveCheck, str]]:
    with WeaverLiveCheck(
        schema_version=SEMCONV_SCHEMA_VERSION,
        extra_args=["--otlp-http-port=0"],
    ) as live_check:
        # Weaver may finish logging the listeners just after its admin endpoint becomes ready.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            match = re.search(r"OTLP HTTP listener started on (127\.0\.0\.1:\d+)", live_check.stderr)
            if match is not None:
                yield live_check, f"http://{match[1]}"
                return
            time.sleep(0.05)
        raise RuntimeError(f"Weaver did not report its OTLP/HTTP address:\n{live_check.stderr}")


@pytest.mark.parametrize(
    ("directory", "instrumentation", "command"),
    SERVER_APPLICATIONS,
)
def test_http_server(
    directory: str,
    instrumentation: str,
    command: tuple[str, ...],
    free_tcp_port: int,
    weaver_http: tuple[WeaverLiveCheck, str],
) -> None:
    weaver, endpoint = weaver_http
    with InstrumentedServer(
        otlp_endpoint=endpoint,
        instrumentation=instrumentation,
        application_path=TESTS_PATH / directory,
        command=command,
        port=free_tcp_port,
    ) as server:
        exercise_server(server.port)

    assert_http_weaver_report(weaver.end(), "server", instrumentation, free_tcp_port)


@pytest.mark.parametrize(
    ("script", "instrumentation"),
    CLIENT_APPLICATIONS,
)
def test_http_client(
    script: str,
    instrumentation: str,
    free_tcp_port: int,
    weaver_http: tuple[WeaverLiveCheck, str],
) -> None:
    weaver, endpoint = weaver_http
    run_instrumented_client(
        otlp_endpoint=endpoint,
        instrumentation=instrumentation,
        script=TESTS_PATH / script,
        port=free_tcp_port,
    )

    assert_http_weaver_report(weaver.end(), "client", instrumentation, free_tcp_port)
