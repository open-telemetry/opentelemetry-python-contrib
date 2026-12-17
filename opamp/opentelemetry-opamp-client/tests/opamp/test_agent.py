# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import atexit
import logging
import threading
from collections.abc import Callable, Generator
from time import monotonic, sleep
from unittest import mock

import pytest

from opentelemetry._opamp.agent import OpAMPAgent, _safe_invoke
from opentelemetry._opamp.agent import _Job as Job
from opentelemetry._opamp.callbacks import MessageData, OpAMPCallbacks
from opentelemetry._opamp.client import OpAMPClient
from opentelemetry._opamp.proto import opamp_pb2
from opentelemetry._opamp.transport.base import HttpTransport
from opentelemetry._opamp.transport.exceptions import OpAMPThrottledException


class _NoOpCallbacks(OpAMPCallbacks):
    pass


class _RecordingTransport(HttpTransport):
    """Records every AgentToServer it is given, and the ones that reach the server.

    Requests are numbered from 1. The ones numbered in ``fail`` raise without reaching the
    server, and the one numbered ``hold`` waits until ``release`` is set. ``responses`` are
    returned in order, then empty messages.
    """

    def __init__(self, hold=None, fail=(), responses=()):
        self.attempts = []
        self.sent = []
        self.hold, self.fail = hold, fail
        self.held = threading.Event()
        self.release = threading.Event()
        self._responses = list(responses)

    def send(
        self, *, url, headers, data, timeout_millis, tls_certificate, tls_client_certificate=None, tls_client_key=None
    ):
        message = opamp_pb2.AgentToServer()
        message.ParseFromString(data)
        self.attempts.append(message)
        if len(self.attempts) in self.fail:
            raise ConnectionError("request failed")
        self.sent.append(message)
        if len(self.attempts) == self.hold:
            self.held.set()
            assert self.release.wait(5)
        return self._responses.pop(0) if self._responses else opamp_pb2.ServerToAgent()

    def sequence_nums(self):
        return [message.sequence_num for message in self.sent]


def _client(transport):
    return OpAMPClient(
        endpoint="http://localhost/v1/opamp",
        agent_identifying_attributes={"service.name": "test"},
        transport=transport,
    )


def _wait_for(condition, timeout=5.0):
    deadline = monotonic() + timeout
    while not condition():
        assert monotonic() < deadline, "timed out"
        sleep(0.005)


def _wait_until_idle(agent):
    _wait_for(lambda: agent._queue.unfinished_tasks == 0)


@pytest.fixture(name="agent_factory")
def _agent_factory() -> Generator[Callable[..., OpAMPAgent], None, None]:
    agents: list[OpAMPAgent] = []

    def create_agent(
        *, interval: float = 30, client: OpAMPClient, callbacks: OpAMPCallbacks, initial_backoff: float = 1.0
    ) -> OpAMPAgent:
        agent = OpAMPAgent(interval=interval, client=client, callbacks=callbacks, initial_backoff=initial_backoff)
        agents.append(agent)
        return agent

    try:
        yield create_agent
    finally:
        for agent in reversed(agents):
            transport = agent._client._transport
            if isinstance(transport, _RecordingTransport):
                transport.release.set()
            agent._schedule = False
            if agent._worker.is_alive() or agent._scheduler.is_alive():
                agent.stop(timeout=5)
            atexit.unregister(agent.stop)


def test_can_instantiate_agent():
    agent = OpAMPAgent(interval=30, client=mock.Mock(), callbacks=_NoOpCallbacks())
    assert isinstance(agent, OpAMPAgent)


def test_can_start_agent():
    agent = OpAMPAgent(interval=30, client=mock.Mock(), callbacks=_NoOpCallbacks())
    agent.start()
    agent.stop()


def test_agent_start_will_send_connection_and_disconnetion_messages():
    client_mock = mock.Mock()
    mock_message = mock.Mock()
    mock_message.HasField.return_value = False
    mock_message.flags = 0
    client_mock.send.return_value = mock_message

    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=cb)
    agent.start()
    # wait for the queue to be consumed
    sleep(0.1)
    agent.stop()

    # one send for connection message, one for disconnect agent message
    assert client_mock.send.call_count == 2
    # connection callback has been called
    assert agent._schedule is True
    # on_connect and on_message called for the connection response
    cb.on_connect.assert_called_once_with(agent, client_mock)
    cb.on_message.assert_called_once_with(agent, client_mock, MessageData(remote_config=None))


