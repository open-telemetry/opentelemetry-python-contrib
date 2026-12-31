# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
"""Fake ibmmq/pymqi client doubles shared by the ibmmq instrumentation tests.

Neither the real ``ibmmq`` package nor the real ``pymqi`` package is
installed in CI (no MQ broker, no native MQI client library on the test
host), so these doubles mirror just enough of both client APIs' shape to
drive the instrumentation code under test.
"""

# The fakes copy the real ibmmq and pymqi APIs verbatim, which means camelCase
# attribute and argument names, a keyword argument ahead of *opts, and private
# members that only the code under test reads. Those are properties of the APIs
# being imitated, not style choices, so the matching checks are off here.
# pylint: disable=invalid-name,keyword-arg-before-vararg,unused-private-member

from __future__ import annotations

import types
from typing import Any

# A queue manager id: the queue manager name plus its creation timestamp. The
# client library hands it back from MQINQ as a raw 48 byte space padded MQ
# character field.
QMID = "QM1_2026-01-01_00.00.00"
QMID_PADDED = QMID.encode().ljust(48)

# A NUL padded queue name, as read back from an opened queue's MQOD, and its
# clean form.
QUEUE_NAME = "DEV.QUEUE.1"
QUEUE_NAME_PADDED = QUEUE_NAME.encode() + b"\x00" * 37


class FakeMQMIError(Exception):
    """Stands in for ibmmq's/pymqi's MQMIError: any exception with .reason."""

    def __init__(self, reason: int) -> None:
        self.reason = reason
        super().__init__(f"MQI error, reason {reason}")


class FakeQueueDesc:
    """Stands in for an opened queue's MQOD, as read back after MQOPEN."""

    def __init__(self, object_name: bytes) -> None:
        self.ObjectName = object_name


class FakeGMO:
    """Stands in for an MQGMO. Only the Options bitmask matters here."""

    def __init__(self, options: int = 0) -> None:
        self.Options = options


class FakeCBD:
    """Stands in for an MQCBD. Only CallbackFunction is read/replaced."""

    def __init__(self, callback: Any) -> None:
        self.CallbackFunction = callback


class FakeCBC:
    """Stands in for an MQCBC delivered to a callback at delivery time."""

    def __init__(self, call_type: int, reason: int | None = None) -> None:
        self.CallType = call_type
        self.Reason = reason


def make_cmqc() -> types.SimpleNamespace:
    """Build a fresh CMQC constants namespace."""
    return types.SimpleNamespace(
        MQCA_Q_MGR_IDENTIFIER=2032,
        MQRC_CONNECTION_BROKEN=2009,
        MQRC_GET_INHIBITED=2016,
        MQRC_NO_MSG_AVAILABLE=2033,
        MQRC_NOT_AUTHORIZED=2035,
        MQRC_PUT_INHIBITED=2051,
        MQRC_Q_FULL=2053,
        MQRC_Q_MGR_NOT_AVAILABLE=2059,
        MQRC_UNKNOWN_OBJECT_NAME=2085,
        MQOP_REGISTER=0x00000100,
        MQOP_DEREGISTER=0x00000200,
        MQCBCT_MSG_REMOVED=6,
        MQCBCT_MSG_NOT_REMOVED=7,
        MQCBCT_START_CALL=1,
        MQGMO_BROWSE_FIRST=0x00000010,
        MQGMO_BROWSE_NEXT=0x00000020,
        MQGMO_BROWSE_MSG_UNDER_CURSOR=0x00000800,
        MQGMO_WAIT=0x00000001,
    )


class _QueueManagerBase:
    """QueueManager shape shared by ibmmq and pymqi (no async cb())."""

    def __init__(self) -> None:
        self.connect_calls: list[tuple] = []
        self.put1_calls: list[tuple] = []
        self.inquire_calls = 0
        self.inquire_return: Any = QMID_PADDED
        self.inquire_error: Exception | None = None
        self.connect_error: Exception | None = None
        self.put1_error: Exception | None = None

    def connect(self, name: str) -> None:
        self.connect_calls.append(("connect", name))
        if self.connect_error is not None:
            raise self.connect_error

    def connect_with_options(self, name: str, **kwargs: Any) -> None:
        self.connect_calls.append(("connect_with_options", name, kwargs))
        if self.connect_error is not None:
            raise self.connect_error

    def connect_tcp_client(self, name: str, cd: Any, channel: Any, conn_name: Any) -> None:
        # Both real clients end by delegating to connect_with_options.
        self.connect_calls.append(("connect_tcp_client", name, cd, channel, conn_name))
        self.connect_with_options(name, cd=cd)

    def put1(self, q_desc: Any, msg: Any, *opts: Any) -> None:
        self.put1_calls.append((q_desc, msg, opts))
        if self.put1_error is not None:
            raise self.put1_error

    def inquire(self, selector: int) -> Any:
        self.inquire_calls += 1
        if self.inquire_error is not None:
            raise self.inquire_error
        return self.inquire_return


