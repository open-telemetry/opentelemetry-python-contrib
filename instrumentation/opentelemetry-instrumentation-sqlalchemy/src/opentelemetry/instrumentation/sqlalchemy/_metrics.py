# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Connection pool and operation metrics following the database semantic conventions.

These metrics are only reported when the ``database`` (or ``database/dup``)
semantic convention stability opt-in is enabled.
"""

from __future__ import annotations

import weakref
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy.pool import QueuePool

from opentelemetry.instrumentation._semconv import (
    HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
)
from opentelemetry.metrics import CallbackOptions, Meter, Observation
from opentelemetry.semconv._incubating.attributes.db_attributes import (
    DB_CLIENT_CONNECTION_POOL_NAME,
)
from opentelemetry.semconv._incubating.metrics.db_metrics import (
    DB_CLIENT_CONNECTION_IDLE_MAX,
    DB_CLIENT_CONNECTION_MAX,
    DB_CLIENT_OPERATION_DURATION,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine


def _create_duration_histogram(meter: Meter, name: str, description: str):
    return meter.create_histogram(
        name=name,
        description=description,
        unit="s",
        explicit_bucket_boundaries_advisory=HTTP_DURATION_HISTOGRAM_BUCKETS_NEW,
    )


class _ConnectionPoolMetrics:
    def __init__(self, meter: Meter) -> None:
        self.operation_duration = _create_duration_histogram(
            meter,
            DB_CLIENT_OPERATION_DURATION,
            "Duration of database client operations.",
        )
        self._engines: weakref.WeakKeyDictionary[Engine, str] = weakref.WeakKeyDictionary()
        meter.create_observable_up_down_counter(
            name=DB_CLIENT_CONNECTION_MAX,
            callbacks=[self._observe_max],
            unit="{connection}",
            description="The maximum number of open connections allowed.",
        )
        meter.create_observable_up_down_counter(
            name=DB_CLIENT_CONNECTION_IDLE_MAX,
            callbacks=[self._observe_idle_max],
            unit="{connection}",
            description="The maximum number of idle open connections allowed.",
        )

    def register(self, engine: Engine, pool_name: str) -> None:
        self._engines[engine] = pool_name

    def pool_name(self, engine: Engine) -> str | None:
        return self._engines.get(engine)

    def clear(self) -> None:
        self._engines.clear()

    @staticmethod
    def pool_attributes(pool_name: str) -> dict[str, str]:
        return {DB_CLIENT_CONNECTION_POOL_NAME: pool_name}

    def _queue_pools(self) -> Iterable[tuple[QueuePool, str]]:
        for engine, pool_name in list(self._engines.items()):
            pool = getattr(engine, "pool", None)
            if isinstance(pool, QueuePool):
                yield pool, pool_name

    def _observe_max(self, options: CallbackOptions) -> Iterable[Observation]:
        for pool, pool_name in self._queue_pools():
            # a negative max_overflow means that the pool size is unbounded
            max_overflow = getattr(pool, "_max_overflow", None)
            if isinstance(max_overflow, int) and max_overflow >= 0:
                yield Observation(pool.size() + max_overflow, self.pool_attributes(pool_name))

    def _observe_idle_max(self, options: CallbackOptions) -> Iterable[Observation]:
        for pool, pool_name in self._queue_pools():
            yield Observation(pool.size(), self.pool_attributes(pool_name))