def test_agent_can_call_agent_stop_multiple_times():
    agent = OpAMPAgent(interval=30, client=mock.Mock(), callbacks=_NoOpCallbacks())
    agent.start()
    agent.stop()
    agent.stop()


@pytest.mark.parametrize(
    "outcome", ["interrupted_after_limit", "interrupted", "success", "recovered", "success_during_stop"]
)
def test_startup_enables_heartbeats_only_after_response(outcome: str) -> None:
    client = mock.create_autospec(OpAMPClient, instance=True)
    client.build_full_state_message.return_value = opamp_pb2.AgentToServer()
    callbacks = mock.create_autospec(OpAMPCallbacks, instance=True)
    agent = OpAMPAgent(client=client, callbacks=callbacks, max_retries=1, initial_backoff=0)
    attempts = 0

    def send(data: bytes) -> opamp_pb2.ServerToAgent:
        nonlocal attempts
        attempts += 1
        assert agent._schedule is False
        if outcome in ("interrupted_after_limit", "interrupted") or (outcome == "recovered" and attempts <= 3):
            raise ConnectionError("request failed")
        if outcome == "success_during_stop":
            agent._stop.set()
        return opamp_pb2.ServerToAgent()

    def wait_for_backoff(delay: float) -> bool:
        if outcome == "interrupted" or (outcome == "interrupted_after_limit" and attempts == 3):
            agent._stop.set()
            return True
        return False

    client.send.side_effect = send
    task_done = agent._queue.task_done

    def finish_job() -> None:
        task_done()
        agent._stop.set()

    with (
        mock.patch.object(agent._worker, "start"),
        mock.patch.object(agent._scheduler, "start"),
        mock.patch.object(atexit, "register"),
        mock.patch.object(agent._stop, "wait", side_effect=wait_for_backoff),
        mock.patch.object(agent._queue, "task_done", side_effect=finish_job),
    ):
        agent.start()
        agent._run_worker()

    succeeded = outcome in ("success", "recovered", "success_during_stop")
    assert agent._schedule is succeeded
    assert agent._queue.unfinished_tasks == 0
    expected_attempts = {"interrupted_after_limit": 3, "recovered": 4}.get(outcome, 1)
    assert client.send.call_count == expected_attempts
    assert callbacks.on_connect_failed.call_count == expected_attempts - int(succeeded)
    assert all(call == client.send.call_args_list[0] for call in client.send.call_args_list)
    assert callbacks.on_connect.call_count == int(succeeded)
    assert callbacks.on_message.call_count == int(succeeded)


@pytest.mark.parametrize("initial_backoff", [0.0, 1.0, 120.0])
def test_initial_job_backoff_is_bounded(initial_backoff: float) -> None:
    job = Job(opamp_pb2.AgentToServer(), initial_backoff=initial_backoff, is_initial=True)
    with mock.patch("opentelemetry._opamp.agent.random.uniform", return_value=1.0):
        for attempt in range(1, 1100):
            job.attempt = attempt
            delay = job.delay()
            assert 0 <= delay <= 60
            if attempt == 1:
                assert delay == min(initial_backoff, 60)
        assert delay == (60 if initial_backoff else 0)