class FakeQueueManager(_QueueManagerBase):
    """ibmmq-flavor QueueManager double: also has the async cb() API."""

    def cb(self, *args: Any, **kwargs: Any) -> None:
        pass


class AccessorQueue:
    """ibmmq-flavor Queue double: exposes the public get_name() /
    get_queue_manager() accessors, plus the async cb() registration API.

    ``name_on_open`` emulates the lazy MQOPEN inside the first put()/get():
    the name stays unreadable until then.
    """

    def __init__(self, qmgr: Any = None, name: Any = None) -> None:
        self._qmgr = qmgr
        self._name = name
        self.name_on_open: Any = None
        self.get_return: Any = b"hello"
        self.put_error: Exception | None = None
        self.get_error: Exception | None = None
        self.get_name_error: Exception | None = None
        self.get_queue_manager_error: Exception | None = None
        self.put_calls: list[tuple] = []
        self.get_calls: list[tuple] = []

    def _open_lazily(self) -> None:
        if self._name is None and self.name_on_open is not None:
            self._name = self.name_on_open

    def get_queue_manager(self) -> Any:
        if self.get_queue_manager_error is not None:
            raise self.get_queue_manager_error
        return self._qmgr

    def get_name(self) -> Any:
        if self.get_name_error is not None:
            raise self.get_name_error
        return self._name

    def put(self, msg: Any, *opts: Any) -> None:
        self.put_calls.append((msg, opts))
        self._open_lazily()
        if self.put_error is not None:
            raise self.put_error

    def get(self, maxLength: Any = None, *opts: Any, **kwargs: Any) -> Any:
        self.get_calls.append((maxLength, opts))
        self._open_lazily()
        if self.get_error is not None:
            raise self.get_error
        return self.get_return

    def cb(self, *args: Any, **kwargs: Any) -> None:
        pass


class Queue:
    """pymqi-flavor Queue double: NEITHER get_name() nor
    get_queue_manager() exists, only the name mangled attributes real pymqi
    carries, ``_Queue__qMgr`` and ``_Queue__qDesc``. The class must be
    literally named ``Queue`` for Python's own name mangling to produce
    those exact attribute names.

    ``q_desc_on_open`` emulates the lazy MQOPEN inside the first put()/get().
    """

    def __init__(self, qmgr: Any = None, q_desc: Any = None) -> None:
        self.__qMgr = qmgr
        self.__qDesc = q_desc
        self.q_desc_on_open: Any = None
        self.get_return: Any = b"hello"
        self.put_error: Exception | None = None
        self.get_error: Exception | None = None
        self.put_calls: list[tuple] = []
        self.get_calls: list[tuple] = []

    def _open_lazily(self) -> None:
        if self.__qDesc is None and self.q_desc_on_open is not None:
            self.__qDesc = self.q_desc_on_open

    def put(self, msg: Any, *opts: Any) -> None:
        self.put_calls.append((msg, opts))
        self._open_lazily()
        if self.put_error is not None:
            raise self.put_error

    def get(self, maxLength: Any = None, *opts: Any, **kwargs: Any) -> Any:
        self.get_calls.append((maxLength, opts))
        self._open_lazily()
        if self.get_error is not None:
            raise self.get_error
        return self.get_return


class FakeClientModule(types.ModuleType):
    """A fake ibmmq/pymqi module with the attributes the instrumentor reads.

    Declared as real attributes so static checks see them, unlike attributes
    assigned onto a bare ModuleType.
    """

    def __init__(
        self,
        name: str,
        qmgr_cls: type[_QueueManagerBase],
        queue_cls: type[Any],
    ) -> None:
        super().__init__(name)
        self.CMQC = make_cmqc()
        self.QueueManager = qmgr_cls
        self.Queue = queue_cls
        self.MQMIError = FakeMQMIError


def make_client_module(name: str) -> FakeClientModule:
    """Build a fresh fake client module, suitable for injection into
    sys.modules, so the instrumentor's own import_module("ibmmq"/"pymqi")
    picks it up.

    ``"ibmmq"`` gets the accessor-flavor Queue and the async cb() API,
    ``"pymqi"`` the name mangled Queue and no cb(). Fresh subclasses every
    call, so wrapping applied by one test can never leak into another test
    through a shared class object.
    """
    if name == "ibmmq":

        class IbmmqQueueManager(FakeQueueManager):
            pass

        class IbmmqQueue(AccessorQueue):
            pass

        return FakeClientModule(name, IbmmqQueueManager, IbmmqQueue)

    class PymqiQueueManager(_QueueManagerBase):
        pass

    class PymqiQueue(Queue):
        pass

    return FakeClientModule(name, PymqiQueueManager, PymqiQueue)
