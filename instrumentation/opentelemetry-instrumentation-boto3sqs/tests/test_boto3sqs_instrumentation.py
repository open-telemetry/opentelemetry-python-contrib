# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

# pylint: disable=no-name-in-module

from contextlib import contextmanager
from typing import Any
from unittest import TestCase, mock

import boto3
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ParamValidationError
from wrapt import BoundFunctionWrapper

from opentelemetry.instrumentation.boto3sqs import (
    Boto3SQSGetter,
    Boto3SQSInstrumentor,
    Boto3SQSSetter,
)
from opentelemetry.instrumentation.utils import (
    is_http_instrumentation_enabled,
    is_instrumentation_enabled,
    suppress_instrumentation,
)
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv.trace import (
    MessagingDestinationKindValues,
    MessagingOperationValues,
    SpanAttributes,
)
from opentelemetry.test.samplertestutil import CapturingSampler
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind, StatusCode, TraceFlags
from opentelemetry.trace.span import Span, format_span_id, format_trace_id


def _make_sqs_client(*, session=False):
    return (boto3.Session() if session else boto3).client(
        "sqs",
        region_name="us-east-1",
        aws_access_key_id="dummy",
        aws_secret_access_key="dummy",
    )


def _make_sqs_resource(*, session=False):
    return (boto3.Session() if session else boto3).resource(
        "sqs",
        region_name="us-east-1",
        aws_access_key_id="dummy",
        aws_secret_access_key="dummy",
    )


class TestBoto3SQSInstrumentor(TestCase):
    def _assert_instrumented(self, client):
        self.assertIsInstance(client.send_message, BoundFunctionWrapper)
        self.assertIsInstance(client.send_message_batch, BoundFunctionWrapper)
        self.assertIsInstance(client.receive_message, BoundFunctionWrapper)
        self.assertIsInstance(client.delete_message, BoundFunctionWrapper)
        self.assertIsInstance(client.delete_message_batch, BoundFunctionWrapper)

    def _assert_uninstrumented(self, client):
        self.assertNotIsInstance(client.send_message, BoundFunctionWrapper)
        self.assertNotIsInstance(client.send_message_batch, BoundFunctionWrapper)
        self.assertNotIsInstance(client.receive_message, BoundFunctionWrapper)
        self.assertNotIsInstance(client.delete_message, BoundFunctionWrapper)
        self.assertNotIsInstance(client.delete_message_batch, BoundFunctionWrapper)

    @staticmethod
    @contextmanager
    def _active_instrumentor():
        Boto3SQSInstrumentor().instrument()
        try:
            yield
        finally:
            Boto3SQSInstrumentor().uninstrument()

    def test_instrument_api_before_client_init(self) -> None:
        for session in (False, True):
            with self._active_instrumentor():
                client = _make_sqs_client(session=session)
                self._assert_instrumented(client)
            self._assert_uninstrumented(client)

    def test_instrument_api_after_client_init(self) -> None:
        for session in (False, True):
            client = _make_sqs_client(session=session)
            with self._active_instrumentor():
                self._assert_instrumented(client)
            self._assert_uninstrumented(client)

    def test_instrument_multiple_clients(self):
        for session in (False, True):
            with self._active_instrumentor():
                self._assert_instrumented(_make_sqs_client(session=session))
                self._assert_instrumented(_make_sqs_client(session=session))

    def test_instrument_api_before_resource_init(self) -> None:
        for session in (False, True):
            with self._active_instrumentor():
                sqs = _make_sqs_resource(session=session)
                self._assert_instrumented(sqs.meta.client)
            self._assert_uninstrumented(sqs.meta.client)

    def test_instrument_api_after_resource_init(self) -> None:
        for session in (False, True):
            sqs = _make_sqs_resource(session=session)
            with self._active_instrumentor():
                self._assert_instrumented(sqs.meta.client)
            self._assert_uninstrumented(sqs.meta.client)

    def test_instrument_multiple_resources(self):
        for session in (False, True):
            with self._active_instrumentor():
                self._assert_instrumented(_make_sqs_resource(session=session).meta.client)
                self._assert_instrumented(_make_sqs_resource(session=session).meta.client)


