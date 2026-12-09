from __future__ import annotations

import logging
import sys
import unittest
from unittest.mock import patch

from flask import Flask
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import telemetry

CONNECTION = {"APPLICATIONINSIGHTS_CONNECTION_STRING": "InstrumentationKey=00000000-0000-0000-0000-000000000000"}
EXPORTER = InMemorySpanExporter()


def setUpModule():
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
    trace.set_tracer_provider(provider)


def traced_app() -> Flask:
    app = Flask("telemetry-test")

    @app.post("/api/chat")
    @telemetry.traced_agent("chat")
    def chat():
        return {"ok": True}

    return app


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        telemetry._tracer = None
        EXPORTER.clear()
        self.addCleanup(setattr, telemetry, "_tracer", None)
        configure = patch("azure.monitor.opentelemetry.configure_azure_monitor")
        self.configure = configure.start()
        self.addCleanup(configure.stop)
        instrument = patch("opentelemetry.instrumentation.openai_v2.OpenAIInstrumentor.instrument")
        self.instrument = instrument.start()
        self.addCleanup(instrument.stop)

    def test_tracing_is_off_without_a_connection_string(self):
        self.assertFalse(telemetry.configure_telemetry(traced_app(), {}))
        self.configure.assert_not_called()

    def test_agent_spans_carry_the_foundry_agent_id(self):
        app = traced_app()
        self.assertTrue(telemetry.configure_telemetry(app, CONNECTION))
        self.assertEqual(app.test_client().post("/api/chat").status_code, 200)
        agent = [span for span in EXPORTER.get_finished_spans() if span.name == "invoke_agent SAGEPILOT"]
        self.assertEqual(len(agent), 1)
        self.assertEqual(agent[0].attributes["gen_ai.agent.id"], "SAGEPILOT")
        self.assertEqual(agent[0].attributes["gen_ai.operation.name"], "invoke_agent")

    def test_application_logs_and_live_metrics_are_not_exported(self):
        telemetry.configure_telemetry(traced_app(), CONNECTION)
        options = self.configure.call_args.kwargs
        self.assertEqual(options["logger_name"], telemetry.TRACE_LOGGER)
        self.assertFalse(options["enable_live_metrics"])
        for name in telemetry.QUIET_LOGGERS:
            self.assertEqual(logging.getLogger(name).level, logging.WARNING)

    def test_broken_openai_instrumentation_does_not_disable_tracing(self):
        app = traced_app()
        with patch.dict(sys.modules, {"opentelemetry.instrumentation.openai_v2": None}):
            with self.assertLogs("telemetry", level="WARNING"):
                self.assertTrue(telemetry.configure_telemetry(app, CONNECTION))
        app.test_client().post("/api/chat")
        self.assertIn("invoke_agent SAGEPILOT", [span.name for span in EXPORTER.get_finished_spans()])


if __name__ == "__main__":
    unittest.main()
