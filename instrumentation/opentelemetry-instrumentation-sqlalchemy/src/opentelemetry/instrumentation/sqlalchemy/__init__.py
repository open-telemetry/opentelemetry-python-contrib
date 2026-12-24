# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""
Instrument `sqlalchemy`_ to report SQL queries.

There are two options for instrumenting code. The first option is to use
the ``opentelemetry-instrument`` executable which will automatically
instrument your SQLAlchemy engine. The second is to programmatically enable
instrumentation via the following code:

.. _sqlalchemy: https://pypi.org/project/sqlalchemy/

Usage
-----
.. code:: python

    from sqlalchemy import create_engine

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    import sqlalchemy

    engine = create_engine("sqlite:///:memory:")
    SQLAlchemyInstrumentor().instrument(
        engine=engine,
    )

.. code:: python

    # of the async variant of SQLAlchemy

    from sqlalchemy.ext.asyncio import create_async_engine

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    import sqlalchemy

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    SQLAlchemyInstrumentor().instrument(
        engine=engine.sync_engine
    )

``instrument()`` only takes effect the first time it is called, so calling it
again for another engine does not instrument that engine. To instrument several
existing engines, pass them all at once with ``engines``:

.. code:: python

    from sqlalchemy import create_engine

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    engine_1 = create_engine("sqlite:///:memory:")
    engine_2 = create_engine("sqlite:///:memory:")
    SQLAlchemyInstrumentor().instrument(
        engines=[engine_1, engine_2],
    )

Engines created after calling ``instrument()`` through
``sqlalchemy.create_engine`` or ``sqlalchemy.ext.asyncio.create_async_engine``
are instrumented too, even if ``engine`` and ``engines`` are not passed. Engines
created before calling ``instrument()``, or with a ``create_engine`` function
imported before calling it, are only instrumented if passed with ``engine`` or
``engines``.

Configuration
-------------

Database client metrics
***********************
Connection pool usage is reported as the ``db.client.connection.count``
metric, with the ``db.client.connection.pool.name`` and
``db.client.connection.state`` (``idle``/``used``) attributes. See the
`database semantic conventions
<https://opentelemetry.io/docs/specs/semconv/database/>`_ for more information.

SQLCommenter
************
You can optionally enable sqlcommenter which enriches the query with contextual
information. Queries made after setting up trace integration with sqlcommenter
enabled will have configurable key-value pairs appended to them, e.g.
``"select * from auth_users; /*traceparent=00-01234567-abcd-01*/"``. This
supports context propagation between database client and server when database log
records are enabled. For more information, see:

* `Semantic Conventions - Database Spans <https://github.com/open-telemetry/semantic-conventions/blob/main/docs/db/database-spans.md#sql-commenter>`_
* `sqlcommenter <https://google.github.io/sqlcommenter/>`_

.. code:: python

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    SQLAlchemyInstrumentor().instrument(enable_commenter=True)

SQLCommenter with commenter_options
***********************************
The key-value pairs appended to the query can be configured using
``commenter_options``. When sqlcommenter is enabled, all available KVs/tags
are calculated by default. ``commenter_options`` supports *opting out*
of specific KVs.

.. code:: python

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    # Opts into sqlcomment for SQLAlchemy trace integration.
    # Opts out of tags for db_driver, db_framework.
    SQLAlchemyInstrumentor().instrument(
        enable_commenter=True,
        commenter_options={
            "db_driver": False,
            "db_framework": False,
        }
    )

Available commenter_options
###########################

The following sqlcomment key-values can be opted out of through ``commenter_options``:

+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| Commenter Option          | Description                                               | Example                                                                   |
+===========================+===========================================================+===========================================================================+
| ``db_driver``             | Database driver name.                                     | ``db_driver='psycopg2'``                                                  |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| ``db_framework``          | Database framework name with version.                     | ``db_framework='sqlalchemy:1.4.0'``                                       |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| ``opentelemetry_values``  | OpenTelemetry context as traceparent at time of query.    | ``traceparent='00-03afa25236b8cd948fa853d67038ac79-405ff022e8247c46-01'`` |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+

