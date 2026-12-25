# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
import importlib.util
import os
import unittest
from unittest.mock import patch

import botocore.session
from botocore.awsrequest import AWSRequest
from moto import mock_aws  # pylint: disable=import-error

from opentelemetry import baggage, context
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.instrumentation.botocore import (
    AiobotocoreInstrumentor,
    BotocoreInstrumentor,
    _inject_trace_headers,
)
from opentelemetry.propagators.aws.aws_xray_propagator import (
    TRACE_HEADER_KEY,
    AwsXRayPropagator,
)
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import Span
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)

aiobotocore_installed = importlib.util.find_spec("aiobotocore") is not None

_LINEAGE = "Lineage=2:a87bd80c:1"
_LAMBDA_TRACE_HEADER = f"Root=1-11111111-111111111111111111111111;Parent=2222222222222222;Sampled=0;{_LINEAGE}"
_LAMBDA_ENV = {
    "AWS_LAMBDA_FUNCTION_NAME": "test-function",
    "_X_AMZN_TRACE_ID": _LAMBDA_TRACE_HEADER,
}


def _span_trace_header(span: Span) -> str:
    span_context = span.get_span_context()
    trace_id = f"{span_context.trace_id:032x}"
    return f"Root=1-{trace_id[:8]}-{trace_id[8:]};Parent={span_context.span_id:016x};Sampled=1"


def _span_traceparent(span: Span) -> str:
    span_context = span.get_span_context()
    return f"00-{span_context.trace_id:032x}-{span_context.span_id:016x}-{span_context.trace_flags:02x}"


