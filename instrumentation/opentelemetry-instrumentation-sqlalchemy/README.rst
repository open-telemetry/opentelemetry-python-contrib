OpenTelemetry SQLAlchemy Instrumentation
========================================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-sqlalchemy.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-sqlalchemy/

This library allows tracing requests made by the SQLAlchemy library.

Installation
------------

::

    pip install opentelemetry-instrumentation-sqlalchemy


sqlalchemy metric types
-----------------------

``db.client.connection.count`` is always reported; with the ``database`` or ``database/dup``
semconv opt-in the following metrics are reported as well.

Common tags: ``db.client.connection.pool.name`` (all connection metrics).

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Specific attributes
   * - ``db.client.connection.count``
     - UpDownCounter ({connection})
     - Number of connections in the ``idle`` or ``used`` state
     - ``db.client.connection.state``
   * - ``db.client.connection.max``
     - ObservableUpDownCounter ({connection})
     - Maximum number of open connections allowed (``QueuePool`` only)
     - —
   * - ``db.client.connection.idle.max``
     - ObservableUpDownCounter ({connection})
     - Maximum number of idle open connections allowed (``QueuePool`` only)
     - —
   * - ``db.client.connection.pending_requests``
     - UpDownCounter ({request})
     - Number of pending requests for an open connection
     - —
   * - ``db.client.connection.timeouts``
     - Counter ({timeout})
     - Number of connection timeouts
     - —
   * - ``db.client.connection.create_time``
     - Histogram (s)
     - Time it took to create a new connection
     - —
   * - ``db.client.connection.wait_time``
     - Histogram (s)
     - Time it took to obtain an open connection from the pool
     - —
   * - ``db.client.connection.use_time``
     - Histogram (s)
     - Time between borrowing a connection and returning it to the pool
     - —
   * - ``db.client.operation.duration``
     - Histogram (s)
     - Duration of database client operations
     - ``db.system.name``, ``db.namespace``, ``db.operation.name``, ``server.address``, ``server.port``, ``error.type``

``db.client.connection.max`` and ``db.client.connection.idle.max`` are reported for
``QueuePool`` engines only and ``error.type`` is only present on failures. See the
`database semantic conventions
<https://opentelemetry.io/docs/specs/semconv/database/>`_ for more information.


References
----------

* `SQLAlchemy Project <https://www.sqlalchemy.org/>`_
* `OpenTelemetry SQLAlchemy Tracing <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/sqlalchemy/sqlalchemy.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_