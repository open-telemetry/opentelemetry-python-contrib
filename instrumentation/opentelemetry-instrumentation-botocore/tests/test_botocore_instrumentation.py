# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
import json
import os
from importlib.metadata import EntryPoint
from unittest.mock import ANY, Mock, call, patch
from urllib.parse import urlparse

import botocore.session
from botocore.exceptions import ClientError, ParamValidationError
from botocore.stub import Stubber
from moto import mock_aws  # pylint: disable=import-error

from opentelemetry import trace as trace_api
from opentelemetry.instrumentation.auto_instrumentation import (
    _load_instrumentors,
)
from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
from opentelemetry.instrumentation.utils import (
    suppress_http_instrumentation,
    suppress_instrumentation,
)
from opentelemetry.propagate import get_global_textmap, set_global_textmap
from opentelemetry.propagators.aws.aws_xray_propagator import TRACE_HEADER_KEY
from opentelemetry.semconv._incubating.attributes import rpc_attributes
from opentelemetry.semconv._incubating.attributes.cloud_attributes import (
    CLOUD_REGION,
)
from opentelemetry.semconv._incubating.attributes.exception_attributes import (
    EXCEPTION_MESSAGE,
    EXCEPTION_STACKTRACE,
    EXCEPTION_TYPE,
)
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_STATUS_CODE,
)
from opentelemetry.semconv._incubating.attributes.server_attributes import (
    SERVER_ADDRESS,
    SERVER_PORT,
)
from opentelemetry.test.mock_textmap import MockTextMapPropagator
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace.span import format_span_id, format_trace_id

_REQUEST_ID_REGEX_MATCH = r"[A-Za-z0-9]{52}"