SQLComment in span attribute
****************************
If sqlcommenter is enabled, you can opt into the inclusion of sqlcomment in
the query span ``db.statement`` and/or ``db.query.text`` attribute for your
needs. If ``commenter_options`` have been set, the span attribute comment
will also be configured by this setting.

.. code:: python

    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    # Opts into sqlcomment for SQLAlchemy trace integration.
    # Opts into sqlcomment for `db.statement` and/or `db.query.text` span attribute.
    SQLAlchemyInstrumentor().instrument(
        enable_commenter=True,
        commenter_options={},
        enable_attribute_commenter=True,
    )

Warning:
    Capture of sqlcomment in ``db.statement``/``db.query.text`` may have high cardinality without platform normalization. See `Semantic Conventions for database spans <https://opentelemetry.io/docs/specs/semconv/database/database-spans/#generating-a-summary-of-the-query-text>`_ for more information.

Stable Semantic Conventions
***************************

This instrumentation supports the database semantic convention migration plan.
You can control which conventions are emitted by setting the
``OTEL_SEMCONV_STABILITY_OPT_IN`` environment variable to one of these values:

- ``database`` - emit the stable database conventions and stop emitting the
  old experimental conventions.
- ``database/dup`` - emit both the old experimental and stable database
  conventions during a transition period.
- ``http`` - emit the stable HTTP conventions and stop emitting the old
  experimental conventions.
- ``http/dup`` - emit both the old experimental and stable HTTP conventions
  during a transition period.

The environment variable accepts a comma-separated list of opt-in values. For
example, ``database,http/dup`` enables stable database conventions and emits
both old and stable HTTP conventions.

By default, when the environment variable is not set, the old experimental
database and HTTP conventions are emitted.

Metrics
*******

The ``db.client.connection.count`` metric is always reported with the
``db.client.connection.pool.name`` and ``db.client.connection.state``
(``idle``/``used``) attributes. With the ``database`` or ``database/dup``
opt-in the following metrics are reported as well, all with the
``db.client.connection.pool.name`` attribute:

- ``db.client.connection.max`` and ``db.client.connection.idle.max``
  (``QueuePool`` only)

and the ``db.client.operation.duration`` metric with the ``db.system.name``,
``db.namespace``, ``db.operation.name``, ``server.address``, ``server.port``
and, on failures, ``error.type`` attributes.

