# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
"""Instrumentor wiring tests for opentelemetry.instrumentation.ibmmq.

Neither the real ibmmq nor the real pymqi package is importable in this
environment (no MQ broker, no native MQI client library), so every test
here injects a fake client module straight into sys.modules before calling
instrument(), scoped to the test with mock.patch.dict so nothing leaks
between tests. skip_dep_check=True is passed to instrument() throughout:
IbmMqInstrumentor.instrumentation_dependencies() checks real installed
package metadata (importlib.metadata.distribution), which the sys.modules
trick does not affect, and in a clean environment matching the stated CI
constraint (neither package's metadata present) the dependency check would
otherwise always report a conflict and silently skip _instrument().
"""

# pylint: disable=too-many-public-methods

from __future__ import annotations

import os
import sys
from importlib.metadata import PackageNotFoundError
from unittest import mock

import wrapt

from opentelemetry.instrumentation.ibmmq import IbmMqInstrumentor, utils
from opentelemetry.instrumentation.ibmmq.package import (
    _instruments_any,
    _instruments_ibmmq,
    _instruments_pymqi,
)
from opentelemetry.instrumentation.ibmmq.version import __version__
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.sdk.trace.sampling import Decision, Sampler, SamplingResult
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv.attributes import error_attributes
from opentelemetry.semconv.schemas import Schemas
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind, StatusCode

from . import fakes