@pytest.mark.parametrize("is_initial", [False, True])
@pytest.mark.parametrize(
    "retry_after,expected_delay",
    [(120.0, 120.0), (0.0, 1.0), (float(threading.TIMEOUT_MAX) * 2, threading.TIMEOUT_MAX)],
)
def test_worker_honors_retry_after(is_initial: bool, retry_after: float, expected_delay: float) -> None:
    client = mock.create_autospec(OpAMPClient, instance=True)
    client.prepare_message.return_value = b"payload"
    client.send.side_effect = [OpAMPThrottledException("throttled", retry_after), opamp_pb2.ServerToAgent()]
    agent = OpAMPAgent(client=client, callbacks=_NoOpCallbacks())
    agent._queue.put(Job(opamp_pb2.AgentToServer(), is_initial=is_initial))
    task_done = agent._queue.task_done

    def finish_job() -> None:
        task_done()
        agent._stop.set()

    with (
        mock.patch.object(Job, "delay", return_value=1.0),
        mock.patch.object(agent._stop, "wait", return_value=False) as wait,
        mock.patch.object(agent._queue, "task_done", side_effect=finish_job),
    ):
        agent._run_worker()

    wait.assert_called_once_with(expected_delay)
    assert client.send.call_count == 2
    assert client.send.call_args_list[0] == client.send.call_args_list[1]
    assert agent._queue.unfinished_tasks == 0


@pytest.mark.parametrize("max_retries", [0, 1])
def test_throttled_job_respects_stop_and_retry_limit(max_retries: int) -> None:
    client = mock.create_autospec(OpAMPClient, instance=True)
    client.send.side_effect = OpAMPThrottledException("throttled", 120.0)
    agent = OpAMPAgent(client=client, callbacks=_NoOpCallbacks())
    agent._queue.put(Job(opamp_pb2.AgentToServer(), max_retries=max_retries))
    task_done = agent._queue.task_done

    def finish_job() -> None:
        task_done()
        agent._stop.set()

    with (
        mock.patch.object(Job, "delay", return_value=1.0),
        mock.patch.object(agent._stop, "wait", return_value=True) as wait,
        mock.patch.object(agent._queue, "task_done", side_effect=finish_job),
    ):
        agent._run_worker()

    assert client.send.call_count == 1
    assert agent._queue.unfinished_tasks == 0
    if max_retries:
        wait.assert_called_once_with(120.0)
    else:
        wait.assert_not_called()


@pytest.mark.parametrize("succeeds", [False, True])
def test_send_completion_callback_runs_after_success_or_exhaustion(succeeds: bool) -> None:
    client = mock.create_autospec(OpAMPClient, instance=True)
    agent = OpAMPAgent(client=client, callbacks=_NoOpCallbacks(), max_retries=0)
    callback = mock.Mock()

    def send(data: bytes) -> opamp_pb2.ServerToAgent:
        agent._stop.set()
        if not succeeds:
            raise ConnectionError("request failed")
        return opamp_pb2.ServerToAgent()

    client.send.side_effect = send
    agent.send(opamp_pb2.AgentToServer(), callback=callback)
    agent._run_worker()

    callback.assert_called_once_with()
    assert agent._queue.unfinished_tasks == 0


def test_agent_can_call_agent_stop_before_start():
    agent = OpAMPAgent(interval=30, client=mock.Mock(), callbacks=_NoOpCallbacks())
    agent.stop()


def test_agent_send_warns_without_worker_thread(caplog):
    agent = OpAMPAgent(interval=30, client=mock.Mock(), callbacks=_NoOpCallbacks())
    agent.send(payload="payload")

    assert caplog.record_tuples == [
        (
            "opentelemetry._opamp.agent",
            logging.WARNING,
            "Called send() but worker thread is not alive. Worker threads is started with start()",
        )
    ]


def test_agent_retries_before_max_attempts(caplog):
    caplog.set_level(logging.DEBUG, logger="opentelemetry._opamp.agent")

    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    client_mock = mock.Mock()
    connection_message = mock.Mock()
    connection_message.HasField.return_value = False
    connection_message.flags = 0
    server_message = mock.Mock()
    server_message.HasField.return_value = False
    server_message.flags = 0
    disconnection_message = mock.Mock()
    client_mock.send.side_effect = [
        connection_message,
        Exception("fail"),
        server_message,
        disconnection_message,
    ]
    agent = OpAMPAgent(
        interval=30,
        client=client_mock,
        callbacks=cb,
        initial_backoff=0,
    )
    agent.start()
    agent.send(payload="payload")
    # wait for the queue to be consumed
    sleep(0.1)
    agent.stop()

    assert client_mock.send.call_count == 4
    assert cb.on_message.call_count == 2
    assert cb.on_connect.call_count == 2
    assert cb.on_connect_failed.call_count == 1


