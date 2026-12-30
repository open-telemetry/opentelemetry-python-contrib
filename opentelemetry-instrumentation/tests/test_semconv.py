# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import os
from unittest import TestCase
from unittest.mock import Mock, create_autospec, patch

from opentelemetry.instrumentation._semconv import (
    _DB_STATEMENT_PARAMETERS,
    _LEGACY_SCHEMA_VERSION,
    OTEL_SEMCONV_STABILITY_OPT_IN,
    _get_schema_url_for_signal_types,
    _get_schema_version_for_opt_in_mode,
    _get_semconv_opt_in_modes,
    _OpenTelemetrySemanticConventionStability,
    _OpenTelemetryStabilitySignalType,
    _set_db_name,
    _set_db_operation,
    _set_db_query_parameters,
    _set_db_redis_database_index,
    _set_db_statement,
    _set_db_system,
    _set_db_user,
    _set_messaging_conversation_id,
    _set_messaging_destination,
    _set_messaging_operation,
    _set_messaging_temp_destination,
    _set_net_transport,
    _set_status,
    _StabilityMode,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.semconv._incubating.attributes import messaging_attributes
from opentelemetry.semconv._incubating.attributes.db_attributes import (
    DB_NAME,
    DB_OPERATION,
    DB_QUERY_PARAMETER_TEMPLATE,
    DB_REDIS_DATABASE_INDEX,
    DB_STATEMENT,
    DB_SYSTEM,
    DB_USER,
)
from opentelemetry.semconv._incubating.attributes.net_attributes import NET_TRANSPORT
from opentelemetry.semconv.attributes.db_attributes import (
    DB_NAMESPACE,
    DB_OPERATION_NAME,
    DB_QUERY_TEXT,
    DB_SYSTEM_NAME,
)
from opentelemetry.semconv.attributes.network_attributes import (
    NETWORK_TRANSPORT,
)
from opentelemetry.semconv.trace import MessagingOperationValues, SpanAttributes
from opentelemetry.trace import Span
from opentelemetry.trace.status import Status, StatusCode


def stability_mode(mode):
    def decorator(test_case):
        @patch.dict(os.environ, {OTEL_SEMCONV_STABILITY_OPT_IN: mode})
        def wrapper(*args, **kwargs):
            _OpenTelemetrySemanticConventionStability._initialized = False
            _OpenTelemetrySemanticConventionStability._initialize()
            return test_case(*args, **kwargs)

        return wrapper

    return decorator


class TestOpenTelemetrySemConvStability(TestCase):
    @stability_mode("")
    def test_default_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.DEFAULT,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DEFAULT,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.GEN_AI
            ),
            _StabilityMode.DEFAULT,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.MESSAGING
            ),
            _StabilityMode.DEFAULT,
        )

    @stability_mode("http")
    def test_http_stable_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.HTTP,
        )

    @stability_mode("http/dup")
    def test_http_dup_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.HTTP_DUP,
        )

    @stability_mode("database")
    def test_database_stable_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DATABASE,
        )

    @stability_mode("database/dup")
    def test_database_dup_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DATABASE_DUP,
        )

    @stability_mode("messaging")
    def test_messaging_stable_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.MESSAGING
            ),
            _StabilityMode.MESSAGING,
        )

    @stability_mode("messaging/dup")
    def test_messaging_dup_mode(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.MESSAGING
            ),
            _StabilityMode.MESSAGING_DUP,
        )

    @stability_mode("messaging,messaging/dup")
    def test_messaging_dup_mode_precedence(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.MESSAGING
            ),
            _StabilityMode.MESSAGING_DUP,
        )

    @stability_mode("gen_ai_latest_experimental")
    def test_genai_latest_experimental(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.GEN_AI
            ),
            _StabilityMode.GEN_AI_LATEST_EXPERIMENTAL,
        )

    @stability_mode("database,http,gen_ai_latest_experimental")
    def test_multiple_stability_database_http_modes(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DATABASE,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.HTTP,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.GEN_AI
            ),
            _StabilityMode.GEN_AI_LATEST_EXPERIMENTAL,
        )

    @stability_mode("")
    def test_get_semconv_opt_in_modes_default(self):
        self.assertEqual(
            _get_semconv_opt_in_modes(
                (
                    _OpenTelemetryStabilitySignalType.DATABASE,
                    _OpenTelemetryStabilitySignalType.HTTP,
                )
            ),
            {
                _OpenTelemetryStabilitySignalType.DATABASE: _StabilityMode.DEFAULT,
                _OpenTelemetryStabilitySignalType.HTTP: _StabilityMode.DEFAULT,
            },
        )

    @stability_mode("database,http/dup")
    def test_get_semconv_opt_in_modes_database_and_http_dup(self):
        self.assertEqual(
            _get_semconv_opt_in_modes(
                (
                    _OpenTelemetryStabilitySignalType.DATABASE,
                    _OpenTelemetryStabilitySignalType.HTTP,
                )
            ),
            {
                _OpenTelemetryStabilitySignalType.DATABASE: _StabilityMode.DATABASE,
                _OpenTelemetryStabilitySignalType.HTTP: _StabilityMode.HTTP_DUP,
            },
        )

    @stability_mode("messaging")
    def test_get_semconv_opt_in_modes_messaging(self):
        self.assertEqual(
            _get_semconv_opt_in_modes((_OpenTelemetryStabilitySignalType.MESSAGING,)),
            {
                _OpenTelemetryStabilitySignalType.MESSAGING: _StabilityMode.MESSAGING,
            },
        )

    @stability_mode("database,http,gen_ai_latest_experimental")
    def test_get_semconv_opt_in_modes_database_http_and_gen_ai(self):
        self.assertEqual(
            _get_semconv_opt_in_modes(
                (
                    _OpenTelemetryStabilitySignalType.DATABASE,
                    _OpenTelemetryStabilitySignalType.HTTP,
                    _OpenTelemetryStabilitySignalType.GEN_AI,
                )
            ),
            {
                _OpenTelemetryStabilitySignalType.DATABASE: _StabilityMode.DATABASE,
                _OpenTelemetryStabilitySignalType.HTTP: _StabilityMode.HTTP,
                _OpenTelemetryStabilitySignalType.GEN_AI: _StabilityMode.GEN_AI_LATEST_EXPERIMENTAL,
            },
        )

    @stability_mode("database,http/dup")
    def test_multiple_stability_database_http_dup_modes(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DATABASE,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.HTTP_DUP,
        )

    @stability_mode("database/dup,http")
    def test_multiple_stability_database_dup_http_stable_modes(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DATABASE_DUP,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.HTTP,
        )

    @stability_mode("database,database/dup,http,http/dup")
    def test_stability_mode_dup_precedence(self):
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.DATABASE
            ),
            _StabilityMode.DATABASE_DUP,
        )
        self.assertEqual(
            _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
                _OpenTelemetryStabilitySignalType.HTTP
            ),
            _StabilityMode.HTTP_DUP,
        )


