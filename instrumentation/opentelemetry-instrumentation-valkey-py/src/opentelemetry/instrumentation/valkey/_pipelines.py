# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe the commands queued on a pipeline or transaction."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from opentelemetry.instrumentation.valkey._commands import (
    _CMD_MAX_LEN,
    _format_command_args,
    _get_operation_name,
    _get_stored_procedure_name,
    _truncate_query_text,
)

if TYPE_CHECKING:
    from opentelemetry.instrumentation.valkey.types import (
        AsyncPipelineInstance,
        CommandStackEntry,
        PipelineInstance,
    )

# https://opentelemetry.io/docs/specs/semconv/db/redis/ requires pipelined and
# transactional calls to be named MULTI or PIPELINE rather than the generic
# BATCH term used by the database conventions.
_MULTI_OPERATION_NAME = "MULTI"
_PIPELINE_OPERATION_NAME = "PIPELINE"

# Attributes valkey-py uses for the "this pipeline is a transaction" flag. The
# name differs between the sync client, the async client and .multi().
_TRANSACTION_FLAGS = ("transaction", "is_transaction", "explicit_transaction")


def _get_command_stack(
    instance: PipelineInstance | AsyncPipelineInstance,
) -> list[tuple[Any, ...]]:
    """Return the arguments of every command queued on a pipeline.

    ``Pipeline`` queues ``(args, options)`` tuples while ``ClusterPipeline``
    queues ``PipelineCommand`` objects, and the async cluster pipeline keeps
    them on a private attribute.
    """
    command_stack: list[CommandStackEntry] | None = getattr(instance, "command_stack", None)
    if not isinstance(command_stack, list):
        command_stack = getattr(instance, "_command_stack", None)
    if not isinstance(command_stack, list):
        return []

    commands: list[tuple[Any, ...]] = []
    for entry in command_stack:
        if isinstance(entry, tuple):
            commands.append(tuple(entry[0]))
            continue
        args = getattr(entry, "args", None)
        if isinstance(args, tuple):
            commands.append(cast("tuple[Any, ...]", args))
    return commands


def _get_returned_error(result: Any) -> Exception | None:
    """Return the first error a pipeline returned instead of raising.

    This happens with ``raise_on_error=False``. The first one is also the error
    that is raised otherwise.
    """
    if not isinstance(result, list):
        return None
    replies = cast("list[Any]", result)
    return next((reply for reply in replies if isinstance(reply, Exception)), None)


def _is_transaction(instance: PipelineInstance | AsyncPipelineInstance) -> bool:
    """Return whether a pipeline is executed as a MULTI/EXEC transaction."""
    for flag in _TRANSACTION_FLAGS:
        value = getattr(instance, flag, False)
        # Valkey.transaction is also the name of a method, which the async
        # pipeline does not shadow with a flag, so only accept a real boolean.
        if isinstance(value, bool) and value:
            return True
    return False


def _get_shared_command(command_stack: list[tuple[Any, ...]]) -> str | None:
    """Return the command shared by every queued operation, if there is one."""
    if not command_stack:
        return None
    first = _get_operation_name(command_stack[0])
    if not first:
        return None
    if any(_get_operation_name(command) != first for command in command_stack):
        return None
    return first


def _get_batch_operation_name(
    instance: PipelineInstance | AsyncPipelineInstance,
    command_stack: list[tuple[Any, ...]],
) -> str:
    """Return ``db.operation.name`` for a pipeline or transaction.

    The Redis conventions ask for ``MULTI`` or ``PIPELINE``, with the command
    prepended to it when every queued operation shares the same one.
    """
    name = _MULTI_OPERATION_NAME if _is_transaction(instance) else _PIPELINE_OPERATION_NAME
    shared_command = _get_shared_command(command_stack)
    if shared_command is None:
        return name
    return f"{name} {shared_command}"


def _get_batch_stored_procedure_name(
    command_stack: list[tuple[Any, ...]],
) -> str | None:
    """Return the stored procedure shared by every queued operation, if any."""
    if not command_stack:
        return None
    first = _get_stored_procedure_name(command_stack[0])
    if any(_get_stored_procedure_name(command) != first for command in command_stack):
        return None
    return first


def _get_batch_query_text(command_stack: list[tuple[Any, ...]]) -> str:
    """Return ``db.query.text`` for a pipeline or transaction.

    Commands are joined with a newline, the separator the Redis CLI uses, and
    collapse to a single entry when every queued operation has the same text.
    """
    if not command_stack:
        return ""
    first = _format_command_args(command_stack[0])
    if all(_format_command_args(command) == first for command in command_stack):
        return first
    text = first
    for command in command_stack[1:]:
        # The rest would only be built to be cut off.
        if len(text) > _CMD_MAX_LEN:
            break
        text += "\n" + _format_command_args(command)
    return _truncate_query_text(text)
