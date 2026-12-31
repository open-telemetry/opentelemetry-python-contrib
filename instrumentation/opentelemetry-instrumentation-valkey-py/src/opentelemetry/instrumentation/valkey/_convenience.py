# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe client methods that send several commands as the one they stand for."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import chain
from typing import Any, cast

import valkey.asyncio.client
import valkey.asyncio.cluster
import valkey.client
import valkey.cluster

_PIPELINE_CLASSES = (
    valkey.client.Pipeline,
    valkey.cluster.ClusterPipeline,
    valkey.asyncio.client.Pipeline,
    valkey.asyncio.cluster.ClusterPipeline,
)


@dataclass(frozen=True)
class _ConvenienceCall:
    """A call to a method that sends several commands."""

    client: Any
    # What to call the method with. Differs from the original arguments in that
    # iterators, which can only be read once, are replaced by lists.
    args: tuple[Any, ...]
    # The command the caller asked for.
    command: tuple[Any, ...]


@dataclass(frozen=True)
class _Operands:
    """The arguments of a method and the operands of its command."""

    args: tuple[Any, ...]
    operands: tuple[Any, ...]


def _get_key_operands(*keys: Any) -> _Operands:
    return _Operands(keys, keys)


def _get_mget_operands(keys: Any, *args: Any) -> _Operands:
    if isinstance(keys, Iterator):
        keys = list(cast("Iterator[Any]", keys))
    first: Iterable[Any] = (keys,) if isinstance(keys, (str, bytes)) else keys
    return _Operands((keys, *args), (*first, *args))


def _get_mset_operands(mapping: Mapping[Any, Any]) -> _Operands:
    return _Operands((mapping,), tuple(chain.from_iterable(mapping.items())))


# Methods of cluster clients that split a command by the slot of its keys.
_MULTI_KEY_METHODS: dict[str, tuple[str, Callable[..., _Operands]]] = {
    "delete": ("DEL", _get_key_operands),
    "exists": ("EXISTS", _get_key_operands),
    "touch": ("TOUCH", _get_key_operands),
    "unlink": ("UNLINK", _get_key_operands),
    "mget_nonatomic": ("MGET", _get_mget_operands),
    "mset_nonatomic": ("MSET", _get_mset_operands),
}


def _get_multi_key_call(
    client: Any, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> _ConvenienceCall | None:
    """Describe a call to one of the multi-key methods.

    Returns None if it only queues commands on a pipeline, or if the arguments are
    not valid, which is left to the method itself to report.
    """
    if isinstance(client, _PIPELINE_CLASSES):
        return None
    command, get_operands = _MULTI_KEY_METHODS[method]
    try:
        operands = get_operands(*args, **kwargs)
    except (AttributeError, TypeError):
        return None
    return _ConvenienceCall(client, operands.args, (command, *operands.operands))


def _is_queueing(client: Any) -> bool:
    """Return whether a client keeps commands for later instead of sending them."""
    if not isinstance(client, _PIPELINE_CLASSES):
        return False
    # While watching keys, commands are sent right away until multi() is called.
    return not getattr(client, "watching", False) or bool(getattr(client, "explicit_transaction", False))


def _get_script_call(script: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> _ConvenienceCall | None:
    """Describe a call to a registered script, or return None as above.

    Unless this returns None, the script must be called with the arguments of the
    result, as iterators among the original ones have been read.
    """

    def bind(keys: Any = None, args: Any = None, client: Any = None) -> _ConvenienceCall | None:
        client = script.registered_client if client is None else client
        if _is_queueing(client):
            return None
        keys = keys or ()
        command = ("EVALSHA", script.sha, len(keys), *keys)
        args = list(args or ())
        return _ConvenienceCall(client, (keys, args, client), (*command, *args))

    try:
        return bind(*args, **kwargs)
    except TypeError:
        return None