def test_agent_stops_after_max_attempts(caplog):
    caplog.set_level(logging.DEBUG, logger="opentelemetry._opamp.agent")

    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    client_mock = mock.Mock()
    connection_message = mock.Mock()
    connection_message.HasField.return_value = False
    connection_message.flags = 0
    disconnection_message = mock.Mock()
    exc1 = Exception("fail1")
    exc2 = Exception("fail2")
    client_mock.send.side_effect = [
        connection_message,
        exc1,
        exc2,
        disconnection_message,
    ]
    agent = OpAMPAgent(
        interval=30,
        client=client_mock,
        callbacks=cb,
        max_retries=1,
        initial_backoff=0,
    )
    agent.start()
    agent.send(payload="payload")
    # wait for the queue to be consumed
    sleep(0.1)
    agent.stop()

    assert client_mock.send.call_count == 4
    assert cb.on_message.call_count == 1
    assert cb.on_connect_failed.call_count == 2
    cb.on_connect_failed.assert_any_call(agent, client_mock, exc1)
    cb.on_connect_failed.assert_any_call(agent, client_mock, exc2)


def test_agent_send_enqueues_job():
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    client_mock = mock.Mock()
    msg = mock.Mock()
    msg.HasField.return_value = False
    msg.flags = 0
    client_mock.send.return_value = msg

    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=cb)
    agent.start()
    # wait for the queue to be consumed
    sleep(0.1)
    # on_message called for connection message
    assert cb.on_message.call_count == 1
    agent.send(payload="payload")
    # wait for the queue to be consumed
    sleep(0.1)
    agent.stop()

    # on_message called once for connection and once for our message
    assert cb.on_message.call_count == 2


def test_on_error_called_without_on_message_for_error_response():
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    client_mock = mock.Mock()

    error_response = opamp_pb2.ServerErrorResponse(
        error_message="server error",
    )
    server_msg = opamp_pb2.ServerToAgent(
        error_response=error_response,
    )
    # connection message (no error)
    conn_msg = opamp_pb2.ServerToAgent()

    client_mock.send.side_effect = [
        conn_msg,  # connection
        server_msg,  # message with error_response
        mock.Mock(),  # disconnect
    ]
    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=cb)
    agent.start()
    agent.send(payload="payload")
    sleep(0.1)
    agent.stop()

    # on_message called only for connection (not for error_response message)
    assert cb.on_message.call_count == 1
    # on_error called for the message with error_response
    cb.on_error.assert_called_once_with(agent, client_mock, error_response)


def test_on_error_not_called_without_error_response():
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    client_mock = mock.Mock()

    server_msg = opamp_pb2.ServerToAgent()
    client_mock.send.side_effect = [
        server_msg,  # connection
        server_msg,  # message without error_response
        mock.Mock(),  # disconnect
    ]
    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=cb)
    agent.start()
    agent.send(payload="payload")
    sleep(0.1)
    agent.stop()

    assert cb.on_message.call_count == 2
    cb.on_error.assert_not_called()


def test_dispatch_order_with_error():
    """Verify that error_response skips on_message: on_connect -> on_error."""
    call_order = []
    client_mock = mock.Mock()

    error_response = opamp_pb2.ServerErrorResponse(
        error_message="err",
    )
    server_msg = opamp_pb2.ServerToAgent(
        error_response=error_response,
    )

    class OrderTrackingCallbacks(OpAMPCallbacks):
        def on_connect(self, agent, client):
            call_order.append("on_connect")

        def on_message(self, agent, client, message):
            call_order.append("on_message")

        def on_error(self, agent, client, error_response):
            call_order.append("on_error")

    client_mock.send.side_effect = [
        server_msg,  # connection message with error
        mock.Mock(),  # disconnect
    ]
    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=OrderTrackingCallbacks())
    agent.start()
    sleep(0.1)
    agent.stop()

    assert call_order == ["on_connect", "on_error"]


