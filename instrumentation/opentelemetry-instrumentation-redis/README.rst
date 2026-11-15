OpenTelemetry Redis Instrumentation
===================================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-redis.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-redis/

This library allows tracing requests made by the Redis library.

Installation
------------

::

    pip install opentelemetry-instrumentation-redis


redis metric types
------------------

With the ``database`` or ``database/dup`` semconv opt-in the following metrics are reported.

Common tags: ``db.client.connection.pool.name`` (connection metrics).

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Specific attributes
   * - ``db.client.operation.duration``
     - Histogram (s)
     - Duration of commands and pipelines
     - ``db.system.name``, ``db.namespace``, ``db.operation.name``, ``server.address``, ``server.port``, ``error.type``
   * - ``db.client.connection.count``
     - ObservableUpDownCounter ({connection})
     - Number of connections in the ``idle`` or ``used`` state
     - ``db.client.connection.state``
   * - ``db.client.connection.max``
     - ObservableUpDownCounter ({connection})
     - Maximum number of open connections allowed (bounded pools only)
     - —

``db.system.name`` is ``redis`` and ``db.operation.name`` is the command name
(``BATCH <command>`` for a pipeline of identical commands, ``BATCH`` otherwise).
``db.client.connection.pool.name`` is ``host:port/db`` and ``error.type`` is only present
on failures.


References
----------

* `OpenTelemetry Redis Instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/redis/redis.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