class TestOpenTelemetrySemConvSchemaUrl(TestCase):
    @stability_mode("")
    def test_get_schema_version_for_opt_in_mode_default(self):
        version = _get_schema_version_for_opt_in_mode(_OpenTelemetryStabilitySignalType.HTTP, _StabilityMode.DEFAULT)
        self.assertEqual(version, _LEGACY_SCHEMA_VERSION)

        version = _get_schema_version_for_opt_in_mode(
            _OpenTelemetryStabilitySignalType.DATABASE, _StabilityMode.DEFAULT
        )
        self.assertEqual(version, _LEGACY_SCHEMA_VERSION)

        version = _get_schema_version_for_opt_in_mode(_OpenTelemetryStabilitySignalType.GEN_AI, _StabilityMode.DEFAULT)
        self.assertEqual(version, _LEGACY_SCHEMA_VERSION)

        version = _get_schema_version_for_opt_in_mode(
            _OpenTelemetryStabilitySignalType.MESSAGING, _StabilityMode.DEFAULT
        )
        self.assertEqual(version, _LEGACY_SCHEMA_VERSION)

    @stability_mode("")
    def test_get_schema_version_for_opt_in_mode_http_stable(self):
        version = _get_schema_version_for_opt_in_mode(_OpenTelemetryStabilitySignalType.HTTP, _StabilityMode.HTTP)
        self.assertEqual(version, "1.21.0")

    @stability_mode("")
    def test_get_schema_version_for_opt_in_mode_database_stable(self):
        version = _get_schema_version_for_opt_in_mode(
            _OpenTelemetryStabilitySignalType.DATABASE, _StabilityMode.DATABASE
        )
        self.assertEqual(version, "1.25.0")

    @stability_mode("")
    def test_get_schema_version_for_opt_in_mode_gen_ai_stable(self):
        version = _get_schema_version_for_opt_in_mode(
            _OpenTelemetryStabilitySignalType.GEN_AI,
            _StabilityMode.GEN_AI_LATEST_EXPERIMENTAL,
        )
        self.assertEqual(version, "1.26.0")

    @stability_mode("")
    def test_get_schema_version_for_opt_in_mode_messaging_stable(self):
        version = _get_schema_version_for_opt_in_mode(
            _OpenTelemetryStabilitySignalType.MESSAGING,
            _StabilityMode.MESSAGING,
        )
        self.assertEqual(version, "1.44.0")

    @stability_mode("")
    def test_get_schema_url_for_signal_types_single_http_default(self):
        url = _get_schema_url_for_signal_types([_OpenTelemetryStabilitySignalType.HTTP])
        self.assertEqual(url, f"https://opentelemetry.io/schemas/{_LEGACY_SCHEMA_VERSION}")

    @stability_mode("http")
    def test_get_schema_url_for_signal_types_single_http_stable(self):
        url = _get_schema_url_for_signal_types([_OpenTelemetryStabilitySignalType.HTTP])
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.21.0")

    @stability_mode("database")
    def test_get_schema_url_for_signal_types_single_database_stable(self):
        url = _get_schema_url_for_signal_types([_OpenTelemetryStabilitySignalType.DATABASE])
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.25.0")

    @stability_mode("messaging")
    def test_get_schema_url_for_signal_types_single_messaging_stable(self):
        url = _get_schema_url_for_signal_types([_OpenTelemetryStabilitySignalType.MESSAGING])
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.44.0")

    @stability_mode("http,database")
    def test_get_schema_url_for_signal_types_multiple_both_stable(self):
        # DATABASE has higher version (1.25.0) than HTTP (1.21.0)
        url = _get_schema_url_for_signal_types(
            [
                _OpenTelemetryStabilitySignalType.HTTP,
                _OpenTelemetryStabilitySignalType.DATABASE,
            ]
        )
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.25.0")

    @stability_mode("http")
    def test_get_schema_url_for_signal_types_mixed_modes(self):
        # HTTP is stable (1.21.0), DATABASE is default (1.11.0)
        # Should return HTTP version as it's higher
        url = _get_schema_url_for_signal_types(
            [
                _OpenTelemetryStabilitySignalType.HTTP,
                _OpenTelemetryStabilitySignalType.DATABASE,
            ]
        )
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.21.0")

    @stability_mode("database")
    def test_get_schema_url_for_signal_types_database_only_stable(self):
        # DATABASE is stable (1.25.0), HTTP is default (1.11.0)
        # Should return DATABASE version as it's highest
        url = _get_schema_url_for_signal_types(
            [
                _OpenTelemetryStabilitySignalType.HTTP,
                _OpenTelemetryStabilitySignalType.DATABASE,
            ]
        )
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.25.0")

    @stability_mode("")
    def test_get_schema_url_for_signal_types_empty_list(self):
        url = _get_schema_url_for_signal_types([])
        self.assertEqual(url, f"https://opentelemetry.io/schemas/{_LEGACY_SCHEMA_VERSION}")

    @stability_mode("http/dup,database/dup")
    def test_get_schema_url_for_signal_types_dup_modes(self):
        url = _get_schema_url_for_signal_types(
            [
                _OpenTelemetryStabilitySignalType.HTTP,
                _OpenTelemetryStabilitySignalType.DATABASE,
            ]
        )
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.25.0")

    @stability_mode("http,database,gen_ai_latest_experimental")
    def test_get_schema_url_for_signal_types_with_gen_ai(self):
        # GEN_AI should be highest at 1.26.0
        url = _get_schema_url_for_signal_types(
            [
                _OpenTelemetryStabilitySignalType.HTTP,
                _OpenTelemetryStabilitySignalType.DATABASE,
                _OpenTelemetryStabilitySignalType.GEN_AI,
            ]
        )
        self.assertEqual(url, "https://opentelemetry.io/schemas/1.26.0")


