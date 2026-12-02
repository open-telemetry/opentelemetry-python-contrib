# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""
The opentelemetry-instrumentation-aws-lambda package provides an Instrumentor
to traces calls within a Python AWS Lambda function.

Usage
-----

.. code:: python

    # Copy this snippet into an AWS Lambda function

    import boto3
    from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
    from opentelemetry.instrumentation.aws_lambda import AwsLambdaInstrumentor

    # Enable instrumentation
    BotocoreInstrumentor().instrument()

    # Lambda function
    def lambda_handler(event, context):
        s3 = boto3.resource('s3')
        for bucket in s3.buckets.all():
            print(bucket.name)

        return "200 OK"

    AwsLambdaInstrumentor().instrument()

Configuration
-------------

.. include:: /_includes/http-semconv.rst

API
---

The `instrument` method accepts the following keyword args:

tracer_provider (TracerProvider) - an optional tracer provider
meter_provider (MeterProvider) - an optional meter provider
event_context_extractor (Callable) - a function that returns an OTel Trace
Context given the Lambda Event the AWS Lambda was invoked with
this function signature is: def event_context_extractor(lambda_event: Any) -> Context
for example:

.. code:: python

    from opentelemetry.instrumentation.aws_lambda import AwsLambdaInstrumentor
    from opentelemetry.propagate import get_global_textmap

    def custom_event_context_extractor(lambda_event):
        # If the `TraceContextTextMapPropagator` is the global propagator, we
        # can use it to parse out the context from the HTTP Headers.
        return get_global_textmap().extract(lambda_event["foo"]["headers"])

    AwsLambdaInstrumentor().instrument(
        event_context_extractor=custom_event_context_extractor
    )

---
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Collection
from enum import Enum
from importlib import import_module
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from wrapt import wrap_function_wrapper

from opentelemetry import context as context_api
from opentelemetry.context.context import Context
from opentelemetry.instrumentation._semconv import (
    _get_schema_url,
    _OpenTelemetrySemanticConventionStability,
    _OpenTelemetryStabilitySignalType,
    _report_new,
    _set_http_method,
    _set_http_net_host,
    _set_http_scheme,
    _set_http_target,
    _set_http_user_agent,
    _set_status,
    _StabilityMode,
)
from opentelemetry.instrumentation.aws_lambda._sqs import (
    _is_sqs_event,
    _run_sqs_handler,
)
from opentelemetry.instrumentation.aws_lambda.package import _instruments
from opentelemetry.instrumentation.aws_lambda.version import __version__
from opentelemetry.instrumentation.cidict import CIDict
from opentelemetry.instrumentation.instrumentor import BaseInstrumentor
from opentelemetry.instrumentation.utils import unwrap
from opentelemetry.metrics import MeterProvider, get_meter_provider
from opentelemetry.propagate import get_global_textmap
from opentelemetry.semconv._incubating.attributes.cloud_attributes import (
    CLOUD_ACCOUNT_ID,
    CLOUD_RESOURCE_ID,
)
from opentelemetry.semconv._incubating.attributes.faas_attributes import (
    FAAS_INVOCATION_ID,
    FAAS_TRIGGER,
    FaasTriggerValues,
)
from opentelemetry.semconv.attributes.error_attributes import ERROR_TYPE
from opentelemetry.semconv.attributes.http_attributes import (
    HTTP_ROUTE,
)
from opentelemetry.trace import (
    SpanKind,
    TracerProvider,
    get_tracer,
    get_tracer_provider,
)
from opentelemetry.trace.status import Status, StatusCode
from opentelemetry.util.http import redact_query_string, sanitize_method

logger = logging.getLogger(__name__)

_HANDLER = "_HANDLER"

_X_AMZN_TRACE_ID = "_X_AMZN_TRACE_ID"
ORIG_HANDLER = "ORIG_HANDLER"
OTEL_INSTRUMENTATION_AWS_LAMBDA_FLUSH_TIMEOUT = "OTEL_INSTRUMENTATION_AWS_LAMBDA_FLUSH_TIMEOUT"

