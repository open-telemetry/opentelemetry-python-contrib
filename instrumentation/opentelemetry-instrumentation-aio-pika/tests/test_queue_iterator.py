# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from types import SimpleNamespace, TracebackType
from typing import Any
from unittest import IsolatedAsyncioTestCase, mock

import wrapt
from aio_pika import Queue, RobustQueue
from aio_pika.queue import QueueIterator

from opentelemetry import context, trace
from opentelemetry.instrumentation.aio_pika import AioPikaInstrumentor
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_MESSAGE_ID,
    MESSAGING_OPERATION,
    MESSAGING_SYSTEM,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_NAME,
    NET_PEER_PORT,
)
from opentelemetry.semconv.trace import (
    MessagingOperationValues,
    SpanAttributes,
)
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanKind,
    StatusCode,
    get_current_span,
)
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)
from opentelemetry.util.types import AttributeValue

from .consts import (
    AIOPIKA_VERSION_INFO,
    CORRELATION_ID,
    EXCHANGE_NAME,
    MESSAGE_ID,
    MESSAGING_SYSTEM_VALUE,
    QUEUE_NAME,
    ROUTING_KEY,
    SERVER_HOST,
    SERVER_PORT,
    SERVER_URL,
)

_TRACE_ID = 0x03AFA25236B8CD948FA853D67038AC79
_PARENT_SPAN_ID = 0x405FF022E8247C46
_TRACEPARENT = f"00-{_TRACE_ID:032x}-{_PARENT_SPAN_ID:016x}-01"


def _make_message(
    *,
    message_id: str = MESSAGE_ID,
    correlation_id: str = CORRELATION_ID,
    exchange: str = EXCHANGE_NAME,
    routing_key: str = ROUTING_KEY,
    headers: dict[str, Any] | None = None,
) -> SimpleNamespace:
    msg_headers = {} if headers is None else headers
    return SimpleNamespace(
        properties=SimpleNamespace(
            message_id=message_id,
            correlation_id=correlation_id,
            headers=msg_headers,
        ),
        exchange=exchange,
        routing_key=routing_key,
        headers=headers,
    )


class _FakeUnderlayChannel:
    def __init__(self) -> None:
        self.is_closed: bool = False
        self.callbacks: list[Callable[[Any], Awaitable[Any]]] = []
        self.cancelled_tags: list[str] = []

    async def basic_consume(
        self,
        *,
        consumer_callback: partial[Any],
        **kwargs: Any,
    ) -> SimpleNamespace:
        del kwargs
        self.callbacks.append(consumer_callback.args[0])
        return SimpleNamespace(consumer_tag=f"ctag-{len(self.callbacks)}")

    async def basic_cancel(
        self,
        *,
        consumer_tag: str,
        **kwargs: Any,
    ) -> SimpleNamespace:
        del kwargs
        self.cancelled_tags.append(consumer_tag)
        return SimpleNamespace(consumer_tag=consumer_tag)


class _FakeConnection:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.url = SERVER_URL
        self.connection = SimpleNamespace(url=SERVER_URL)
        self.is_closed: bool = False
        self.close_called: bool = False
        self._closed: asyncio.Future[None] = loop.create_future()
        self.connected = asyncio.Event()
        self.connected.set()

    def closed(self) -> asyncio.Future[None]:
        return self._closed


class _FakeChannel:
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.is_closed: bool = False
        self.close_callbacks: set[Callable[..., Any]] = set()
        self.connection = _FakeConnection(loop)
        self.channel = _FakeUnderlayChannel()
        self._closed: asyncio.Future[None] = loop.create_future()

    def closed(self) -> asyncio.Future[None]:
        return self._closed

    async def get_underlay_channel(self) -> _FakeUnderlayChannel:
        return self.channel


class _ScriptedIterator:
    def __init__(
        self,
        messages: list[SimpleNamespace],
        *,
        aexit_return: bool | None = None,
    ) -> None:
        self._messages = list(messages)
        self._index = 0
        self._aexit_return = aexit_return
        self.aenter_calls = 0
        self.aexit_args: list[tuple[type[BaseException] | None, BaseException | None, TracebackType | None]] = []
        self.close_calls = 0

    def __aiter__(self) -> _ScriptedIterator:
        return self

    async def __aenter__(self) -> _ScriptedIterator:
        self.aenter_calls += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        self.aexit_args.append((exc_type, exc_val, exc_tb))
        return self._aexit_return

    async def __anext__(self) -> Any:
        if self._index >= len(self._messages):
            raise StopAsyncIteration
        message = self._messages[self._index]
        self._index += 1
        return message

    async def close(self) -> None:
        self.close_calls += 1


