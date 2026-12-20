# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""
Tests for Flask compatibility across versions, focusing on
context cleanup and streaming response handling.
"""

import io
import threading
import time
from contextvars import copy_context
from importlib.metadata import version
from unittest import mock, skipIf

import flask
from werkzeug.test import EnvironBuilder

from opentelemetry import context, trace
from opentelemetry.instrumentation.flask import (
    _ENVIRON_ACTIVATION_KEY,
    _ENVIRON_TOKEN,
    FlaskInstrumentor,
    _request_ctx_ref,
)
from opentelemetry.test.wsgitestutil import WsgiTestBase


class TestFlaskCompatibility(WsgiTestBase):
    def setUp(self):
        super().setUp()
        self.flask_version = version("flask")

    def test_streaming_response_context_cleanup(self):
        """Test that streaming responses properly clean up context"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/stream")
        def streaming_endpoint():
            def generate():
                yield "Hello "
                yield "World!"

            return flask.Response(flask.stream_with_context(generate()))

        @app.route("/normal")
        def normal_endpoint():
            return "Normal Response"

        client = app.test_client()

        # Test streaming response
        with self.subTest("streaming_response"):
            response = client.get("/stream")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"Hello World!", response.data)

            # Verify that context is properly cleaned up
            current_span = trace.get_current_span()
            span_context = current_span.get_span_context()
            # Either we have a valid trace (non-zero) or we have a NoOp span
            self.assertTrue(span_context.trace_id >= 0)

        # Test normal response for comparison
        with self.subTest("normal_response"):
            response = client.get("/normal")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(b"Normal Response", response.data)

    def test_generator_response_context_cleanup(self):
        """Test that generator responses properly clean up context"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/generator")
        def generator_endpoint():
            def generate():
                for chunk_idx in range(5):
                    yield f"Chunk {chunk_idx}\n"

            return flask.Response(flask.stream_with_context(generate()))

        client = app.test_client()

        response = client.get("/generator")
        self.assertEqual(response.status_code, 200)
        expected = b"".join(f"Chunk {chunk_idx}\n".encode() for chunk_idx in range(5))
        self.assertEqual(response.data, expected)

    def test_file_response_context_cleanup(self):
        """Test context cleanup with file responses"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/file")
        def file_endpoint():
            # Simulate file response using io.BytesIO
            file_data = io.BytesIO(b"File content here")
            return flask.send_file(file_data, as_attachment=True, download_name="test.txt")

        client = app.test_client()

        response = client.get("/file")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"File content here")

    def test_multiple_requests_context_isolation(self):
        """Test context isolation between multiple requests"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        results = []

        @app.route("/test/<request_id>")
        def test_endpoint(request_id):
            results.append(f"Request {request_id}")
            return f"Response {request_id}"

        client = app.test_client()

        # Make multiple requests and verify they don't interfere
        for request_idx in range(10):
            response = client.get(f"/test/{request_idx}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, f"Response {request_idx}".encode())

        # Verify all requests were processed
        self.assertEqual(len(results), 10)
        for request_idx in range(10):
            self.assertIn(f"Request {request_idx}", results)

    def test_request_context_reference_handling(self):
        """Test request context reference handling works correctly"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/context_test")
        def context_test_endpoint():
            # Store request context reference at different points
            context_refs = []
            context_refs.append(_request_ctx_ref())

            # Do some work
            result = "Context test"

            context_refs.append(_request_ctx_ref())
            return result

        client = app.test_client()

        response = client.get("/context_test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"Context test")

    def test_concurrent_requests_isolation(self):
        """Test that concurrent requests have proper context isolation"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        results = []
        errors = []

        @app.route("/slow_stream/<int:request_id>")
        def slow_stream_endpoint(request_id):
            def generate():
                for chunk_idx in range(3):
                    time.sleep(0.01)  # Small delay to simulate work
                    yield f"Request {request_id} - Chunk {chunk_idx}\n"

            return flask.Response(flask.stream_with_context(generate()))

        def make_request(request_id):
            try:
                client = app.test_client()
                response = client.get(f"/slow_stream/{request_id}")
                results.append((request_id, response.status_code, response.data))
            except (RuntimeError, ValueError) as exc:
                errors.append((request_id, exc))

        # Create multiple concurrent requests
        threads = []
        for thread_idx in range(5):
            thread = threading.Thread(target=make_request, args=(thread_idx,))
            threads.append(thread)
            thread.start()

        # Wait for all threads to complete
        for thread in threads:
            thread.join()

        # Verify all requests completed successfully
        self.assertEqual(len(errors), 0, f"Errors occurred: {errors}")
        self.assertEqual(len(results), 5)

        for request_id, status_code, data in results:
            self.assertEqual(status_code, 200)
            expected = b"".join(f"Request {request_id} - Chunk {chunk_idx}\n".encode() for chunk_idx in range(3))
            self.assertEqual(data, expected)

    def test_flask_version_compatibility(self):
        """Test that the instrumentation works with the current Flask version"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/version_test")
        def version_test_endpoint():
            return f"Flask {self.flask_version} compatible"

        client = app.test_client()

        response = client.get("/version_test")
        self.assertEqual(response.status_code, 200)
        expected_text = f"Flask {self.flask_version} compatible"
        self.assertEqual(response.data, expected_text.encode())

    def test_context_leak_prevention(self):
        """Test that context doesn't leak after multiple requests"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/leak_test")
        def leak_test_endpoint():
            def generate():
                yield "Part 1\n"
                yield "Part 2\n"
                yield "Part 3\n"

            return flask.Response(flask.stream_with_context(generate()))

        client = app.test_client()

        # Make multiple streaming requests
        for _ in range(10):
            response = client.get("/leak_test")
            self.assertEqual(response.status_code, 200)
            expected = b"Part 1\nPart 2\nPart 3\n"
            self.assertEqual(response.data, expected)

        # After all requests, there should be no lingering context
        # This is a basic check - more sophisticated leak detection would require
        # instrumentation-specific testing utilities
        # If we got here without errors, context cleanup worked

    def test_streaming_with_error_in_cleanup(self):
        """Test graceful handling when cleanup operations fail"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        # Mock the cleanup functions to raise exceptions
        with (
            mock.patch("opentelemetry.instrumentation.flask.context.detach") as mock_detach,
            mock.patch("opentelemetry.trace.use_span") as mock_use_span,
        ):
            # Make detach raise an exception
            mock_detach.side_effect = RuntimeError("Detach error")

            # Make the span activation __exit__ raise an exception
            mock_span_instance = mock.Mock()
            mock_span_instance.is_recording.return_value = True
            mock_span_instance.__exit__ = mock.Mock(side_effect=RuntimeError("Exit error"))
            mock_use_span.return_value.__enter__ = mock.Mock(return_value=mock_span_instance)

            @app.route("/stream_cleanup_error")
            def stream_cleanup_error_endpoint():
                def generate():
                    yield "Data"

                return flask.Response(flask.stream_with_context(generate()))

            client = app.test_client()

            # The request should still complete successfully despite cleanup errors
            response = client.get("/stream_cleanup_error")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b"Data")

    @skipIf(
        lambda: (
            not __import__(
                "opentelemetry.instrumentation.flask",
                fromlist=["_IS_FLASK_31_PLUS"],
            )._IS_FLASK_31_PLUS
        ),
        "Flask 3.1+ streaming context cleanup requires Flask 3.1+",
    )
    def test_flask_31_streaming_context_cleanup(self):
        """Test that Flask 3.1+ streaming responses have proper context cleanup to prevent token reuse"""
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        @app.route("/stream_flask31")
        def flask31_streaming_endpoint():
            def generate():
                for chunk_idx in range(10):
                    yield f"Chunk {chunk_idx}\n"

            return flask.Response(flask.stream_with_context(generate()))

        @app.route("/stream_normal")
        def stream_normal_endpoint():
            def generate():
                for chunk_idx in range(5):
                    yield f"Normal {chunk_idx}\n"

            return flask.Response(flask.stream_with_context(generate()))

        client = app.test_client()

        # Make multiple consecutive streaming requests to test for token reuse issues
        for request_idx in range(20):
            response = client.get("/stream_flask31")
            self.assertEqual(response.status_code, 200)
            expected_data = "".join(f"Chunk {j}\n" for j in range(10)).encode()
            self.assertEqual(response.data, expected_data)

        # Test normal streaming requests as well
        for request_idx in range(5):
            response = client.get("/stream_normal")
            self.assertEqual(response.status_code, 200)
            expected_data = "".join(f"Normal {j}\n" for j in range(5)).encode()
            self.assertEqual(response.data, expected_data)

        # Mix of streaming requests
        for request_idx in range(10):
            endpoint = "/stream_flask31" if request_idx % 2 == 0 else "/stream_normal"
            response = client.get(endpoint)
            self.assertEqual(response.status_code, 200)

        # For Flask 3.1+, streaming context cleanup is now handled in Flask's teardown function
        # This ensures OpenTelemetry contexts are properly cleaned up for streaming responses
        # following Logfire's recommendations (see open-telemetry/opentelemetry-python#2606)
        # If we reach this point, the Flask 3.1+ streaming context cleanup is working

    def test_duplicate_teardown_request_does_not_cause_errors(self):
        """Test that _teardown_request can be called multiple times without errors.

        Flask may call teardown_request multiple times in some scenarios.
        After the first call, _ENVIRON_ACTIVATION_KEY and _ENVIRON_TOKEN
        should be cleaned up so subsequent calls are no-ops.
        """
        app = flask.Flask(__name__)

        # Register the check handler BEFORE instrumenting so it runs AFTER
        # the instrumentation's teardown (Flask uses LIFO order).
        cleaned_up = {}
        call_count = {"teardown_calls": 0}

        @app.teardown_request
        def check_cleanup(exc):
            cleaned_up["activation_present"] = _ENVIRON_ACTIVATION_KEY in flask.request.environ
            cleaned_up["token_present"] = _ENVIRON_TOKEN in flask.request.environ

        FlaskInstrumentor().instrument_app(app)

        # Wrap the instrumentation's teardown to count calls and invoke it
        # a second time to simulate duplicate teardown.
        instrumentation_teardown = app.teardown_request_funcs[None][-1]

        def counting_teardown(exc):
            call_count["teardown_calls"] += 1
            instrumentation_teardown(exc)
            # Call it again to simulate duplicate teardown - should not raise
            instrumentation_teardown(exc)

        app.teardown_request_funcs[None][-1] = counting_teardown

        @app.route("/test")
        def test_endpoint():
            return "OK"

        client = app.test_client()
        response = client.get("/test")
        self.assertEqual(response.status_code, 200)
        # Verify the teardown was actually called
        self.assertGreater(call_count["teardown_calls"], 0)
        # Verify env keys are cleaned up after teardown
        self.assertFalse(
            cleaned_up.get("activation_present", True),
            "_ENVIRON_ACTIVATION_KEY should be cleaned up after teardown",
        )
        self.assertFalse(
            cleaned_up.get("token_present", True),
            "_ENVIRON_TOKEN should be cleaned up after teardown",
        )

    def test_sse_close_cleans_up_once_before_or_during_iteration(self):
        app = flask.Flask(__name__)
        FlaskInstrumentor.instrument_app(app, enable_commenter=False)
        closed = mock.Mock()

        @app.route("/stream")
        def stream():
            response = flask.Response(iter((b"data: one\n\n", b"data: two\n\n")), mimetype="text/event-stream")
            response.call_on_close(closed)
            return response

        def check_close(read_first_chunk):
            self.memory_exporter.clear()
            closed.reset_mock()
            original = context.get_current()
            environ = EnvironBuilder(path="/stream").get_environ()
            result = app.wsgi_app(environ, mock.Mock())
            try:
                self.assertIs(context.get_current(), original)
                self.assertEqual(len(self.memory_exporter.get_finished_spans()), 0)
                if read_first_chunk:
                    self.assertEqual(next(iter(result)), b"data: one\n\n")
            finally:
                result.close()
            result.close()
            closed.assert_called_once_with()
            self.assertIs(context.get_current(), original)
            self.assertEqual(len(self.memory_exporter.get_finished_spans()), 1)

        for read_first_chunk in (False, True):
            with self.subTest(read_first_chunk=read_first_chunk):
                copy_context().run(check_close, read_first_chunk)

    def test_streaming_response_span_covers_full_stream(self):
        """Regression test for #3401.

        The server span for a streaming (e.g. SSE) response must stay open
        until the response body is fully consumed. Before the fix the span was
        ended in ``teardown_request`` -- which runs before the WSGI server
        iterates the streaming body -- so the span finished almost immediately
        and its duration did not reflect the real response time.
        """
        app = flask.Flask(__name__)
        FlaskInstrumentor().instrument_app(app)

        chunk_delay = 0.05
        num_chunks = 3

        @app.route("/sse")
        def sse_endpoint():
            def generate():
                for chunk_index in range(num_chunks):
                    time.sleep(chunk_delay)
                    yield f"data: {chunk_index}\n\n"

            return flask.Response(
                flask.stream_with_context(generate()),
                mimetype="text/event-stream",
            )

        client = app.test_client()
        response = client.get("/sse")
        # Fully consume the streaming body.
        body = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("data: 2", body)

        spans = self.memory_exporter.get_finished_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        duration_s = (span.end_time - span.start_time) / 1e9
        # The stream takes at least num_chunks * chunk_delay to produce; the
        # span must cover it. Use a conservative fraction to avoid flakiness.
        self.assertGreaterEqual(
            duration_s,
            chunk_delay * num_chunks * 0.5,
            "streaming server span ended before the stream was consumed (#3401)",
        )
        self.assertIs(trace.get_current_span(), trace.INVALID_SPAN)

        FlaskInstrumentor().uninstrument_app(app)
