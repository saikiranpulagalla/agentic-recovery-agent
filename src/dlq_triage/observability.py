"""Optional observability hooks."""

from __future__ import annotations

from fastapi import FastAPI


def try_instrument_fastapi(app: FastAPI, *, enabled: bool) -> bool:
    if not enabled:
        return False
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    except ImportError as exc:
        raise RuntimeError(
            "RECOVERY_AGENT_OTEL_ENABLED requires the observability dependencies."
        ) from exc

    FastAPIInstrumentor.instrument_app(app)
    return True