def test_dispatch_order_without_error():
    """Verify normal dispatch order: on_connect -> on_message."""
    call_order = []
    client_mock = mock.Mock()

    server_msg = opamp_pb2.ServerToAgent()

    class OrderTrackingCallbacks(OpAMPCallbacks):
        def on_connect(self, agent, client):
            call_order.append("on_connect")

        def on_message(self, agent, client, message):
            call_order.append("on_message")

        def on_error(self, agent, client, error_response):
            call_order.append("on_error")

    client_mock.send.side_effect = [
        server_msg,  # connection message, no error
        mock.Mock(),  # disconnect
    ]
    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=OrderTrackingCallbacks())
    agent.start()
    sleep(0.1)
    agent.stop()

    assert call_order == ["on_connect", "on_message"]


def test_report_full_state_flag_triggers_full_state_send():
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    client_mock = mock.Mock()

    conn_msg = opamp_pb2.ServerToAgent()
    flag_msg = opamp_pb2.ServerToAgent(
        flags=opamp_pb2.ServerToAgentFlags_ReportFullState,
    )

    no_flag_msg = opamp_pb2.ServerToAgent()
    client_mock.send.side_effect = [
        conn_msg,  # connection
        flag_msg,  # response with ReportFullState
        no_flag_msg,  # full state response
        no_flag_msg,  # disconnect
    ]
    client_mock.build_full_state_message.return_value = b"full-state"

    agent = OpAMPAgent(interval=30, client=client_mock, callbacks=cb)
    agent.start()
    agent.send(payload="payload")
    sleep(0.2)
    agent.stop()

    client_mock.build_full_state_message.assert_called()


def test_heartbeats_queued_behind_a_slow_request_are_numbered_when_sent(agent_factory):
    transport = _RecordingTransport(hold=2)
    client = _client(transport)
    agent = agent_factory(interval=0.01, client=client, callbacks=_NoOpCallbacks())
    agent.start()
    assert transport.held.wait(5)
    # the first heartbeat is in flight: let a few more queue up behind it
    _wait_for(lambda: agent._queue.qsize() >= 2)
    agent._schedule = False
    transport.release.set()
    _wait_until_idle(agent)
    agent.stop()

    assert len(transport.sent) >= 5
    assert transport.sequence_nums() == list(range(len(transport.sent)))


def test_message_sent_from_on_message_behind_queued_heartbeats_is_numbered_when_sent(agent_factory):
    # As distros do: answer a remote config with a status message from on_message.
    class Callbacks(OpAMPCallbacks):
        def on_message(self, agent, client, message):
            if message.remote_config is None:
                return
            status = client.update_remote_config_status(
                remote_config_hash=message.remote_config.config_hash,
                status=opamp_pb2.RemoteConfigStatuses_APPLIED,
            )
            if status is not None:
                agent.send(client.build_remote_config_status_response_message(status))

    remote_config = opamp_pb2.ServerToAgent(remote_config=opamp_pb2.AgentRemoteConfig(config_hash=b"1234"))
    transport = _RecordingTransport(hold=2, responses=[opamp_pb2.ServerToAgent(), remote_config])
    agent = agent_factory(interval=0.01, client=_client(transport), callbacks=Callbacks())
    agent.start()
    assert transport.held.wait(5)
    # the first heartbeat is in flight and its reply carries a remote config: let more
    # heartbeats queue up before the status message is queued behind them
    _wait_for(lambda: agent._queue.qsize() >= 2)
    agent._schedule = False
    transport.release.set()
    _wait_until_idle(agent)
    agent.stop()

    assert transport.sequence_nums() == list(range(len(transport.sent)))
    assert any(message.HasField("remote_config_status") for message in transport.sent[3:])


def test_retried_message_keeps_its_sequence_num(agent_factory):
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    transport = _RecordingTransport(
        fail={2},
        responses=[opamp_pb2.ServerToAgent(flags=opamp_pb2.ServerToAgentFlags_ReportFullState)],
    )
    agent = agent_factory(interval=30, client=_client(transport), callbacks=cb, initial_backoff=0)
    agent.start()
    _wait_for(lambda: len(transport.sent) == 2)
    _wait_until_idle(agent)
    agent.stop()

    # connection, full state report (sent on the second attempt), disconnect
    assert [message.sequence_num for message in transport.attempts] == [0, 1, 1, 2]
    assert transport.sequence_nums() == [0, 1, 2]
    assert transport.sent[1].HasField("agent_description")
    assert cb.on_connect_failed.call_count == 1


