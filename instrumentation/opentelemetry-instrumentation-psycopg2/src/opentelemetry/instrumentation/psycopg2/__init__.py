# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""
The integration with PostgreSQL supports the `psycopg2`_ library. It can be enabled by
using ``Psycopg2Instrumentor``.

.. _Psycopg2: https://www.psycopg.org/docs/

Usage
-----

.. code-block:: python

    import psycopg2
    from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor

    # Call instrument() to wrap all database connections
    Psycopg2Instrumentor().instrument()

    cnx = psycopg2.connect(database="Database")

    cursor = cnx.cursor()
    cursor.execute("CREATE TABLE IF NOT EXISTS test (testField INTEGER)")
    cursor.execute("INSERT INTO test (testField) VALUES (123)")
    cursor.close()
    cnx.close()

.. code-block:: python

    import psycopg2
    from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor

    # Alternatively, use instrument_connection for an individual connection
    cnx = psycopg2.connect(database="Database")
    instrumented_cnx = Psycopg2Instrumentor().instrument_connection(cnx)
    cursor = instrumented_cnx.cursor()
    cursor.execute("CREATE TABLE IF NOT EXISTS test (testField INTEGER)")
    cursor.execute("INSERT INTO test (testField) VALUES (123)")
    cursor.close()
    instrumented_cnx.close()

Configuration
-------------

SQLCommenter
************
You can optionally configure Psycopg2 instrumentation to enable sqlcommenter which enriches
the query with contextual information. Queries made after setting up trace integration with
sqlcommenter enabled will have configurable key-value pairs appended to them, e.g.
``"select * from auth_users; /*traceparent=00-01234567-abcd-01*/"``. This supports context
propagation between database client and server when database log records are enabled.
For more information, see:

* `Semantic Conventions - Database Spans <https://github.com/open-telemetry/semantic-conventions/blob/main/docs/db/database-spans.md#sql-commenter>`_
* `sqlcommenter <https://google.github.io/sqlcommenter/>`_

.. code:: python

    import psycopg2
    from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor

    Psycopg2Instrumentor().instrument(enable_commenter=True)

    # OR with specific connection
    cnx = psycopg2.connect(database='Database')
    instrumented_cnx = Psycopg2Instrumentor().instrument_connection(
        cnx,
        enable_commenter=True,
    )

SQLCommenter with commenter_options
***********************************
The key-value pairs appended to the query can be configured using
``commenter_options``. When sqlcommenter is enabled, all available KVs/tags
are calculated by default. ``commenter_options`` supports *opting out*
of specific KVs.

.. code:: python

    from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor

    # Opts into sqlcomment for Psycopg2 trace integration.
    # Opts out of tags for libpq_version, db_driver.
    Psycopg2Instrumentor().instrument(
        enable_commenter=True,
        commenter_options={
            "libpq_version": False,
            "db_driver": False,
        }
    )

Available commenter_options
###########################

The following sqlcomment key-values can be opted out of through ``commenter_options``:

+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| Commenter Option          | Description                                               | Example                                                                   |
+===========================+===========================================================+===========================================================================+
| ``db_driver``             | Database driver name with version.                        | ``psycopg2='2.9.3'``                                                      |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| ``dbapi_threadsafety``    | DB-API threadsafety value: 0-3 or unknown.                | ``dbapi_threadsafety=2``                                                  |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| ``dbapi_level``           | DB-API API level: 1.0, 2.0, or unknown.                   | ``dbapi_level='2.0'``                                                     |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| ``driver_paramstyle``     | DB-API paramstyle for SQL statement parameter.            | ``driver_paramstyle='pyformat'``                                          |
+---------------------------+-----------------------------------------------------------+---------------------------------------------------------------------------+
| ``libpq_version``         | PostgreSQL libpq version                                  | ``libpq_version=140001``                                                  |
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

    from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor

    # Opts into sqlcomment for Psycopg2 trace integration.
    # Opts into sqlcomment for `db.statement` and/or `db.query.text` span attribute.
    Psycopg2Instrumentor().instrument(
        enable_commenter=True,
        enable_attribute_commenter=True,
    )

