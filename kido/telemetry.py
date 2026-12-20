"""OpenTelemetry tracing, when it is installed (the optional ``otel`` extra); otherwise every call is a no-op.

Spans: ``kido.run`` (one headless run or service run), ``kido.clone``, ``kido.step``, ``kido.model_call`` and
``kido.tool``. Attributes carry identifiers, counts, statuses and tool names only: never goals, evidence,
file contents, paths or keys.

``kido serve`` exports spans over OTLP/HTTP when ``OTEL_EXPORTER_OTLP_ENDPOINT`` (or
``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``) is set; the exporter reads the standard ``OTEL_*`` variables
(headers, service name). Running under ``opentelemetry-instrument`` works too: an existing tracer
provider is left alone.
"""

import contextlib
import logging
import os

try:
    from opentelemetry import trace
    from opentelemetry.trace import Status, StatusCode
except ImportError:  # the extra is optional
    trace = None

log = logging.getLogger("kido.telemetry")


def tracer():
    return trace.get_tracer("kido") if trace is not None else None


@contextlib.contextmanager
def span(name, **attributes):
    """A span with the given attributes (None values are skipped); yields it, or None without OpenTelemetry."""
    current = tracer()
    if current is None:
        yield None
        return
    clean = {f"kido.{key}": value for key, value in attributes.items() if value is not None}
    with current.start_as_current_span(name, attributes=clean) as active:
        try:
            yield active
        except BaseException as error:
            active.set_status(Status(StatusCode.ERROR, type(error).__name__))
            raise


def annotate(active, **attributes):
    """Add attributes to a span from ``span`` (a no-op when it is None)."""
    if active is None:
        return
    for key, value in attributes.items():
        if value is not None:
            active.set_attribute(f"kido.{key}", value)


def configure_exporter(environ=None):
    """Export spans over OTLP/HTTP when an endpoint is configured. Returns True when an exporter was added."""
    environ = os.environ if environ is None else environ
    if trace is None or not (environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")):
        return False
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError:
        log.warning("OTEL_EXPORTER_OTLP_ENDPOINT is set, but the OpenTelemetry SDK or OTLP exporter is not installed; "
                    "install kido-cli[otel] to export traces")
        return False
    if isinstance(trace.get_tracer_provider(), TracerProvider):
        return False  # already configured, for example by opentelemetry-instrument
    provider = TracerProvider(resource=Resource.create({"service.name": environ.get("OTEL_SERVICE_NAME", "kido")}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return True
