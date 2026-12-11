# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import unittest

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware

from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor


class TestUninstrumentBeforeStart(unittest.TestCase):
    def test_can_add_middleware_after_uninstrumenting(self):
        app = FastAPI()
        FastAPIInstrumentor.instrument_app(app)
        FastAPIInstrumentor.uninstrument_app(app)

        app.add_middleware(CORSMiddleware, allow_origins=["https://example.com"])

        self.assertIsNone(app.middleware_stack)
        self.assertEqual(app.user_middleware[0].cls, CORSMiddleware)

    def test_can_add_middleware_when_never_instrumented(self):
        app = FastAPI()
        FastAPIInstrumentor.uninstrument_app(app)

        app.add_middleware(CORSMiddleware, allow_origins=["https://example.com"])

        self.assertIsNone(app.middleware_stack)
