OpenTelemetry aiokafka instrumentation
=======================================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-aiokafka.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-aiokafka/

Installation
------------

::

    pip install opentelemetry-instrumentation-aiokafka


aiokafka metric types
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
     - Duration of ``send`` (until the broker acknowledged the message), ``getone`` and ``getmany``
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.operation.type``, ``messaging.destination.name``, ``messaging.destination.partition.id``, ``messaging.consumer.group.name``, ``error.type``
   * - ``messaging.client.sent.messages``
     - Counter ({message})
     - Number of messages sent by the producer
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.destination.name``, ``messaging.destination.partition.id``, ``error.type``
   * - ``messaging.client.consumed.messages``
     - Counter ({message})
     - Number of messages returned by ``getone`` and ``getmany``
     - ``messaging.system``, ``messaging.operation.name``, ``messaging.destination.name``, ``messaging.destination.partition.id``, ``messaging.consumer.group.name``
   * - ``messaging.kafka.consumer.lag``
     - ObservableGauge ({message})
     - Number of messages between the last consumed offset and the high watermark of every assigned partition (not defined by the semantic conventions yet)
     - ``messaging.system``, ``messaging.destination.name``, ``messaging.destination.partition.id``, ``messaging.consumer.group.name``, ``messaging.client.id``

``messaging.system`` is ``kafka``, ``messaging.operation.name`` is ``send`` or ``receive``.
``messaging.destination.name`` and ``messaging.destination.partition.id`` are only present
when a single topic partition is involved, ``messaging.consumer.group.name`` only on the
consumer metrics and ``error.type`` only on failures.


References
----------

* `OpenTelemetry aiokafka Instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/aiokafka/aiokafka.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