def test_dropped_message_leaves_a_gap_in_sequence_nums(agent_factory):
    transport = _RecordingTransport(fail={2, 3})
    client = _client(transport)
    agent = agent_factory(interval=30, client=client, callbacks=_NoOpCallbacks(), initial_backoff=0)
    agent.start()
    agent.send(client.build_heartbeat_message(), max_retries=1)
    agent.send(client.build_heartbeat_message())
    _wait_until_idle(agent)
    agent.stop()

    # the server can tell that it missed a message and ask for a full state report
    assert transport.sequence_nums() == [0, 2, 3]


@pytest.mark.parametrize("encoded", [False, True], ids=["protobuf", "bytes"])
@pytest.mark.parametrize("retry", [False, True], ids=["first-attempt", "retry"])
def test_queued_message_takes_the_instance_uid_when_sent(
    agent_factory: Callable[..., OpAMPAgent], encoded: bool, retry: bool
) -> None:
    new_uid = b"\x01" * 16
    response = opamp_pb2.ServerToAgent(agent_identification=opamp_pb2.AgentIdentification(new_instance_uid=new_uid))
    transport = _RecordingTransport(hold=1, fail={2} if retry else (), responses=[response])
    client = _client(transport)
    agent = agent_factory(interval=30, client=client, callbacks=_NoOpCallbacks(), initial_backoff=0)
    agent.start()
    assert transport.held.wait(5)
    # Queue an old-UID payload before the server's response assigns a new UID.
    heartbeat = client.build_heartbeat_message()
    agent.send(heartbeat.SerializeToString() if encoded else heartbeat)
    transport.release.set()
    _wait_until_idle(agent)
    agent.stop()

    assert transport.sequence_nums() == [0, 1, 2]
    assert transport.sent[0].instance_uid == heartbeat.instance_uid != new_uid
    assert all(message.instance_uid == new_uid for message in transport.attempts[1:])
    assert [message.sequence_num for message in transport.attempts] == ([0, 1, 1, 2] if retry else [0, 1, 2])
    if retry:
        assert transport.attempts[1] == transport.attempts[2]


def test_full_state_report_follows_messages_sent_from_on_message(agent_factory):
    class Callbacks(OpAMPCallbacks):
        def on_message(self, agent, client, message):
            status = client.update_remote_config_status(
                remote_config_hash=b"1234", status=opamp_pb2.RemoteConfigStatuses_APPLIED
            )
            if status is not None:
                agent.send(client.build_remote_config_status_response_message(status))

    transport = _RecordingTransport(
        responses=[opamp_pb2.ServerToAgent(flags=opamp_pb2.ServerToAgentFlags_ReportFullState)],
    )
    agent = agent_factory(interval=30, client=_client(transport), callbacks=Callbacks())
    agent.start()
    _wait_for(lambda: len(transport.sent) == 3)
    _wait_until_idle(agent)
    agent.stop()

    # connection, remote config status, full state report, disconnect
    assert transport.sequence_nums() == [0, 1, 2, 3]
    assert transport.sent[2].HasField("agent_description")
    assert transport.sent[2].remote_config_status.last_remote_config_hash == b"1234"


def test_send_numbers_bytes_payload_when_sent(agent_factory):
    transport = _RecordingTransport()
    client = _client(transport)
    agent = agent_factory(interval=30, client=client, callbacks=_NoOpCallbacks())
    agent.start()
    stale = opamp_pb2.AgentToServer(instance_uid=b"\x02" * 16, sequence_num=41, capabilities=client._capabilities)
    agent.send(stale.SerializeToString())
    _wait_until_idle(agent)
    agent.stop()

    # connection, the bytes, disconnect
    assert transport.sequence_nums() == [0, 1, 2]
    assert transport.sent[1].instance_uid == client._instance_uid
    assert transport.sent[1].capabilities == client._capabilities