if TYPE_CHECKING:
    import typing
    from collections.abc import MutableMapping

    class LambdaContext(typing.Protocol):
        """Type definition for AWS Lambda context object.

        This Protocol defines the interface for the context object passed to Lambda
        function handlers, providing information about the invocation, function, and
        execution environment.

         See Also:
            AWS Lambda Context Object documentation:
            https://docs.aws.amazon.com/lambda/latest/dg/python-context.html
        """

        function_name: str
        function_version: str
        invoked_function_arn: str
        memory_limit_in_mb: int
        aws_request_id: str
        log_group_name: str
        log_stream_name: str


class _LambdaEventType(Enum):
    SQS = "sqs"
    API_GATEWAY = "api_gateway"
    UNKNOWN = "unknown"


def _get_lambda_event_type(lambda_event: Any) -> _LambdaEventType:
    if _is_sqs_event(lambda_event):
        return _LambdaEventType.SQS
    if isinstance(lambda_event, dict) and lambda_event.get("requestContext"):
        return _LambdaEventType.API_GATEWAY
    return _LambdaEventType.UNKNOWN


def _default_event_context_extractor(lambda_event: Any) -> Context:
    """Default way of extracting the context from the Lambda Event.

    Assumes the Lambda Event is a map with the headers under the 'headers' key.
    This is the mapping to use when the Lambda is invoked by an API Gateway
    REST API where API Gateway is acting as a pure proxy for the request.
    Protects headers from being something other than dictionary, as this
    is what downstream propagators expect.

    See more:
    https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-lambda-proxy-integrations.html#api-gateway-simple-proxy-for-lambda-input-format

    Args:
        lambda_event: user-defined, so it could be anything, but this
            method counts on it being a map with a 'headers' key
    Returns:
        A Context with configuration found in the event.
    """
    return get_global_textmap().extract(
        CIDict(_extract_http_headers(lambda_event)),
    )


def _extract_http_headers(lambda_event: Any) -> dict[str, Any]:
    if not isinstance(lambda_event, dict):
        return {}

    headers = lambda_event.get("headers")
    multi_value_headers = lambda_event.get("multiValueHeaders")
    normalized_multi_value_headers = {}
    if isinstance(multi_value_headers, dict):
        normalized_multi_value_headers = {
            key: values[0] for key, values in multi_value_headers.items() if isinstance(values, list) and values
        }

    if not isinstance(headers, dict):
        return normalized_multi_value_headers

    return {
        **headers,
        **normalized_multi_value_headers,
    }


def _determine_parent_context(
    lambda_event: Any,
    event_context_extractor: Callable[[Any], Context],
) -> Context:
    """Determine the parent context for the current Lambda invocation.

    See more:
    https://github.com/open-telemetry/opentelemetry-specification/blob/main/specification/trace/semantic_conventions/instrumentation/aws-lambda.md#determining-the-parent-of-a-span

    Args:
        lambda_event: user-defined, so it could be anything, but this
            method counts it being a map with a 'headers' key
        event_context_extractor: a method which takes the Lambda
            Event as input and extracts an OTel Context from it. By default,
            the context is extracted from the HTTP headers of an API Gateway
            request.
    Returns:
        A Context with configuration found in the carrier.
    """

    if event_context_extractor is None:
        return _default_event_context_extractor(lambda_event)

    return event_context_extractor(lambda_event)


