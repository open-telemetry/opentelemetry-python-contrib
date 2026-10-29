OpenTelemetry Aio-pika Instrumentation
======================================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-aio-pika.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-aio-pika/

This library allows tracing requests made by the Aio-pika library.

Installation
------------

::

    pip install opentelemetry-instrumentation-aio-pika


aio-pika metric types
---------------------

With the `messaging` or `messaging/dup` semconv opt-in the following metrics are reported:

* `messaging.client.operation.duration` (seconds) - Duration of `Exchange.publish`
* `messaging.client.sent.messages` ({message}) - Number of messages published with `Exchange.publish`
* `messaging.process.duration` (seconds) - Duration of the callbacks registered with `Queue.consume`
* `messaging.client.consumed.messages` ({message}) - Number of messages delivered to the `Queue.consume` callbacks

All metrics have the `messaging.system` (`rabbitmq`), `messaging.operation.name`,
`messaging.destination.name` (the exchange name, `amq.default` for the default exchange,
or the queue name), `server.address`, `server.port` and, on failures, `error.type`
attributes. `messaging.client.operation.duration` also has the `messaging.operation.type`
(`send`) attribute.


References
----------

* `OpenTelemetry Aio-pika instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/aio_pika/aio_pika.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
