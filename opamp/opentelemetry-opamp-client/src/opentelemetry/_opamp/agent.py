# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import atexit
import logging
import queue
import random
import threading
from collections.abc import Callable
from typing import Any

from opentelemetry._opamp.callbacks import MessageData, OpAMPCallbacks
from opentelemetry._opamp.client import OpAMPClient
from opentelemetry._opamp.proto import opamp_pb2

logger = logging.getLogger(__name__)


def _safe_invoke(function: Callable[..., Any], *args: Any) -> None:
    function_name = "<unknown>"
    try:
        function_name = function.__name__
        function(*args)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("Error when invoking function '%s'", function_name, exc_info=exc)


class _Job:
    """
    Represents a single request job, with retry/backoff metadata.

    The payload is an AgentToServer message, or bytes encoding one. The worker sets its
    instance UID and sequence number when it picks up the job, and retries send the same
    message.
    """

    def __init__(
        self,
        payload: opamp_pb2.AgentToServer | bytes,
        max_retries: int = 1,
        initial_backoff: float = 1.0,
        callback: Callable[..., None] | None = None,
        is_initial: bool = False,
        is_heartbeat: bool = False,
    ) -> None:
        if isinstance(payload, opamp_pb2.AgentToServer):
            queued_message = opamp_pb2.AgentToServer()
            queued_message.CopyFrom(payload)
            payload = queued_message
        self.payload = payload
        self.attempt = 0
        self.max_retries = max_retries
        self.initial_backoff = initial_backoff
        self._backoff = initial_backoff
        # callback is called after OpAMP message handler is executed
        self.callback = callback
        self.is_initial: bool = is_initial
        self.is_heartbeat = is_heartbeat

    def __repr__(self) -> str:
        if isinstance(self.payload, opamp_pb2.AgentToServer):
            fields = ",".join(field.name for field, _ in self.payload.ListFields())
            return f"<_Job AgentToServer({fields})>"
        return f"<_Job {type(self.payload).__name__}>"

    def should_retry(self) -> bool:
        """Checks if we should retry again"""
        return self.attempt <= self.max_retries

    def delay(self) -> float:
        """Calculate the delay before next retry

        Delay is capped at 60 seconds before applying 20% jitter"""
        max_delay = 60.0
        jitter = random.uniform(0.8, 1.2)
        if self.is_initial:
            delay = min(self._backoff, max_delay)
            self._backoff = min(delay * 2, max_delay)
            return delay * jitter
        assert self.attempt > 0
        delay = min(self.initial_backoff * (2 ** (self.attempt - 1)), max_delay)
        return delay * jitter


