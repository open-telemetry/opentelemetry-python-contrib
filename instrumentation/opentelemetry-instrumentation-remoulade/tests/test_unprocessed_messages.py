# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import remoulade
from remoulade.brokers.stub import StubBroker
from remoulade.cancel import MessageCanceled
from remoulade.middleware import Middleware, SkipMessage

from opentelemetry import trace
from opentelemetry.instrumentation.remoulade import (
    RemouladeInstrumentor,
    _InstrumentationMiddleware,
)
from opentelemetry.test.test_base import TestBase


class _RaisingMiddleware(Middleware):
    def __init__(self, exception):
        self._exception = exception

    def before_process_message(self, broker, message):
        raise self._exception


class _RecordActiveSpanMiddleware(Middleware):
    """Records the span still active on the worker thread after a message."""

    def __init__(self):
        self.active_spans = []

    def after_worker_thread_process_message(self, broker, thread):
        self.active_spans.append(trace.get_current_span())


@remoulade.actor
def actor_noop():
    pass


class TestUnprocessedMessages(TestBase):
    def setUp(self):
        super().setUp()
        RemouladeInstrumentor().instrument()
        self.addCleanup(RemouladeInstrumentor().uninstrument)

    @staticmethod
    def _process_message(exception):
        broker = StubBroker()
        recorder = _RecordActiveSpanMiddleware()
        broker.add_middleware(recorder)
        broker.add_middleware(_RaisingMiddleware(exception))
        remoulade.set_broker(broker)
        broker.declare_actor(actor_noop)

        worker = remoulade.Worker(broker, worker_timeout=100, worker_threads=1)
        worker.start()
        try:
            actor_noop.send()
            broker.join(actor_noop.queue_name)
            worker.join()
        finally:
            worker.stop()
            broker.close()
        return broker, recorder

    def test_span_ends_when_message_is_not_processed(self):
        for exception in (SkipMessage(), MessageCanceled()):
            with self.subTest(exception=type(exception).__name__):
                self.memory_exporter.clear()
                broker, recorder = self._process_message(exception)

                spans = self.memory_exporter.get_finished_spans()
                self.assertCountEqual(
                    [span.name for span in spans],
                    ["remoulade/send", "remoulade/process"],
                )

                instrumentation = next(
                    middleware for middleware in broker.middleware if isinstance(middleware, _InstrumentationMiddleware)
                )
                self.assertEqual(instrumentation._span_registry, {})
                self.assertTrue(recorder.active_spans)
                for span in recorder.active_spans:
                    self.assertIs(span, trace.INVALID_SPAN)
