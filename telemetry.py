"""Optional OpenTelemetry tracing to Azure Application Insights for Azure AI Foundry.

Tracing is off unless APPLICATIONINSIGHTS_CONNECTION_STRING is configured. Spans carry
the Foundry external-agent ID so Foundry can correlate them with the registered agent.
"""
from __future__ import annotations

import contextlib
import functools
import logging
import os
from typing import Any, Callable, Iterator, Mapping, Optional

LOGGER = logging.getLogger(__name__)
DEFAULT_AGENT_ID = "SAGEPILOT"
TRACE_LOGGER = "sage_pilot.exported"
QUIET_LOGGERS = ("azure.core.pipeline.policies.http_logging_policy", "azure.monitor.opentelemetry.exporter")

_tracer: Any = None
_agent_id = DEFAULT_AGENT_ID


def _setting(config: Mapping[str, str], name: str, default: str = "") -> str:
    return str(config.get(name) or os.environ.get(name) or default).strip()


def configure_telemetry(app: Any, config: Mapping[str, str]) -> bool:
    """Enable tracing for this Flask app when a connection string is configured."""
    global _tracer, _agent_id
    connection_string = _setting(config, "APPLICATIONINSIGHTS_CONNECTION_STRING")
    if not connection_string or app.config.get("TESTING"):
        return False
    # Prompts and answers can contain business data; keep them out of traces unless explicitly enabled.
    os.environ.setdefault("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "false")
    # The Azure VM detector probes the instance metadata service, adding seconds to startup off-VM.
    os.environ.setdefault("OTEL_EXPERIMENTAL_RESOURCE_DETECTORS", "azure_app_service")
    # Background polling and static files would otherwise drown out the agent traces.
    os.environ.setdefault("OTEL_PYTHON_FLASK_EXCLUDED_URLS", "api/workspace,api/state,static/.*")
    os.environ.setdefault("OTEL_SERVICE_NAME", "sage-pilot")
    # Statsbeat also probes the VM metadata service; Sage needs only its own traces.
    os.environ.setdefault("APPLICATIONINSIGHTS_STATSBEAT_DISABLED_ALL", "true")
    _agent_id = _setting(config, "FOUNDRY_AGENT_ID", DEFAULT_AGENT_ID)
    # Every upload would otherwise write several INFO lines to logs/app.log; keep warnings and errors.
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        from azure.monitor.opentelemetry import configure_azure_monitor
        from opentelemetry import trace
        from opentelemetry.instrumentation.flask import FlaskInstrumentor

        if _tracer is None:
            configure_azure_monitor(
                connection_string=connection_string,
                instrumentation_options={"flask": {"enabled": False}},
                # Export spans only: application logs stay in logs/app.log. Exporting the root logger
                # also exports the exporter's own HTTP logs, which feed back into every upload.
                logger_name=TRACE_LOGGER,
                enable_live_metrics=False,
            )
            _instrument_openai()
        FlaskInstrumentor().instrument_app(app)
        _tracer = trace.get_tracer("sage-pilot")
    except Exception:
        LOGGER.exception("Application Insights tracing could not be enabled; continuing without it")
        _tracer = None
        return False
    LOGGER.info("Application Insights tracing enabled", extra={"action": "telemetry.start", "status": "ready"})
    return True


def _instrument_openai() -> None:
    """Add Azure OpenAI call spans; request and agent spans still work if this fails."""
    try:
        from opentelemetry.instrumentation.openai_v2 import OpenAIInstrumentor

        OpenAIInstrumentor().instrument()
    except Exception:
        LOGGER.warning("Azure OpenAI call tracing is unavailable; request and agent traces continue",
                       exc_info=True, extra={"action": "telemetry.openai", "status": "degraded"})


@contextlib.contextmanager
def agent_span(operation: str) -> Iterator[Optional[Any]]:
    """Wrap one agent invocation in a GenAI span; a no-op when tracing is off."""
    if _tracer is None:
        yield None
        return
    with _tracer.start_as_current_span(f"invoke_agent {_agent_id}") as span:
        span.set_attribute("gen_ai.operation.name", "invoke_agent")
        span.set_attribute("gen_ai.system", "az.ai.openai")
        span.set_attribute("gen_ai.agent.id", _agent_id)
        span.set_attribute("gen_ai.agent.name", _agent_id)
        span.set_attribute("sage.operation", operation)
        yield span


def traced_agent(operation: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    def decorate(view: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with agent_span(operation):
                return view(*args, **kwargs)
        return wrapper
    return decorate