class OpAMPAgent:
    """
    OpAMPAgent handles:
      - periodic “heartbeat” calls enqueued at a fixed interval
      - on-demand calls via send()
      - exponential backoff retry on failures
      - immediate cancellation of all jobs on shutdown
    """

    def __init__(
        self,
        *,
        interval: float = 30,
        callbacks: OpAMPCallbacks,
        max_retries: int = 10,
        heartbeat_max_retries: int = 1,
        initial_backoff: float = 1.0,
        client: OpAMPClient,
    ):
        """
        :param interval: seconds between heartbeat calls
        :param callbacks: OpAMPCallbacks instance for receiving client events
        :param max_retries: how many times to retry a failed job for ad-hoc messages
        :param heartbeat_max_retries: how many times to retry an heartbeat failed job
        :param initial_backoff: base seconds for exponential backoff
        :param client: an OpAMPClient instance

        The initial state report retries until a response is received or the agent is
        stopped. Its backoff is capped at 60 seconds before applying jitter.
        """
        self._interval = interval
        self._callbacks = callbacks
        self._max_retries = max_retries
        self._heartbeat_max_retries = heartbeat_max_retries
        self._initial_backoff = initial_backoff

        self._queue: queue.Queue[_Job] = queue.Queue()
        self._heartbeat_pending = threading.Event()
        self._stop = threading.Event()

        self._worker = threading.Thread(name="OpAMPAgentWorker", target=self._run_worker, daemon=True)
        self._scheduler = threading.Thread(name="OpAMPAgentScheduler", target=self._run_scheduler, daemon=True)
        # start scheduling only after connection with server has been established
        self._schedule = False

        self._client = client

    def _enable_scheduler(self) -> None:
        self._schedule = True
        logger.debug("Connected with endpoint, enabling heartbeat")

    def start(self) -> None:
        """
        Starts the scheduler and worker threads.
        """
        self._stop.clear()
        self._worker.start()
        self._scheduler.start()

        atexit.register(self.stop)

        # enqueue the connection message so we can then enable heartbeat
        payload = self._client.build_full_state_message()
        self._queue.put(
            _Job(
                payload,
                max_retries=self._max_retries,
                initial_backoff=self._initial_backoff,
                is_initial=True,
            )
        )

    def send(
        self,
        payload: opamp_pb2.AgentToServer | bytes,
        max_retries: int | None = None,
        callback: Callable[..., None] | None = None,
    ) -> None:
        """
        Enqueue an on-demand request, copying protobuf messages so callers can reuse them.

        :param payload: the AgentToServer message to send, usually from one of the client's
            build_*_message methods, or bytes encoding one. Its instance UID and sequence
            number are set when it is sent, so messages are numbered in the order they are
            sent by the worker and carry the instance UID current at that point.
        :param callback: called after the message has been sent, or sending it has failed,
            and the response has been handled. Not called if the payload is not a valid
            AgentToServer message.
        """
        if not self._worker.is_alive():
            logger.warning("Called send() but worker thread is not alive. Worker threads is started with start()")

        if max_retries is None:
            max_retries = self._max_retries
        job = _Job(
            payload,
            max_retries=max_retries,
            initial_backoff=self._initial_backoff,
            callback=callback,
        )
        self._queue.put(job)
        logger.debug("On-demand job enqueued: %r", job)

    def _run_scheduler(self) -> None:
        """
        After we made a connection, periodically enqueue “heartbeat” jobs until stop is signaled.
        """
        while not self._stop.wait(self._interval):
            if self._schedule and not self._heartbeat_pending.is_set():
                job = _Job(
                    payload=self._client.build_heartbeat_message(),
                    max_retries=self._heartbeat_max_retries,
                    initial_backoff=self._initial_backoff,
                    is_heartbeat=True,
                )
                self._heartbeat_pending.set()
                self._queue.put(job)
                logger.debug("Periodic job enqueued")

    def _finish_job(self, job: _Job) -> None:
        if job.is_heartbeat:
            self._heartbeat_pending.clear()
        self._queue.task_done()

    def _run_worker(self) -> None:
        """
        Worker loop: pull jobs, attempt the message handler, retry on failure with backoff.
        """
        # pylint: disable=broad-exception-caught
        while not self._stop.is_set():
            try:
                job: _Job = self._queue.get(timeout=1)
            except queue.Empty:
                continue

            try:
                prepared_message = self._client.prepare_message(job.payload)
            except Exception:
                # nothing was sent, so the job's callback is not called either
                logger.exception("Failed to prepare message for job %r, dropping it", job)
                self._finish_job(job)
                continue

            response = None
            while not self._stop.is_set():
                try:
                    response = self._client.send(prepared_message)
                    _safe_invoke(self._callbacks.on_connect, self, self._client)
                    logger.debug("Job succeeded: %r", job)
                    break
                except Exception as exc:
                    job.attempt += 1
                    _safe_invoke(
                        self._callbacks.on_connect_failed,
                        self,
                        self._client,
                        exc,
                    )
                    logger.warning(
                        "Job %r failed attempt %d/%s: %s",
                        job,
                        job.attempt,
                        "unlimited" if job.is_initial else job.max_retries + 1,
                        exc,
                    )

                    if not job.is_initial and not job.should_retry():
                        logger.error("Job %r dropped after max retries", job)
                        break

                    # exponential backoff with +/- 20% jitter, interruptible by stop event
                    delay = job.delay()
                    logger.debug("Retrying in %.1fs", delay)
                    if self._stop.wait(delay):
                        # stop requested during backoff: abandon job
                        logger.debug("Stop signaled, abandoning job %r", job)
                        break

            if response is not None:
                self._process_message(response)
                if job.is_initial:
                    self._enable_scheduler()

            try:
                if job.callback is not None:
                    job.callback()
            except Exception as exc:
                logging.warning("Callback for job failed: %s", exc)
            finally:
                self._finish_job(job)

    def _process_message(self, message: opamp_pb2.ServerToAgent) -> None:
        # The server may send a new instance UID alongside an error_response
        # (e.g. when rejecting a duplicate), so apply it first.
        if message.HasField("agent_identification"):
            try:
                self._client.update_instance_uid(message.agent_identification.new_instance_uid)
            except ValueError as exc:
                logger.warning("Ignoring agent_identification: %s", exc)

        if message.HasField("error_response"):
            _safe_invoke(
                self._callbacks.on_error,
                self,
                self._client,
                message.error_response,
            )
            return

        msg_data = MessageData.from_server_message(message)
        _safe_invoke(
            self._callbacks.on_message,
            self,
            self._client,
            msg_data,
        )

        # Built after on_message so that it includes any status the callback has just updated.
        if message.flags & opamp_pb2.ServerToAgentFlags_ReportFullState:
            logger.debug("Server requested full state report")
            self.send(self._client.build_full_state_message())

    def stop(self, timeout: float | None = None) -> None:
        """
        Signal server we are disconnecting and then threads to exit

        :param timeout: seconds to wait for each thread to join
        """

        # Before exiting send signal the server we are disconnecting to free our resources
        # This is not required by the spec but is helpful in practice
        logger.debug("Stopping OpAMPAgent: sending AgentDisconnect")
        payload = self._client.build_agent_disconnect_message()
        try:
            prepared_message = self._client.prepare_message(payload)
            self._client.send(prepared_message)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.debug("Stopping OpAMPAgent: failed to send AgentDisconnect message")

        logger.debug("Stopping OpAMPAgent: signaling threads")
        # Signal threads to exit
        self._stop.set()
        # don't crash if the user calls stop() before start() or calls stop() multiple times
        try:
            self._worker.join(timeout=timeout)
        except RuntimeError as exc:
            logger.warning("Stopping OpAMPAgent: worker thread failed to join %s", exc)
        try:
            self._scheduler.join(timeout=timeout)
        except RuntimeError as exc:
            logger.warning("Stopping OpAMPAgent: scheduler thread failed to join %s", exc)
        logger.debug("OpAMPAgent stopped")