def _to_str(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _new_request(trace_header: str | None = None) -> AWSRequest:
    request = AWSRequest(method="POST", url="https://sqs.us-east-1.amazonaws.com/")
    if trace_header is not None:
        request.headers[TRACE_HEADER_KEY] = trace_header
    return request


class TestInjectTraceHeaders(TestBase):
    def setUp(self):
        super().setUp()
        self.tracer = self.tracer_provider.get_tracer(__name__)
        self.propagator = CompositePropagator(
            [
                TraceContextTextMapPropagator(),
                W3CBaggagePropagator(),
                AwsXRayPropagator(),
            ]
        )
        # Run tests outside of AWS Lambda unless a test opts in
        env_patcher = patch.dict(os.environ)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop("AWS_LAMBDA_FUNCTION_NAME", None)
        os.environ.pop("_X_AMZN_TRACE_ID", None)

    def _inject(self, request: AWSRequest, times: int = 1) -> Span:
        with self.tracer.start_as_current_span("test") as span:
            for _ in range(times):
                _inject_trace_headers(self.propagator, request.headers)
        return span

    def _assert_single_trace_header(self, request: AWSRequest, expected: str):
        self.assertEqual(request.headers.get_all(TRACE_HEADER_KEY), [expected])

    def test_existing_header_with_lineage_is_merged(self):
        request = _new_request(_LAMBDA_TRACE_HEADER)
        span = self._inject(request)
        self._assert_single_trace_header(request, f"{_span_trace_header(span)};{_LINEAGE}")

    def test_existing_header_without_lineage_is_replaced(self):
        request = _new_request("Root=1-11111111-111111111111111111111111;Parent=2222222222222222;Sampled=0")
        span = self._inject(request)
        self._assert_single_trace_header(request, _span_trace_header(span))

    def test_unknown_fields_are_kept_in_order(self):
        request = _new_request(
            "Self=1-33333333-333333333333333333333333;Root=1-11111111-111111111111111111111111;Foo=bar"
        )
        span = self._inject(request)
        self._assert_single_trace_header(
            request,
            f"{_span_trace_header(span)};Self=1-33333333-333333333333333333333333;Foo=bar",
        )

    def test_existing_header_is_kept_without_active_span(self):
        request = _new_request(_LAMBDA_TRACE_HEADER)
        _inject_trace_headers(self.propagator, request.headers)
        self._assert_single_trace_header(request, _LAMBDA_TRACE_HEADER)
        self.assertNotIn("traceparent", request.headers)

    def test_baggage_is_injected_without_active_span(self):
        request = _new_request(_LAMBDA_TRACE_HEADER)
        token = context.attach(baggage.set_baggage("key", "value"))
        try:
            _inject_trace_headers(self.propagator, request.headers)
        finally:
            context.detach(token)
        self._assert_single_trace_header(request, _LAMBDA_TRACE_HEADER)
        self.assertEqual(request.headers.get_all("baggage"), ["key=value"])

    @patch.dict(os.environ, _LAMBDA_ENV)
    def test_lambda_environment_is_used_when_header_is_absent(self):
        request = _new_request()
        span = self._inject(request)
        self._assert_single_trace_header(request, f"{_span_trace_header(span)};{_LINEAGE}")

    @patch.dict(os.environ, {"_X_AMZN_TRACE_ID": _LAMBDA_TRACE_HEADER})
    def test_trace_id_environment_is_ignored_outside_lambda(self):
        request = _new_request()
        span = self._inject(request)
        self._assert_single_trace_header(request, _span_trace_header(span))

    @patch.dict(os.environ, _LAMBDA_ENV)
    def test_existing_header_takes_precedence_over_lambda_environment(self):
        request = _new_request("Root=1-11111111-111111111111111111111111;Lineage=5:11111111:2")
        span = self._inject(request)
        self._assert_single_trace_header(request, f"{_span_trace_header(span)};Lineage=5:11111111:2")

    def test_repeated_injection_is_idempotent(self):
        request = _new_request(_LAMBDA_TRACE_HEADER)
        span = self._inject(request, times=2)
        self._assert_single_trace_header(request, f"{_span_trace_header(span)};{_LINEAGE}")
        self.assertEqual(request.headers.get_all("traceparent"), [_span_traceparent(span)])

    def test_each_propagated_header_is_set_once(self):
        request = _new_request(_LAMBDA_TRACE_HEADER)
        request.headers["traceparent"] = "00-11111111111111111111111111111111-2222222222222222-00"
        request.headers["baggage"] = "stale=value"
        token = context.attach(baggage.set_baggage("key", "value"))
        try:
            span = self._inject(request)
        finally:
            context.detach(token)
        self.assertEqual(request.headers.get_all("traceparent"), [_span_traceparent(span)])
        self.assertEqual(request.headers.get_all("baggage"), ["key=value"])
        self._assert_single_trace_header(request, f"{_span_trace_header(span)};{_LINEAGE}")


class TestBotocoreTraceHeader(TestBase):
    def setUp(self):
        super().setUp()
        BotocoreInstrumentor().instrument()
        self.session = botocore.session.get_session()
        self.session.set_credentials(access_key="access-key", secret_key="secret-key")
        env_patcher = patch.dict(os.environ, _LAMBDA_ENV)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def tearDown(self):
        super().tearDown()
        BotocoreInstrumentor().uninstrument()

    def _list_queues_trace_headers(self) -> tuple[list[str], str]:
        """Return the str X-Amzn-Trace-Id values of the request and the value
        of the prepared request that is sent."""
        captured = []
        original_prepare = AWSRequest.prepare

        def prepare(request):
            # botocore encodes str headers to bytes in place before preparing
            # the request, which appends a bytes copy of each str value
            values = [value for value in request.headers.get_all(TRACE_HEADER_KEY, []) if isinstance(value, str)]
            prepared = original_prepare(request)
            captured.append((values, _to_str(prepared.headers[TRACE_HEADER_KEY])))
            return prepared

        sqs = self.session.create_client("sqs", region_name="us-west-2")
        with patch.object(AWSRequest, "prepare", autospec=True, side_effect=prepare):
            sqs.list_queues()
        # The last prepare call is the one made by Endpoint.prepare_request
        return captured[-1]

    def _assert_span_trace_header(self, trace_headers: tuple[list[str], str]):
        (span,) = self.memory_exporter.get_finished_spans()
        expected = f"{_span_trace_header(span)};{_LINEAGE}"
        self.assertEqual(trace_headers, ([expected], expected))

    @mock_aws
    def test_lambda_trace_header_is_merged(self):
        trace_headers = self._list_queues_trace_headers()
        self._assert_span_trace_header(trace_headers)

    @unittest.skipIf(not aiobotocore_installed, "aiobotocore is not installed")
    @mock_aws
    def test_botocore_and_aiobotocore_instrumented_inject_single_header(self):
        # Both instrumentors wrap botocore.endpoint.Endpoint.prepare_request
        AiobotocoreInstrumentor().instrument()
        try:
            trace_headers = self._list_queues_trace_headers()
        finally:
            AiobotocoreInstrumentor().uninstrument()
        self._assert_span_trace_header(trace_headers)
