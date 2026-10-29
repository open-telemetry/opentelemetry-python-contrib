OpenTelemetry threading Instrumentation
=======================================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-threading.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-threading/

This library provides instrumentation for the `threading` module to ensure that
the OpenTelemetry context is propagated across threads. By default this
instrumentation does not produce any telemetry data on its own. It merely
ensures that the context is correctly propagated when threads are used.

Installation
------------

::

    pip install opentelemetry-instrumentation-threading


threading metric types
----------------------

When `OTEL_PYTHON_THREADING_EXECUTOR_METRICS_ENABLED` is `true`, the following metrics are
reported for `futures.ThreadPoolExecutor`:

* `executor.pool.size` ({thread}) - Current number of worker threads
* `executor.pool.max` ({thread}) - Maximum number of worker threads
* `executor.queued` ({task}) - Number of tasks waiting in the queue
* `executor.active` ({task}) - Number of tasks being executed
* `executor.completed` ({task}) - Number of executed tasks
* `executor.task.duration` (seconds) - Execution time of the tasks
* `executor.task.queue_time` (seconds) - Time the tasks spent in the queue

All metrics have the `executor.name` attribute (the `thread_name_prefix` of the executor,
or `ThreadPoolExecutor` when it was not set). `executor.completed` and `executor.task.duration`
also have the `error.type` attribute when the task raised an exception. These metrics are not
defined by the semantic conventions yet; their names follow the executor metrics of Micrometer.


References
----------

* `OpenTelemetry Threading Tracing <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/threading/threading.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