Warning:
    Capture of sqlcomment in ``db.statement``/``db.query.text`` may have high cardinality without platform normalization. See `Semantic Conventions for database spans <https://opentelemetry.io/docs/specs/semconv/database/database-spans/#generating-a-summary-of-the-query-text>`_ for more information.

Capture parameters
******************
By default, only statements are captured, without the associated query parameters.
To capture query parameters in the span attribute `db.statement.parameters`, enable `capture_parameters`.

.. code:: python

    from opentelemetry.instrumentation.psycopg2 import Psycopg2Instrumentor

    Psycopg2Instrumentor().instrument(
        capture_parameters=True,
    )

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

API
---
"""

from __future__ import annotations

import logging
import threading
import typing
import weakref
from collections.abc import Collection
from importlib.metadata import PackageNotFoundError, distribution
from typing import Any

import psycopg2
from psycopg2.extensions import (
    connection as PgConnection,  # pylint: disable=no-name-in-module
)
from psycopg2.extensions import (
    cursor as pg_cursor,  # pylint: disable=no-name-in-module
)
from psycopg2.sql import Composed  # pylint: disable=no-name-in-module

from opentelemetry import trace as trace_api
from opentelemetry.instrumentation import dbapi
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.psycopg2.package import (
    _instruments_any,
    _instruments_psycopg2,
    _instruments_psycopg2_binary,
)
from opentelemetry.instrumentation.psycopg2.version import __version__

_logger = logging.getLogger(__name__)


class Psycopg2Instrumentor(BaseInstrumentor):
    _CONNECTION_ATTRIBUTES = {
        "database": "info.dbname",
        "port": "info.port",
        "host": "info.host",
        "user": "info.user",
    }

    _DATABASE_SYSTEM = "postgresql"
    _INSTRUMENTED_CONNECTIONS = weakref.WeakKeyDictionary()
    _INSTRUMENTED_CONNECTIONS_LOCK = threading.Lock()

    def instrumentation_dependencies(self) -> Collection[str]:
        # Determine which package of psycopg2 is installed
        # Right now there are two packages, psycopg2 and psycopg2-binary
        # The latter is a binary wheel package that does not require a compiler
        try:
            distribution("psycopg2")
            return (_instruments_psycopg2,)
        except PackageNotFoundError:
            pass

        try:
            distribution("psycopg2-binary")
            return (_instruments_psycopg2_binary,)
        except PackageNotFoundError:
            pass

        return _instruments_any

    def _instrument(self, **kwargs):
        """Integrate with PostgreSQL Psycopg library.
        Psycopg: http://initd.org/psycopg/
        """
        tracer_provider = kwargs.get("tracer_provider")
        enable_sqlcommenter = kwargs.get("enable_commenter", False)
        commenter_options = kwargs.get("commenter_options", {})
        enable_attribute_commenter = kwargs.get("enable_attribute_commenter", False)
        capture_parameters = kwargs.get("capture_parameters", False)
        dbapi.wrap_connect(
            __name__,
            psycopg2,
            "connect",
            self._DATABASE_SYSTEM,
            self._CONNECTION_ATTRIBUTES,
            version=__version__,
            tracer_provider=tracer_provider,
            db_api_integration_factory=DatabaseApiIntegration,
            enable_commenter=enable_sqlcommenter,
            commenter_options=commenter_options,
            enable_attribute_commenter=enable_attribute_commenter,
            capture_parameters=capture_parameters,
        )

    def _uninstrument(self, **kwargs):
        """ "Disable Psycopg2 instrumentation"""
        dbapi.unwrap_connect(psycopg2, "connect")

    # TODO(owais): check if core dbapi can do this for all dbapi implementations e.g, pymysql and mysql
    @staticmethod
    def instrument_connection(
        connection: PgConnection,
        tracer_provider: trace_api.TracerProvider | None = None,
        enable_commenter: bool = False,
        commenter_options: dict[Any, Any] | None = None,
        enable_attribute_commenter: bool = False,
    ) -> PgConnection:
        """Enable instrumentation in a psycopg2 connection.

        Uses `_INSTRUMENTED_CONNECTIONS` to store the original `cursor_factory`
        per connection.

        Args:
            connection:
                The psycopg2 connection object to be instrumented.
            tracer_provider: opentelemetry.trace.TracerProvider, optional
                The TracerProvider to use for instrumentation. If not specified,
                the global TracerProvider will be used.
            enable_commenter: bool, optional
                Optional flag to enable/disable sqlcommenter (default False).
            commenter_options: dict, optional
                Optional configurations for tags to be appended at the sql query.
            enable_attribute_commenter:
                Optional flag to enable/disable addition of sqlcomment to span attribute (default False). Requires enable_commenter=True.

        Returns:
            An instrumented psycopg2 connection object.
        """

        with Psycopg2Instrumentor._INSTRUMENTED_CONNECTIONS_LOCK:
            if connection in Psycopg2Instrumentor._INSTRUMENTED_CONNECTIONS:
                _logger.warning("Attempting to instrument Psycopg connection while already instrumented")
                return connection

            original_cursor_factory = connection.cursor_factory
            connection.cursor_factory = _new_cursor_factory(
                base_factory=original_cursor_factory,
                tracer_provider=tracer_provider,
                enable_commenter=enable_commenter,
                commenter_options=commenter_options,
                enable_attribute_commenter=enable_attribute_commenter,
            )
            Psycopg2Instrumentor._INSTRUMENTED_CONNECTIONS[connection] = original_cursor_factory

        return connection

    # TODO(owais): check if core dbapi can do this for all dbapi implementations e.g, pymysql and mysql
    @staticmethod
    def uninstrument_connection(connection: PgConnection) -> PgConnection:
        """Disable instrumentation for a psycopg2 connection.

        Restores the original `cursor_factory` from `_INSTRUMENTED_CONNECTIONS`.
        """
        with Psycopg2Instrumentor._INSTRUMENTED_CONNECTIONS_LOCK:
            original_cursor_factory = Psycopg2Instrumentor._INSTRUMENTED_CONNECTIONS.pop(connection, None)
        connection.cursor_factory = original_cursor_factory

        return connection


