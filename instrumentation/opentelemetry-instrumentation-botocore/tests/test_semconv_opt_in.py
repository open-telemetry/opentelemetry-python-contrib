# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import asyncio
import importlib.util
import os
import unittest
from contextlib import contextmanager
from unittest import mock

import botocore.session
import botocore.stub
from botocore.exceptions import ClientError
from moto import mock_aws  # pylint: disable=import-error

from opentelemetry.instrumentation._semconv import (
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _OpenTelemetrySemanticConventionStability,
)
from opentelemetry.instrumentation.botocore import (
    AiobotocoreInstrumentor,
    BotocoreInstrumentor,
)
from opentelemetry.semconv._incubating.attributes.http_attributes import (
    HTTP_STATUS_CODE,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import (
    NET_PEER_NAME,
)
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_RESPONSE_STATUS_CODE,
)
from opentelemetry.semconv.attributes.server_attributes import SERVER_ADDRESS
from opentelemetry.semconv.schemas import Schemas
from opentelemetry.test.test_base import TestBase

_REGION = "us-west-2"
_LEGACY_SCHEMA_URL = "https://opentelemetry.io/schemas/1.11.0"

aiobotocore_installed = importlib.util.find_spec("aiobotocore") is not None


class TestHttpSemanticConventionOptIn(TestBase):
    # opt-in value, expected status code attributes, expected schema URL
    status_code_cases = (
        ("", {HTTP_STATUS_CODE}, _LEGACY_SCHEMA_URL),
        ("http", {HTTP_RESPONSE_STATUS_CODE}, Schemas.V1_21_0.value),
        ("http/dup", {HTTP_STATUS_CODE, HTTP_RESPONSE_STATUS_CODE}, Schemas.V1_21_0.value),
    )

    @contextmanager
    def _instrument(self, instrumentor, opt_in):
        self.memory_exporter.clear()
        _OpenTelemetrySemanticConventionStability._initialized = False
        with mock.patch.dict(os.environ, {OTEL_SEMCONV_STABILITY_OPT_IN: opt_in}):
            instrumentor.instrument()
        try:
            yield
        finally:
            instrumentor.uninstrument()
            _OpenTelemetrySemanticConventionStability._initialized = False

    @staticmethod
    def _make_client(service):
        session = botocore.session.get_session()
        session.set_credentials(access_key="access-key", secret_key="secret-key")
        return session.create_client(service, region_name=_REGION)

    def assert_status_codes(self, expected_attributes, schema_url, *status_codes):
        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(status_codes), len(spans))
        for span, status_code in zip(spans, status_codes):
            actual = {
                key: value
                for key, value in span.attributes.items()
                if key in (HTTP_STATUS_CODE, HTTP_RESPONSE_STATUS_CODE)
            }
            self.assertEqual(dict.fromkeys(expected_attributes, status_code), actual)
            self.assertEqual(schema_url, span.instrumentation_scope.schema_url)

    @mock_aws
    def test_botocore_status_code(self):
        for opt_in, expected_attributes, schema_url in self.status_code_cases:
            with self.subTest(opt_in=opt_in), self._instrument(BotocoreInstrumentor(), opt_in):
                s3 = self._make_client("s3")
                s3.list_buckets()
                with self.assertRaises(ClientError):
                    s3.get_object(Bucket="non-existent-bucket", Key="non-existent-key")

                self.assert_status_codes(expected_attributes, schema_url, 200, 404)

    @unittest.skipIf(not aiobotocore_installed, "aiobotocore is not installed")
    def test_aiobotocore_status_code(self):
        # pylint: disable-next=import-outside-toplevel
        import aiobotocore.session  # noqa: PLC0415

        async def _call_s3():
            session = aiobotocore.session.get_session()
            session.set_credentials(access_key="access-key", secret_key="secret-key")
            async with session.create_client("s3", region_name=_REGION) as client:
                with botocore.stub.Stubber(client) as stubber:
                    stubber.add_response("list_buckets", {"ResponseMetadata": {"HTTPStatusCode": 200}})
                    stubber.add_client_error("get_object", http_status_code=404)
                    await client.list_buckets()
                    with self.assertRaises(ClientError):
                        await client.get_object(Bucket="test-bucket", Key="test-key")

        for opt_in, expected_attributes, schema_url in self.status_code_cases:
            with self.subTest(opt_in=opt_in), self._instrument(AiobotocoreInstrumentor(), opt_in):
                asyncio.run(_call_s3())

                self.assert_status_codes(expected_attributes, schema_url, 200, 404)

    @mock_aws
    def test_dynamodb_peer_name(self):
        endpoint = f"dynamodb.{_REGION}.amazonaws.com"
        for opt_in, expected_peer_name in (("", endpoint), ("http", None), ("http/dup", endpoint)):
            with self.subTest(opt_in=opt_in), self._instrument(BotocoreInstrumentor(), opt_in):
                self._make_client("dynamodb").list_tables()

                (span,) = self.memory_exporter.get_finished_spans()
                self.assertEqual(expected_peer_name, span.attributes.get(NET_PEER_NAME))
                self.assertEqual(endpoint, span.attributes[SERVER_ADDRESS])