class TestQueueIteratorInstrumentation(TestBase, IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.instrumentor = AioPikaInstrumentor()
        self.instrumentor.instrument(tracer_provider=self.tracer_provider)
        self.addCleanup(self._cleanup_instrumentor)
        self.tracer = self.tracer_provider.get_tracer(__name__)

    def _cleanup_instrumentor(self) -> None:
        if self.instrumentor.is_instrumented_by_opentelemetry:
            self.instrumentor.uninstrument()

    @staticmethod
    def _make_queue(queue_cls: type[Queue] = Queue) -> tuple[Queue, _FakeChannel]:
        loop = asyncio.get_running_loop()
        channel = _FakeChannel(loop)
        queue = queue_cls(channel, QUEUE_NAME, False, False, False, None)
        return queue, channel

    @staticmethod
    def _expected_attributes(
        destination: str = EXCHANGE_NAME,
        message_id: str = MESSAGE_ID,
    ) -> dict[str, AttributeValue]:
        return {
            MESSAGING_SYSTEM: MESSAGING_SYSTEM_VALUE,
            SpanAttributes.MESSAGING_DESTINATION: destination,
            NET_PEER_NAME: SERVER_HOST,
            NET_PEER_PORT: SERVER_PORT,
            MESSAGING_MESSAGE_ID: message_id,
            SpanAttributes.MESSAGING_CONVERSATION_ID: CORRELATION_ID,
            MESSAGING_OPERATION: MessagingOperationValues.RECEIVE.value,
        }

    def _assert_span_attributes(
        self,
        attributes: dict[str, Any],
        expected: dict[str, AttributeValue],
    ) -> None:
        self.assertEqual(attributes, expected)
        for key, value in expected.items():
            self.assertIs(type(attributes[key]), type(value))

    async def test_queue_iterator_extracts_context_and_emits_single_span(self) -> None:
        for queue_cls in (Queue, RobustQueue):
            with self.subTest(queue_cls=queue_cls.__name__):
                self.memory_exporter.clear()
                queue, channel = self._make_queue(queue_cls)
                message = _make_message(headers={"traceparent": _TRACEPARENT})
                previous_span = get_current_span()
                observed_span_contexts: list[trace.SpanContext] = []

                async with queue.iterator() as queue_iter:
                    callback = channel.channel.callbacks[-1]
                    await callback(message)
                    async for received in queue_iter:
                        self.assertIs(received, message)
                        active_span = get_current_span()
                        observed_span_contexts.append(active_span.get_span_context())
                        with self.tracer.start_as_current_span("child-work"):
                            pass
                        break

                self.assertIs(get_current_span(), previous_span)
                spans = self.memory_exporter.get_finished_spans()
                self.assertEqual(len(spans), 2)
                child_span, consumer_span = spans
                self.assertEqual(child_span.name, "child-work")
                self.assertEqual(
                    child_span.parent.span_id,
                    consumer_span.get_span_context().span_id,
                )
                self.assertEqual(consumer_span.name, f"{EXCHANGE_NAME} receive")
                self.assertEqual(consumer_span.kind, SpanKind.CONSUMER)
                self.assertEqual(consumer_span.parent.span_id, _PARENT_SPAN_ID)
                self.assertEqual(consumer_span.get_span_context().trace_id, _TRACE_ID)
                self.assertEqual(consumer_span.status.status_code, StatusCode.UNSET)
                self.assertEqual(
                    observed_span_contexts,
                    [consumer_span.get_span_context()],
                )
                self._assert_span_attributes(
                    dict(consumer_span.attributes),
                    self._expected_attributes(),
                )

    async def test_queue_iterator_multiple_messages_end_previous_span(self) -> None:
        queue, channel = self._make_queue()
        msg1 = _make_message(message_id="msg-1", headers={"traceparent": _TRACEPARENT})
        msg2 = _make_message(message_id="msg-2", exchange="", headers={})
        previous_span = get_current_span()

        received_ids: list[str] = []
        active_during_loop: list[tuple[int, bool]] = []
        scripted_done = False

        async with queue.iterator() as entered_iter:
            await channel.channel.callbacks[-1](msg1)
            await channel.channel.callbacks[-1](msg2)
            if AIOPIKA_VERSION_INFO >= (8, 0):
                raw_iter = getattr(entered_iter, "_iterator", entered_iter)
                async for item in entered_iter:
                    span = get_current_span()
                    active_during_loop.append((span.get_span_context().trace_id, span.is_recording()))
                    received_ids.append(item.properties.message_id)
                    if len(received_ids) == 2 and not scripted_done:
                        scripted_done = True
                        raw_iter._closed.set_result(True)
                        raw_iter._message_or_closed.set()
            else:
                async for item in entered_iter:
                    span = get_current_span()
                    active_during_loop.append((span.get_span_context().trace_id, span.is_recording()))
                    received_ids.append(item.properties.message_id)
                    if len(received_ids) == 2:
                        break

        self.assertIs(get_current_span(), previous_span)
        self.assertEqual(received_ids, ["msg-1", "msg-2"])
        self.assertEqual(len(active_during_loop), 2)
        self.assertTrue(all(rec for _, rec in active_during_loop))
        self.assertEqual(active_during_loop[0][0], _TRACE_ID)
        self.assertNotEqual(active_during_loop[1][0], _TRACE_ID)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        self.assertEqual(spans[0].name, f"{EXCHANGE_NAME} receive")
        self._assert_span_attributes(
            dict(spans[0].attributes),
            self._expected_attributes(destination=EXCHANGE_NAME, message_id="msg-1"),
        )
        self.assertEqual(spans[1].name, f"{ROUTING_KEY} receive")
        self._assert_span_attributes(
            dict(spans[1].attributes),
            self._expected_attributes(destination=ROUTING_KEY, message_id="msg-2"),
        )
        # Second span must not inherit the first message's extracted parent context.
        self.assertIsNone(spans[1].parent)

    async def test_queue_aiter_uses_instrumented_iterator(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        previous_span = get_current_span()
        observed_names: list[str] = []

        with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
            async for received in queue:
                self.assertIs(received, msg)
                observed_names.append(get_current_span().name)

        self.assertEqual(observed_names, [f"{EXCHANGE_NAME} receive"])
        self.assertIs(get_current_span(), previous_span)
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].parent.span_id, _PARENT_SPAN_ID)
        self.assertEqual(spans[0].status.status_code, StatusCode.UNSET)

    async def test_exception_in_body_records_error_detaches_and_calls_aexit(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        error = RuntimeError("processing failed")
        previous_span = get_current_span()

        with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
            with self.assertRaises(RuntimeError) as raised:
                async with queue.iterator() as queue_iter:
                    async for _ in queue_iter:
                        raise error

        self.assertIs(raised.exception, error)
        self.assertEqual(scripted.aenter_calls, 1)
        self.assertEqual(len(scripted.aexit_args), 1)
        self.assertIs(scripted.aexit_args[0][0], RuntimeError)
        self.assertIs(scripted.aexit_args[0][1], error)
        self.assertIs(get_current_span(), previous_span)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].status.status_code, StatusCode.ERROR)
        self.assertEqual(spans[0].status.description, "RuntimeError: processing failed")
        self.assertEqual(len(spans[0].events), 1)
        self.assertEqual(spans[0].events[0].name, "exception")

    async def test_cancelled_error_ends_span_without_error_status(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        previous_span = get_current_span()

        with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
            with self.assertRaises(asyncio.CancelledError):
                async with queue.iterator() as queue_iter:
                    async for _ in queue_iter:
                        raise asyncio.CancelledError

        self.assertEqual(len(scripted.aexit_args), 1)
        self.assertIs(scripted.aexit_args[0][0], asyncio.CancelledError)
        self.assertIs(get_current_span(), previous_span)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].status.status_code, StatusCode.UNSET)
        self.assertEqual(len(spans[0].events), 0)

    async def test_early_break_and_close_do_not_double_detach(self) -> None:
        queue, _ = self._make_queue()
        msg1 = _make_message(message_id="msg-1", headers={"traceparent": _TRACEPARENT})
        msg2 = _make_message(message_id="msg-2", headers={})
        scripted = _ScriptedIterator([msg1, msg2])
        previous_span = get_current_span()

        with mock.patch.object(
            context,
            "detach",
            wraps=context.detach,
        ) as detach_spy:
            with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
                async with queue.iterator() as queue_iter:
                    async for _ in queue_iter:
                        await queue_iter.close()
                        break

        self.assertEqual(scripted.close_calls, 1)
        self.assertEqual(len(scripted.aexit_args), 1)
        # Exactly two attaches (extracted context + span) -> exactly two detaches.
        self.assertEqual(detach_spy.call_count, 2)
        self.assertIs(get_current_span(), previous_span)
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].status.status_code, StatusCode.UNSET)

    async def test_zero_messages_and_empty_context_manager(self) -> None:
        queue, _ = self._make_queue()
        previous_span = get_current_span()

        for drain in (False, True):
            with self.subTest(drain=drain):
                scripted = _ScriptedIterator([])
                with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
                    async with queue.iterator() as queue_iter:
                        if drain:
                            async for _ in queue_iter:
                                self.fail("Expected no messages")

        self.assertIs(get_current_span(), previous_span)
        self.assertEqual(self.memory_exporter.get_finished_spans(), ())

    async def test_concurrent_iterators_have_isolated_spans_and_contexts(self) -> None:
        queue, _ = self._make_queue()
        trace_id_1 = 0x11111111111111111111111111111111
        span_id_1 = 0x1111111111111111
        trace_id_2 = 0x22222222222222222222222222222222
        span_id_2 = 0x2222222222222222
        msg1 = _make_message(
            message_id="m1",
            headers={"traceparent": f"00-{trace_id_1:032x}-{span_id_1:016x}-01"},
        )
        msg2 = _make_message(
            message_id="m2",
            headers={"traceparent": f"00-{trace_id_2:032x}-{span_id_2:016x}-01"},
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _consume_one(
            *,
            wait_first: bool,
        ) -> tuple[int, int]:
            async with queue.iterator() as queue_iter:
                async for _ in queue_iter:
                    if wait_first:
                        entered.set()
                        await release.wait()
                    else:
                        await entered.wait()
                        release.set()
                    span_ctx = get_current_span().get_span_context()
                    return span_ctx.trace_id, span_ctx.span_id
            raise AssertionError("Iterator did not yield a message")

        with mock.patch(
            "aio_pika.queue.QueueIterator",
            side_effect=[_ScriptedIterator([msg1]), _ScriptedIterator([msg2])],
        ):
            result1, result2 = await asyncio.gather(
                _consume_one(wait_first=True),
                _consume_one(wait_first=False),
            )
        self.assertEqual(result1[0], trace_id_1)
        self.assertEqual(result2[0], trace_id_2)
        self.assertNotEqual(result1[1], result2[1])
        spans = {span.attributes[MESSAGING_MESSAGE_ID]: span for span in self.memory_exporter.get_finished_spans()}
        self.assertEqual(set(spans.keys()), {"m1", "m2"})
        self.assertEqual(spans["m1"].parent.span_id, span_id_1)
        self.assertEqual(spans["m2"].parent.span_id, span_id_2)

    async def test_suppress_instrumentation_emits_no_span(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        previous_span = get_current_span()

        with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
            with suppress_instrumentation():
                async with queue.iterator() as queue_iter:
                    async for received in queue_iter:
                        self.assertIs(received, msg)
                        self.assertIs(get_current_span(), previous_span)

        self.assertIs(get_current_span(), previous_span)
        self.assertEqual(self.memory_exporter.get_finished_spans(), ())

    async def test_none_span_detaches_context_token(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        previous_span = get_current_span()

        with (
            mock.patch("aio_pika.queue.QueueIterator", return_value=scripted),
            mock.patch(
                "opentelemetry.instrumentation.aio_pika.callback_decorator._build_consumer_span",
                return_value=None,
            ),
        ):
            async with queue.iterator() as queue_iter:
                async for _ in queue_iter:
                    self.assertIs(get_current_span(), previous_span)

        self.assertIs(get_current_span(), previous_span)
        self.assertEqual(self.memory_exporter.get_finished_spans(), ())

    async def test_non_recording_span_restores_context(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        previous_span = get_current_span()
        non_recording = NonRecordingSpan(
            trace.SpanContext(
                trace_id=_TRACE_ID,
                span_id=_PARENT_SPAN_ID,
                is_remote=False,
            )
        )

        with (
            mock.patch("aio_pika.queue.QueueIterator", return_value=scripted),
            mock.patch(
                "opentelemetry.instrumentation.aio_pika.callback_decorator._build_consumer_span",
                return_value=non_recording,
            ),
        ):
            async with queue.iterator() as queue_iter:
                async for _ in queue_iter:
                    self.assertIs(get_current_span(), non_recording)

        self.assertIs(get_current_span(), previous_span)
        self.assertEqual(self.memory_exporter.get_finished_spans(), ())

    async def test_consume_still_wraps_user_and_direct_queue_iterator_callbacks(self) -> None:
        queue, channel = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        seen_in_user_callback: list[int] = []

        async def user_callback(message: Any) -> None:
            del message
            seen_in_user_callback.append(get_current_span().parent.span_id)

        await queue.consume(user_callback)
        await channel.channel.callbacks[-1](msg)
        self.assertEqual(seen_in_user_callback, [_PARENT_SPAN_ID])
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

        # Directly constructed QueueIterator(queue) bypasses Queue.iterator(), so
        # Queue.consume keeps its existing CallbackDecorator behavior.
        self.memory_exporter.clear()
        direct_iter = QueueIterator(queue)
        await direct_iter.consume()
        await channel.channel.callbacks[-1](msg)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    async def test_uninstrument_restores_queue_and_robust_queue_iterator(self) -> None:
        self.assertIsInstance(Queue.iterator, wrapt.BoundFunctionWrapper)
        self.assertIsInstance(RobustQueue.iterator, wrapt.BoundFunctionWrapper)
        self.instrumentor.uninstrument()
        self.assertNotIsInstance(Queue.iterator, wrapt.BoundFunctionWrapper)
        self.assertNotIsInstance(RobustQueue.iterator, wrapt.BoundFunctionWrapper)

        queue, channel = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        previous_span = get_current_span()

        async with queue.iterator() as queue_iter:
            self.assertIsInstance(queue_iter, QueueIterator)
            await channel.channel.callbacks[-1](msg)
            async for received in queue_iter:
                self.assertIs(received, msg)
                self.assertIs(get_current_span(), previous_span)
                break

        self.assertEqual(self.memory_exporter.get_finished_spans(), ())

    async def test_sequential_loops_and_none_headers_propagate_cleanly(self) -> None:
        queue, _ = self._make_queue()
        msg1 = _make_message(message_id="m1", headers=None)
        msg2 = _make_message(message_id="m2", exchange="", headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg1, msg2])
        previous_span = get_current_span()

        with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
            async with queue.iterator() as queue_iter:
                async for item in queue_iter:
                    self.assertEqual(item.properties.message_id, "m1")
                    break
                async for item in queue_iter:
                    self.assertEqual(item.properties.message_id, "m2")
                    carrier: dict[str, str] = {}
                    TraceContextTextMapPropagator().inject(carrier)
                    self.assertIn(f"{_TRACE_ID:032x}", carrier["traceparent"])

        self.assertIs(get_current_span(), previous_span)
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        self._assert_span_attributes(
            dict(spans[0].attributes),
            self._expected_attributes(destination=EXCHANGE_NAME, message_id="m1"),
        )
        self._assert_span_attributes(
            dict(spans[1].attributes),
            self._expected_attributes(destination=ROUTING_KEY, message_id="m2"),
        )

    async def test_cross_task_close_ends_span_and_preserves_owner_tokens(self) -> None:
        queue, _ = self._make_queue()
        msg = _make_message(headers={"traceparent": _TRACEPARENT})
        scripted = _ScriptedIterator([msg])
        previous_span = get_current_span()

        with mock.patch.object(context, "detach", wraps=context.detach) as detach_spy:
            with mock.patch("aio_pika.queue.QueueIterator", return_value=scripted):
                async with queue.iterator() as queue_iter:
                    async for _ in queue_iter:
                        await asyncio.shield(queue_iter.close())
                        # Cross-task close must end the span without failing to detach owner tokens.
                        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)
                        self.assertEqual(detach_spy.call_count, 0)
                        break

        self.assertEqual(scripted.close_calls, 1)
        self.assertEqual(len(scripted.aexit_args), 1)
        self.assertEqual(detach_spy.call_count, 2)
        self.assertIs(get_current_span(), previous_span)
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].status.status_code, StatusCode.UNSET)