class TestIbmMqInstrumentation(TestBase):
    def setUp(self) -> None:
        super().setUp()
        self.instrumentor = IbmMqInstrumentor()
        if self.instrumentor.is_instrumented_by_opentelemetry:
            self.instrumentor.uninstrument()

    def tearDown(self) -> None:
        if self.instrumentor.is_instrumented_by_opentelemetry:
            self.instrumentor.uninstrument()
        super().tearDown()

    # -- 1: instrument()/uninstrument() restore the originals --------------

    def test_instrument_then_uninstrument_restores_originals(self) -> None:
        module = fakes.make_client_module("ibmmq")
        qmgr_cls, queue_cls = module.QueueManager, module.Queue
        wrapped_methods = [
            (qmgr_cls, "connect"),
            (qmgr_cls, "connect_with_options"),
            (qmgr_cls, "put1"),
            (qmgr_cls, "cb"),
            (queue_cls, "put"),
            (queue_cls, "get"),
            (queue_cls, "cb"),
        ]
        # connect_tcp_client is deliberately not wrapped: both real clients
        # have it delegate to connect_with_options.
        original_connect_tcp_client = qmgr_cls.connect_tcp_client
        originals = {(cls, name): getattr(cls, name) for cls, name in wrapped_methods}

        with mock.patch.dict(sys.modules, {"ibmmq": module}, clear=False):
            self.instrumentor.instrument(skip_dep_check=True)
            for cls, name in wrapped_methods:
                self.assertIsInstance(getattr(cls, name), wrapt.BoundFunctionWrapper)
            self.assertIs(qmgr_cls.connect_tcp_client, original_connect_tcp_client)

            self.instrumentor.uninstrument()
            for cls, name in wrapped_methods:
                self.assertIs(getattr(cls, name), originals[(cls, name)])

    # -- 2: pymqi only, wraps put/get/put1/connect*, never cb ---------------

    def test_pymqi_only_wraps_expected_methods_and_never_touches_cb(self) -> None:
        module = fakes.make_client_module("pymqi")
        qmgr_cls, queue_cls = module.QueueManager, module.Queue
        self.assertFalse(hasattr(qmgr_cls, "cb"))
        self.assertFalse(hasattr(queue_cls, "cb"))

        original_connect_tcp_client = qmgr_cls.connect_tcp_client

        with mock.patch.dict(sys.modules, {"pymqi": module}, clear=False):
            self.instrumentor.instrument(skip_dep_check=True)

            for name in (
                "connect",
                "connect_with_options",
                "put1",
            ):
                self.assertIsInstance(getattr(qmgr_cls, name), wrapt.BoundFunctionWrapper)
            for name in ("put", "get"):
                self.assertIsInstance(getattr(queue_cls, name), wrapt.BoundFunctionWrapper)
            # connect_tcp_client is deliberately not wrapped.
            self.assertIs(qmgr_cls.connect_tcp_client, original_connect_tcp_client)

            wrapped_pairs = set(self.instrumentor._wrapped)
            self.assertNotIn((qmgr_cls, "cb"), wrapped_pairs)
            self.assertNotIn((queue_cls, "cb"), wrapped_pairs)
            self.assertNotIn((qmgr_cls, "connect_tcp_client"), wrapped_pairs)
            # Other installed clients (a real pymqi) are wrapped by the same
            # instrument() call, so count only this module's own targets.
            own_pairs = {pair for pair in wrapped_pairs if pair[0] in (qmgr_cls, queue_cls)}
            self.assertEqual(len(own_pairs), 5)

    # -- 3: ibmmq present, also wraps Queue.cb and QueueManager.cb -----------

    def test_ibmmq_present_also_wraps_cb(self) -> None:
        module = fakes.make_client_module("ibmmq")
        qmgr_cls, queue_cls = module.QueueManager, module.Queue

        with mock.patch.dict(sys.modules, {"ibmmq": module}, clear=False):
            self.instrumentor.instrument(skip_dep_check=True)

            self.assertIsInstance(qmgr_cls.cb, wrapt.BoundFunctionWrapper)
            self.assertIsInstance(queue_cls.cb, wrapt.BoundFunctionWrapper)
            wrapped_pairs = set(self.instrumentor._wrapped)
            self.assertIn((qmgr_cls, "cb"), wrapped_pairs)
            self.assertIn((queue_cls, "cb"), wrapped_pairs)
            self.assertNotIn((qmgr_cls, "connect_tcp_client"), wrapped_pairs)
            # Other installed clients (a real pymqi) are wrapped by the same
            # instrument() call, so count only this module's own targets.
            own_pairs = {pair for pair in wrapped_pairs if pair[0] in (qmgr_cls, queue_cls)}
            self.assertEqual(len(own_pairs), 7)

    # -- 4: instrumentation_dependencies() resolution order -----------------

    def test_instrumentation_dependencies_resolution_order(self) -> None:
        def only_ibmmq(name: str) -> mock.MagicMock:
            if name == "ibmmq":
                return mock.MagicMock()
            raise PackageNotFoundError(name)

        with mock.patch("opentelemetry.instrumentation.ibmmq.distribution", side_effect=only_ibmmq):
            self.assertEqual(self.instrumentor.instrumentation_dependencies(), (_instruments_ibmmq,))

        def only_pymqi(name: str) -> mock.MagicMock:
            if name == "pymqi":
                return mock.MagicMock()
            raise PackageNotFoundError(name)

        with mock.patch("opentelemetry.instrumentation.ibmmq.distribution", side_effect=only_pymqi):
            self.assertEqual(self.instrumentor.instrumentation_dependencies(), (_instruments_pymqi,))

        def neither(name: str) -> mock.MagicMock:
            raise PackageNotFoundError(name)

        with mock.patch("opentelemetry.instrumentation.ibmmq.distribution", side_effect=neither):
            self.assertEqual(self.instrumentor.instrumentation_dependencies(), _instruments_any)

    # -- 5: double instrument()/uninstrument() are safe ----------------------

    def test_double_instrument_and_uninstrument_never_instrumented_are_safe(self) -> None:
        module = fakes.make_client_module("pymqi")

        with mock.patch.dict(sys.modules, {"pymqi": module}, clear=False):
            # uninstrument() before ever having instrumented must not raise.
            self.instrumentor.uninstrument()

            self.instrumentor.instrument(skip_dep_check=True)
            wrapped_after_first = list(self.instrumentor._wrapped)

            # BaseInstrumentor guards a second instrument(): no re-wrap.
            self.instrumentor.instrument(skip_dep_check=True)
            self.assertEqual(self.instrumentor._wrapped, wrapped_after_first)

            self.instrumentor.uninstrument()
            # uninstrument() a second time, already uninstrumented, must not raise.
            self.instrumentor.uninstrument()


