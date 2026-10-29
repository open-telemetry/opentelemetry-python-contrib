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

* `messaging.client.operation.duration` (seconds) - Duration of `send` (until the broker acknowledged the message), `getone` and `getmany`
* `messaging.client.sent.messages` ({message}) - Number of messages sent by the producer
* `messaging.client.consumed.messages` ({message}) - Number of messages returned by `getone` and `getmany`
* `messaging.kafka.consumer.lag` ({message}) - Number of messages between the last consumed offset and the high watermark of every assigned partition (not defined by the semantic conventions yet)

The metrics have the `messaging.system` (`kafka`), `messaging.operation.name`,
`messaging.destination.name`, `messaging.destination.partition.id`,
`messaging.consumer.group.name` (consumers only) and, on failures, `error.type`
attributes. `messaging.client.operation.duration` also has the `messaging.operation.type`
attribute and `messaging.kafka.consumer.lag` the `messaging.client.id` attribute.


References
----------

* `OpenTelemetry aiokafka Instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/aiokafka/aiokafka.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
