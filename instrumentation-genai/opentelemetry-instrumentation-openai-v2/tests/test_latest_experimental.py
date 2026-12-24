# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import importlib.metadata
import logging

import pytest
from openai.resources.chat.completions import Completions
from wrapt import FunctionWrapper, wrap_function_wrapper

from opentelemetry.instrumentation import openai_v2
from opentelemetry.instrumentation._semconv import OTEL_SEMCONV_STABILITY_OPT_IN
from opentelemetry.instrumentation.openai_v2 import OpenAIInstrumentor
from opentelemetry.instrumentation.utils import unwrap

from .test_utils import not_wrapped


@pytest.fixture(name="latest_experimental")
def fixture_latest_experimental(monkeypatch: pytest.MonkeyPatch, reset_instrumentors: None) -> None:
    monkeypatch.setenv(OTEL_SEMCONV_STABILITY_OPT_IN, "gen_ai_latest_experimental")


def test_latest_experimental_disables_instrumentation(latest_experimental, tracer_provider, caplog):
    caplog.set_level(logging.WARNING, logger=openai_v2.__name__)

    instrumentor = OpenAIInstrumentor()
    instrumentor.instrument(tracer_provider=tracer_provider)

    assert not_wrapped()
    assert "opentelemetry-instrumentation-genai-openai" in caplog.text

    instrumentor.uninstrument()
    assert not instrumentor.is_instrumented_by_opentelemetry


@pytest.fixture(name="genai_openai_installed")
def fixture_genai_openai_installed(monkeypatch: pytest.MonkeyPatch, reset_instrumentors: None) -> None:
    original_version = importlib.metadata.version

    def fake_version(distribution_name: str) -> str:
        if distribution_name == "opentelemetry-instrumentation-genai-openai":
            return "1.3b0"
        return original_version(distribution_name)

    monkeypatch.setattr(importlib.metadata, "version", fake_version)


def test_genai_openai_installed_disables_instrumentation(genai_openai_installed, tracer_provider, caplog):
    caplog.set_level(logging.WARNING, logger=openai_v2.__name__)

    instrumentor = OpenAIInstrumentor()
    instrumentor.instrument(tracer_provider=tracer_provider)

    assert not_wrapped()
    assert "opentelemetry-instrumentation-genai-openai is installed" in caplog.text

    instrumentor.uninstrument()
    assert not instrumentor.is_instrumented_by_opentelemetry


def test_uninstrument_preserves_other_wrappers_when_disabled(genai_openai_installed, tracer_provider):
    def external_wrapper(wrapped, instance, args, kwargs):
        return wrapped(*args, **kwargs)

    wrap_function_wrapper("openai.resources.chat.completions", "Completions.create", external_wrapper)
    try:
        instrumentor = OpenAIInstrumentor()
        instrumentor.instrument(tracer_provider=tracer_provider)
        instrumentor.uninstrument()

        attr = Completions.__dict__["create"]
        assert isinstance(attr, FunctionWrapper)
        assert attr._self_wrapper is external_wrapper
    finally:
        unwrap(Completions, "create")