class TestOpenTelemetrySemConvStabilityHTTP(TestCase):
    def test_net_transport_http_default(self):
        result = {}
        _set_net_transport(
            result,
            "ip_tcp",
            "tcp",
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        self.assertIn(NET_TRANSPORT, result)
        self.assertEqual(result[NET_TRANSPORT], "ip_tcp")
        self.assertNotIn(NETWORK_TRANSPORT, result)

    def test_net_transport_http_stable(self):
        result = {}
        _set_net_transport(
            result,
            "ip_tcp",
            "tcp",
            sem_conv_opt_in_mode=_StabilityMode.HTTP,
        )
        self.assertNotIn(NET_TRANSPORT, result)
        self.assertIn(NETWORK_TRANSPORT, result)
        self.assertEqual(result[NETWORK_TRANSPORT], "tcp")

    def test_net_transport_http_dup(self):
        result = {}
        _set_net_transport(
            result,
            "ip_tcp",
            "tcp",
            sem_conv_opt_in_mode=_StabilityMode.HTTP_DUP,
        )
        self.assertIn(NET_TRANSPORT, result)
        self.assertEqual(result[NET_TRANSPORT], "ip_tcp")
        self.assertIn(NETWORK_TRANSPORT, result)
        self.assertEqual(result[NETWORK_TRANSPORT], "tcp")

    def test_net_transport_none_value(self):
        result = {}
        _set_net_transport(
            result,
            None,
            None,
            sem_conv_opt_in_mode=_StabilityMode.HTTP_DUP,
        )
        self.assertNotIn(NET_TRANSPORT, result)
        self.assertNotIn(NETWORK_TRANSPORT, result)

    def test_set_status_for_non_http_code_with_recording_span(self):
        span = Mock()
        span.is_recording.return_value = True
        metric_attributes = {}
        _set_status(
            span,
            metric_attributes,
            -1,
            "Exception",
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )

        self.assertIsNone(metric_attributes.get("error.type"))
        span.set_attribute.assert_not_called()
        status_call = span.set_status.call_args[0][0]
        self.assertEqual(status_call.status_code, StatusCode.ERROR)
        self.assertEqual(status_call.description, "Non-integer HTTP status: " + "Exception")

    def test_status_code_http_default(self):
        span = Mock()
        metrics_attributes = {}
        _set_status(
            span=span,
            metrics_attributes=metrics_attributes,
            status_code=404,
            status_code_str="404",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        # Verify only old conventions are emitted
        span.set_attribute.assert_called_with("http.status_code", 404)
        self.assertIn("http.status_code", metrics_attributes)
        self.assertNotIn("http.response_status_code", metrics_attributes)

    def test_status_code_http_stable(self):
        span = Mock()
        metrics_attributes = {}
        _set_status(
            span=span,
            metrics_attributes=metrics_attributes,
            status_code=200,
            status_code_str="200",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.HTTP,
        )
        # Verify only new conventions are emitted
        span.set_attribute.assert_called_with("http.response.status_code", 200)
        self.assertIn("http.response.status_code", metrics_attributes)
        self.assertNotIn("http.status_code", metrics_attributes)

    def test_status_code_http_dup(self):
        span = Mock()
        metrics_attributes = {}
        _set_status(
            span=span,
            metrics_attributes=metrics_attributes,
            status_code=500,
            status_code_str="500",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.HTTP_DUP,
        )
        # Verify both old and new conventions are emitted
        span.set_attribute.assert_any_call("http.status_code", 500)
        span.set_attribute.assert_any_call("http.response.status_code", 500)
        self.assertIn("http.status_code", metrics_attributes)
        self.assertIn("http.response.status_code", metrics_attributes)

    def test_error_status_code_new_mode(self):
        span = Mock()
        metrics_attributes = {}
        _set_status(
            span=span,
            metrics_attributes=metrics_attributes,
            status_code=500,
            status_code_str="500",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.HTTP,
        )
        # Verify error type is set for new conventions
        span.set_attribute.assert_any_call("error.type", "500")
        self.assertIn("error.type", metrics_attributes)
        self.assertEqual(metrics_attributes["error.type"], "500")

    def test_non_recording_span(self):
        span = Mock()
        span.is_recording.return_value = False
        metrics_attributes = {}
        _set_status(
            span=span,
            metrics_attributes=metrics_attributes,
            status_code=200,
            status_code_str="200",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.HTTP_DUP,
        )
        # Verify no span attributes are set if not recording
        span.set_attribute.assert_not_called()
        span.set_status.assert_not_called()
        # Verify status code set for metrics independent of tracing decision
        self.assertIn("http.status_code", metrics_attributes)
        self.assertIn("http.response.status_code", metrics_attributes)

    @staticmethod
    def _recording_span():
        return TracerProvider().get_tracer(__name__).start_span("test")

    def test_set_status_sets_error_when_status_unset(self):
        span = self._recording_span()
        _set_status(
            span=span,
            metrics_attributes={},
            status_code=500,
            status_code_str="500",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertIsNone(span.status.description)

    def test_set_status_success_leaves_status_unset(self):
        span = self._recording_span()
        with patch.object(span, "set_status", wraps=span.set_status) as mock_set_status:
            _set_status(
                span=span,
                metrics_attributes={},
                status_code=200,
                status_code_str="200",
                server_span=True,
                sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
            )
        mock_set_status.assert_not_called()
        self.assertEqual(span.status.status_code, StatusCode.UNSET)

    def test_set_status_preserves_existing_ok_status(self):
        span = self._recording_span()
        span.set_status(Status(StatusCode.OK))
        with patch.object(span, "set_status", wraps=span.set_status) as mock_set_status:
            _set_status(
                span=span,
                metrics_attributes={},
                status_code=500,
                status_code_str="500",
                server_span=True,
                sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
            )
        mock_set_status.assert_not_called()
        self.assertEqual(span.status.status_code, StatusCode.OK)

    def test_set_status_preserves_existing_error_status_and_description(self):
        span = self._recording_span()
        span.set_status(Status(StatusCode.ERROR, "original error description"))
        with patch.object(span, "set_status", wraps=span.set_status) as mock_set_status:
            _set_status(
                span=span,
                metrics_attributes={},
                status_code=500,
                status_code_str="500",
                server_span=True,
                sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
            )
        mock_set_status.assert_not_called()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.status.description, "original error description")

    def test_set_status_non_http_code_preserves_existing_error_status(self):
        span = self._recording_span()
        span.set_status(Status(StatusCode.ERROR, "original error description"))
        with patch.object(span, "set_status", wraps=span.set_status) as mock_set_status:
            _set_status(
                span=span,
                metrics_attributes={},
                status_code=-1,
                status_code_str="Exception",
                server_span=True,
                sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
            )
        mock_set_status.assert_not_called()
        self.assertEqual(span.status.status_code, StatusCode.ERROR)
        self.assertEqual(span.status.description, "original error description")

    def test_set_status_non_sdk_span_without_status_attribute(self):
        span = create_autospec(Span, spec_set=True)
        span.is_recording.return_value = True
        _set_status(
            span=span,
            metrics_attributes={},
            status_code=500,
            status_code_str="500",
            server_span=True,
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        span.set_status.assert_called_once()
        self.assertEqual(span.set_status.call_args[0][0].status_code, StatusCode.ERROR)


# pylint: disable=too-many-public-methods
class TestOpenTelemetrySemConvStabilityDatabase(TestCase):
    def test_db_system_default(self):
        result = {}
        _set_db_system(result, "postgresql", sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertIn(DB_SYSTEM, result)
        self.assertEqual(result[DB_SYSTEM], "postgresql")
        self.assertNotIn(DB_SYSTEM_NAME, result)

    def test_db_system_database_stable(self):
        result = {}
        _set_db_system(result, "postgresql", sem_conv_opt_in_mode=_StabilityMode.DATABASE)
        self.assertNotIn(DB_SYSTEM, result)
        self.assertIn(DB_SYSTEM_NAME, result)
        self.assertEqual(result[DB_SYSTEM_NAME], "postgresql")

    def test_db_system_database_dup(self):
        result = {}
        _set_db_system(
            result,
            "postgresql",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
        )
        self.assertIn(DB_SYSTEM, result)
        self.assertEqual(result[DB_SYSTEM], "postgresql")
        self.assertIn(DB_SYSTEM_NAME, result)
        self.assertEqual(result[DB_SYSTEM_NAME], "postgresql")

    def test_db_system_none_value(self):
        result = {}
        _set_db_system(result, None, sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP)
        self.assertNotIn(DB_SYSTEM, result)
        self.assertNotIn(DB_SYSTEM_NAME, result)

    def test_db_name_default(self):
        result = {}
        _set_db_name(result, "my_database", sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertIn(DB_NAME, result)
        self.assertEqual(result[DB_NAME], "my_database")
        self.assertNotIn(DB_NAMESPACE, result)

    def test_db_name_database_stable(self):
        result = {}
        _set_db_name(result, "my_database", sem_conv_opt_in_mode=_StabilityMode.DATABASE)
        self.assertNotIn(DB_NAME, result)
        self.assertIn(DB_NAMESPACE, result)
        self.assertEqual(result[DB_NAMESPACE], "my_database")

    def test_db_name_database_dup(self):
        result = {}
        _set_db_name(
            result,
            "my_database",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
        )
        self.assertIn(DB_NAME, result)
        self.assertEqual(result[DB_NAME], "my_database")
        self.assertIn(DB_NAMESPACE, result)
        self.assertEqual(result[DB_NAMESPACE], "my_database")

    def test_db_name_none_value(self):
        result = {}
        _set_db_name(result, None, sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP)
        self.assertNotIn(DB_NAME, result)
        self.assertNotIn(DB_NAMESPACE, result)

    def test_db_redis_database_index_default(self):
        result = {}
        _set_db_redis_database_index(result, 0, sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertIn(DB_REDIS_DATABASE_INDEX, result)
        self.assertEqual(result[DB_REDIS_DATABASE_INDEX], 0)
        self.assertNotIn(DB_NAMESPACE, result)

    def test_db_redis_database_index_database_stable(self):
        result = {}
        _set_db_redis_database_index(result, 0, sem_conv_opt_in_mode=_StabilityMode.DATABASE)
        self.assertNotIn(DB_REDIS_DATABASE_INDEX, result)
        self.assertNotIn(DB_NAMESPACE, result)

    def test_db_redis_database_index_database_dup(self):
        result = {}
        _set_db_redis_database_index(result, 0, sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP)
        self.assertIn(DB_REDIS_DATABASE_INDEX, result)
        self.assertEqual(result[DB_REDIS_DATABASE_INDEX], 0)
        self.assertNotIn(DB_NAMESPACE, result)

    def test_db_redis_database_index_none_value(self):
        result = {}
        _set_db_redis_database_index(result, None, sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP)
        self.assertNotIn(DB_REDIS_DATABASE_INDEX, result)
        self.assertNotIn(DB_NAMESPACE, result)

    def test_db_statement_default(self):
        result = {}
        _set_db_statement(
            result,
            "SELECT * FROM users",
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        self.assertIn(DB_STATEMENT, result)
        self.assertEqual(result[DB_STATEMENT], "SELECT * FROM users")
        self.assertNotIn(DB_QUERY_TEXT, result)

    def test_db_statement_database_stable(self):
        result = {}
        _set_db_statement(
            result,
            "SELECT * FROM users",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE,
        )
        self.assertNotIn(DB_STATEMENT, result)
        self.assertIn(DB_QUERY_TEXT, result)
        self.assertEqual(result[DB_QUERY_TEXT], "SELECT * FROM users")

    def test_db_statement_database_dup(self):
        result = {}
        _set_db_statement(
            result,
            "SELECT * FROM users",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
        )
        self.assertIn(DB_STATEMENT, result)
        self.assertEqual(result[DB_STATEMENT], "SELECT * FROM users")
        self.assertIn(DB_QUERY_TEXT, result)
        self.assertEqual(result[DB_QUERY_TEXT], "SELECT * FROM users")

    def test_db_statement_empty(self):
        result = {}
        _set_db_statement(result, "", sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertEqual(result[DB_STATEMENT], "")

    def test_db_statement_none_value(self):
        result = {}
        _set_db_statement(result, None, sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertNotIn(DB_STATEMENT, result)
        self.assertNotIn(DB_QUERY_TEXT, result)

    def test_db_user_default(self):
        result = {}
        _set_db_user(result, "admin", sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertIn(DB_USER, result)
        self.assertEqual(result[DB_USER], "admin")

    def test_db_user_database_stable(self):
        result = {}
        _set_db_user(result, "admin", sem_conv_opt_in_mode=_StabilityMode.DATABASE)
        # No new attribute - db.user was removed with no replacement
        self.assertNotIn(DB_USER, result)

    def test_db_user_database_dup(self):
        result = {}
        _set_db_user(
            result,
            "admin",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
        )
        self.assertIn(DB_USER, result)
        self.assertEqual(result[DB_USER], "admin")

    def test_db_user_none_value(self):
        result = {}
        _set_db_user(result, None, sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertNotIn(DB_USER, result)

    def test_db_operation_default(self):
        result = {}
        _set_db_operation(
            result,
            "SELECT",
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        self.assertIn(DB_OPERATION, result)
        self.assertEqual(result[DB_OPERATION], "SELECT")
        self.assertNotIn(DB_OPERATION_NAME, result)

    def test_db_operation_database_stable(self):
        result = {}
        _set_db_operation(
            result,
            "SELECT",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE,
        )
        self.assertNotIn(DB_OPERATION, result)
        self.assertIn(DB_OPERATION_NAME, result)
        self.assertEqual(result[DB_OPERATION_NAME], "SELECT")

    def test_db_operation_database_dup(self):
        result = {}
        _set_db_operation(
            result,
            "SELECT",
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
        )
        self.assertIn(DB_OPERATION, result)
        self.assertEqual(result[DB_OPERATION], "SELECT")
        self.assertIn(DB_OPERATION_NAME, result)
        self.assertEqual(result[DB_OPERATION_NAME], "SELECT")

    def test_db_operation_none_value(self):
        result = {}
        _set_db_operation(result, None, sem_conv_opt_in_mode=_StabilityMode.DEFAULT)
        self.assertNotIn(DB_OPERATION, result)
        self.assertNotIn(DB_OPERATION_NAME, result)

    def test_db_query_parameters_default_sets_only_legacy_blob(self):
        result = {}
        _set_db_query_parameters(
            result,
            ("jdoe", 42),
            sem_conv_opt_in_mode=_StabilityMode.DEFAULT,
        )
        # Under the old semconv the parameters are a single stringified blob.
        self.assertEqual(result, {_DB_STATEMENT_PARAMETERS: "('jdoe', 42)"})

    def test_db_query_parameters_positional(self):
        result = {}
        _set_db_query_parameters(
            result,
            ("jdoe", 42),
            sem_conv_opt_in_mode=_StabilityMode.DATABASE,
        )
        self.assertEqual(
            result,
            {
                f"{DB_QUERY_PARAMETER_TEMPLATE}.0": "jdoe",
                f"{DB_QUERY_PARAMETER_TEMPLATE}.1": "42",
            },
        )

    def test_db_query_parameters_named(self):
        result = {}
        _set_db_query_parameters(
            result,
            {"userName": "jdoe", "age": 42},
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
        )
        # DATABASE_DUP reports both the legacy blob and the new attributes.
        self.assertEqual(
            result,
            {
                _DB_STATEMENT_PARAMETERS: "{'userName': 'jdoe', 'age': 42}",
                f"{DB_QUERY_PARAMETER_TEMPLATE}.userName": "jdoe",
                f"{DB_QUERY_PARAMETER_TEMPLATE}.age": "42",
            },
        )

    def test_db_query_parameters_are_strings(self):
        result = {}
        _set_db_query_parameters(
            result,
            (False, 0, None),
            sem_conv_opt_in_mode=_StabilityMode.DATABASE,
        )
        # Every value is stringified, including falsy values.
        self.assertEqual(result[f"{DB_QUERY_PARAMETER_TEMPLATE}.0"], "False")
        self.assertEqual(result[f"{DB_QUERY_PARAMETER_TEMPLATE}.1"], "0")
        self.assertEqual(result[f"{DB_QUERY_PARAMETER_TEMPLATE}.2"], "None")

    def test_db_query_parameters_scalar_string_not_iterated(self):
        result = {}
        _set_db_query_parameters(result, "jdoe", sem_conv_opt_in_mode=_StabilityMode.DATABASE)
        # A bare string is a single scalar parameter, not a sequence of
        # single-character parameters, so nothing is captured.
        self.assertEqual(result, {})

    def test_db_query_parameters_none(self):
        result = {}
        _set_db_query_parameters(result, None, sem_conv_opt_in_mode=_StabilityMode.DATABASE)
        self.assertEqual(result, {})

    def test_db_query_parameters_batch_keeps_only_legacy_blob(self):
        result = {}
        _set_db_query_parameters(
            result,
            (("jdoe", 42), ("asmith", 43)),
            sem_conv_opt_in_mode=_StabilityMode.DATABASE_DUP,
            is_batch=True,
        )
        # The legacy blob still covers batch operations, the new attributes
        # must not.
        self.assertEqual(
            result,
            {_DB_STATEMENT_PARAMETERS: "(('jdoe', 42), ('asmith', 43))"},
        )

    def test_db_query_parameters_batch_new_only_is_noop(self):
        result = {}
        _set_db_query_parameters(
            result,
            (("jdoe", 42), ("asmith", 43)),
            sem_conv_opt_in_mode=_StabilityMode.DATABASE,
            is_batch=True,
        )
        self.assertEqual(result, {})


class TestOpenTelemetrySemConvStabilityMessaging(TestCase):
    def _assert_attribute_mapping(
        self,
        setter,
        input_value,
        expected_old_value,
        expected_new_value,
        old_key,
        new_key,
        expected_type,
    ):
        cases = (
            (_StabilityMode.DEFAULT, {old_key: expected_old_value}),
            (_StabilityMode.MESSAGING, {new_key: expected_new_value}),
            (
                _StabilityMode.MESSAGING_DUP,
                {old_key: expected_old_value, new_key: expected_new_value},
            ),
        )
        for mode, expected_attributes in cases:
            with self.subTest(mode=mode):
                result = {}
                setter(result, input_value, sem_conv_opt_in_mode=mode)
                self.assertEqual(result, expected_attributes)
                for value in result.values():
                    self.assertIs(type(value), expected_type)

    def test_string_attribute_mappings(self):
        mappings = (
            (
                _set_messaging_destination,
                "orders",
                SpanAttributes.MESSAGING_DESTINATION,
                messaging_attributes.MESSAGING_DESTINATION_NAME,
            ),
            (
                _set_messaging_conversation_id,
                "conversation-1",
                SpanAttributes.MESSAGING_CONVERSATION_ID,
                messaging_attributes.MESSAGING_MESSAGE_CONVERSATION_ID,
            ),
        )
        for setter, value, old_key, new_key in mappings:
            with self.subTest(setter=setter.__name__):
                self._assert_attribute_mapping(
                    setter,
                    value,
                    value,
                    value,
                    old_key,
                    new_key,
                    str,
                )

    def test_operation_mapping(self):
        old_operation = MessagingOperationValues.PUBLISH.value
        new_operation = messaging_attributes.MessagingOperationTypeValues.SEND.value
        self._assert_attribute_mapping(
            _set_messaging_operation,
            old_operation,
            old_operation,
            new_operation,
            SpanAttributes.MESSAGING_OPERATION,
            messaging_attributes.MESSAGING_OPERATION_TYPE,
            str,
        )

    def test_temporary_destination_mapping_preserves_false(self):
        self._assert_attribute_mapping(
            _set_messaging_temp_destination,
            False,
            False,
            False,
            SpanAttributes.MESSAGING_TEMP_DESTINATION,
            messaging_attributes.MESSAGING_DESTINATION_TEMPORARY,
            bool,
        )

    def test_none_values_are_ignored(self):
        setters = (
            _set_messaging_operation,
            _set_messaging_temp_destination,
            _set_messaging_destination,
            _set_messaging_conversation_id,
        )
        for setter in setters:
            with self.subTest(setter=setter.__name__):
                result = {}
                setter(result, None, sem_conv_opt_in_mode=_StabilityMode.MESSAGING_DUP)
                self.assertEqual(result, {})