# TODO(owais): check if core dbapi can do this for all dbapi implementations e.g, pymysql and mysql
class DatabaseApiIntegration(dbapi.DatabaseApiIntegration):
    def wrapped_connection(
        self,
        connect_method: typing.Callable[..., typing.Any],
        args: tuple[typing.Any, typing.Any],
        kwargs: dict[typing.Any, typing.Any],
    ):
        """Add object proxy to connection object."""
        base_cursor_factory = kwargs.pop("cursor_factory", None)
        new_factory_kwargs = {"db_api": self}
        if base_cursor_factory:
            new_factory_kwargs["base_factory"] = base_cursor_factory
        kwargs["cursor_factory"] = _new_cursor_factory(**new_factory_kwargs)
        # Wrap the connection class too, so that a cursor_factory passed to
        # connection.cursor() is also traced. Skip it when connection_factory
        # is given positionally, to avoid passing it twice, or when it is not
        # a psycopg2 connection class (e.g. a plain callable or a proxy).
        connection_factory = kwargs.get("connection_factory") or PgConnection
        if len(args) < 2 and isinstance(connection_factory, type) and issubclass(connection_factory, PgConnection):
            kwargs["connection_factory"] = _new_connection_factory(connection_factory)
        connection = connect_method(*args, **kwargs)
        self.get_connection_attributes(connection)
        return connection


