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

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Attributes
   * - ``messaging.client.operation.duration``
     - Histogram (s)
     - Duration of ``Exchange.publish``
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.operation.type``, ``messaging.destination.name``, ``server.address``, ``server.port``, ``error.type``
   * - ``messaging.client.sent.messages``
     - Counter ({message})
     - Number of messages published with ``Exchange.publish``
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.destination.name``, ``server.address``, ``server.port``, ``error.type``
   * - ``messaging.process.duration``
     - Histogram (s)
     - Duration of the callbacks registered with ``Queue.consume``
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.destination.name``, ``server.address``, ``server.port``, ``error.type``
   * - ``messaging.client.consumed.messages``
     - Counter ({message})
     - Number of messages delivered to the ``Queue.consume`` callbacks
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.destination.name``, ``server.address``, ``server.port``, ``error.type``

``messaging.system`` is ``rabbitmq``, ``messaging.operation.name`` is ``publish`` or
``process`` and ``messaging.destination.name`` is the exchange name (``amq.default`` for
the default exchange) or the queue name. ``error.type`` is only present on failures and
``messaging.operation.type`` (``send``) only on ``messaging.client.operation.duration``.


References
----------

* `OpenTelemetry Aio-pika instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/aio_pika/aio_pika.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
