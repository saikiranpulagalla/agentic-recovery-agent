"""Optional observability hooks."""

from __future__ import annotations

from fastapi import FastAPI


def try_instrument_fastapi(app: FastAPI, *, enabled: bool) -> bool:
    if not enabled:
        return False
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    except ImportError:
        return False

    FastAPIInstrumentor.instrument_app(app)
    return True