class TestIbmMqEndToEnd(TestBase):
    """Spans produced end to end: instrument(), then call the patched client.

    The wiring tests above check which methods get wrapped; these check what
    the application actually observes when it uses the client afterwards.
    """

    def setUp(self) -> None:
        super().setUp()
        self.instrumentor = IbmMqInstrumentor()
        if self.instrumentor.is_instrumented_by_opentelemetry:
            self.instrumentor.uninstrument()

    def tearDown(self) -> None:
        if self.instrumentor.is_instrumented_by_opentelemetry:
            self.instrumentor.uninstrument()
        super().tearDown()

    def _instrument(
        self,
        *modules: fakes.FakeClientModule,
        experimental: bool = False,
        **instrument_kwargs: object,
    ) -> None:
        """Inject the fake client modules, then call instrument()."""
        modules_patcher = mock.patch.dict(sys.modules, {module.__name__: module for module in modules})
        modules_patcher.start()
        self.addCleanup(modules_patcher.stop)

        env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(utils._EXPERIMENTAL_ENV_VAR, None)
        if experimental:
            os.environ[utils._EXPERIMENTAL_ENV_VAR] = "true"

        self.instrumentor.instrument(skip_dep_check=True, **instrument_kwargs)

    def _only_spans(self, count: int) -> list:
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), count)
        return list(spans)

    # -- ibmmq: put and get -------------------------------------------------

    def test_ibmmq_put_and_get_emit_spans_with_expected_attributes(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)

        qmgr = module.QueueManager()
        qmgr.connect("QM1")
        queue = module.Queue(qmgr, name=fakes.QUEUE_NAME)
        queue.put(b"hello")
        self.assertEqual(queue.get(), b"hello")

        put_span, get_span = self._only_spans(2)

        self.assertEqual(put_span.name, "send DEV.QUEUE.1")
        self.assertEqual(put_span.kind, SpanKind.PRODUCER)
        self.assertEqual(
            dict(put_span.attributes),
            {
                messaging_attributes.MESSAGING_SYSTEM: "ibm.mq",
                messaging_attributes.MESSAGING_OPERATION_NAME: "send",
                messaging_attributes.MESSAGING_OPERATION_TYPE: "send",
                messaging_attributes.MESSAGING_DESTINATION_NAME: fakes.QUEUE_NAME,
            },
        )

        self.assertEqual(get_span.name, "receive DEV.QUEUE.1")
        self.assertEqual(get_span.kind, SpanKind.CLIENT)
        self.assertEqual(
            dict(get_span.attributes),
            {
                messaging_attributes.MESSAGING_SYSTEM: "ibm.mq",
                messaging_attributes.MESSAGING_OPERATION_NAME: "receive",
                messaging_attributes.MESSAGING_OPERATION_TYPE: "receive",
                messaging_attributes.MESSAGING_DESTINATION_NAME: fakes.QUEUE_NAME,
            },
        )
        # The experimental attributes are off by default, and so is the
        # MQINQ round trip that would feed them.
        self.assertEqual(qmgr.inquire_calls, 0)
        self.assertEqual(put_span.status.status_code, StatusCode.UNSET)

    def test_tracer_scope_carries_package_version_and_semconv_schema_url(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)

        module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME).put(b"hello")

        (span,) = self._only_spans(1)
        scope = span.instrumentation_scope
        self.assertEqual(scope.name, "opentelemetry.instrumentation.ibmmq")
        self.assertEqual(scope.version, __version__)
        self.assertEqual(scope.schema_url, Schemas.V1_27_0.value)

    def test_sampler_sees_the_messaging_attributes_at_span_creation(self) -> None:
        seen: list[tuple[str, dict]] = []

        class RecordingSampler(Sampler):
            def should_sample(
                self, parent_context, trace_id, name, kind=None, attributes=None, links=None, trace_state=None
            ):
                seen.append((name, dict(attributes or {})))
                return SamplingResult(Decision.RECORD_AND_SAMPLE)

            def get_description(self) -> str:
                return "RecordingSampler"

        provider, _ = self.create_tracer_provider(sampler=RecordingSampler())
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, tracer_provider=provider)

        queue = module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME)
        queue.put(b"hello")
        queue.get()

        self.assertEqual([name for name, _ in seen], ["send DEV.QUEUE.1", "receive DEV.QUEUE.1"])
        for operation, (_, attributes) in zip(("send", "receive"), seen):
            self.assertEqual(
                attributes,
                {
                    messaging_attributes.MESSAGING_SYSTEM: "ibm.mq",
                    messaging_attributes.MESSAGING_OPERATION_NAME: operation,
                    messaging_attributes.MESSAGING_OPERATION_TYPE: operation,
                    messaging_attributes.MESSAGING_DESTINATION_NAME: fakes.QUEUE_NAME,
                },
            )

    def test_explicit_tracer_provider_receives_the_spans(self) -> None:
        provider, exporter = self.create_tracer_provider()
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, tracer_provider=provider)

        module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME).put(b"hello")

        self.assertEqual(len(exporter.get_finished_spans()), 1)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    # -- pymqi: put1, put and get ---------------------------------------------

    def test_pymqi_put1_put_and_get_emit_spans(self) -> None:
        module = fakes.make_client_module("pymqi")
        self._instrument(module)

        qmgr = module.QueueManager()
        qmgr.connect("QM1")
        qmgr.put1(fakes.QUEUE_NAME_PADDED, b"one")
        queue = module.Queue(qmgr, fakes.FakeQueueDesc(fakes.QUEUE_NAME_PADDED))
        queue.put(b"two")
        queue.get()

        put1_span, put_span, get_span = self._only_spans(3)
        self.assertEqual([put1_span.kind, put_span.kind, get_span.kind], [SpanKind.PRODUCER] * 2 + [SpanKind.CLIENT])
        for span in (put1_span, put_span, get_span):
            # The NUL padding of the raw MQ name field never reaches a span.
            self.assertEqual(span.attributes[messaging_attributes.MESSAGING_DESTINATION_NAME], fakes.QUEUE_NAME)
            self.assertEqual(span.attributes[messaging_attributes.MESSAGING_SYSTEM], "ibm.mq")
        self.assertEqual(put1_span.name, "send DEV.QUEUE.1")
        self.assertEqual(put_span.name, "send DEV.QUEUE.1")
        self.assertEqual(get_span.name, "receive DEV.QUEUE.1")

    def test_both_clients_installed_are_both_instrumented(self) -> None:
        ibmmq_module = fakes.make_client_module("ibmmq")
        pymqi_module = fakes.make_client_module("pymqi")
        self._instrument(ibmmq_module, pymqi_module)

        ibmmq_module.Queue(ibmmq_module.QueueManager(), name=fakes.QUEUE_NAME).put(b"a")
        pymqi_module.QueueManager().put1(fakes.QUEUE_NAME, b"b")

        self._only_spans(2)

    # -- experimental attributes ------------------------------------------------

    def test_experimental_attributes_carry_queue_manager_id_and_browse(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, experimental=True)

        qmgr = module.QueueManager()
        qmgr.connect("QM1")
        queue = module.Queue(qmgr, name=fakes.QUEUE_NAME)
        queue.put(b"hello")
        queue.get(None, fakes.FakeGMO(options=module.CMQC.MQGMO_BROWSE_FIRST))
        queue.get()

        put_span, browse_span, get_span = self._only_spans(3)
        # The trimmed id, not the 48 byte space padded field MQINQ returns.
        self.assertEqual(put_span.attributes["ibm.mq.queue_manager.id"], fakes.QMID)
        self.assertEqual(browse_span.attributes["ibm.mq.queue_manager.id"], fakes.QMID)
        self.assertIs(browse_span.attributes["ibm.mq.browse"], True)
        self.assertNotIn("ibm.mq.browse", put_span.attributes)
        self.assertNotIn("ibm.mq.browse", get_span.attributes)
        # A browse is still a plain receive as far as the semconv keys go.
        self.assertEqual(browse_span.attributes[messaging_attributes.MESSAGING_OPERATION_NAME], "receive")
        self.assertEqual(qmgr.inquire_calls, 1)

    def test_tcp_client_connect_resolves_queue_manager_id_once(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, experimental=True)

        qmgr = module.QueueManager()
        # connect_tcp_client delegates to connect_with_options in both real
        # clients, so only the latter is wrapped.
        qmgr.connect_tcp_client("QM1", None, "DEV.APP.SVRCONN", "localhost(1414)")

        self.assertEqual(qmgr.inquire_calls, 1)
        self.assertEqual(qmgr._otel_qmid, fakes.QMID)

    def test_failed_queue_manager_id_lookup_does_not_break_the_application(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, experimental=True)

        qmgr = module.QueueManager()
        qmgr.inquire_error = fakes.FakeMQMIError(2035)
        qmgr.connect("QM1")  # must not raise
        module.Queue(qmgr, name=fakes.QUEUE_NAME).put(b"hello")

        (span,) = self._only_spans(1)
        self.assertNotIn("ibm.mq.queue_manager.id", span.attributes)
        self.assertEqual(span.status.status_code, StatusCode.UNSET)

    # -- client errors ----------------------------------------------------------------

    def test_failed_put_records_error_and_reraises_the_original_exception(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME)
        error = fakes.FakeMQMIError(module.CMQC.MQRC_Q_FULL)
        queue.put_error = error

        with self.assertRaises(fakes.FakeMQMIError) as raised:
            queue.put(b"hello")

        self.assertIs(raised.exception, error)
        (span,) = self._only_spans(1)
        self.assertEqual(span.name, "send DEV.QUEUE.1")
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "MQRC_Q_FULL")
        self.assertEqual([event.name for event in span.events], ["exception"])

    def test_failed_put1_records_error_and_reraises_the_original_exception(self) -> None:
        module = fakes.make_client_module("pymqi")
        self._instrument(module)
        qmgr = module.QueueManager()
        error = fakes.FakeMQMIError(module.CMQC.MQRC_UNKNOWN_OBJECT_NAME)
        qmgr.put1_error = error

        with self.assertRaises(fakes.FakeMQMIError) as raised:
            qmgr.put1(fakes.QUEUE_NAME, b"hello")

        self.assertIs(raised.exception, error)
        (span,) = self._only_spans(1)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "MQRC_UNKNOWN_OBJECT_NAME")

    def test_failed_get_records_error_and_reraises_the_original_exception(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME)
        error = fakes.FakeMQMIError(module.CMQC.MQRC_GET_INHIBITED)
        queue.get_error = error

        with self.assertRaises(fakes.FakeMQMIError) as raised:
            queue.get()

        self.assertIs(raised.exception, error)
        (span,) = self._only_spans(1)
        self.assertEqual(span.name, "receive DEV.QUEUE.1")
        self.assertEqual(span.kind, SpanKind.CLIENT)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "MQRC_GET_INHIBITED")
        self.assertEqual([event.name for event in span.events], ["exception"])

    def test_error_without_a_known_reason_code_reports_the_exception_class(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME)
        queue.put_error = fakes.FakeMQMIError(99999)
        queue.get_error = ValueError("not an MQI error")

        with self.assertRaises(fakes.FakeMQMIError):
            queue.put(b"hello")
        with self.assertRaises(ValueError):
            queue.get()

        put_span, get_span = self._only_spans(2)
        self.assertEqual(put_span.attributes[error_attributes.ERROR_TYPE], "FakeMQMIError")
        self.assertEqual(get_span.attributes[error_attributes.ERROR_TYPE], "ValueError")

    def test_get_on_an_empty_queue_leaves_no_span_behind(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME)
        queue.get_error = fakes.FakeMQMIError(module.CMQC.MQRC_NO_MSG_AVAILABLE)

        for _ in range(3):  # an idle polling loop
            with self.assertRaises(fakes.FakeMQMIError):
                queue.get()

        self._only_spans(0)

    def test_failed_connect_propagates_and_skips_the_queue_manager_id_lookup(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, experimental=True)
        qmgr = module.QueueManager()
        error = fakes.FakeMQMIError(2059)
        qmgr.connect_error = error

        with self.assertRaises(fakes.FakeMQMIError) as raised:
            qmgr.connect("QM1")

        self.assertIs(raised.exception, error)
        self.assertEqual(qmgr.inquire_calls, 0)

    # -- lazily opened queues -------------------------------------------------------

    def test_queue_opened_inside_the_call_gets_its_name_afterwards(self) -> None:
        ibmmq_module = fakes.make_client_module("ibmmq")
        pymqi_module = fakes.make_client_module("pymqi")
        self._instrument(ibmmq_module, pymqi_module)

        ibmmq_queue = ibmmq_module.Queue(ibmmq_module.QueueManager())
        ibmmq_queue.name_on_open = fakes.QUEUE_NAME
        ibmmq_queue.put(b"a")
        pymqi_queue = pymqi_module.Queue(pymqi_module.QueueManager())
        pymqi_queue.q_desc_on_open = fakes.FakeQueueDesc(fakes.QUEUE_NAME_PADDED)
        pymqi_queue.get()

        put_span, get_span = self._only_spans(2)
        self.assertEqual(put_span.name, "send DEV.QUEUE.1")
        self.assertEqual(get_span.name, "receive DEV.QUEUE.1")
        for span in (put_span, get_span):
            self.assertEqual(span.attributes[messaging_attributes.MESSAGING_DESTINATION_NAME], fakes.QUEUE_NAME)

    def test_queue_that_is_never_opened_yields_spans_without_destination(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager())
        # Real ibmmq raises AttributeError from get_name() on a queue that
        # was never opened; the application's own call must still go through.
        queue.get_name_error = AttributeError("no queue descriptor")
        queue.get_queue_manager_error = AttributeError("no queue manager")

        queue.put(b"hello")

        (span,) = self._only_spans(1)
        self.assertEqual(span.name, "send")
        self.assertNotIn(messaging_attributes.MESSAGING_DESTINATION_NAME, span.attributes)

    def test_failed_put_on_a_lazily_opened_queue_still_names_the_span(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager())
        queue.name_on_open = fakes.QUEUE_NAME
        queue.put_error = fakes.FakeMQMIError(module.CMQC.MQRC_Q_FULL)

        with self.assertRaises(fakes.FakeMQMIError):
            queue.put(b"hello")

        (span,) = self._only_spans(1)
        self.assertEqual(span.name, "send DEV.QUEUE.1")
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_DESTINATION_NAME], fakes.QUEUE_NAME)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "MQRC_Q_FULL")

    # -- suppression and uninstrument -------------------------------------------------

    def test_suppressed_calls_reach_the_client_without_spans(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        qmgr = module.QueueManager()
        queue = module.Queue(qmgr, name=fakes.QUEUE_NAME)

        with suppress_instrumentation():
            qmgr.put1(fakes.QUEUE_NAME, b"one")
            queue.put(b"two")
            queue.get()

        self._only_spans(0)
        self.assertEqual(len(qmgr.put1_calls), 1)
        self.assertEqual(len(queue.put_calls), 1)
        self.assertEqual(len(queue.get_calls), 1)

    def test_calls_after_uninstrument_reach_the_client_without_spans(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        queue = module.Queue(module.QueueManager(), name=fakes.QUEUE_NAME)
        self.instrumentor.uninstrument()

        queue.put(b"hello")
        queue.get()

        self._only_spans(0)
        self.assertEqual(len(queue.put_calls), 1)

    # -- async callbacks (ibmmq only) ----------------------------------------------------

    def test_registered_callback_gets_a_process_span_per_delivered_message(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module, experimental=True)
        qmgr = module.QueueManager()
        qmgr.connect("QM1")
        queue = module.Queue(qmgr, name=fakes.QUEUE_NAME)
        delivered: list[dict] = []

        def user_callback(**kwargs: object) -> str:
            delivered.append(kwargs)
            return "done"

        cbd = fakes.FakeCBD(user_callback)
        queue.cb(operation=module.CMQC.MQOP_REGISTER, cbd=cbd)

        # The client library later invokes whatever sits in the CBD.
        cbc = fakes.FakeCBC(module.CMQC.MQCBCT_MSG_REMOVED)
        result = cbd.CallbackFunction(queue_manager=qmgr, queue=queue, md=None, gmo=None, msg=b"m", cbc=cbc)

        self.assertEqual(result, "done")
        self.assertEqual(len(delivered), 1)
        (span,) = self._only_spans(1)
        self.assertEqual(span.name, "process DEV.QUEUE.1")
        self.assertEqual(span.kind, SpanKind.CONSUMER)
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_SYSTEM], "ibm.mq")
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_OPERATION_NAME], "process")
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_OPERATION_TYPE], "process")
        self.assertEqual(span.attributes["ibm.mq.queue_manager.id"], fakes.QMID)

    def test_queue_manager_level_callback_has_no_destination_until_known(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        qmgr = module.QueueManager()
        cbd = fakes.FakeCBD(lambda **kwargs: None)
        qmgr.cb(operation=module.CMQC.MQOP_REGISTER, cbd=cbd)

        # For a QueueManager level registration ibmmq passes queue=None.
        cbc = fakes.FakeCBC(module.CMQC.MQCBCT_MSG_REMOVED)
        cbd.CallbackFunction(queue_manager=qmgr, queue=None, md=None, gmo=None, msg=b"m", cbc=cbc)

        (span,) = self._only_spans(1)
        self.assertEqual(span.name, "process")
        self.assertNotIn(messaging_attributes.MESSAGING_DESTINATION_NAME, span.attributes)

    def test_callback_registered_before_uninstrument_stops_tracing_but_keeps_delivering(self) -> None:
        module = fakes.make_client_module("ibmmq")
        self._instrument(module)
        qmgr = module.QueueManager()
        queue = module.Queue(qmgr, name=fakes.QUEUE_NAME)
        delivered: list[dict] = []
        cbd = fakes.FakeCBD(lambda **kwargs: delivered.append(kwargs))
        queue.cb(operation=module.CMQC.MQOP_REGISTER, cbd=cbd)

        self.instrumentor.uninstrument()
        cbc = fakes.FakeCBC(module.CMQC.MQCBCT_MSG_REMOVED)
        cbd.CallbackFunction(queue_manager=qmgr, queue=queue, md=None, gmo=None, msg=b"m", cbc=cbc)

        self._only_spans(0)
        self.assertEqual(len(delivered), 1)