class CursorTracer(dbapi.CursorTracer):
    def get_operation_name(self, cursor, args):
        if not args:
            return ""

        statement = args[0]
        if isinstance(statement, Composed):
            statement = statement.as_string(cursor)

        if isinstance(statement, str):
            # Strip leading comments so we get the operation name. A statement that
            # is truthy but has no tokens left (comment-only or whitespace-only)
            # must not raise IndexError; return an empty operation name instead.
            tokens = self._leading_comment_remover.sub("", statement).split()
            return tokens[0] if tokens else ""

        return ""

    def get_statement(self, cursor, args):
        if not args:
            return ""

        statement = args[0]
        if isinstance(statement, Composed):
            statement = statement.as_string(cursor)
        return statement


def _new_cursor_factory(
    db_api: dbapi.DatabaseApiIntegration = None,
    base_factory: type[pg_cursor] | None = None,
    tracer_provider: trace_api.TracerProvider | None = None,
    enable_commenter: bool = False,
    commenter_options: dict[Any, Any] | None = None,
    enable_attribute_commenter: bool = False,
):
    if not db_api:
        db_api = DatabaseApiIntegration(
            __name__,
            Psycopg2Instrumentor._DATABASE_SYSTEM,
            connection_attributes=Psycopg2Instrumentor._CONNECTION_ATTRIBUTES,
            version=__version__,
            tracer_provider=tracer_provider,
            enable_commenter=enable_commenter,
            commenter_options=commenter_options,
            connect_module=psycopg2,
            enable_attribute_commenter=enable_attribute_commenter,
        )

    base_factory = base_factory or pg_cursor
    _cursor_tracer = CursorTracer(db_api)

    class TracedCursorFactory(base_factory):
        _otel_traced = True
        _otel_db_api: dbapi.DatabaseApiIntegration = db_api

        def execute(self, *args, **kwargs):
            return _cursor_tracer.traced_execution(self, super().execute, *args, **kwargs)

        def executemany(self, *args, **kwargs):
            return _cursor_tracer.traced_execution(self, super().executemany, *args, **kwargs)

        def callproc(self, *args, **kwargs):
            return _cursor_tracer.traced_execution(self, super().callproc, *args, **kwargs)

    return TracedCursorFactory


def _new_connection_factory(base_factory: type[PgConnection]) -> type[PgConnection]:
    # One traced class per integration and cursor factory, so repeated
    # cursor() calls reuse the same class instead of creating a new one each
    # time. Weak, so that a long-lived connection doesn't keep unused classes
    # alive.
    traced_cursor_factories: weakref.WeakValueDictionary[tuple[dbapi.DatabaseApiIntegration, type], type] = (
        weakref.WeakValueDictionary()
    )

    def _traced(cursor_factory: Any, cursor_db_api: dbapi.DatabaseApiIntegration) -> Any:
        # Only cursor classes are wrapped. psycopg2 also accepts plain
        # callables, which can't be subclassed.
        if (
            not isinstance(cursor_factory, type)
            or not issubclass(cursor_factory, pg_cursor)
            or getattr(cursor_factory, "_otel_traced", False)
        ):
            return cursor_factory
        key = (cursor_db_api, cursor_factory)
        traced = traced_cursor_factories.get(key)
        if traced is None:
            traced = _new_cursor_factory(db_api=cursor_db_api, base_factory=cursor_factory)
            traced_cursor_factories[key] = traced
        return traced

    class TracedConnectionFactory(base_factory):
        def cursor(self, *args, **kwargs):
            # Take the integration from the current cursor_factory and not
            # from connect(): uninstrument_connection() removes the traced
            # factory and instrument_connection() sets one with a new
            # integration.
            cursor_db_api = getattr(self.cursor_factory, "_otel_db_api", None)
            if cursor_db_api is None:
                return super().cursor(*args, **kwargs)
            # cursor(name=None, cursor_factory=None, ...)
            if len(args) >= 2 and args[1] is not None:
                args = (args[0], _traced(args[1], cursor_db_api), *args[2:])
            elif kwargs.get("cursor_factory") is not None:
                kwargs["cursor_factory"] = _traced(kwargs["cursor_factory"], cursor_db_api)
            return super().cursor(*args, **kwargs)

    return TracedConnectionFactory
