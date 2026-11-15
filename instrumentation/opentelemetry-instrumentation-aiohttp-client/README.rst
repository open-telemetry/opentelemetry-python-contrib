OpenTelemetry aiohttp client Integration
========================================

|pypi|

.. |pypi| image:: https://badge.fury.io/py/opentelemetry-instrumentation-aiohttp-client.svg
   :target: https://pypi.org/project/opentelemetry-instrumentation-aiohttp-client/

This library allows tracing HTTP requests made by the
`aiohttp client <https://docs.aiohttp.org/en/stable/client.html>`_ library.

Installation
------------

::

     pip install opentelemetry-instrumentation-aiohttp-client


aiohttp client metric types
---------------------------

With the `http` or `http/dup` semconv opt-in the following metrics are reported in addition
to `http.client.request.duration`:

.. list-table::
   :header-rows: 1

   * - Metric
     - Type
     - Description
     - Attributes
   * - ``http.client.request.body.size``
     - Histogram (By)
     - Size of the request body (sum of the sent chunks, or the ``Content-Length`` request header)
     - ``http.request.method``, ``http.response.status_code``, ``error.type``, ``network.protocol.version``, ``server.address``, ``server.port``
   * - ``http.client.response.body.size``
     - Histogram (By)
     - Size of the response body (the ``Content-Length`` response header)
     - ``http.request.method``, ``http.response.status_code``, ``error.type``, ``network.protocol.version``, ``server.address``, ``server.port``
   * - ``http.client.active_requests``
     - UpDownCounter ({request})
     - Number of active HTTP requests
     - ``http.request.method``, ``server.address``, ``server.port``
   * - ``http.client.open_connections``
     - UpDownCounter ({connection})
     - Number of ``active`` or ``idle`` connections of the connectors of the instrumented sessions
     - ``http.connection.state``, ``server.address``, ``server.port``, ``url.scheme``

The body size metrics have the same attributes as ``http.client.request.duration`` and
``error.type`` is only present on failures.


References
----------

* `OpenTelemetry aiohttp client Instrumentation <https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/aiohttp_client/aiohttp_client.html>`_
* `aiohttp Tracing Reference <https://docs.aiohttp.org/en/stable/tracing_reference.html>`_
* `OpenTelemetry Project <https://opentelemetry.io/>`_
* `OpenTelemetry Python Examples <https://github.com/open-telemetry/opentelemetry-python/tree/main/docs/examples>`_
