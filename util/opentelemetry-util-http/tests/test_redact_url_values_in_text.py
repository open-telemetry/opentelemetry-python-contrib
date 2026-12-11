# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import unittest

from opentelemetry.util.http import redact_url_values_in_text


class TestRedactUrlValuesInText(unittest.TestCase):
    def test_redacts_sensitive_query_values(self):
        url = "https://bucket.s3.amazonaws.com/key?X-Amz-Signature=abc123&X-Amz-Credential=AKID%2Fscope&color=blue"
        text = "Max retries exceeded with url: /key?X-Amz-Signature=abc123&X-Amz-Credential=AKID%2Fscope&color=blue"
        self.assertEqual(
            redact_url_values_in_text(text, url),
            "Max retries exceeded with url: /key?X-Amz-Signature=REDACTED&X-Amz-Credential=REDACTED&color=blue",
        )

    def test_redacts_decoded_form(self):
        url = "https://example.com/key?X-Amz-Credential=AKID%2Fscope"
        self.assertEqual(
            redact_url_values_in_text("credential was AKID/scope", url),
            "credential was REDACTED",
        )

    def test_redacts_credentials(self):
        url = "https://user:p%40ss@example.com/path"
        self.assertEqual(
            redact_url_values_in_text("failed for user with p%40ss and p@ss", url),
            "failed for REDACTED with REDACTED and REDACTED",
        )

    def test_leaves_text_without_secrets_unchanged(self):
        url = "https://example.com/path?color=blue&Signature="
        text = "Connection refused for /path?color=blue"
        self.assertEqual(redact_url_values_in_text(text, url), text)

    def test_empty_inputs(self):
        self.assertEqual(redact_url_values_in_text("", "https://example.com?sig=abc"), "")
        self.assertEqual(redact_url_values_in_text("sig abc", ""), "sig abc")

    def test_invalid_url(self):
        self.assertEqual(redact_url_values_in_text("abc", "http://[invalid"), "abc")
