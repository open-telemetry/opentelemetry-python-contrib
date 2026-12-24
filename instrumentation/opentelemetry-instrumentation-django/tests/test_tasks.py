# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import asyncio
import os
import unittest
from unittest.mock import patch

from django import VERSION, conf
from django.test.utils import setup_test_environment, teardown_test_environment

from opentelemetry import trace
from opentelemetry.instrumentation.django import DjangoInstrumentor
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.semconv._incubating.attributes.messaging_attributes import (
    MESSAGING_DESTINATION_NAME,
    MESSAGING_MESSAGE_ID,
    MESSAGING_OPERATION_NAME,
    MESSAGING_OPERATION_TYPE,
    MESSAGING_SYSTEM,
)
from opentelemetry.trace import SpanKind, StatusCode

DJANGO_6_0 = VERSION >= (6, 0)

_django_instrumentor = DjangoInstrumentor()


def add(a, b):
    return a + b


async def aadd(a, b):
    return a + b


def fail():
    raise ValueError("task failed")


@unittest.skipUnless(DJANGO_6_0, "django.tasks requires Django 6.0 or newer")
class TestDjangoTasksInstrumentation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not conf.settings.configured:
            conf.settings.configure(MIDDLEWARE=[])
        super().setUpClass()
        setup_test_environment()

    @classmethod
    def tearDownClass(cls):
        teardown_test_environment()
        _django_instrumentor.uninstrument()
        conf.settings = conf.LazySettings()
        super().tearDownClass()

    def setUp(self):
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer(__name__)

    def tearDown(self):
        _django_instrumentor.uninstrument()

    def _instrument(self, **kwargs):
        _django_instrumentor.instrument(tracer_provider=self.provider, **kwargs)

    @staticmethod
    def _task(func):
        from django.tasks import task  # pylint: disable=import-outside-toplevel

        return task(func)

    def _spans_by_name(self, name):
        return [span for span in self.exporter.get_finished_spans() if span.name == name]

    def test_enqueue_and_process_spans(self):
        add_task = self._task(add)
        self._instrument()

        with self.tracer.start_as_current_span("request") as request_span:
            result = add_task.enqueue(1, 2)

        request_finished = self._spans_by_name("request")[0]
        send_span = self._spans_by_name("add send")[0]
        process_span = self._spans_by_name("add process")[0]

        self.assertEqual(send_span.kind, SpanKind.PRODUCER)
        self.assertEqual(
            send_span.attributes,
            {
                MESSAGING_SYSTEM: "django.tasks",
                MESSAGING_DESTINATION_NAME: "default",
                MESSAGING_OPERATION_NAME: f"{add.__module__}.{add.__qualname__}",
                MESSAGING_OPERATION_TYPE: "send",
                MESSAGING_MESSAGE_ID: result.id,
            },
        )
        self.assertEqual(send_span.parent.span_id, request_finished.context.span_id)
        self.assertEqual(send_span.parent.span_id, request_span.get_span_context().span_id)

        self.assertEqual(process_span.kind, SpanKind.CONSUMER)
        self.assertEqual(
            process_span.attributes,
            {
                MESSAGING_SYSTEM: "django.tasks",
                MESSAGING_DESTINATION_NAME: "default",
                MESSAGING_OPERATION_NAME: f"{add.__module__}.{add.__qualname__}",
                MESSAGING_OPERATION_TYPE: "process",
            },
        )
        self.assertEqual(process_span.parent.span_id, send_span.context.span_id)
        self.assertEqual(result.kwargs["_otel_context"]["traceparent"].split("-")[0], "00")

    def test_async_enqueue_and_process_spans(self):
        aadd_task = self._task(aadd)
        self._instrument()

        async def run():
            with self.tracer.start_as_current_span("async request"):
                return await aadd_task.aenqueue(3, 4)

        result = asyncio.run(run())

        send_span = self._spans_by_name("aadd send")[0]
        process_span = self._spans_by_name("aadd process")[0]

        self.assertEqual(send_span.attributes[MESSAGING_OPERATION_TYPE], "send")
        self.assertEqual(send_span.attributes[MESSAGING_MESSAGE_ID], result.id)
        self.assertEqual(process_span.attributes[MESSAGING_OPERATION_TYPE], "process")
        self.assertEqual(process_span.parent.span_id, send_span.context.span_id)

    def test_process_span_records_exception(self):
        fail_task = self._task(fail)
        self._instrument()

        result = fail_task.enqueue()

        process_span = self._spans_by_name("fail process")[0]
        self.assertEqual(result.status.value, "FAILED")
        self.assertEqual(process_span.status.status_code, StatusCode.ERROR)
        self.assertEqual(process_span.status.description, "ValueError: task failed")
        self.assertEqual([event.name for event in process_span.events], ["exception"])

    def test_use_span_links(self):
        add_task = self._task(add)
        self._instrument(use_span_links=True)

        with self.tracer.start_as_current_span("request"):
            add_task.enqueue(1, 2)

        send_span = self._spans_by_name("add send")[0]
        process_span = self._spans_by_name("add process")[0]

        self.assertIsNone(process_span.parent)
        self.assertEqual(len(process_span.links), 1)
        self.assertEqual(process_span.links[0].context.span_id, send_span.context.span_id)

    def test_suppress_instrumentation(self):
        add_task = self._task(add)
        self._instrument()

        with suppress_instrumentation():
            result = add_task.enqueue(1, 2)

        self.assertEqual(self.exporter.get_finished_spans(), ())
        self.assertNotIn("_otel_context", result.kwargs)

    def test_tasks_can_be_disabled_by_environment_variable(self):
        add_task = self._task(add)
        with patch.dict(os.environ, {"OTEL_PYTHON_DJANGO_TASKS_ENABLED": "false"}):
            self._instrument()
            add_task.enqueue(1, 2)

        self.assertEqual(self.exporter.get_finished_spans(), ())

    def test_uninstrument_restores_task_methods(self):
        add_task = self._task(add)
        self._instrument()
        add_task.enqueue(1, 2)
        self.assertEqual(len(self.exporter.get_finished_spans()), 2)

        _django_instrumentor.uninstrument()
        add_task.enqueue(1, 2)
        self.assertEqual(len(self.exporter.get_finished_spans()), 2)

        # The original return value is preserved after uninstrumentation.
        result = add_task.call(2, 3)
        self.assertEqual(result, 5)


if __name__ == "__main__":
    unittest.main()
