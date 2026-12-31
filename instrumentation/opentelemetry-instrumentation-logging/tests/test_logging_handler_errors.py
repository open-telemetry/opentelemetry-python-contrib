# Copyright The OpenTelemetry Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import logging
from unittest.mock import patch

from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.sdk.logs import LoggerProvider, LogRecordProcessor
from opentelemetry.test.test_base import TestBase


class _BrokenStrError(Exception):
    def __str__(self) -> str:
        raise RuntimeError("broken __str__")


class _FailingProcessor(LogRecordProcessor):
    def on_emit(self, log_record) -> None:
        raise RuntimeError("processor failed")

    def shutdown(self, timeout_millis: int = 30000) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class TestLoggingHandlerErrors(TestBase):
    def _make_logger(self, provider: LoggerProvider | None = None) -> tuple[logging.Logger, LoggingHandler]:
        handler = LoggingHandler(logger_provider=provider or LoggerProvider())
        logger = logging.getLogger(f"{__name__}.{self._testMethodName}")
        logger.handlers.clear()
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        return logger, handler

    def test_bad_format_args_calls_handle_error_and_does_not_raise(self):
        logger, handler = self._make_logger()
        with patch.object(handler, "handleError") as handle_error:
            logger.error("user %d logged in", "alice")

        handle_error.assert_called_once()
        self.assertFalse(handler._is_emitting.get())

    def test_broken_formatter_calls_handle_error_and_does_not_raise(self):
        logger, handler = self._make_logger()

        class _BrokenFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                raise ValueError("format failed")

        handler.setFormatter(_BrokenFormatter())
        with patch.object(handler, "handleError") as handle_error:
            logger.info("hello")

        handle_error.assert_called_once()
        self.assertFalse(handler._is_emitting.get())

    def test_broken_exception_str_calls_handle_error_and_does_not_raise(self):
        logger, handler = self._make_logger()
        with patch.object(handler, "handleError") as handle_error:
            try:
                raise _BrokenStrError("boom")
            except _BrokenStrError:
                logger.exception("failed")

        handle_error.assert_called_once()
        self.assertFalse(handler._is_emitting.get())

    def test_processor_exception_calls_handle_error_and_does_not_raise(self):
        provider = LoggerProvider()
        provider.add_log_record_processor(_FailingProcessor())
        logger, handler = self._make_logger(provider=provider)

        with patch.object(handler, "handleError") as handle_error:
            logger.warning("processor test")

        handle_error.assert_called_once()
        self.assertFalse(handler._is_emitting.get())

    def test_recursion_error_is_propagated_and_resets_guard(self):
        logger, handler = self._make_logger()
        with patch.object(handler, "_translate", side_effect=RecursionError("deep")):
            with patch.object(handler, "handleError") as handle_error:
                with self.assertRaises(RecursionError):
                    logger.error("recurse")

        handle_error.assert_not_called()
        self.assertFalse(handler._is_emitting.get())
