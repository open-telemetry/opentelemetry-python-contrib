# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0


class OpAMPException(Exception):
    pass


class OpAMPThrottledException(OpAMPException):
    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after
