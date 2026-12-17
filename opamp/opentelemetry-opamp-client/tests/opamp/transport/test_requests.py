# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from unittest import mock

import pytest
import requests

from opentelemetry._opamp.proto import opamp_pb2
from opentelemetry._opamp.transport.base import base_headers
from opentelemetry._opamp.transport.exceptions import OpAMPException, OpAMPThrottledException
from opentelemetry._opamp.transport.requests import RequestsTransport


def test_can_instantiate_requests_transport():
    transport = RequestsTransport()

    assert transport


def test_can_instantiate_requests_transport_with_own_session():
    session = requests.Session()
    transport = RequestsTransport(session=session)

    assert transport
    assert transport.session is session


def test_can_send():
    transport = RequestsTransport()
    serialized_message = opamp_pb2.ServerToAgent().SerializeToString()
    response_mock = mock.Mock(content=serialized_message)
    headers = {"foo": "bar"}
    expected_headers = {**base_headers, **headers}
    data = b""
    with mock.patch.object(transport, "session") as session_mock:
        session_mock.post.return_value = response_mock
        response = transport.send(
            url="http://127.0.0.1/v1/opamp",
            headers=headers,
            data=data,
            timeout_millis=1_000,
            tls_certificate=True,
        )

        session_mock.post.assert_called_once_with(
            "http://127.0.0.1/v1/opamp",
            headers=expected_headers,
            data=data,
            timeout=1,
            verify=True,
            cert=None,
        )

    assert isinstance(response, opamp_pb2.ServerToAgent)


def test_send_tls_certificate_mapped_to_verify():
    transport = RequestsTransport()
    serialized_message = opamp_pb2.ServerToAgent().SerializeToString()
    response_mock = mock.Mock(content=serialized_message)
    data = b""
    with mock.patch.object(transport, "session") as session_mock:
        session_mock.post.return_value = response_mock
        response = transport.send(
            url="https://127.0.0.1/v1/opamp",
            headers={},
            data=data,
            timeout_millis=1_000,
            tls_certificate=False,
        )

        session_mock.post.assert_called_once_with(
            "https://127.0.0.1/v1/opamp",
            headers=base_headers,
            data=data,
            timeout=1,
            verify=False,
            cert=None,
        )

    assert isinstance(response, opamp_pb2.ServerToAgent)


def test_send_mtls():
    transport = RequestsTransport()
    serialized_message = opamp_pb2.ServerToAgent().SerializeToString()
    response_mock = mock.Mock(content=serialized_message)
    data = b""
    with mock.patch.object(transport, "session") as session_mock:
        session_mock.post.return_value = response_mock
        response = transport.send(
            url="https://127.0.0.1/v1/opamp",
            headers={},
            data=data,
            timeout_millis=1_000,
            tls_certificate="server.pem",
            tls_client_certificate="client.pem",
            tls_client_key="client.key",
        )

        session_mock.post.assert_called_once_with(
            "https://127.0.0.1/v1/opamp",
            headers=base_headers,
            data=data,
            timeout=1,
            verify="server.pem",
            cert=("client.pem", "client.key"),
        )

    assert isinstance(response, opamp_pb2.ServerToAgent)


def test_send_mtls_no_client_key():
    transport = RequestsTransport()
    serialized_message = opamp_pb2.ServerToAgent().SerializeToString()
    response_mock = mock.Mock(content=serialized_message)
    data = b""
    with mock.patch.object(transport, "session") as session_mock:
        session_mock.post.return_value = response_mock
        response = transport.send(
            url="https://127.0.0.1/v1/opamp",
            headers={},
            data=data,
            timeout_millis=1_000,
            tls_certificate="server.pem",
            tls_client_certificate="client.pem",
        )

        session_mock.post.assert_called_once_with(
            "https://127.0.0.1/v1/opamp",
            headers=base_headers,
            data=data,
            timeout=1,
            verify="server.pem",
            cert="client.pem",
        )

    assert isinstance(response, opamp_pb2.ServerToAgent)


def test_send_exceptions_raises_opamp_exception():
    transport = RequestsTransport()
    response_mock = mock.Mock()
    headers = {"foo": "bar"}
    expected_headers = {**base_headers, **headers}
    data = b""
    with mock.patch.object(transport, "session") as session_mock:
        session_mock.post.return_value = response_mock
        response_mock.raise_for_status.side_effect = Exception
        with pytest.raises(OpAMPException):
            transport.send(
                url="http://127.0.0.1/v1/opamp",
                headers=headers,
                data=data,
                timeout_millis=1_000,
                tls_certificate=True,
            )

        session_mock.post.assert_called_once_with(
            "http://127.0.0.1/v1/opamp",
            headers=expected_headers,
            data=data,
            timeout=1,
            verify=True,
            cert=None,
        )


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    "header,expected",
    [
        ("120", 120.0),
        (" 30 ", 30.0),
        ("0", 0.0),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 60.0),
        ("Wed, 21 Oct 2015 07:26:00 GMT", 0.0),
        (None, None),
        ("not a date", None),
        ("-1", None),
        ("1.5", None),
        ("inf", None),
        ("9" * 400, None),
    ],
)
def test_send_preserves_retry_after(status: int, header: str | None, expected: float | None) -> None:
    response = requests.Response()
    response.status_code = status
    if header is not None:
        response.headers["Retry-After"] = header
    transport = RequestsTransport()
    with (
        mock.patch.object(transport.session, "post", return_value=response),
        mock.patch("opentelemetry._opamp.transport.requests.time", return_value=1445412420, create=True),
        pytest.raises(OpAMPException) as caught,
    ):
        transport.send(url="https://opamp.example", headers={}, data=b"", timeout_millis=1000, tls_certificate=True)
    if expected is None:
        assert not isinstance(caught.value, OpAMPThrottledException)
    else:
        assert isinstance(caught.value, OpAMPThrottledException)
        assert caught.value.retry_after == expected
    assert isinstance(caught.value.__cause__, requests.HTTPError)


@pytest.mark.parametrize("status", [400, 401, 500])
def test_send_ignores_retry_after_for_other_statuses(status: int) -> None:
    response = requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = "120"
    transport = RequestsTransport()
    with mock.patch.object(transport.session, "post", return_value=response), pytest.raises(OpAMPException) as caught:
        transport.send(url="https://opamp.example", headers={}, data=b"", timeout_millis=1000, tls_certificate=True)
    assert not isinstance(caught.value, OpAMPThrottledException)
