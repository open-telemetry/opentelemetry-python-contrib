# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
import collections
from unittest import TestCase, mock

from pika.adapters.blocking_connection import (
    _ConsumerCancellationEvt,
    _ConsumerDeliveryEvt,
    _QueueConsumerGeneratorInfo,
)
from pika.channel import Channel
from pika.spec import Basic, BasicProperties

from opentelemetry.instrumentation.pika import utils
from opentelemetry.instrumentation.pika.utils import (
    OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME,
    OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME,
)
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_NAME,
    NET_PEER_PORT,
)
from opentelemetry.semconv.trace import (
    MessagingOperationValues,
    SpanAttributes,
)
from opentelemetry.trace import SpanKind, Tracer


class TestUtils(TestCase):
    @staticmethod
    @mock.patch("opentelemetry.context.get_value")
    @mock.patch("opentelemetry.instrumentation.pika.utils._generate_span_name")
    @mock.patch("opentelemetry.instrumentation.pika.utils._get_attributes")
    def test_get_span(
        get_attributes: mock.MagicMock,
        generate_span_name: mock.MagicMock,
        get_value: mock.MagicMock,
    ) -> None:
        tracer = mock.MagicMock(spec=Tracer)
        channel = mock.MagicMock()
        properties = mock.MagicMock()
        task_name = "test.test"
        destination = "myqueue"
        span_kind = mock.MagicMock(spec=SpanKind)
        get_value.return_value = None
        _ = utils._get_span(tracer, channel, properties, task_name, destination, span_kind)
        generate_span_name.assert_called_once()
        tracer.start_span.assert_called_once_with(
            name=generate_span_name.return_value, kind=span_kind, attributes=get_attributes.return_value
        )
        get_attributes.assert_called_once_with(
            channel,
            properties,
            destination,
            None,
        )

    @mock.patch("opentelemetry.context.get_value")
    @mock.patch("opentelemetry.instrumentation.pika.utils._generate_span_name")
    @mock.patch("opentelemetry.instrumentation.pika.utils._get_attributes")
    def test_get_span_suppressed(
        self,
        get_attributes: mock.MagicMock,
        generate_span_name: mock.MagicMock,
        get_value: mock.MagicMock,
    ) -> None:
        tracer = mock.MagicMock(spec=Tracer)
        channel = mock.MagicMock()
        properties = mock.MagicMock()
        task_name = "test.test"
        span_kind = mock.MagicMock(spec=SpanKind)
        get_value.return_value = True
        ctx = mock.MagicMock()
        span = utils._get_span(tracer, channel, properties, task_name, span_kind, ctx)
        self.assertEqual(span, None)
        generate_span_name.assert_not_called()
        get_attributes.assert_not_called()

    def test_generate_span_name_no_operation(self) -> None:
        task_name = "test.test"
        operation = None
        span_name = utils._generate_span_name(task_name, operation)
        self.assertEqual(span_name, f"{task_name} send")

    def test_generate_span_name_with_operation(self) -> None:
        task_name = "test.test"
        operation = mock.MagicMock()
        operation.value = "process"
        span_name = utils._generate_span_name(task_name, operation)
        self.assertEqual(span_name, f"{task_name} {operation.value}")

    def test_get_attributes_basic_values(self) -> None:
        channel = mock.MagicMock()
        properties = mock.MagicMock()
        task_destination = "test.test"
        attributes = utils._get_attributes(channel, properties, task_destination)
        self.assertEqual(
            attributes,
            {
                messaging_attributes.MESSAGING_SYSTEM: messaging_attributes.MessagingSystemValues.RABBITMQ.value,
                SpanAttributes.MESSAGING_TEMP_DESTINATION: True,
                SpanAttributes.MESSAGING_DESTINATION: task_destination,
                messaging_attributes.MESSAGING_MESSAGE_ID: properties.message_id,
                SpanAttributes.MESSAGING_CONVERSATION_ID: properties.correlation_id,
                NET_PEER_NAME: channel.connection.params.host,
                NET_PEER_PORT: channel.connection.params.port,
            },
        )
        self.assertNotIn(utils.RABBITMQ_VHOST_NAME, attributes)
        self.assertNotIn(utils.RABBITMQ_CLUSTER_NAME, attributes)

    @mock.patch.dict("os.environ", {OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME: "true"})
    def test_get_attributes_capture_vhost_name_enabled(self) -> None:
        channel = mock.MagicMock()
        attributes = utils._get_attributes(channel, BasicProperties(), "test.test")
        self.assertEqual(attributes[utils.RABBITMQ_VHOST_NAME], channel.connection.params.virtual_host)
        self.assertNotIn(utils.RABBITMQ_CLUSTER_NAME, attributes)

    @mock.patch.dict("os.environ", {OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME: "true"})
    def test_get_attributes_capture_cluster_name_enabled(self) -> None:
        channel = mock.MagicMock()
        attributes = utils._get_attributes(channel, BasicProperties(), "test.test")
        self.assertEqual(
            attributes[utils.RABBITMQ_CLUSTER_NAME],
            channel.connection.server_properties.get("cluster_name"),
        )
        self.assertNotIn(utils.RABBITMQ_VHOST_NAME, attributes)

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME: "true",
            OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME: "true",
        },
    )
    def test_get_attributes_skips_empty_vhost_and_cluster_name(self) -> None:
        channel = mock.MagicMock()
        channel.connection.params.virtual_host = ""
        channel.connection.server_properties = {}
        attributes = utils._get_attributes(channel, BasicProperties(), "test.test")
        self.assertNotIn(utils.RABBITMQ_VHOST_NAME, attributes)
        self.assertNotIn(utils.RABBITMQ_CLUSTER_NAME, attributes)

    def test_get_attributes_with_operation(self) -> None:
        attributes = utils._get_attributes(None, BasicProperties(), "test.test", MessagingOperationValues.RECEIVE)
        self.assertEqual(attributes[SpanAttributes.MESSAGING_OPERATION], MessagingOperationValues.RECEIVE.value)
        self.assertNotIn(SpanAttributes.MESSAGING_TEMP_DESTINATION, attributes)

    def test_get_attributes_without_optional_properties(self) -> None:
        attributes = utils._get_attributes(None, BasicProperties(), "test.test")
        self.assertEqual(
            attributes,
            {
                messaging_attributes.MESSAGING_SYSTEM: messaging_attributes.MessagingSystemValues.RABBITMQ.value,
                SpanAttributes.MESSAGING_TEMP_DESTINATION: True,
                SpanAttributes.MESSAGING_DESTINATION: "test.test",
            },
        )

    @mock.patch.dict(
        "os.environ",
        {
            OTEL_PYTHON_PIKA_CAPTURE_VHOST_NAME: "true",
            OTEL_PYTHON_PIKA_CAPTURE_CLUSTER_NAME: "true",
        },
    )
    def test_get_attributes_unique_connection(self) -> None:
        channel = mock.MagicMock()
        # Blocking connections expose parameters through their implementation.
        del channel.connection.params
        attributes = utils._get_attributes(channel, BasicProperties(), "test.test")
        self.assertEqual(attributes[NET_PEER_NAME], channel.connection._impl.params.host)
        self.assertEqual(attributes[NET_PEER_PORT], channel.connection._impl.params.port)
        self.assertEqual(attributes[utils.RABBITMQ_VHOST_NAME], channel.connection._impl.params.virtual_host)
        self.assertEqual(
            attributes[utils.RABBITMQ_CLUSTER_NAME],
            channel.connection._impl.server_properties.get("cluster_name"),
        )

    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.extract")
    @mock.patch("opentelemetry.trace.use_span")
    def test_decorate_callback(
        self,
        use_span: mock.MagicMock,
        extract: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        mock_task_name = "mock_task_name"
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        method = mock.MagicMock(spec=Basic.Deliver)
        method.exchange = "test_exchange"
        properties = mock.MagicMock()
        mock_body = b"mock_body"
        decorated_callback = utils._decorate_callback(callback, tracer, mock_task_name)
        retval = decorated_callback(channel, method, properties, mock_body)
        extract.assert_called_once_with(properties.headers, getter=utils._pika_getter)
        get_span.assert_called_once_with(
            tracer,
            channel,
            properties,
            destination=method.exchange,
            span_kind=SpanKind.CONSUMER,
            task_name=mock_task_name,
            operation=MessagingOperationValues.RECEIVE,
        )
        use_span.assert_called_once_with(get_span.return_value, end_on_exit=True)
        callback.assert_called_once_with(channel, method, properties, mock_body)
        self.assertEqual(retval, callback.return_value)

    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.extract")
    @mock.patch("opentelemetry.trace.use_span")
    def test_decorate_callback_with_hook(
        self,
        use_span: mock.MagicMock,
        extract: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        mock_task_name = "mock_task_name"
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        method = mock.MagicMock(spec=Basic.Deliver)
        method.exchange = "test_exchange"
        properties = mock.MagicMock()
        mock_body = b"mock_body"
        consume_hook = mock.MagicMock()

        decorated_callback = utils._decorate_callback(callback, tracer, mock_task_name, consume_hook)
        retval = decorated_callback(channel, method, properties, mock_body)
        extract.assert_called_once_with(properties.headers, getter=utils._pika_getter)
        get_span.assert_called_once_with(
            tracer,
            channel,
            properties,
            destination=method.exchange,
            span_kind=SpanKind.CONSUMER,
            task_name=mock_task_name,
            operation=MessagingOperationValues.RECEIVE,
        )
        use_span.assert_called_once_with(get_span.return_value, end_on_exit=True)
        consume_hook.assert_called_once_with(get_span.return_value, mock_body, properties)
        callback.assert_called_once_with(channel, method, properties, mock_body)
        self.assertEqual(retval, callback.return_value)

    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.inject")
    @mock.patch("opentelemetry.trace.use_span")
    def test_decorate_basic_publish(
        self,
        use_span: mock.MagicMock,
        inject: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        exchange_name = "test-exchange"
        routing_key = "test-routing-key"
        properties = mock.MagicMock()
        mock_body = b"mock_body"
        decorated_basic_publish = utils._decorate_basic_publish(callback, channel, tracer)
        retval = decorated_basic_publish(exchange_name, routing_key, mock_body, properties)
        get_span.assert_called_once_with(
            tracer,
            channel,
            properties,
            destination=exchange_name,
            span_kind=SpanKind.PRODUCER,
            task_name="(temporary)",
            operation=None,
        )
        use_span.assert_called_once_with(get_span.return_value, end_on_exit=True)
        inject.assert_called_once_with(properties.headers)
        callback.assert_called_once_with(exchange_name, routing_key, mock_body, properties, False)
        self.assertEqual(retval, callback.return_value)

    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.inject")
    @mock.patch("opentelemetry.trace.use_span")
    @mock.patch("pika.spec.BasicProperties.__new__")
    def test_decorate_basic_publish_no_properties(
        self,
        basic_properties: mock.MagicMock,
        use_span: mock.MagicMock,
        inject: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        method = mock.MagicMock(spec=Basic.Deliver)
        mock_body = b"mock_body"
        decorated_basic_publish = utils._decorate_basic_publish(callback, channel, tracer)
        retval = decorated_basic_publish(channel, method, body=mock_body)
        basic_properties.assert_called_once_with(BasicProperties, headers={})
        use_span.assert_called_once_with(get_span.return_value, end_on_exit=True)
        inject.assert_called_once_with(basic_properties.return_value.headers)
        self.assertEqual(retval, callback.return_value)

    @staticmethod
    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    def test_decorate_basic_publish_published_message_to_queue(
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        exchange_name = ""
        routing_key = "test-routing-key"
        properties = mock.MagicMock()
        mock_body = b"mock_body"

        decorated_basic_publish = utils._decorate_basic_publish(callback, channel, tracer)
        decorated_basic_publish(exchange_name, routing_key, mock_body, properties)

        get_span.assert_called_once_with(
            tracer,
            channel,
            properties,
            destination=routing_key,
            span_kind=SpanKind.PRODUCER,
            task_name="(temporary)",
            operation=None,
        )

    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.inject")
    @mock.patch("opentelemetry.trace.use_span")
    def test_decorate_basic_publish_with_hook(
        self,
        use_span: mock.MagicMock,
        inject: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        exchange_name = "test-exchange"
        routing_key = "test-routing-key"
        properties = mock.MagicMock()
        mock_body = b"mock_body"
        publish_hook = mock.MagicMock()

        decorated_basic_publish = utils._decorate_basic_publish(callback, channel, tracer, publish_hook)
        retval = decorated_basic_publish(exchange_name, routing_key, mock_body, properties)
        get_span.assert_called_once_with(
            tracer,
            channel,
            properties,
            destination=exchange_name,
            span_kind=SpanKind.PRODUCER,
            task_name="(temporary)",
            operation=None,
        )
        use_span.assert_called_once_with(get_span.return_value, end_on_exit=True)
        inject.assert_called_once_with(properties.headers)
        publish_hook.assert_called_once_with(get_span.return_value, mock_body, properties)
        callback.assert_called_once_with(exchange_name, routing_key, mock_body, properties, False)
        self.assertEqual(retval, callback.return_value)

    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.inject")
    @mock.patch("opentelemetry.trace.use_span")
    def test_decorate_basic_publish_when_span_is_not_recording(
        self,
        use_span: mock.MagicMock,
        inject: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        callback = mock.MagicMock()
        tracer = mock.MagicMock()
        channel = mock.MagicMock(spec=Channel)
        exchange_name = "test-exchange"
        routing_key = "test-routing-key"
        properties = mock.MagicMock()
        mock_body = b"mock_body"
        publish_hook = mock.MagicMock()

        mocked_span = mock.MagicMock()
        mocked_span.is_recording.return_value = False
        get_span.return_value = mocked_span

        decorated_basic_publish = utils._decorate_basic_publish(callback, channel, tracer, publish_hook)
        retval = decorated_basic_publish(exchange_name, routing_key, mock_body, properties)
        get_span.assert_called_once_with(
            tracer,
            channel,
            properties,
            destination=exchange_name,
            span_kind=SpanKind.PRODUCER,
            task_name="(temporary)",
            operation=None,
        )
        use_span.assert_called_once_with(get_span.return_value, end_on_exit=True)
        inject.assert_called_once_with(properties.headers)
        publish_hook.assert_called_once_with(get_span.return_value, mock_body, properties)
        callback.assert_called_once_with(exchange_name, routing_key, mock_body, properties, False)
        self.assertEqual(retval, callback.return_value)

    # pylint: disable=too-many-statements
    @mock.patch("opentelemetry.instrumentation.pika.utils._get_span")
    @mock.patch("opentelemetry.propagate.extract")
    @mock.patch("opentelemetry.context.detach")
    @mock.patch("opentelemetry.context.attach")
    @mock.patch("opentelemetry.context.get_current")
    def test_decorate_deque_proxy(
        self,
        context_get_current: mock.MagicMock,
        context_attach: mock.MagicMock,
        context_detach: mock.MagicMock,
        extract: mock.MagicMock,
        get_span: mock.MagicMock,
    ) -> None:
        returned_span = mock.MagicMock()
        get_span.return_value = returned_span
        consume_hook = mock.MagicMock()
        tracer = mock.MagicMock()
        generator_info = mock.MagicMock(
            spec=_QueueConsumerGeneratorInfo,
            pending_events=mock.MagicMock(spec=collections.deque),
            consumer_tag="mock_task_name",
        )
        method = mock.MagicMock(spec=Basic.Deliver)
        method.exchange = "test_exchange"
        properties = mock.MagicMock()
        evt = _ConsumerDeliveryEvt(method, properties, b"mock_body")
        generator_info.pending_events.popleft.return_value = evt
        proxy = utils.ReadyMessagesDequeProxy(generator_info.pending_events, generator_info, tracer, consume_hook)

        # First call (no detach cleanup)
        res = proxy.popleft()
        self.assertEqual(res, evt)
        generator_info.pending_events.popleft.assert_called_once()
        extract.assert_called_once_with(properties.headers, getter=utils._pika_getter)
        context_get_current.assert_called_once()
        self.assertEqual(context_attach.call_count, 2)
        self.assertEqual(context_detach.call_count, 1)
        get_span.assert_called_once_with(
            tracer,
            None,
            properties,
            destination=method.exchange,
            span_kind=SpanKind.CONSUMER,
            task_name=generator_info.consumer_tag,
            operation=MessagingOperationValues.RECEIVE,
        )
        consume_hook.assert_called_once()
        returned_span.end.assert_called_once()

        generator_info.pending_events.reset_mock()
        extract.reset_mock()
        context_get_current.reset_mock()
        get_span.reset_mock()
        context_attach.reset_mock()
        context_detach.reset_mock()
        returned_span.end.reset_mock()
        consume_hook.reset_mock()

        # Second call (has detach cleanup)
        res = proxy.popleft()
        self.assertEqual(res, evt)
        generator_info.pending_events.popleft.assert_called_once()
        extract.assert_called_once_with(properties.headers, getter=utils._pika_getter)
        context_get_current.assert_called_once()
        self.assertEqual(context_attach.call_count, 2)
        self.assertEqual(context_detach.call_count, 2)
        get_span.assert_called_once_with(
            tracer,
            None,
            properties,
            destination=method.exchange,
            span_kind=SpanKind.CONSUMER,
            task_name=generator_info.consumer_tag,
            operation=MessagingOperationValues.RECEIVE,
        )
        consume_hook.assert_called_once()
        returned_span.end.assert_called_once()
        generator_info.pending_events.reset_mock()

        extract.reset_mock()
        context_get_current.reset_mock()
        get_span.reset_mock()
        context_attach.reset_mock()
        context_detach.reset_mock()
        returned_span.end.reset_mock()
        consume_hook.reset_mock()

        # Third call (cancellation event)
        evt = _ConsumerCancellationEvt("")
        generator_info.pending_events.popleft.return_value = evt

        res = proxy.popleft()

        self.assertEqual(res, evt)
        generator_info.pending_events.popleft.assert_called_once()
        extract.assert_not_called()
        context_get_current.assert_not_called()
        context_detach.assert_called_once()
        context_attach.assert_not_called()
        get_span.assert_not_called()
        consume_hook.assert_not_called()
        returned_span.end.assert_not_called()

    def test_deque_proxy_is_iterable(self) -> None:
        deque = collections.deque([1, 2, 3])
        generator_info = mock.MagicMock(
            spec=_QueueConsumerGeneratorInfo,
            consumer_tag="mock_task_name",
        )
        proxy = utils.ReadyMessagesDequeProxy(deque, generator_info, None)
        self.assertEqual(list(proxy), [1, 2, 3])