# pylint:disable=too-many-public-methods
class TestBotocoreInstrumentor(TestBase):
    """Botocore integration testsuite"""

    def setUp(self):
        super().setUp()
        BotocoreInstrumentor().instrument()

        self.session = botocore.session.get_session()
        self.session.set_credentials(access_key="access-key", secret_key="secret-key")
        self.region = "us-west-2"

    def tearDown(self):
        super().tearDown()
        BotocoreInstrumentor().uninstrument()

    def _make_client(self, service: str):
        return self.session.create_client(service, region_name=self.region)

    def _default_span_attributes(self, service: str, operation: str):
        return {
            rpc_attributes.RPC_SYSTEM: "aws-api",
            rpc_attributes.RPC_SERVICE: service,
            rpc_attributes.RPC_METHOD: operation,
            CLOUD_REGION: self.region,
            "retry_attempts": 0,
            HTTP_STATUS_CODE: 200,
            # Some services like IAM or STS have a global endpoint and exclude specified region.
            SERVER_ADDRESS: f"{service.lower()}.{'' if self.region == 'aws-global' else self.region + '.'}amazonaws.com",
            SERVER_PORT: 443,
        }

    def assert_only_span(self):
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(1, len(spans))
        return spans[0]

    def assert_span(
        self,
        service: str,
        operation: str,
        request_id=None,
        attributes=None,
    ):
        span = self.assert_only_span()
        expected = self._default_span_attributes(service, operation)
        if attributes:
            expected.update(attributes)

        span_attributes_request_id = "aws.request_id"
        if request_id is _REQUEST_ID_REGEX_MATCH:
            actual_request_id = span.attributes[span_attributes_request_id]
            self.assertRegex(actual_request_id, _REQUEST_ID_REGEX_MATCH)
            expected[span_attributes_request_id] = actual_request_id
        elif request_id is not None:
            expected[span_attributes_request_id] = request_id

        self.assertSpanHasAttributes(span, expected)
        self.assertEqual(f"{service}.{operation}", span.name)
        return span

    @mock_aws
    def test_traced_client(self):
        ec2 = self._make_client("ec2")

        ec2.describe_instances()

        request_id = "fdcdcab1-ae5c-489e-9c33-4637c5dda355"
        self.assert_span("EC2", "DescribeInstances", request_id=request_id)

    @mock_aws
    def test_no_op_tracer_provider_ec2(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        ec2 = self._make_client("ec2")
        ec2.describe_instances()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_not_recording(self):
        mock_tracer = Mock()
        mock_span = Mock()
        mock_span.is_recording.return_value = False
        mock_tracer.start_span.return_value = mock_span
        with patch("opentelemetry.trace.get_tracer") as tracer:
            tracer.return_value = mock_tracer
            ec2 = self._make_client("ec2")
            ec2.describe_instances()
            self.assertFalse(mock_span.is_recording())
            self.assertTrue(mock_span.is_recording.called)
            self.assertFalse(mock_span.set_attribute.called)
            self.assertFalse(mock_span.set_status.called)

    @mock_aws
    def test_exception(self):
        s3 = self._make_client("s3")

        with self.assertRaises(ParamValidationError):
            s3.list_objects(bucket="mybucket")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(1, len(spans))
        span = spans[0]

        expected = self._default_span_attributes("S3", "ListObjects")
        expected.pop(HTTP_STATUS_CODE)
        expected.pop("retry_attempts")
        self.assertEqual(expected, span.attributes)
        self.assertIs(span.status.status_code, trace_api.StatusCode.ERROR)

        self.assertEqual(1, len(span.events))
        event = span.events[0]
        self.assertIn(EXCEPTION_STACKTRACE, event.attributes)
        self.assertIn(EXCEPTION_TYPE, event.attributes)
        self.assertIn(EXCEPTION_MESSAGE, event.attributes)

    @mock_aws
    def test_client_error_with_http_error_status(self):
        """ClientError with HTTP 4xx sets span status to ERROR."""
        s3 = self._make_client("s3")

        with self.assertRaises(ClientError):
            s3.get_object(Bucket="non-existent-bucket", Key="non-existent-key")

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(1, len(spans))
        span = spans[0]
        self.assertIs(span.status.status_code, trace_api.StatusCode.ERROR)

    @mock_aws
    def test_client_error_304_not_modified(self):
        """S3 IfNoneMatch returning 304 leaves span status as UNSET."""
        s3 = self._make_client("s3")
        s3.create_bucket(
            Bucket="test-bucket",
            CreateBucketConfiguration={"LocationConstraint": self.region},
        )
        etag = s3.put_object(Bucket="test-bucket", Key="key", Body=b"data")["ETag"]

        with self.assertRaises(ClientError):
            s3.get_object(Bucket="test-bucket", Key="key", IfNoneMatch=etag)

        spans = self.memory_exporter.get_finished_spans()
        # Filter to the GetObject span
        get_spans = [s for s in spans if s.name == "S3.GetObject"]
        self.assertEqual(1, len(get_spans))
        self.assertIs(get_spans[0].status.status_code, trace_api.StatusCode.UNSET)

    @mock_aws
    def test_s3_client(self):
        s3 = self._make_client("s3")

        s3.list_buckets()
        self.assert_span("S3", "ListBuckets")

    @mock_aws
    def test_no_op_tracer_provider_s3(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        s3 = self._make_client("s3")
        s3.list_buckets()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_s3_put(self):
        s3 = self._make_client("s3")

        location = {"LocationConstraint": "us-west-2"}
        s3.create_bucket(Bucket="mybucket", CreateBucketConfiguration=location)
        self.assert_span("S3", "CreateBucket", request_id=_REQUEST_ID_REGEX_MATCH)
        self.memory_exporter.clear()

        s3.put_object(Key="foo", Bucket="mybucket", Body=b"bar")
        self.assert_span("S3", "PutObject", request_id=_REQUEST_ID_REGEX_MATCH)
        self.memory_exporter.clear()

        s3.get_object(Bucket="mybucket", Key="foo")
        self.assert_span("S3", "GetObject", request_id=_REQUEST_ID_REGEX_MATCH)

    @mock_aws
    def test_sqs_client(self):
        sqs = self._make_client("sqs")

        sqs.list_queues()

        self.assert_span("SQS", "ListQueues", request_id=_REQUEST_ID_REGEX_MATCH)

    @mock_aws
    def test_no_op_tracer_provider_sqs(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        sqs = self._make_client("sqs")
        sqs.list_queues()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_sqs_send_message(self):
        sqs = self._make_client("sqs")
        test_queue_name = "test_queue_name"

        response = sqs.create_queue(QueueName=test_queue_name)
        self.assert_span("SQS", "CreateQueue", request_id=_REQUEST_ID_REGEX_MATCH)
        self.memory_exporter.clear()

        queue_url = response["QueueUrl"]
        sqs.send_message(QueueUrl=queue_url, MessageBody="Test SQS MESSAGE!")

        self.assert_span(
            "SQS",
            "SendMessage",
            request_id=_REQUEST_ID_REGEX_MATCH,
            attributes={"aws.queue_url": queue_url},
        )

    @mock_aws
    def test_kinesis_client(self):
        kinesis = self._make_client("kinesis")

        kinesis.list_streams()
        self.assert_span("Kinesis", "ListStreams")

    @mock_aws
    def test_no_op_tracer_provider_kinesis(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        kinesis = self._make_client("kinesis")
        kinesis.list_streams()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_unpatch(self):
        kinesis = self._make_client("kinesis")

        BotocoreInstrumentor().uninstrument()

        kinesis.list_streams()
        self.assertEqual(0, len(self.memory_exporter.get_finished_spans()))

    @mock_aws
    def test_no_op_tracer_provider_kms(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        kms = self._make_client("kms")
        kms.list_keys(Limit=21)

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_uninstrument_does_not_inject_headers(self):
        headers = {}

        def intercept_headers(**kwargs):
            headers.update(kwargs["request"].headers)

        ec2 = self._make_client("ec2")

        BotocoreInstrumentor().uninstrument()

        ec2.meta.events.register_first("before-send.ec2.DescribeInstances", intercept_headers)
        with self.tracer_provider.get_tracer("test").start_span("parent"):
            ec2.describe_instances()

        self.assertNotIn(TRACE_HEADER_KEY, headers)

    @mock_aws
    def test_double_patch(self):
        sqs = self._make_client("sqs")

        BotocoreInstrumentor().instrument()
        BotocoreInstrumentor().instrument()

        sqs.list_queues()
        self.assert_span("SQS", "ListQueues", request_id=_REQUEST_ID_REGEX_MATCH)

    @mock_aws
    def test_kms_client(self):
        kms = self._make_client("kms")

        kms.list_keys(Limit=21)

        span = self.assert_only_span()
        expected = self._default_span_attributes("KMS", "ListKeys")
        expected["aws.request_id"] = ANY
        # check for exact attribute set to make sure not to leak any kms secrets
        self.assertEqual(expected, dict(span.attributes))

    @mock_aws
    def test_sts_client(self):
        sts = self._make_client("sts")

        sts.get_caller_identity()

        span = self.assert_only_span()
        expected = self._default_span_attributes("STS", "GetCallerIdentity")
        expected["aws.request_id"] = ANY
        expected[SERVER_ADDRESS] = urlparse(sts.meta.endpoint_url).hostname
        # check for exact attribute set to make sure not to leak any sts secrets
        self.assertEqual(expected, dict(span.attributes))

    @mock_aws
    def test_no_op_tracer_provider_sts(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        sts = self._make_client("sts")
        sts.get_caller_identity()

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_propagator_injects_into_request(self):
        headers = {}
        previous_propagator = get_global_textmap()

        def check_headers(**kwargs):
            nonlocal headers
            headers = kwargs["request"].headers

        try:
            set_global_textmap(MockTextMapPropagator())

            ec2 = self._make_client("ec2")
            ec2.meta.events.register_first("before-send.ec2.DescribeInstances", check_headers)
            ec2.describe_instances()

            request_id = "fdcdcab1-ae5c-489e-9c33-4637c5dda355"
            span = self.assert_span("EC2", "DescribeInstances", request_id=request_id)

            # only x-ray propagation is used in HTTP requests
            self.assertIn(TRACE_HEADER_KEY, headers)
            xray_context = headers[TRACE_HEADER_KEY]
            formated_trace_id = format_trace_id(span.get_span_context().trace_id)
            formated_trace_id = formated_trace_id[:8] + "-" + formated_trace_id[8:]

            self.assertEqual(
                xray_context.lower(),
                f"root=1-{formated_trace_id};parent={format_span_id(span.get_span_context().span_id)};sampled=1".lower(),
            )
        finally:
            set_global_textmap(previous_propagator)

    @mock_aws
    def test_no_op_tracer_provider_xray(self):
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(tracer_provider=trace_api.NoOpTracerProvider())

        xray_client = self._make_client("xray")
        xray_client.put_trace_segments(TraceSegmentDocuments=["str1"])

        spans_list = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans_list), 0)

    @mock_aws
    def test_override_xray_propagator_injects_into_request(self):
        headers = {}

        def check_headers(**kwargs):
            nonlocal headers
            headers = kwargs["request"].headers

        BotocoreInstrumentor().instrument()

        ec2 = self._make_client("ec2")
        ec2.meta.events.register_first("before-send.ec2.DescribeInstances", check_headers)
        ec2.describe_instances()

        self.assertNotIn(MockTextMapPropagator.TRACE_ID_KEY, headers)
        self.assertNotIn(MockTextMapPropagator.SPAN_ID_KEY, headers)

    @mock_aws
    def test_suppress_instrumentation_xray_client(self):
        xray_client = self._make_client("xray")
        with suppress_instrumentation():
            xray_client.put_trace_segments(TraceSegmentDocuments=["str1"])
            xray_client.put_trace_segments(TraceSegmentDocuments=["str2"])
        self.assertEqual(0, len(self.get_finished_spans()))

    @mock_aws
    def test_suppress_http_instrumentation_xray_client(self):
        xray_client = self._make_client("xray")
        with suppress_http_instrumentation():
            xray_client.put_trace_segments(TraceSegmentDocuments=["str1"])
            xray_client.put_trace_segments(TraceSegmentDocuments=["str2"])
        self.assertEqual(2, len(self.get_finished_spans()))

    @mock_aws
    def test_request_hook(self):
        request_hook_service_attribute_name = "request_hook.service_name"
        request_hook_operation_attribute_name = "request_hook.operation_name"
        request_hook_api_params_attribute_name = "request_hook.api_params"

        def request_hook(span, service_name, operation_name, api_params):
            hook_attributes = {
                request_hook_service_attribute_name: service_name,
                request_hook_operation_attribute_name: operation_name,
                request_hook_api_params_attribute_name: json.dumps(api_params),
            }

            span.set_attributes(hook_attributes)

        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(request_hook=request_hook)

        s3 = self._make_client("s3")

        params = {
            "Bucket": "mybucket",
            "CreateBucketConfiguration": {"LocationConstraint": "us-west-2"},
        }
        s3.create_bucket(**params)
        self.assert_span(
            "S3",
            "CreateBucket",
            attributes={
                request_hook_service_attribute_name: "s3",
                request_hook_operation_attribute_name: "CreateBucket",
                request_hook_api_params_attribute_name: json.dumps(params),
            },
        )

    @mock_aws
    def test_hook_failures_do_not_break_requests(self) -> None:
        request_hook = Mock(spec=[], side_effect=RuntimeError("request hook failed"))
        response_hook = Mock(spec=[], side_effect=RuntimeError("response hook failed"))
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(request_hook=request_hook, response_hook=response_hook)

        with self.assertLogs("opentelemetry.instrumentation.botocore.utils", level="ERROR") as logs:
            result = self._make_client("s3").list_buckets()

        self.assertEqual(result["Buckets"], [])
        request_hook.assert_called_once()
        response_hook.assert_called_once()
        self.assertEqual(len(logs.records), 2)
        span = self.assert_only_span()
        self.assertEqual(span.status.status_code, trace_api.StatusCode.UNSET)

    def test_response_hook_failure_preserves_client_error(self) -> None:
        response_hook = Mock(spec=[], side_effect=RuntimeError("response hook failed"))
        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(response_hook=response_hook)
        client = self._make_client("s3")
        with Stubber(client) as stubber:
            stubber.add_client_error("list_buckets", service_error_code="AccessDenied", http_status_code=403)
            with self.assertLogs("opentelemetry.instrumentation.botocore.utils", level="ERROR"):
                with self.assertRaises(ClientError) as raised:
                    client.list_buckets()

        self.assertEqual(raised.exception.response["Error"]["Code"], "AccessDenied")
        response_hook.assert_called_once()

    @mock_aws
    def test_response_hook(self):
        response_hook_service_attribute_name = "request_hook.service_name"
        response_hook_operation_attribute_name = "response_hook.operation_name"
        response_hook_result_attribute_name = "response_hook.result"

        def response_hook(span, service_name, operation_name, result):
            hook_attributes = {
                response_hook_service_attribute_name: service_name,
                response_hook_operation_attribute_name: operation_name,
                response_hook_result_attribute_name: len(result["Buckets"]),
            }
            span.set_attributes(hook_attributes)

        BotocoreInstrumentor().uninstrument()
        BotocoreInstrumentor().instrument(response_hook=response_hook)

        s3 = self._make_client("s3")
        s3.list_buckets()
        self.assert_span(
            "S3",
            "ListBuckets",
            attributes={
                response_hook_service_attribute_name: "s3",
                response_hook_operation_attribute_name: "ListBuckets",
                response_hook_result_attribute_name: 0,
            },
        )

    @mock_aws
    def test_server_attributes(self):
        # Test regional endpoint
        ec2 = self._make_client("ec2")
        ec2.describe_instances()
        self.assert_span(
            "EC2",
            "DescribeInstances",
            attributes={
                SERVER_ADDRESS: f"ec2.{self.region}.amazonaws.com",
                SERVER_PORT: 443,
            },
        )
        self.memory_exporter.clear()

        # Test global endpoint
        iam_global = self._make_client("iam")
        iam_global.list_users()
        self.assert_span(
            "IAM",
            "ListUsers",
            attributes={
                SERVER_ADDRESS: "iam.amazonaws.com",
                SERVER_PORT: 443,
                CLOUD_REGION: "aws-global",
            },
        )

    @mock_aws
    def test_server_attributes_with_custom_endpoint(self):
        with patch.dict(
            os.environ,
            {"MOTO_S3_CUSTOM_ENDPOINTS": "https://proxy.amazon.org:2025"},
        ):
            s3 = self.session.create_client(
                "s3",
                region_name=self.region,
                endpoint_url="https://proxy.amazon.org:2025",
            )

            s3.list_buckets()

            self.assert_span(
                "S3",
                "ListBuckets",
                attributes={
                    SERVER_ADDRESS: "proxy.amazon.org",
                    SERVER_PORT: 2025,
                },
            )

    @patch("opentelemetry.instrumentation.auto_instrumentation._load.get_dist_dependency_conflicts")
    @patch("opentelemetry.instrumentation.auto_instrumentation._load._logger")
    def test_instruments_with_botocore_installed(self, mock_logger, mock_dep):
        def _load_instrumentor(ep: EntryPoint, **kwargs):
            # simulate aiobotocore not being present
            if ep.name == "aiobotocore":
                raise ModuleNotFoundError("aiobotocore")

        mock_distro = Mock()
        mock_dep.return_value = None
        mock_distro.load_instrumentor.side_effect = _load_instrumentor
        _load_instrumentors(mock_distro)
        eps = [c[0][0].name for c in mock_distro.load_instrumentor.call_args_list]
        self.assertIn("botocore", eps)
        mock_logger.debug.assert_has_calls(
            [
                call("Instrumented %s", "botocore"),
                call(
                    "Skipping instrumentation %s: %s",
                    "aiobotocore",
                    "aiobotocore",
                ),
            ],
            any_order=True,
        )