class TestBoto3SQSSuppression(TestBase):
    def setUp(self):
        super().setUp()
        self._queue_url = "https://sqs.us-east-1.amazonaws.com/123456789012/test-queue"
        Boto3SQSInstrumentor().instrument()
        self._client = _make_sqs_client()

    def tearDown(self):
        super().tearDown()
        if Boto3SQSInstrumentor().is_instrumented_by_opentelemetry:
            Boto3SQSInstrumentor().uninstrument()

    @staticmethod
    def _record_make_request(
        parsed_response: dict[str, Any] | None = None,
        *,
        error: Exception | None = None,
    ) -> tuple[Any, list[tuple[str, bool, bool]]]:
        recorded: list[tuple[str, bool, bool]] = []

        def _fake_make_request(_self, operation_model, _request_dict):
            recorded.append(
                (
                    operation_model.name,
                    is_instrumentation_enabled(),
                    is_http_instrumentation_enabled(),
                )
            )
            if error is not None:
                raise error
            return (AWSResponse("http://mock", 200, {}, b""), parsed_response or {})

        return _fake_make_request, recorded

    def test_suppresses_downstream_instrumentation_for_traced_operations(self) -> None:
        fake_send, recorded_send = self._record_make_request({"MessageId": "m-1"})
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_send):
            self._client.send_message(QueueUrl=self._queue_url, MessageBody="hello")
        self.assertEqual(recorded_send, [("SendMessage", False, False)])
        self.assertTrue(is_instrumentation_enabled())
        self.assertTrue(is_http_instrumentation_enabled())

        fake_batch, recorded_batch = self._record_make_request(
            {"Successful": [{"Id": "1", "MessageId": "m-1"}], "Failed": []}
        )
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_batch):
            self._client.send_message_batch(
                QueueUrl=self._queue_url,
                Entries=[{"Id": "1", "MessageBody": "hello"}],
            )
        self.assertEqual(recorded_batch, [("SendMessageBatch", False, False)])
        self.assertTrue(is_instrumentation_enabled())
        self.assertTrue(is_http_instrumentation_enabled())

        fake_recv, recorded_recv = self._record_make_request(
            {"Messages": [{"MessageId": "m-1", "ReceiptHandle": "rh-1", "Body": "hello"}]}
        )
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_recv):
            resp = self._client.receive_message(QueueUrl=self._queue_url)
        self.assertEqual(recorded_recv, [("ReceiveMessage", False, False)])
        self.assertTrue(is_instrumentation_enabled())
        self.assertTrue(is_http_instrumentation_enabled())

        for msg in resp["Messages"]:
            self.assertEqual(msg["MessageId"], "m-1")
        fake_del, recorded_del = self._record_make_request({})
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_del):
            self._client.delete_message(QueueUrl=self._queue_url, ReceiptHandle="rh-1")
        self.assertEqual(recorded_del, [("DeleteMessage", True, True)])

        spans = self.get_finished_spans()
        self.assertEqual(
            [span.name for span in spans],
            ["test-queue send", "test-queue send", "test-queue receive", "test-queue process"],
        )

    def test_does_not_suppress_delete_message_batch(self) -> None:
        fake_del_batch, recorded_del_batch = self._record_make_request({"Successful": [], "Failed": []})
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_del_batch):
            self._client.delete_message_batch(
                QueueUrl=self._queue_url,
                Entries=[{"Id": "1", "ReceiptHandle": "rh-1"}],
            )
        self.assertEqual(recorded_del_batch, [("DeleteMessageBatch", True, True)])
        self.assertEqual(len(self.get_finished_spans()), 0)

    def test_downstream_suppression_restored_on_error(self) -> None:
        fake_err, recorded = self._record_make_request(error=RuntimeError("boom"))
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_err):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self._client.send_message(QueueUrl=self._queue_url, MessageBody="hello")
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self._client.receive_message(QueueUrl=self._queue_url)
        self.assertEqual(
            recorded,
            [("SendMessage", False, False), ("ReceiveMessage", False, False)],
        )
        self.assertTrue(is_instrumentation_enabled())
        self.assertTrue(is_http_instrumentation_enabled())

    def test_receive_message_respects_suppress_instrumentation(self) -> None:
        fake_recv, recorded_recv = self._record_make_request(
            {"Messages": [{"MessageId": "m-1", "ReceiptHandle": "rh-1", "Body": "hello"}]}
        )
        with mock.patch("botocore.endpoint.Endpoint.make_request", fake_recv):
            with suppress_instrumentation():
                resp = self._client.receive_message(QueueUrl=self._queue_url)
        self.assertEqual(recorded_recv, [("ReceiveMessage", False, False)])
        self.assertEqual(len(resp["Messages"]), 1)
        self.assertEqual(len(self.get_finished_spans()), 0)