def _get_api_gateway_v1_proxy_attributes(
    lambda_event: Any,
    sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
) -> MutableMapping[str, Any]:
    """Sets HTTP attributes for REST APIs and v1 HTTP APIs

    More info:
    https://docs.aws.amazon.com/apigateway/latest/developerguide/set-up-lambda-proxy-integrations.html#api-gateway-simple-proxy-for-lambda-input-format
    """
    attributes: MutableMapping[str, Any] = {}
    if http_method := lambda_event.get("httpMethod"):
        _set_http_method(
            attributes,
            http_method,
            sanitize_method(http_method),
            sem_conv_opt_in_mode,
        )

    if headers := _extract_http_headers(lambda_event):
        headers = CIDict(headers)
        if "User-Agent" in headers:
            _set_http_user_agent(attributes, headers["User-Agent"], sem_conv_opt_in_mode)
        if "X-Forwarded-Proto" in headers:
            _set_http_scheme(attributes, headers["X-Forwarded-Proto"], sem_conv_opt_in_mode)
        if "Host" in headers:
            _set_http_net_host(attributes, headers["Host"], sem_conv_opt_in_mode)

    query_string: str | None = None
    if query_parameters := lambda_event.get("queryStringParameters"):
        query_string = redact_query_string(urlencode(query_parameters))

    target = ""
    if "resource" in lambda_event:
        resource = lambda_event["resource"]
        attributes[HTTP_ROUTE] = resource
        target = f"{resource}?{query_string}" if query_string else resource

    path = lambda_event.get("path") or lambda_event.get("resource")
    _set_http_target(
        attributes,
        target,
        path,
        query_string,
        sem_conv_opt_in_mode,
    )
    return attributes


def _get_api_gateway_v2_proxy_attributes(
    lambda_event: Any,
    sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
) -> MutableMapping[str, Any]:
    """Sets HTTP attributes for v2 HTTP APIs

    More info:
    https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-develop-integrations-lambda.html
    """
    attributes: MutableMapping[str, Any] = {}
    if "domainName" in lambda_event["requestContext"]:
        _set_http_net_host(
            attributes,
            lambda_event["requestContext"]["domainName"],
            sem_conv_opt_in_mode,
        )

    if lambda_event["requestContext"].get("http"):
        http = lambda_event["requestContext"]["http"]
        if method := http.get("method"):
            _set_http_method(
                attributes,
                method,
                sanitize_method(method),
                sem_conv_opt_in_mode,
            )
        if "userAgent" in http:
            _set_http_user_agent(attributes, http["userAgent"], sem_conv_opt_in_mode)
        if "path" in http:
            path = http["path"]
            attributes[HTTP_ROUTE] = path
            query_string: str | None = None
            if raw_query_string := lambda_event.get("rawQueryString"):
                query_string = redact_query_string(str(raw_query_string))
                target = f"{path}?{query_string}"
            else:
                target = path
            _set_http_target(
                attributes,
                target,
                path,
                query_string,
                sem_conv_opt_in_mode,
            )
    return attributes


def _get_lambda_context_attributes(
    lambda_context: LambdaContext,
) -> dict[str, str]:
    """Extracts OpenTelemetry span attributes from AWS Lambda context.

    Extract FaaS specific attributes from the AWS Lambda context
    according to OpenTelemetry semantic conventions for FaaS & AWS Lambda.

    Args:
        lambda_context: The AWS Lambda context object.

    Returns:
        A dictionary mapping of OpenTelemetry attribute names to their values.
    """
    function_arn_parts: list[str] = lambda_context.invoked_function_arn.split(":")
    # NOTE: `cloud.account.id` can be parsed from the ARN as the fifth item when splitting on `:`
    #
    # See more:
    # https://github.com/open-telemetry/semantic-conventions/blob/main/docs/faas/aws-lambda.md#all-triggers
    aws_account_id: str = function_arn_parts[4]
    # NOTE: The unmodified function ARN may contain an alias extension e.g.
    # `arn:aws:lambda:region:account:function:name:alias`. We can ensure
    # the alias extension is not included in the `cloud.resource_id` by keeping
    # only the first 7 parts of the original ARN.
    #
    # See more:
    # https://docs.aws.amazon.com/lambda/latest/dg/python-context.html
    formatted_function_arn: str = ":".join(function_arn_parts[:7])

    # NOTE: The specs mention an exception here, allowing the
    # `SpanAttributes.CLOUD_RESOURCE_ID` attribute to be set as a span
    # attribute instead of a resource attribute.
    #
    # See more:
    # https://github.com/open-telemetry/semantic-conventions/blob/main/docs/faas/aws-lambda.md#resource-detector
    return {
        CLOUD_ACCOUNT_ID: aws_account_id,
        CLOUD_RESOURCE_ID: formatted_function_arn,
        FAAS_INVOCATION_ID: lambda_context.aws_request_id,
    }