def test_send_copies_the_message_before_queueing(agent_factory):
    transport = _RecordingTransport(hold=1)
    client = _client(transport)
    agent = agent_factory(interval=30, client=client, callbacks=_NoOpCallbacks())
    agent.start()
    assert transport.held.wait(5)
    payload = client.build_remote_config_status_response_message(
        opamp_pb2.RemoteConfigStatus(last_remote_config_hash=b"original")
    )
    agent.send(payload)
    payload.remote_config_status.last_remote_config_hash = b"changed"
    agent.send(payload)
    transport.release.set()
    _wait_until_idle(agent)
    agent.stop()

    assert [message.remote_config_status.last_remote_config_hash for message in transport.sent[1:3]] == [
        b"original",
        b"changed",
    ]
    assert payload.remote_config_status.last_remote_config_hash == b"changed"
    assert transport.sequence_nums() == [0, 1, 2, 3]


def test_start_raises_if_the_connection_message_cannot_be_built(agent_factory):
    client_mock = mock.Mock()
    client_mock.build_full_state_message.side_effect = ValueError("boom")
    agent = agent_factory(interval=30, client=client_mock, callbacks=_NoOpCallbacks())
    with pytest.raises(ValueError, match="boom"):
        agent.start()
    agent.stop()


def test_job_is_dropped_when_its_payload_is_not_a_message(caplog, agent_factory):
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    transport = _RecordingTransport()
    client = _client(transport)
    agent = agent_factory(interval=30, client=client, callbacks=cb)
    agent.start()

    broken_callback = mock.Mock()
    heartbeat_callback = mock.Mock()
    agent.send(b"not a message", callback=broken_callback)
    agent.send(client.build_heartbeat_message(), callback=heartbeat_callback)
    _wait_until_idle(agent)
    agent.stop()

    # not retried, and nothing was sent for it: connection, heartbeat, disconnect
    broken_callback.assert_not_called()
    heartbeat_callback.assert_called_once_with()
    assert transport.sequence_nums() == [0, 1, 2]
    cb.on_connect_failed.assert_not_called()
    assert "Failed to prepare message" in caplog.text


def test_invalid_connection_payload_does_not_enable_heartbeats(agent_factory, caplog):
    transport = _RecordingTransport()
    client = _client(transport)
    agent = agent_factory(interval=0.01, client=client, callbacks=_NoOpCallbacks())
    with mock.patch.object(client, "build_full_state_message", return_value=b"not a message"):
        agent.start()
        _wait_until_idle(agent)

    assert not agent._schedule
    assert agent._worker.is_alive()
    assert not transport.attempts
    assert "Failed to prepare message" in caplog.text


def test_agent_identification_updates_instance_uid_before_on_message() -> None:
    new_uid = b"\x01" * 16
    observed_uids: list[bytes] = []
    client = _client(_RecordingTransport())
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    cb.on_message.side_effect = lambda _agent, callback_client, _message: observed_uids.append(
        callback_client._instance_uid
    )
    agent = OpAMPAgent(interval=30, client=client, callbacks=cb)
    agent._process_message(
        opamp_pb2.ServerToAgent(agent_identification=opamp_pb2.AgentIdentification(new_instance_uid=new_uid))
    )

    assert observed_uids == [new_uid]
    cb.on_message.assert_called_once()
    cb.on_error.assert_not_called()


def test_agent_identification_applies_to_full_state_report(agent_factory: Callable[..., OpAMPAgent]) -> None:
    new_uid = b"\x01" * 16
    response = opamp_pb2.ServerToAgent(
        agent_identification=opamp_pb2.AgentIdentification(new_instance_uid=new_uid),
        flags=opamp_pb2.ServerToAgentFlags_ReportFullState,
    )
    transport = _RecordingTransport(responses=[response])
    agent = agent_factory(interval=30, client=_client(transport), callbacks=_NoOpCallbacks())
    agent.start()
    _wait_for(lambda: len(transport.sent) == 2)
    _wait_until_idle(agent)
    agent.stop()

    assert transport.sequence_nums() == [0, 1, 2]
    assert transport.sent[0].instance_uid != new_uid
    assert transport.sent[1].HasField("agent_description")
    assert transport.sent[1].instance_uid == new_uid