API
---
"""

from collections.abc import Collection, Sequence

import sqlalchemy
from sqlalchemy.engine.base import Engine
from wrapt import wrap_function_wrapper as _w

from opentelemetry.instrumentation._semconv import (
    _get_schema_url_for_signal_types,
    _OpenTelemetrySemanticConventionStability,
    _OpenTelemetryStabilitySignalType,
    _report_new,
)
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.sqlalchemy._metrics import (
    _ConnectionPoolMetrics,
)
from opentelemetry.instrumentation.sqlalchemy.engine import (
    EngineTracer,
    _wrap_connect,
    _wrap_create_async_engine,
    _wrap_create_engine,
)
from opentelemetry.instrumentation.sqlalchemy.package import _instruments
from opentelemetry.instrumentation.sqlalchemy.version import __version__
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.metrics import get_meter
from opentelemetry.semconv._incubating.metrics.db_metrics import (
    create_db_client_connection_count,
)
from opentelemetry.trace import get_tracer


class SQLAlchemyInstrumentor(BaseInstrumentor):
    """An instrumentor for SQLAlchemy
    See `BaseInstrumentor`
    """

    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments

    def _instrument(self, **kwargs):
        """Instruments SQLAlchemy engine creation methods and the engine
        if passed as an argument.

        Args:
            **kwargs: Optional arguments
                ``engine``: a SQLAlchemy engine instance
                ``engines``: a list of SQLAlchemy engine instances
                ``tracer_provider``: a TracerProvider, defaults to global
                ``meter_provider``: a MeterProvider, defaults to global
                ``enable_commenter``: bool to enable sqlcommenter, defaults to False
                ``commenter_options``: dict of sqlcommenter config, defaults to {}
                ``enable_attribute_commenter``: bool to enable sqlcomment addition to span attribute, defaults to False. Must also set `enable_commenter`.

        Returns:
            An instrumented engine if passed in as an argument or list of instrumented engines, None otherwise.
        """
        # Initialize semantic conventions opt-in if needed
        _OpenTelemetrySemanticConventionStability._initialize()

        # Determine schema URL based on both DATABASE and HTTP signal types
        # and semconv opt-in mode
        schema_url = _get_schema_url_for_signal_types(
            [
                _OpenTelemetryStabilitySignalType.DATABASE,
                _OpenTelemetryStabilitySignalType.HTTP,
            ]
        )

        tracer_provider = kwargs.get("tracer_provider")
        tracer = get_tracer(
            __name__,
            __version__,
            tracer_provider,
            schema_url=schema_url,
        )

        meter_provider = kwargs.get("meter_provider")
        meter = get_meter(
            __name__,
            __version__,
            meter_provider,
            schema_url=schema_url,
        )

        connection_count = create_db_client_connection_count(meter)
        self._pool_metrics = None
        if _report_new(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE,
            )
        ):
            self._pool_metrics = _ConnectionPoolMetrics(meter)
        pool_metrics = self._pool_metrics

        enable_commenter = kwargs.get("enable_commenter", False)
        commenter_options = kwargs.get("commenter_options", {})
        enable_attribute_commenter = kwargs.get("enable_attribute_commenter", False)

        _w(
            "sqlalchemy",
            "create_engine",
            _wrap_create_engine(
                tracer,
                connection_count,
                enable_commenter,
                commenter_options,
                enable_attribute_commenter,
                pool_metrics,
            ),
        )
        _w(
            "sqlalchemy.engine",
            "create_engine",
            _wrap_create_engine(
                tracer,
                connection_count,
                enable_commenter,
                commenter_options,
                enable_attribute_commenter,
                pool_metrics,
            ),
        )
        _w(
            "sqlalchemy.engine.create",
            "create_engine",
            _wrap_create_engine(
                tracer,
                connection_count,
                enable_commenter,
                commenter_options,
                enable_attribute_commenter,
                pool_metrics,
            ),
        )
        _w(
            "sqlalchemy.engine.base",
            "Engine.connect",
            _wrap_connect(tracer),
        )
        _w(
            "sqlalchemy.ext.asyncio",
            "create_async_engine",
            _wrap_create_async_engine(
                tracer,
                connection_count,
                enable_commenter,
                commenter_options,
                enable_attribute_commenter,
                pool_metrics,
            ),
        )
        if kwargs.get("engine") is not None:
            return EngineTracer(
                tracer,
                kwargs.get("engine"),
                connection_count,
                kwargs.get("enable_commenter", False),
                kwargs.get("commenter_options", {}),
                kwargs.get("enable_attribute_commenter", False),
                pool_metrics=pool_metrics,
            )
        if kwargs.get("engines") is not None and isinstance(kwargs.get("engines"), Sequence):
            return [
                EngineTracer(
                    tracer,
                    engine,
                    connection_count,
                    kwargs.get("enable_commenter", False),
                    kwargs.get("commenter_options", {}),
                    kwargs.get("enable_attribute_commenter", False),
                    pool_metrics=pool_metrics,
                )
                for engine in kwargs.get("engines")
            ]

        return None

    def _uninstrument(self, **kwargs):
        unwrap(sqlalchemy, "create_engine")
        unwrap(sqlalchemy.engine, "create_engine")
        unwrap(sqlalchemy.engine.create, "create_engine")
        unwrap(Engine, "connect")
        unwrap(sqlalchemy.ext.asyncio, "create_async_engine")
        unwrap(Engine, "raw_connection")
        if getattr(self, "_pool_metrics", None) is not None:
            self._pool_metrics.clear()
            self._pool_metrics = None
        EngineTracer.remove_all_event_listeners()