# pylint: disable=too-many-statements
def _instrument(
    wrapped_module_name,
    wrapped_function_name,
    flush_timeout,
    event_context_extractor: Callable[[Any], Context],
    tracer_provider: TracerProvider | None = None,
    meter_provider: MeterProvider | None = None,
    sem_conv_opt_in_mode: _StabilityMode = _StabilityMode.DEFAULT,
):
    # pylint: disable=too-many-locals
    # pylint: disable=too-many-statements
    # pylint: disable=too-many-branches
    def _instrumented_lambda_handler_call(call_wrapped, instance, args, kwargs):
        lambda_event: Any = args[0]
        lambda_context: LambdaContext = args[1]

        parent_context = _determine_parent_context(
            lambda_event,
            event_context_extractor,
        )

        tracer = get_tracer(
            __name__,
            __version__,
            tracer_provider,
            schema_url=_get_schema_url(sem_conv_opt_in_mode),
        )

        token = context_api.attach(parent_context)
        event_type = _get_lambda_event_type(lambda_event)
        span_attributes: MutableMapping[str, Any] = _get_lambda_context_attributes(lambda_context)
        if event_type is _LambdaEventType.SQS:
            span_attributes[FAAS_TRIGGER] = FaasTriggerValues.PUBSUB.value
        elif event_type is _LambdaEventType.API_GATEWAY:
            # If the request came from an API Gateway, extract http attributes from the event
            # https://github.com/open-telemetry/opentelemetry-specification/blob/main/specification/trace/semantic_conventions/instrumentation/aws-lambda.md#api-gateway
            # https://github.com/open-telemetry/opentelemetry-specification/blob/main/specification/trace/semantic_conventions/http.md#http-server-semantic-conventions
            span_attributes[FAAS_TRIGGER] = FaasTriggerValues.HTTP.value
            if lambda_event.get("version") == "2.0":
                span_attributes |= _get_api_gateway_v2_proxy_attributes(lambda_event, sem_conv_opt_in_mode)
            else:
                span_attributes |= _get_api_gateway_v1_proxy_attributes(lambda_event, sem_conv_opt_in_mode)

        try:
            with tracer.start_as_current_span(
                name=lambda_context.function_name,
                kind=SpanKind.SERVER,
                attributes=span_attributes,
            ) as span:
                exception = None
                result = None

                try:
                    if event_type is _LambdaEventType.SQS:
                        result = _run_sqs_handler(tracer, lambda_event, call_wrapped, args, kwargs)
                    else:
                        result = call_wrapped(*args, **kwargs)
                # pylint: disable-next=broad-exception-caught
                except Exception as exc:
                    exception = exc
                    if (
                        event_type is _LambdaEventType.API_GATEWAY
                        and _report_new(sem_conv_opt_in_mode)
                        and span.is_recording()
                    ):
                        span.set_attribute(ERROR_TYPE, type(exc).__qualname__)
                    span.set_status(Status(StatusCode.ERROR))
                    span.record_exception(exception)

                if (
                    event_type is _LambdaEventType.API_GATEWAY
                    and isinstance(result, dict)
                    and (raw_status_code := result.get("statusCode"))
                ):
                    status_code_str = str(raw_status_code)
                    try:
                        status_code = int(raw_status_code)
                    except (ValueError, TypeError):
                        status_code = -1
                    _set_status(
                        span,
                        {},
                        status_code,
                        status_code_str,
                        server_span=True,
                        sem_conv_opt_in_mode=sem_conv_opt_in_mode,
                    )
        finally:
            if token:
                context_api.detach(token)

        now = time.time()
        _tracer_provider = tracer_provider or get_tracer_provider()
        if hasattr(_tracer_provider, "force_flush"):
            try:
                # NOTE: `force_flush` before function quit in case of Lambda freeze.
                _tracer_provider.force_flush(flush_timeout)
            except Exception:  # pylint: disable=broad-except
                logger.exception("TracerProvider failed to flush traces")
        else:
            logger.warning(
                "TracerProvider was missing `force_flush` method. This is necessary in case of a Lambda freeze and would exist in the OTel SDK implementation."
            )

        _meter_provider = meter_provider or get_meter_provider()
        if hasattr(_meter_provider, "force_flush"):
            rem = flush_timeout - (time.time() - now) * 1000
            if rem > 0:
                try:
                    # NOTE: `force_flush` before function quit in case of Lambda freeze.
                    _meter_provider.force_flush(rem)
                except Exception:  # pylint: disable=broad-except
                    logger.exception("MeterProvider failed to flush metrics")
        else:
            logger.warning(
                "MeterProvider was missing `force_flush` method. This is necessary in case of a Lambda freeze and would exist in the OTel SDK implementation."
            )

        if exception is not None:
            raise exception.with_traceback(exception.__traceback__)

        return result

    wrap_function_wrapper(
        wrapped_module_name,
        wrapped_function_name,
        _instrumented_lambda_handler_call,
    )