class TestBoto3SQSGetter(TestCase):
    def setUp(self) -> None:
        self.getter = Boto3SQSGetter()

    def test_get_none(self) -> None:
        carrier = {}
        value = self.getter.get(carrier, "test")
        self.assertIsNone(value)

    def test_get_value(self) -> None:
        key = "test"
        value = "value"
        carrier = {key: {"StringValue": value, "DataType": "String"}}
        val = self.getter.get(carrier, key)
        self.assertEqual(val, [value])

    def test_keys(self):
        carrier = {
            "test1": {"StringValue": "value1", "DataType": "String"},
            "test2": {"StringValue": "value2", "DataType": "String"},
        }
        keys = self.getter.keys(carrier)
        self.assertEqual(keys, list(carrier.keys()))

    def test_keys_empty(self):
        keys = self.getter.keys({})
        self.assertEqual(keys, [])


class TestBoto3SQSSetter(TestCase):
    def setUp(self) -> None:
        self.setter = Boto3SQSSetter()

    def test_simple(self):
        original_key = "SomeHeader"
        original_value = {"NumberValue": 1, "DataType": "Number"}
        carrier = {original_key: original_value.copy()}
        key = "test"
        value = "value"
        self.setter.set(carrier, key, value)
        # Ensure the original value is not harmed
        for dict_key, dict_val in carrier[original_key].items():
            self.assertEqual(original_value[dict_key], dict_val)
        # Ensure the new key is added well
        self.assertEqual(carrier[key]["StringValue"], value)


