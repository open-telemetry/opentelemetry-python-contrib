# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import unittest

from opentelemetry.util.http import redact_query_parameters


class TestRedactSensitiveInfo(unittest.TestCase):
    def test_redact_goog_signature(self):
        url = "https://www.example.com/path?color=blue&X-Goog-Signature=secret"
        self.assertEqual(
            redact_query_parameters(url),
            "https://www.example.com/path?color=blue&X-Goog-Signature=REDACTED",
        )

    def test_no_redaction_needed(self):
        url = "https://www.example.com/path?color=blue&query=secret"
        self.assertEqual(
            redact_query_parameters(url),
            "https://www.example.com/path?color=blue&query=secret",
        )

    def test_no_query_parameters(self):
        url = "https://www.example.com/path"
        self.assertEqual(redact_query_parameters(url), "https://www.example.com/path")

    def test_empty_query_string(self):
        url = "https://www.example.com/path?"
        self.assertEqual(redact_query_parameters(url), "https://www.example.com/path?")

    def test_empty_url(self):
        url = ""
        self.assertEqual(redact_query_parameters(url), "")

    def test_redact_aws_access_key_id(self):
        url = "https://www.example.com/path?color=blue&AWSAccessKeyId=secrets"
        self.assertEqual(
            redact_query_parameters(url),
            "https://www.example.com/path?color=blue&AWSAccessKeyId=REDACTED",
        )

    def test_api_key_not_in_redact_list(self):
        url = "https://www.example.com/path?api_key=secret%20key&user=john"
        self.assertNotEqual(
            redact_query_parameters(url),
            "https://www.example.com/path?api_key=REDACTED&user=john",
        )

    def test_password_key_not_in_redact_list(self):
        url = "https://api.example.com?key=abc&password=123&user=admin"
        self.assertNotEqual(
            redact_query_parameters(url),
            "https://api.example.com?key=REDACTED&password=REDACTED&user=admin",
        )

    def test_url_with_at_symbol_in_path_and_query(self):
        url = "https://example.com/p@th?foo=b@r"
        self.assertEqual(redact_query_parameters(url), "https://example.com/p@th?foo=b@r")

    def test_aws_access_key_with_real_format(self):
        url = "https://mock.com?AWSAccessKeyId=AKIAIOSFODNN7"
        self.assertEqual(
            redact_query_parameters(url),
            "https://mock.com?AWSAccessKeyId=REDACTED",
        )

    def test_signature_parameter(self):
        url = "https://service.com?sig=39Up9jzHkxhuIhFE9594DJxe7w6cIRCg0V6ICGS0"
        self.assertEqual(redact_query_parameters(url), "https://service.com?sig=REDACTED")

    def test_signature_with_url_encoding(self):
        url = "https://service.com?Signature=39Up9jzHkxhuIhFE9594DJxe7w6cIRCg0V6ICGS0%3A377"
        self.assertEqual(
            redact_query_parameters(url),
            "https://service.com?Signature=REDACTED",
        )

    def test_redact_amz_signature(self):
        url = "https://bucket.s3.amazonaws.com/obj?X-Amz-Signature=abc123"
        self.assertEqual(
            redact_query_parameters(url),
            "https://bucket.s3.amazonaws.com/obj?X-Amz-Signature=REDACTED",
        )

    def test_redact_amz_credential(self):
        url = (
            "https://bucket.s3.amazonaws.com/obj?X-Amz-Credential="
            "AKIAEXAMPLE%2F20261101%2Fus-east-1%2Fs3%2Faws4_request"
        )
        self.assertEqual(
            redact_query_parameters(url),
            "https://bucket.s3.amazonaws.com/obj?X-Amz-Credential=REDACTED",
        )

    def test_redact_amz_security_token(self):
        url = "https://bucket.s3.amazonaws.com/obj?X-Amz-Security-Token=FwoGZXIvYXdzEXAMPLETOKEN"
        self.assertEqual(
            redact_query_parameters(url),
            "https://bucket.s3.amazonaws.com/obj?X-Amz-Security-Token=REDACTED",
        )

    def test_redact_sigv4_presigned_url(self):
        url = (
            "https://bucket.s3.amazonaws.com/obj?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=AKIAEXAMPLE%2F20261101%2Fus-east-1%2Fs3%2Faws4_request"
            "&X-Amz-Security-Token=FwoGZXIvYXdzEXAMPLETOKEN&X-Amz-Signature=abc123"
        )
        self.assertEqual(
            redact_query_parameters(url),
            "https://bucket.s3.amazonaws.com/obj?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            "&X-Amz-Credential=REDACTED"
            "&X-Amz-Security-Token=REDACTED&X-Amz-Signature=REDACTED",
        )

    def test_redaction_preserves_blank_values_and_query_order(self):
        url = "https://service.com?first=1&sig=opaque&empty=&first=2"
        self.assertEqual(
            redact_query_parameters(url),
            "https://service.com?first=1&sig=REDACTED&empty=&first=2",
        )
