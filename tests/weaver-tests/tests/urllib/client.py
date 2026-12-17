# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from http_contract import drive, mock_server_url

drive(mock_server_url())