class TestBoto3SQSInstrumentation(TestBase):
    def setUp(self):
        super().setUp()
        self._reset_instrumentor()
        Boto3SQSInstrumentor().instrument()

        self._client = _make_sqs_client()
        self._queue_name = "MyQueue"
        self._queue_url = f"https://sqs.us-east-1.amazonaws.com/123456789012/{self._queue_name}"

    def tearDown(self):
        super().tearDown()
        Boto3SQSInstrumentor().uninstrument()
        self._reset_instrumentor()

    @staticmethod
    def _reset_instrumentor():
        Boto3SQSInstrumentor.received_messages_spans.clear()
        Boto3SQSInstrumentor.current_span_related_to_token = None
        Boto3SQSInstrumentor.current_context_token = None

    @staticmethod
    def _make_aws_response_func(response):
        def _response_func(*args, **kwargs):
            return AWSResponse("http://127.0.0.1", 200, {}, "{}"), response

        return _response_func

    @contextmanager
    def _mocked_endpoint(self, response):
        response_func = self._make_aws_response_func(response)
        with mock.patch("botocore.endpoint.Endpoint.make_request", new=response_func):
            yield

    def _assert_injected_span(self, msg_attrs: dict[str, Any], span: Span):
        trace_parent = msg_attrs["traceparent"]["StringValue"]
        ctx = span.get_span_context()
        self.assertEqual(
            self._to_trace_parent(ctx.trace_id, ctx.span_id, ctx.trace_flags),
            trace_parent.lower(),
        )

    def _default_span_attrs(self):
        return {
            messaging_attributes.MESSAGING_SYSTEM: "aws.sqs",
            SpanAttributes.MESSAGING_DESTINATION: self._queue_name,
            SpanAttributes.MESSAGING_DESTINATION_KIND: MessagingDestinationKindValues.QUEUE.value,
            SpanAttributes.MESSAGING_URL: self._queue_url,
        }

    @staticmethod
    def _to_trace_parent(trace_id: int, span_id: int, trace_flags: TraceFlags) -> str:
        return f"00-{format_trace_id(trace_id)}-{format_span_id(span_id)}-{trace_flags:02x}".lower()

    def _get_only_span(self):
        spans = self.get_finished_spans()
        self.assertEqual(1, len(spans))
        return spans[0]

    @staticmethod
    def _make_message(message_id: str, body: str, receipt: str):
        return {
            "MessageId": message_id,
            "ReceiptHandle": receipt,
            "MD5OfBody": "777",
            "Body": body,
            "Attributes": {},
            "MD5OfMessageAttributes": "111",
            "MessageAttributes": {},
        }

    def _add_trace_parent(self, message: dict[str, Any], trace_id: int, span_id: int):
        message["MessageAttributes"]["traceparent"] = {
            "StringValue": self._to_trace_parent(trace_id, span_id, TraceFlags.get_default()),
            "DataType": "String",
        }

    def _instrument_with_sampler(self, sampler: CapturingSampler) -> None:
        Boto3SQSInstrumentor().uninstrument()
        self.tracer_provider, self.memory_exporter = self.create_tracer_provider(sampler=sampler)
        self.addCleanup(self.tracer_provider.shutdown)
        Boto3SQSInstrumentor().instrument(tracer_provider=self.tracer_provider)

    def test_attributes_control_sampling_send_message(self) -> None:
        for queue_name, sampled in (("sample", True), ("drop", False)):
            with self.subTest(queue_name=queue_name):
                sampler = CapturingSampler(required_attributes={SpanAttributes.MESSAGING_DESTINATION: "sample"})
                self._instrument_with_sampler(sampler)
                queue_url = self._queue_url.rsplit("/", 1)[0] + "/" + queue_name
                with self._mocked_endpoint({"MessageId": "message-1"}):
                    response = self._client.send_message(QueueUrl=queue_url, MessageBody="hello")
                self.assertEqual(response["MessageId"], "message-1")
                self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1 if sampled else 0)

    def test_attributes_control_sampling_send_message_batch(self) -> None:
        for queue_name, sampled in (("sample", True), ("drop", False)):
            with self.subTest(queue_name=queue_name):
                sampler = CapturingSampler(required_attributes={SpanAttributes.MESSAGING_DESTINATION: "sample"})
                self._instrument_with_sampler(sampler)
                queue_url = self._queue_url.rsplit("/", 1)[0] + "/" + queue_name
                with self._mocked_endpoint(
                    {
                        "Successful": [
                            {"Id": "1", "MessageId": "message-1"},
                            {"Id": "2", "MessageId": "message-2"},
                        ]
                    }
                ):
                    response = self._client.send_message_batch(
                        QueueUrl=queue_url,
                        Entries=[{"Id": "1", "MessageBody": "hello"}, {"Id": "2", "MessageBody": "hello"}],
                    )
                self.assertEqual(len(response["Successful"]), 2)
                self.assertEqual(len(self.memory_exporter.get_finished_spans()), 2 if sampled else 0)

    def test_attributes_control_sampling_receive_message(self) -> None:
        for queue_name, sampled in (("sample", True), ("drop", False)):
            with self.subTest(queue_name=queue_name):
                sampler = CapturingSampler(required_attributes={SpanAttributes.MESSAGING_DESTINATION: "sample"})
                self._instrument_with_sampler(sampler)
                queue_url = self._queue_url.rsplit("/", 1)[0] + "/" + queue_name
                with self._mocked_endpoint({"Messages": [self._make_message("message-1", "hello", "receipt-1")]}):
                    response = self._client.receive_message(QueueUrl=queue_url)
                self.assertEqual(response["Messages"][0]["MessageId"], "message-1")
                with self._mocked_endpoint({}):
                    self._client.delete_message(QueueUrl=queue_url, ReceiptHandle="receipt-1")
                self.assertEqual(Boto3SQSInstrumentor.received_messages_spans, {})
                self.assertEqual(len(self.memory_exporter.get_finished_spans()), 2 if sampled else 0)

    def test_batch_entry_id_controls_sampling(self) -> None:
        sampler = CapturingSampler(required_attributes={SpanAttributes.MESSAGING_CONVERSATION_ID: "1"})
        self._instrument_with_sampler(sampler)
        with self._mocked_endpoint(
            {"Successful": [{"Id": "1", "MessageId": "message-1"}, {"Id": "2", "MessageId": "message-2"}]}
        ):
            self._client.send_message_batch(
                QueueUrl=self._queue_url,
                Entries=[{"Id": "1", "MessageBody": "hello"}, {"Id": "2", "MessageBody": "hello"}],
            )

        span = self._get_only_span()
        self.assertEqual(span.attributes[SpanAttributes.MESSAGING_CONVERSATION_ID], "1")
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_MESSAGE_ID], "message-1")

    def test_errors_propagate_with_initial_attributes(self) -> None:
        for method in ("send_message", "receive_message"):
            with self.subTest(method=method):
                sampler = CapturingSampler()
                self._instrument_with_sampler(sampler)
                error = ConnectionError("endpoint unavailable")
                kwargs = {"QueueUrl": self._queue_url}
                if method == "send_message":
                    kwargs["MessageBody"] = "hello"
                with mock.patch("botocore.endpoint.Endpoint.make_request", side_effect=error):
                    with self.assertRaises(ConnectionError) as raised:
                        getattr(self._client, method)(**kwargs)

                self.assertIs(raised.exception, error)
                expected = self._default_span_attrs()
                if method == "receive_message":
                    expected[SpanAttributes.MESSAGING_OPERATION] = MessagingOperationValues.RECEIVE.value
                self.assertEqual(sampler.attributes, expected)
                span = self._get_only_span()
                self.assertEqual(span.attributes, expected)
                self.assertEqual(span.status.status_code, StatusCode.ERROR)

    def test_send_message(self):
        sampler = CapturingSampler()
        self._instrument_with_sampler(sampler)
        message_id = "123456789"
        mock_response = {
            "MD5OfMessageBody": "1234",
            "MD5OfMessageAttributes": "5678",
            "MD5OfMessageSystemAttributes": "9012",
            "MessageId": message_id,
            "SequenceNumber": "0",
        }

        message_attrs = {}

        with self._mocked_endpoint(mock_response):
            self._client.send_message(
                QueueUrl=self._queue_url,
                MessageBody="hello msg",
                MessageAttributes=message_attrs,
            )

        self.assertEqual(sampler.kind, SpanKind.PRODUCER)
        self.assertEqual(sampler.attributes, self._default_span_attrs())
        for value in sampler.attributes.values():
            self.assertIs(type(value), str)
        span = self._get_only_span()
        self.assertEqual(f"{self._queue_name} send", span.name)
        self.assertEqual(SpanKind.PRODUCER, span.kind)
        self.assertEqual(
            {
                messaging_attributes.MESSAGING_MESSAGE_ID: message_id,
                **self._default_span_attrs(),
            },
            span.attributes,
        )
        self._assert_injected_span(message_attrs, span)

    def test_send_message_batch(self):
        sampler = CapturingSampler()
        self._instrument_with_sampler(sampler)
        expected_message_ids = {"1": "msg-1", "2": "msg-2"}
        mock_response = {
            "Successful": [
                {"Id": "1", "MessageId": "msg-1", "MD5OfMessageBody": "11"},
                {"Id": "2", "MessageId": "msg-2", "MD5OfMessageBody": "22"},
            ],
            "Failed": [],
        }
        entries = [
            {"Id": "1", "MessageBody": "hello 1"},
            {"Id": "2", "MessageBody": "hello 2"},
        ]

        with mock.patch.object(sampler, "should_sample", wraps=sampler.should_sample) as should_sample:
            with self._mocked_endpoint(mock_response):
                self._client.send_message_batch(QueueUrl=self._queue_url, Entries=entries)

        self.assertEqual(should_sample.call_count, 2)
        for call, entry in zip(should_sample.call_args_list, entries):
            self.assertEqual(call.args[3], SpanKind.PRODUCER)
            self.assertEqual(
                call.args[4], {**self._default_span_attrs(), SpanAttributes.MESSAGING_CONVERSATION_ID: entry["Id"]}
            )
            for value in call.args[4].values():
                self.assertIs(type(value), str)

        spans = self.get_finished_spans()
        self.assertEqual(2, len(spans))
        spans_by_entry_id = {span.attributes[SpanAttributes.MESSAGING_CONVERSATION_ID]: span for span in spans}
        for entry in entries:
            entry_id = entry["Id"]
            span = spans_by_entry_id[entry_id]
            self.assertEqual(f"{self._queue_name} send", span.name)
            self.assertEqual(SpanKind.PRODUCER, span.kind)
            self.assertEqual(
                {
                    SpanAttributes.MESSAGING_CONVERSATION_ID: entry_id,
                    messaging_attributes.MESSAGING_MESSAGE_ID: expected_message_ids[entry_id],
                    **self._default_span_attrs(),
                },
                span.attributes,
            )
            self._assert_injected_span(entry["MessageAttributes"], span)

    def test_send_message_batch_all_failed(self):
        mock_response = {
            "Failed": [
                {
                    "Id": "1",
                    "SenderFault": True,
                    "Code": "InvalidParameterValue",
                    "Message": "boom",
                }
            ]
        }
        entries = [{"Id": "1", "MessageBody": "hello 1"}]

        with self._mocked_endpoint(mock_response):
            self._client.send_message_batch(QueueUrl=self._queue_url, Entries=entries)

        span = self._get_only_span()
        self.assertEqual(f"{self._queue_name} send", span.name)
        self.assertEqual(SpanKind.PRODUCER, span.kind)
        self.assertEqual(
            {
                SpanAttributes.MESSAGING_CONVERSATION_ID: "1",
                **self._default_span_attrs(),
            },
            span.attributes,
        )
        self.assertNotIn(messaging_attributes.MESSAGING_MESSAGE_ID, span.attributes)
        self._assert_injected_span(entries[0]["MessageAttributes"], span)

    def test_receive_message(self):
        # pylint: disable=too-many-locals
        sampler = CapturingSampler()
        self._instrument_with_sampler(sampler)
        msg_def = {
            "1": {"receipt": "01", "trace_id": 10, "span_id": 1},
            "2": {"receipt": "02", "trace_id": 20, "span_id": 2},
        }

        mock_response = {"Messages": []}
        for msg_id, attrs in msg_def.items():
            message = self._make_message(msg_id, f"hello {msg_id}", attrs["receipt"])
            self._add_trace_parent(message, attrs["trace_id"], attrs["span_id"])
            mock_response["Messages"].append(message)

        message_attr_names = []

        with mock.patch.object(sampler, "should_sample", wraps=sampler.should_sample) as should_sample:
            with self._mocked_endpoint(mock_response):
                response = self._client.receive_message(
                    QueueUrl=self._queue_url,
                    MessageAttributeNames=message_attr_names,
                )

        self.assertEqual(should_sample.call_count, 3)
        expected_receive = {
            **self._default_span_attrs(),
            SpanAttributes.MESSAGING_OPERATION: MessagingOperationValues.RECEIVE.value,
        }
        self.assertEqual(should_sample.call_args_list[0].args[4], expected_receive)
        for call, message_id in zip(should_sample.call_args_list[1:], msg_def):
            self.assertEqual(call.args[3], SpanKind.CONSUMER)
            self.assertEqual(
                call.args[4],
                {
                    **self._default_span_attrs(),
                    SpanAttributes.MESSAGING_OPERATION: MessagingOperationValues.PROCESS.value,
                    messaging_attributes.MESSAGING_MESSAGE_ID: message_id,
                },
            )
        for call in should_sample.call_args_list:
            for value in call.args[4].values():
                self.assertIs(type(value), str)

        self.assertIn("traceparent", message_attr_names)

        # receive span
        span = self._get_only_span()
        self.assertEqual(f"{self._queue_name} receive", span.name)
        self.assertEqual(SpanKind.CONSUMER, span.kind)
        self.assertEqual(
            {
                SpanAttributes.MESSAGING_OPERATION: MessagingOperationValues.RECEIVE.value,
                **self._default_span_attrs(),
            },
            span.attributes,
        )

        self.memory_exporter.clear()

        # processing spans
        self.assertEqual(2, len(response["Messages"]))
        for msg in response["Messages"]:
            msg_id = msg["MessageId"]
            attrs = msg_def[msg_id]
            with self._mocked_endpoint(None):
                self._client.delete_message(QueueUrl=self._queue_url, ReceiptHandle=attrs["receipt"])

            span = self._get_only_span()
            self.assertEqual(f"{self._queue_name} process", span.name)

            # processing span attributes
            self.assertEqual(
                {
                    messaging_attributes.MESSAGING_MESSAGE_ID: msg_id,
                    SpanAttributes.MESSAGING_OPERATION: MessagingOperationValues.PROCESS.value,
                    **self._default_span_attrs(),
                },
                span.attributes,
            )

            # processing span links
            self.assertEqual(1, len(span.links))
            link = span.links[0]
            self.assertEqual(attrs["trace_id"], link.context.trace_id)
            self.assertEqual(attrs["span_id"], link.context.span_id)

            self.memory_exporter.clear()

    def test_uninstrument(self):
        mock_response = {
            "MessageId": "123456789",
        }

        with self._mocked_endpoint(mock_response):
            self._client.send_message(
                QueueUrl=self._queue_url,
                MessageBody="test",
            )

            spans = self.get_finished_spans()
            self.assertEqual(1, len(spans))

            self.memory_exporter.clear()
            Boto3SQSInstrumentor().uninstrument()

            self._client.send_message(
                QueueUrl=self._queue_url,
                MessageBody="test",
            )
            spans = self.get_finished_spans()
            self.assertEqual(0, len(spans))

    def test_delete_message_batch_without_entries(self):
        # botocore reports the missing parameter; the wrapper must not fail first
        with self._mocked_endpoint({"Successful": [], "Failed": []}):
            with self.assertRaises(ParamValidationError):
                self._client.delete_message_batch(QueueUrl=self._queue_url)