class AwsLambdaInstrumentor(BaseInstrumentor):
    def instrumentation_dependencies(self) -> Collection[str]:
        return _instruments

    def _instrument(self, **kwargs):
        """Instruments Lambda Handlers on AWS Lambda.

        See more:
        https://github.com/open-telemetry/semantic-conventions/blob/main/docs/faas/aws-lambda.md

        Args:
            **kwargs: Optional arguments
                ``tracer_provider``: a TracerProvider, defaults to global
                ``meter_provider``: a MeterProvider, defaults to global
                ``event_context_extractor``: a method which takes the Lambda
                    Event as input and extracts an OTel Context from it. By default,
                    the context is extracted from the HTTP headers of an API Gateway
                    request.
        """

        # Don't try if we are not running on AWS Lambda
        if "AWS_LAMBDA_FUNCTION_NAME" not in os.environ:
            return

        lambda_handler = os.environ.get(ORIG_HANDLER, os.environ.get(_HANDLER))
        if not lambda_handler:
            logger.warning(
                (
                    "Could not find the ORIG_HANDLER or _HANDLER in the environment variables. ",
                    "This instrumentation requires the OpenTelemetry Lambda extension installed.",
                )
            )
            return

        # Convert slash-delimited paths to dot-delimited for valid Python imports
        lambda_handler = lambda_handler.replace("/", ".")

        (
            self._wrapped_module_name,
            self._wrapped_function_name,
        ) = lambda_handler.rsplit(".", 1)

        flush_timeout_env = os.environ.get(OTEL_INSTRUMENTATION_AWS_LAMBDA_FLUSH_TIMEOUT, None)
        flush_timeout = 30000
        try:
            if flush_timeout_env is not None:
                flush_timeout = int(flush_timeout_env)
        except ValueError:
            logger.warning(
                "Could not convert OTEL_INSTRUMENTATION_AWS_LAMBDA_FLUSH_TIMEOUT value %s to int",
                flush_timeout_env,
            )

        _OpenTelemetrySemanticConventionStability._initialize()
        sem_conv_opt_in_mode = _OpenTelemetrySemanticConventionStability._get_opentelemetry_stability_opt_in_mode(
            _OpenTelemetryStabilitySignalType.HTTP,
        )

        _instrument(
            self._wrapped_module_name,
            self._wrapped_function_name,
            flush_timeout,
            event_context_extractor=kwargs.get("event_context_extractor", _default_event_context_extractor),
            tracer_provider=kwargs.get("tracer_provider"),
            meter_provider=kwargs.get("meter_provider"),
            sem_conv_opt_in_mode=sem_conv_opt_in_mode,
        )

    def _uninstrument(self, **kwargs):
        unwrap(
            import_module(self._wrapped_module_name),
            self._wrapped_function_name,
        )
