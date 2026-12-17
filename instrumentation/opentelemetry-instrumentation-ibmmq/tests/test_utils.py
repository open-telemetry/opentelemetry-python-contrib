# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
"""Span logic tests for opentelemetry.instrumentation.ibmmq.utils.

Every wrapper factory in utils.py is called directly here, with the
wrapt calling convention (wrapped, instance, args, kwargs) reproduced by
hand, against the fake ibmmq/pymqi doubles in fakes.py. No sys.modules
injection and no IbmMqInstrumentor involved: this file exercises the span
logic in isolation from the instrumentor wiring, which lives in
test_ibmmq_instrumentation.py.
"""

# pylint: disable=too-many-public-methods

from __future__ import annotations

import os
from unittest import mock

from opentelemetry.instrumentation.ibmmq import utils
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.sdk.trace.sampling import ALWAYS_OFF
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv.attributes import error_attributes
from opentelemetry.test.test_base import TestBase
from opentelemetry.trace import SpanKind, StatusCode, get_current_span

from . import fakes


def _mock_user_callback() -> mock.MagicMock:
    """A MagicMock standing in for the app's own MQCB callback.

    Needs a spec, otherwise MagicMock auto-creates any attribute accessed
    on it (including the "already wrapped" marker utils.py probes for via
    getattr(..., marker, False)), which would always come back truthy and
    make make_cb_wrapper() think it is looking at its own previously
    wrapped callback.
    """

    def signature(**kwargs: object) -> None:
        pass

    return mock.MagicMock(spec=signature)