def test_agent_identification_applied_with_error_response() -> None:
    new_uid = b"\x01" * 16
    observed_uids: list[bytes] = []
    client = _client(_RecordingTransport())
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    cb.on_error.side_effect = lambda _agent, callback_client, _error: observed_uids.append(
        callback_client._instance_uid
    )
    agent = OpAMPAgent(interval=30, client=client, callbacks=cb)

    error_response = opamp_pb2.ServerErrorResponse(error_message="duplicate instance_uid")
    agent._process_message(
        opamp_pb2.ServerToAgent(
            error_response=error_response,
            agent_identification=opamp_pb2.AgentIdentification(new_instance_uid=new_uid),
        )
    )

    assert observed_uids == [new_uid]
    cb.on_error.assert_called_once_with(agent, client, error_response)
    cb.on_message.assert_not_called()


@pytest.mark.parametrize(
    "new_uid, error",
    [
        (b"", "instance_uid must be 16 bytes, got 0"),
        (b"\x01" * 8, "instance_uid must be 16 bytes, got 8"),
        (b"\x01" * 17, "instance_uid must be 16 bytes, got 17"),
        (bytes(16), "instance_uid must not be all zeros"),
    ],
    ids=["empty", "short", "long", "zero"],
)
@pytest.mark.parametrize("with_error_response", [False, True])
def test_invalid_agent_identification_is_ignored(
    caplog: pytest.LogCaptureFixture, new_uid: bytes, error: str, with_error_response: bool
) -> None:
    client = _client(_RecordingTransport())
    old_uid = client._instance_uid
    cb = mock.create_autospec(OpAMPCallbacks, instance=True)
    agent = OpAMPAgent(interval=30, client=client, callbacks=cb)
    response = opamp_pb2.ServerToAgent(agent_identification=opamp_pb2.AgentIdentification(new_instance_uid=new_uid))
    if with_error_response:
        response.error_response.error_message = "duplicate instance_uid"

    agent._process_message(response)

    assert client._instance_uid == old_uid
    assert caplog.record_tuples == [
        (
            "opentelemetry._opamp.agent",
            logging.WARNING,
            f"Ignoring agent_identification: {error}",
        )
    ]
    if with_error_response:
        cb.on_error.assert_called_once_with(agent, client, response.error_response)
        cb.on_message.assert_not_called()
    else:
        cb.on_message.assert_called_once()
        cb.on_error.assert_not_called()


def test_safe_invoke_logs_error(caplog):
    caplog.set_level(logging.ERROR, logger="opentelemetry._opamp.agent")

    def bad_callback():
        raise ValueError("boom")

    _safe_invoke(bad_callback)

    assert any("Error when invoking function 'bad_callback'" in record.message for record in caplog.records)


def test_safe_invoke_does_not_propagate():
    def bad_callback():
        raise RuntimeError("should not propagate")

    # Should not raise
    _safe_invoke(bad_callback)


def test_can_instantiate_job():
    job = Job(payload="payload")

    assert isinstance(job, Job)


def test_job_should_retry():
    job = Job(payload="payload")
    assert job.attempt == 0
    assert job.max_retries == 1
    assert job.should_retry() is True

    job.attempt += 1
    assert job.should_retry() is True

    job.attempt += 1
    assert job.should_retry() is False


def test_job_delay():
    job = Job(payload="payload")

    assert job.initial_backoff == 1
    job.attempt = 1
    assert job.initial_backoff * 0.8 <= job.delay() <= job.initial_backoff * 1.2

    job.attempt = 2
    assert 2 * job.initial_backoff * 0.8 <= job.delay() <= 2 * job.initial_backoff * 1.2

    job.attempt = 3
    assert (2**2) * job.initial_backoff * 0.8 <= job.delay() <= (2**2) * job.initial_backoff * 1.2


def test_job_delay_has_jitter():
    job = Job(payload="payload")
    job.attempt = 1
    assert len({job.delay() for i in range(10)}) > 1
