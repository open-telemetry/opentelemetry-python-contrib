OpenTelemetry gRPC Integration
==============================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-grpc.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-grpc/

Client and server interceptors for `gRPC Python`_.

.. _gRPC Python: https://grpc.github.io/grpc/python/grpc.html

Installation
------------

::

     pip install opentelemetry-instrumentation-grpc


grpc metric types
-----------------

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Attributes
   * - ``rpc.server.call.duration``
     - Histogram (s)
     - Duration of incoming RPCs, recorded by the server interceptors
     - ``rpc.system.name``, ``rpc.method``, ``rpc.response.status_code``, ``error.type``
   * - ``rpc.client.call.duration``
     - Histogram (s)
     - Duration of outgoing RPCs, recorded by the client interceptors
     - ``rpc.system.name``, ``rpc.method``, ``rpc.response.status_code``, ``error.type``

``rpc.system.name`` is ``grpc``, ``rpc.method`` is ``package.Service/Method``,
``rpc.response.status_code`` is the gRPC status name (e.g. ``OK``) and ``error.type``
is the gRPC status name of failed calls, ``None`` otherwise.


References
----------

* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_