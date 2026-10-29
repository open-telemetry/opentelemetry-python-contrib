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

With the `database` or `database/dup` semconv opt-in the following metrics are reported:

* `db.client.operation.duration` (seconds) - Duration of commands and pipelines
* `db.client.connection.count` ({connection}) - Number of connections in the `idle` or `used` state
* `db.client.connection.max` ({connection}) - Maximum number of open connections allowed (bounded pools only)

`db.client.operation.duration` has the `db.system.name` (`redis`), `db.namespace`,
`db.operation.name` (the command name, `BATCH <command>` for a pipeline of identical
commands, `BATCH` otherwise), `server.address`, `server.port` and, on failures,
`error.type` attributes. The connection metrics have the `db.client.connection.pool.name`
(`host:port/db`) attribute and `db.client.connection.count` the `db.client.connection.state`
attribute.


References
----------

* `OpenTelemetry Redis Instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/redis/redis.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
