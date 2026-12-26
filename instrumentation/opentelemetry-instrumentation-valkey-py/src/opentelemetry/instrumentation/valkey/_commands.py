# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""Describe a single command without exposing its arguments."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

import re
from typing import Any

from opentelemetry.instrumentation.valkey._protocol import SUBCOMMANDS

_CMD_MAX_LEN = 1000
_VALUE_TOO_LONG_MARK = "..."
_PLACEHOLDER = "?"

# Commands whose first argument names a Lua script or a function. EVAL and
# EVAL_RO are excluded on purpose: their first argument is the script body, not
# a name or a sha1 digest.
_STORED_PROCEDURE_COMMANDS = ("EVALSHA", "EVALSHA_RO", "FCALL", "FCALL_RO")

# What a command name looks like, including module commands such as JSON.SET.
# Anything else is taken for application data passed by mistake.
_COMMAND_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,32}")

# A sha1 digest, or a function name as restricted by the server.
_STORED_PROCEDURE_PATTERN = re.compile(r"[A-Za-z0-9_]{1,128}")


def _truncate_query_text(text: str) -> str:
    """Trim ``db.query.text`` to at most ``_CMD_MAX_LEN`` characters."""
    if len(text) > _CMD_MAX_LEN:
        return text[: _CMD_MAX_LEN - len(_VALUE_TOO_LONG_MARK)] + _VALUE_TOO_LONG_MARK
    return text


def _split_command(args: tuple[Any, ...]) -> tuple[Any, ...]:
    """Split the first argument on whitespace, as valkey-py does before sending.

    valkey-py passes subcommands this way, e.g. ``"CONFIG SET"``, but nothing
    stops an application from passing ``"SET key value"``.
    """
    if not args:
        return ()
    command = args[0]
    if isinstance(command, str):
        command = command.encode(errors="replace")
    elif isinstance(command, memoryview):
        command = command.tobytes()
    if not isinstance(command, bytes):
        return args
    # Keep an empty command in place so its operands are not mistaken for it.
    # Nothing needs more words than fit into the query text.
    return (*(command.split(maxsplit=_CMD_MAX_LEN) or [b""]), *args[1:])


def _match_word(pattern: re.Pattern[str], word: Any) -> str | None:
    """Return a protocol word as text if it fully matches the pattern."""
    if isinstance(word, memoryview):
        word = word.tobytes()
    if isinstance(word, bytes):
        word = word.decode(errors="replace")
    if isinstance(word, str) and pattern.fullmatch(word):
        return word
    return None


def _get_operation_name(args: tuple[Any, ...]) -> str:
    """Return ``db.operation.name`` for a single command.

    This is a metric dimension, so it only ever holds the command and a known
    subcommand. It is empty when the first word does not look like a command.
    """
    # A command and its subcommand are all that is needed, so spare the rest.
    words = _split_command(args[:2])
    command = _match_word(_COMMAND_PATTERN, words[0]) if words else None
    if command is None:
        return ""
    subcommands = SUBCOMMANDS.get(command.upper())
    if subcommands is None or len(words) < 2:
        return command
    subcommand = _match_word(_COMMAND_PATTERN, words[1])
    if subcommand is None or subcommand.upper() not in subcommands:
        return command
    return f"{command} {subcommand}"


def _format_command_args(args: tuple[Any, ...]) -> str:
    """Return the command with every operand masked, trimmed as needed."""
    if not args:
        return ""
    # Sanitized query format: "COMMAND ? ?"
    operation_name = _get_operation_name(args)
    word_count = len(_split_command(args[:1])) + len(args) - 1
    # More placeholders than the limit would only be built to be cut off.
    operand_count = min(word_count - len(operation_name.split()), _CMD_MAX_LEN)
    operands = " ".join([_PLACEHOLDER] * operand_count)
    return _truncate_query_text(f"{operation_name} {operands}".strip())


def _get_stored_procedure_name(args: tuple[Any, ...]) -> str | None:
    """Return ``db.stored_procedure.name`` for a Lua script or function call."""
    if _get_operation_name(args).upper() not in _STORED_PROCEDURE_COMMANDS:
        return None
    words = _split_command(args[:2])
    if len(words) < 2:
        return None
    return _match_word(_STORED_PROCEDURE_PATTERN, words[1])
