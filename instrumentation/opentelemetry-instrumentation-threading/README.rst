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

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Attributes
   * - ``executor.pool.size``
     - ObservableUpDownCounter ({thread})
     - Current number of worker threads
     - ``executor.name``
   * - ``executor.pool.max``
     - ObservableUpDownCounter ({thread})
     - Maximum number of worker threads
     - ``executor.name``
   * - ``executor.queued``
     - ObservableUpDownCounter ({task})
     - Number of tasks waiting in the queue
     - ``executor.name``
   * - ``executor.active``
     - UpDownCounter ({task})
     - Number of tasks being executed
     - ``executor.name``
   * - ``executor.completed``
     - Counter ({task})
     - Number of executed tasks
     - ``executor.name``, ``error.type``
   * - ``executor.task.duration``
     - Histogram (s)
     - Execution time of the tasks
     - ``executor.name``, ``error.type``
   * - ``executor.task.queue_time``
     - Histogram (s)
     - Time the tasks spent in the queue
     - ``executor.name``

All metrics have the ``executor.name`` attribute (the ``thread_name_prefix`` of the
executor, or ``ThreadPoolExecutor`` when it was not set). ``error.type`` is only present
when the task raised an exception. These metrics are not defined by the semantic
conventions yet; their names follow the executor metrics of Micrometer.


References
----------

* `OpenTelemetry Threading Tracing <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/threading/threading.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