class TestUtils(TestBase):
    def setUp(self) -> None:
        super().setUp()
        self.tracer = self.tracer_provider.get_tracer(__name__)
        # utils._experimental_attributes_enabled is read once at instrument()
        # time into module state, never per span, so it never resets itself.
        # Guarantee every test starts from the documented default (off) and
        # never leaks its own env var mutations into the next test.
        utils._experimental_attributes_enabled = False
        # These tests call the wrapper factories directly, bypassing
        # IbmMqInstrumentor._instrument(), which is what normally flips this
        # flag on. Default it on here so cb tests exercise the substituted
        # callback's span behaviour; individual tests may flip it off.
        utils.set_instrumented(True)
        self._env_patcher = mock.patch.dict(os.environ, {}, clear=False)
        self._env_patcher.start()

    def tearDown(self) -> None:
        self._env_patcher.stop()
        utils._experimental_attributes_enabled = False
        utils.set_instrumented(False)
        super().tearDown()

    # -- 6: Queue.put -----------------------------------------------------

    def test_queue_put_produces_producer_span(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        wrapper = utils.make_queue_put_wrapper(self.tracer, cmqc)

        wrapper(queue.put, queue, (b"hello",), {})

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "send DEV.QUEUE.1")
        self.assertEqual(span.kind, SpanKind.PRODUCER)
        self.assertEqual(
            dict(span.attributes),
            {
                messaging_attributes.MESSAGING_SYSTEM: "ibm.mq",
                messaging_attributes.MESSAGING_OPERATION_NAME: "send",
                messaging_attributes.MESSAGING_OPERATION_TYPE: "send",
                messaging_attributes.MESSAGING_DESTINATION_NAME: fakes.QUEUE_NAME,
            },
        )
        self.assertEqual(queue.put_calls, [(b"hello", ())])

    # -- 7: QueueManager.put1, three destination forms --------------------

    def test_put1_resolves_destination_for_str_bytes_and_object_forms(self) -> None:
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        wrapper = utils.make_put1_wrapper(self.tracer, cmqc)

        wrapper(qmgr.put1, qmgr, (fakes.QUEUE_NAME, b"m1"), {})
        wrapper(qmgr.put1, qmgr, (fakes.QUEUE_NAME_PADDED, b"m2"), {})
        wrapper(qmgr.put1, qmgr, (fakes.FakeQueueDesc(fakes.QUEUE_NAME_PADDED), b"m3"), {})

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 3)
        for span in spans:
            self.assertEqual(span.kind, SpanKind.PRODUCER)
            self.assertEqual(
                span.attributes[messaging_attributes.MESSAGING_DESTINATION_NAME],
                fakes.QUEUE_NAME,
            )
        self.assertEqual(len(qmgr.put1_calls), 3)

    # -- 8: Queue.get success -----------------------------------------------

    def test_queue_get_success_produces_client_receive_span(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        result = wrapper(queue.get, queue, (), {})

        self.assertEqual(result, b"hello")
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "receive DEV.QUEUE.1")
        self.assertEqual(span.kind, SpanKind.CLIENT)
        self.assertEqual(
            dict(span.attributes),
            {
                messaging_attributes.MESSAGING_SYSTEM: "ibm.mq",
                messaging_attributes.MESSAGING_OPERATION_NAME: "receive",
                messaging_attributes.MESSAGING_OPERATION_TYPE: "receive",
                messaging_attributes.MESSAGING_DESTINATION_NAME: fakes.QUEUE_NAME,
            },
        )

    # -- 9: Queue.get, MQRC_NO_MSG_AVAILABLE -------------------------------

    def test_queue_get_no_msg_available_produces_no_span_and_reraises(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        queue.get_error = fakes.FakeMQMIError(cmqc.MQRC_NO_MSG_AVAILABLE)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        with self.assertRaises(fakes.FakeMQMIError):
            wrapper(queue.get, queue, (), {})

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)

    # -- 10: Queue.get, some other MQ reason -------------------------------

    def test_queue_get_other_error_produces_error_span_and_reraises(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        queue.get_error = fakes.FakeMQMIError(cmqc.MQRC_NOT_AUTHORIZED)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        with self.assertRaises(fakes.FakeMQMIError):
            wrapper(queue.get, queue, (), {})

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertTrue(any(event.name == "exception" for event in span.events))
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "MQRC_NOT_AUTHORIZED")

    # -- 11: browse detection -----------------------------------------------

    def test_browse_get_stays_a_receive_and_gates_browse_attribute(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        gmo = fakes.FakeGMO(options=cmqc.MQGMO_BROWSE_FIRST)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        # flag off (default): browse is still a receive/CLIENT span, but
        # the experimental attribute must be entirely absent.
        wrapper(queue.get, queue, (None, gmo), {})
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.name, "receive DEV.QUEUE.1")
        self.assertEqual(span.kind, SpanKind.CLIENT)
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_OPERATION_NAME], "receive")
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_OPERATION_TYPE], "receive")
        self.assertNotIn(utils._ATTR_BROWSE, span.attributes)

        self.memory_exporter.clear()
        utils._experimental_attributes_enabled = True
        wrapper(queue.get, queue, (None, gmo), {})
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertIs(span.attributes[utils._ATTR_BROWSE], True)

    # -- 12: QMID on producer and consumer spans ---------------------------

    def test_qmid_present_on_producer_and_consumer_spans_when_enabled(self) -> None:
        utils._experimental_attributes_enabled = True
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        utils.make_connect_wrapper(cmqc)(qmgr.connect_with_options, qmgr, ("QM1",), {})

        queue = fakes.AccessorQueue(qmgr=qmgr, name=fakes.QUEUE_NAME)
        utils.make_queue_put_wrapper(self.tracer, cmqc)(queue.put, queue, (b"m",), {})
        utils.make_queue_get_wrapper(self.tracer, cmqc)(queue.get, queue, (), {})

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 2)
        for span in spans:
            qmid = span.attributes[utils._ATTR_QMID]
            self.assertEqual(qmid, fakes.QMID)
            self.assertEqual(qmid, qmid.strip())

    # -- 13: QMID resolved once per connection, never per message ----------

    def test_qmid_resolved_once_per_connection(self) -> None:
        # QMID is only ever read for the experimental attribute, so the
        # MQINQ resolve itself is gated behind the same flag.
        utils._experimental_attributes_enabled = True
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        utils.make_connect_wrapper(cmqc)(qmgr.connect_with_options, qmgr, ("QM1",), {})

        queue = fakes.AccessorQueue(qmgr=qmgr, name=fakes.QUEUE_NAME)
        put_wrapper = utils.make_queue_put_wrapper(self.tracer, cmqc)
        get_wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)
        for _ in range(5):
            put_wrapper(queue.put, queue, (b"m",), {})
            get_wrapper(queue.get, queue, (), {})

        self.assertEqual(qmgr.inquire_calls, 1)

    # -- 14: QMID gated behind the experimental env var --------------------

    def test_qmid_gated_behind_experimental_env_var(self) -> None:
        cmqc = fakes.make_cmqc()
        cases = (
            (None, False),
            ("true", True),
            ("1", True),
            ("false", False),
            ("0", False),
        )
        for value, expected_present in cases:
            with self.subTest(value=value):
                self.memory_exporter.clear()
                if value is None:
                    os.environ.pop(utils._EXPERIMENTAL_ENV_VAR, None)
                else:
                    os.environ[utils._EXPERIMENTAL_ENV_VAR] = value
                utils.configure_experimental_attributes()

                qmgr = fakes.FakeQueueManager()
                utils.make_connect_wrapper(cmqc)(qmgr.connect_with_options, qmgr, ("QM1",), {})
                queue = fakes.AccessorQueue(qmgr=qmgr, name=fakes.QUEUE_NAME)
                utils.make_queue_put_wrapper(self.tracer, cmqc)(queue.put, queue, (b"m",), {})

                span = self.memory_exporter.get_finished_spans()[0]
                self.assertEqual(utils._ATTR_QMID in span.attributes, expected_present)

    # -- 15: pymqi path, name mangled attributes ---------------------------

    def test_pymqi_queue_resolves_name_and_qmgr_from_mangled_attributes(self) -> None:
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        q_desc = fakes.FakeQueueDesc(fakes.QUEUE_NAME_PADDED)
        queue = fakes.Queue(qmgr=qmgr, q_desc=q_desc)
        wrapper = utils.make_queue_put_wrapper(self.tracer, cmqc)

        wrapper(queue.put, queue, (b"m",), {})

        span = self.memory_exporter.get_finished_spans()[0]
        name = span.attributes[messaging_attributes.MESSAGING_DESTINATION_NAME]
        self.assertEqual(name, "DEV.QUEUE.1")
        self.assertNotIn("\x00", name)

        # Prove the queue manager was found via _Queue__qMgr specifically:
        # the only route QMID can reach this span is through it.
        utils._experimental_attributes_enabled = True
        qmgr._otel_qmid = fakes.QMID
        self.memory_exporter.clear()
        wrapper(queue.put, queue, (b"m",), {})
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.attributes[utils._ATTR_QMID], fakes.QMID)

    # -- 16: pymqi queue constructed but never opened -----------------------

    def test_pymqi_queue_never_opened_has_no_destination(self) -> None:
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        queue = fakes.Queue(qmgr=qmgr)  # q_desc left at its None default
        wrapper = utils.make_queue_put_wrapper(self.tracer, cmqc)

        wrapper(queue.put, queue, (b"m",), {})  # must not raise

        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.name, "send")
        self.assertNotIn(messaging_attributes.MESSAGING_DESTINATION_NAME, span.attributes)

    # -- 17: async MQCB path (ibmmq only) -----------------------------------

    def test_cb_wraps_and_only_spans_message_delivery(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        qmgr = fakes.FakeQueueManager()
        original_callback = _mock_user_callback()
        cbd = fakes.FakeCBD(original_callback)
        cb_wrapper = utils.make_cb_wrapper(self.tracer, cmqc)

        cb_wrapper(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})
        traced_callback = cbd.CallbackFunction
        self.assertIsNot(traced_callback, original_callback)

        md, gmo, msg = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()

        # A real message delivery: one CONSUMER process span, callback called through.
        cbc = fakes.FakeCBC(cmqc.MQCBCT_MSG_REMOVED)
        traced_callback(queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=cbc)
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].name, "process DEV.QUEUE.1")
        self.assertEqual(spans[0].kind, SpanKind.CONSUMER)
        self.assertEqual(spans[0].attributes[messaging_attributes.MESSAGING_OPERATION_NAME], "process")
        self.assertEqual(spans[0].attributes[messaging_attributes.MESSAGING_OPERATION_TYPE], "process")
        original_callback.assert_called_once_with(queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=cbc)

        self.memory_exporter.clear()
        original_callback.reset_mock()

        # A non-message MQCB call type (e.g. START_CALL): no span, callback
        # is still called through unconditionally.
        start_cbc = fakes.FakeCBC(cmqc.MQCBCT_START_CALL)
        traced_callback(queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=start_cbc)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
        original_callback.assert_called_once_with(
            queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=start_cbc
        )

        self.memory_exporter.clear()
        original_callback.reset_mock()

        # MSG_REMOVED but a wait expiring with no message: no span either.
        no_msg_cbc = fakes.FakeCBC(cmqc.MQCBCT_MSG_REMOVED, reason=cmqc.MQRC_NO_MSG_AVAILABLE)
        traced_callback(queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=no_msg_cbc)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
        original_callback.assert_called_once_with(
            queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=no_msg_cbc
        )

    # -- 18: re-registering the same cbd must not double wrap ---------------

    def test_cb_reregistration_of_same_cbd_does_not_double_wrap(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        qmgr = fakes.FakeQueueManager()
        original_callback = _mock_user_callback()
        cbd = fakes.FakeCBD(original_callback)
        cb_wrapper = utils.make_cb_wrapper(self.tracer, cmqc)

        cb_wrapper(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})
        cb_wrapper(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})

        cbc = fakes.FakeCBC(cmqc.MQCBCT_MSG_REMOVED)
        cbd.CallbackFunction(queue_manager=qmgr, queue=queue, md=None, gmo=None, msg=None, cbc=cbc)

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

    # -- 19: suppress_instrumentation() ------------------------------------

    def test_suppressed_instrumentation_produces_no_spans_but_calls_through(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        put_wrapper = utils.make_queue_put_wrapper(self.tracer, cmqc)
        get_wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        with suppress_instrumentation():
            put_wrapper(queue.put, queue, (b"m",), {})
            get_wrapper(queue.get, queue, (), {})

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
        self.assertEqual(len(queue.put_calls), 1)
        self.assertEqual(len(queue.get_calls), 1)

    # -- 20: consumer span is current for the duration of the wrapped call --

    def test_queue_get_span_is_current_during_wrapped_call(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)
        captured: dict = {}

        def spy_get(*args: object, **kwargs: object) -> object:
            # IBM's own ibmmq/mqotel.py reads get_current_span() from inside
            # the real get() call to attach a link, so this must see the
            # consumer span as current, not whatever span was current before.
            current = get_current_span()
            captured["recording"] = current.is_recording()
            captured["span_id"] = current.get_span_context().span_id
            return queue.get(*args, **kwargs)

        result = wrapper(spy_get, queue, (), {})

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        self.assertTrue(captured["recording"])
        self.assertEqual(captured["span_id"], spans[0].context.span_id)
        self.assertEqual(result, b"hello")

    # -- 21: browse bits are read before the wrapped call, not after --------

    def test_browse_detection_reads_gmo_before_wrapped_call(self) -> None:
        utils._experimental_attributes_enabled = True
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        gmo = fakes.FakeGMO(options=cmqc.MQGMO_BROWSE_FIRST)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        def get_then_clear_options(*args: object, **kwargs: object) -> object:
            result = queue.get(*args, **kwargs)
            # Mirrors both real clients calling get_opts.unpack(rv[2]) after
            # MQGET, which overwrites the caller's MQGMO Options in place.
            gmo.Options = 0
            return result

        wrapper(get_then_clear_options, queue, (None, gmo), {})

        span = self.memory_exporter.get_finished_spans()[0]
        self.assertIs(span.attributes[utils._ATTR_BROWSE], True)
        self.assertEqual(gmo.Options, 0)

    # -- 22: substituted MQCB callback goes quiet after uninstrument --------

    def test_cb_callback_goes_quiet_after_set_instrumented_false(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        qmgr = fakes.FakeQueueManager()
        original_callback = _mock_user_callback()
        cbd = fakes.FakeCBD(original_callback)
        cb_wrapper = utils.make_cb_wrapper(self.tracer, cmqc)

        cb_wrapper(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})
        traced_callback = cbd.CallbackFunction

        # Simulate uninstrument(): the class methods are unwrapped, but this
        # callback stays armed inside the IBM client's own _stashedCBD.
        utils.set_instrumented(False)

        md, gmo, msg = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        cbc = fakes.FakeCBC(cmqc.MQCBCT_MSG_REMOVED)
        traced_callback(queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=cbc)

        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
        original_callback.assert_called_once_with(queue_manager=qmgr, queue=queue, md=md, gmo=gmo, msg=msg, cbc=cbc)

    # -- 23: raw MQ character fields ----------------------------------------

    def test_clean_name_trims_every_raw_form_of_an_mq_character_field(self) -> None:
        cases = (
            (None, None),
            ("", None),
            (b"", None),
            (b"\x00" * 48, None),
            (b" " * 48, None),
            (fakes.QUEUE_NAME_PADDED, fakes.QUEUE_NAME),
            (fakes.QMID_PADDED, fakes.QMID),
            (fakes.QUEUE_NAME + "   ", fakes.QUEUE_NAME),
            # Only trailing padding goes: the value is opaque, so leading and
            # inner characters (even spaces) are left exactly as the client gave them.
            (b" QM 1_2026\x00 \x00", " QM 1_2026"),
            (fakes.QUEUE_NAME, fakes.QUEUE_NAME),
            # Undecodable bytes are replaced rather than raised on.
            (b"Q\xff\x00", "Q\ufffd"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(utils._clean_name(raw), expected)

    def test_blank_queue_manager_id_is_not_recorded(self) -> None:
        utils._experimental_attributes_enabled = True
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        qmgr.inquire_return = b" " * 48
        utils.make_connect_wrapper(cmqc)(qmgr.connect_with_options, qmgr, ("QM1",), {})
        queue = fakes.AccessorQueue(qmgr=qmgr, name=fakes.QUEUE_NAME)

        utils.make_queue_put_wrapper(self.tracer, cmqc)(queue.put, queue, (b"m",), {})

        span = self.memory_exporter.get_finished_spans()[0]
        self.assertNotIn(utils._ATTR_QMID, span.attributes)

    def test_connect_skips_the_inquire_unless_experimental_attributes_are_on(self) -> None:
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()

        utils.make_connect_wrapper(cmqc)(qmgr.connect_with_options, qmgr, ("QM1",), {})

        self.assertEqual(qmgr.inquire_calls, 0)
        self.assertFalse(hasattr(qmgr, "_otel_qmid"))
        self.assertEqual(qmgr.connect_calls, [("connect_with_options", "QM1", {})])

    def test_experimental_flag_accepts_true_and_1_in_any_case(self) -> None:
        cases = (("TRUE", True), (" True ", True), ("1", True), ("yes", False), ("", False), ("2", False))
        for value, expected in cases:
            with self.subTest(value=value):
                os.environ[utils._EXPERIMENTAL_ENV_VAR] = value
                utils.configure_experimental_attributes()
                self.assertIs(utils._experimental_attributes_enabled, expected)

    # -- 24: put1 destination forms ------------------------------------------

    def test_put1_destination_from_keyword_arguments_or_missing(self) -> None:
        cmqc = fakes.make_cmqc()
        qmgr = fakes.FakeQueueManager()
        wrapper = utils.make_put1_wrapper(self.tracer, cmqc)
        # ibmmq names the parameter q_desc and pymqi qDesc, so the wrapped
        # call is a plain mock rather than the one fake that fits only one.
        wrapped = mock.Mock()

        wrapper(wrapped, qmgr, (), {"q_desc": fakes.QUEUE_NAME, "msg": b"m1"})
        wrapper(wrapped, qmgr, (), {"qDesc": fakes.QUEUE_NAME, "msg": b"m2"})
        wrapper(wrapped, qmgr, (None, b"m3"), {})

        with_q_desc, with_q_desc_camel, without = self.memory_exporter.get_finished_spans()
        self.assertEqual(with_q_desc.name, "send DEV.QUEUE.1")
        self.assertEqual(with_q_desc_camel.name, "send DEV.QUEUE.1")
        self.assertEqual(without.name, "send")
        self.assertNotIn(messaging_attributes.MESSAGING_DESTINATION_NAME, without.attributes)
        self.assertEqual(wrapped.call_count, 3)

    # -- 25: Queue.get edge paths ---------------------------------------------

    def test_browse_options_are_all_detected_and_other_options_are_not(self) -> None:
        utils._experimental_attributes_enabled = True
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)
        cases = (
            (cmqc.MQGMO_BROWSE_FIRST, True),
            (cmqc.MQGMO_BROWSE_NEXT, True),
            (cmqc.MQGMO_BROWSE_MSG_UNDER_CURSOR, True),
            (cmqc.MQGMO_WAIT, False),
            (0, False),
        )
        for options, expected in cases:
            with self.subTest(options=options):
                self.memory_exporter.clear()
                wrapper(queue.get, queue, (), {"get_opts": fakes.FakeGMO(options=options)})
                span = self.memory_exporter.get_finished_spans()[0]
                self.assertEqual(utils._ATTR_BROWSE in span.attributes, expected)

    def test_queue_get_error_on_lazily_opened_queue_still_names_the_span(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue()
        queue.name_on_open = fakes.QUEUE_NAME
        queue.get_error = fakes.FakeMQMIError(cmqc.MQRC_CONNECTION_BROKEN)
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        with self.assertRaises(fakes.FakeMQMIError):
            wrapper(queue.get, queue, (), {})

        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.name, "receive DEV.QUEUE.1")
        self.assertEqual(span.attributes[messaging_attributes.MESSAGING_DESTINATION_NAME], fakes.QUEUE_NAME)
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "MQRC_CONNECTION_BROKEN")

    def test_queue_get_that_raises_without_a_reason_is_an_error_span(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        error = ValueError("not an MQ error")
        queue.get_error = error
        wrapper = utils.make_queue_get_wrapper(self.tracer, cmqc)

        with self.assertRaises(ValueError) as raised:
            wrapper(queue.get, queue, (), {})

        self.assertIs(raised.exception, error)
        span = self.memory_exporter.get_finished_spans()[0]
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "ValueError")

    def test_dropped_spans_are_not_exported_and_calls_still_go_through(self) -> None:
        provider, exporter = self.create_tracer_provider(sampler=ALWAYS_OFF)
        tracer = provider.get_tracer(__name__)
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)

        utils.make_queue_put_wrapper(tracer, cmqc)(queue.put, queue, (b"m",), {})
        utils.make_queue_get_wrapper(tracer, cmqc)(queue.get, queue, (), {})

        self.assertEqual(len(exporter.get_finished_spans()), 0)
        self.assertEqual(len(queue.put_calls), 1)
        self.assertEqual(len(queue.get_calls), 1)

    # -- 26: async MQCB edge paths ---------------------------------------------------

    def test_cb_only_substitutes_the_callback_when_registering(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        cb_wrapper = utils.make_cb_wrapper(self.tracer, cmqc)
        original_callback = _mock_user_callback()

        deregister_cbd = fakes.FakeCBD(original_callback)
        cb_wrapper(queue.cb, queue, (), {"operation": cmqc.MQOP_DEREGISTER, "cbd": deregister_cbd})
        self.assertIs(deregister_cbd.CallbackFunction, original_callback)

        # No cbd at all: nothing to substitute, and nothing raised.
        cb_wrapper(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER})

        # Positional arguments are read the same way as keywords.
        positional_cbd = fakes.FakeCBD(original_callback)
        cb_wrapper(queue.cb, queue, (cmqc.MQOP_REGISTER, positional_cbd), {})
        self.assertIsNot(positional_cbd.CallbackFunction, original_callback)

    def test_cb_registration_while_suppressed_leaves_the_callback_alone(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        original_callback = _mock_user_callback()
        cbd = fakes.FakeCBD(original_callback)

        with suppress_instrumentation():
            utils.make_cb_wrapper(self.tracer, cmqc)(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})

        self.assertIs(cbd.CallbackFunction, original_callback)

    def test_cb_callback_exception_propagates_once_and_marks_the_span_as_error(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        qmgr = fakes.FakeQueueManager()
        error = ValueError("application bug")
        original_callback = _mock_user_callback()
        original_callback.side_effect = error
        cbd = fakes.FakeCBD(original_callback)
        utils.make_cb_wrapper(self.tracer, cmqc)(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})

        cbc = fakes.FakeCBC(cmqc.MQCBCT_MSG_REMOVED)
        with self.assertRaises(ValueError) as raised:
            cbd.CallbackFunction(queue_manager=qmgr, queue=queue, md=None, gmo=None, msg=b"m", cbc=cbc)

        self.assertIs(raised.exception, error)
        self.assertEqual(original_callback.call_count, 1)
        (span,) = self.memory_exporter.get_finished_spans()
        self.assertEqual(span.name, "process DEV.QUEUE.1")
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.attributes[error_attributes.ERROR_TYPE], "ValueError")
        self.assertEqual([event.name for event in span.events], ["exception"])

    def test_cb_span_failure_still_delivers_the_message_exactly_once(self) -> None:
        cmqc = fakes.make_cmqc()
        queue = fakes.AccessorQueue(name=fakes.QUEUE_NAME)
        qmgr = fakes.FakeQueueManager()
        broken_tracer = mock.Mock()
        broken_tracer.start_span.side_effect = RuntimeError("tracer is broken")
        original_callback = _mock_user_callback()
        original_callback.return_value = "done"
        cbd = fakes.FakeCBD(original_callback)
        utils.make_cb_wrapper(broken_tracer, cmqc)(queue.cb, queue, (), {"operation": cmqc.MQOP_REGISTER, "cbd": cbd})

        cbc = fakes.FakeCBC(cmqc.MQCBCT_MSG_REMOVED)
        result = cbd.CallbackFunction(queue_manager=qmgr, queue=queue, md=None, gmo=None, msg=b"m", cbc=cbc)

        self.assertEqual(result, "done")
        self.assertEqual(original_callback.call_count, 1)
        self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
