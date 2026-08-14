"""FastAPI app for deterministic recovery planning."""

from __future__ import annotations

import logging
from ipaddress import ip_address, ip_network
import secrets
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Security, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from fastapi.exceptions import RequestValidationError
from fastapi.security import APIKeyHeader
from starlette.exceptions import HTTPException as StarletteHTTPException

from dlq_triage.audit import AuditStore, Metrics
from dlq_triage.agent import DLQTriageAgent
from dlq_triage.dependencies import (
    DependencyRegistry,
    DependencyRegistryFullError,
    StaleDependencyHealthError,
    validate_dependency_name,
)
from dlq_triage.models import (
    BatchTriageRequest,
    BatchTriageResponse,
    CircuitState,
    DependencyHealth,
    DependencyStatus,
    TriageRequest,
    TriageResponse,
)
from dlq_triage.observability import try_instrument_fastapi
from dlq_triage.problems import problem_response
from dlq_triage.rate_limit import RateLimiter
from dlq_triage.reliability import stable_hmac_fingerprint
from dlq_triage.settings import get_settings

logger = logging.getLogger("dlq_triage")
BODY_METHODS = {"POST", "PUT", "PATCH"}
settings = get_settings()
agent = DLQTriageAgent(settings)
audit_store = AuditStore(
    settings.audit_max_records if settings.audit_enabled else 0,
    fingerprint_key=settings.fingerprint_secret or settings.api_key,
)
metrics = Metrics()
rate_limiter = RateLimiter(
    settings.rate_limit_per_minute,
    max_identifiers=settings.rate_limit_max_identifiers,
)
dependency_registry = DependencyRegistry(
    settings.dependency_status_ttl_seconds,
    max_ttl_seconds=settings.dependency_max_ttl_seconds,
    max_records=settings.dependency_max_records,
)
api_key_header = APIKeyHeader(
    name="X-API-Key",
    scheme_name="RecoveryAgentApiKey",
    description="Required for recovery and read-only operational endpoints in deployed environments.",
    auto_error=False,
)
control_plane_key_header = APIKeyHeader(
    name="X-Control-API-Key",
    scheme_name="RecoveryAgentControlPlaneApiKey",
    description="Required for dependency-health writes in deployed environments.",
    auto_error=False,
)


def sanitized_validation_errors(errors: Sequence[Any]) -> list[Any]:
    return [_redact_validation_error(error) for error in errors]


def _redact_validation_error(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _redact_validation_error(item)
            for key, item in value.items()
            if key != "input"
        }
    if isinstance(value, list):
        return [_redact_validation_error(item) for item in value]
    if isinstance(value, BaseException):
        return str(value)
    return value


async def cache_limited_body(request: Request) -> bool:
    if request.method.upper() not in BODY_METHODS:
        return False

    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > settings.max_request_bytes - len(body):
            return True
        body.extend(chunk)

    # Starlette will replay this cached value to FastAPI without a second chunk list.
    request._body = bytes(body)  # type: ignore[attr-defined]
    return False


def create_app() -> FastAPI:
    service = FastAPI(
        title="Agentic Recovery Agent",
        description="Deterministic API service for failure triage, retry safety, and recovery planning.",
        version=settings.version,
    )

    if settings.allowed_origins:
        service.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.allowed_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type", "X-API-Key", "X-Request-ID"],
        )

    @service.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        return http_exception_problem(request_id, exc)

    @service.exception_handler(StarletteHTTPException)
    async def starlette_http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ):
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        return http_exception_problem(request_id, exc)

    @service.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ):
        request_id = getattr(request.state, "request_id", str(uuid.uuid4()))
        return problem_response(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            title="Request validation failed",
            detail="The request body or parameters did not match the API contract.",
            request_id=request_id,
            problem_type="https://agentic-recovery-agent.local/problems/request-validation",
            extra={"errors": sanitized_validation_errors(exc.errors())},
        )

    @service.middleware("http")
    async def add_operational_guards(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = request_id
        if is_protected_endpoint(request):
            try:
                if is_control_plane_write(request):
                    authorize_control_plane_request(request)
                else:
                    authorize_api_request(request)
            except HTTPException as exc:
                return http_exception_problem(request_id, exc)
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > settings.max_request_bytes:
                    return problem_response(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        title="Request entity too large",
                        detail="Request size exceeds RECOVERY_AGENT_MAX_REQUEST_BYTES.",
                        request_id=request_id,
                        problem_type="https://agentic-recovery-agent.local/problems/request-too-large",
                        headers={"X-Request-ID": request_id},
                    )
            except ValueError:
                return problem_response(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    title="Invalid Content-Length",
                    detail="Content-Length must be an integer.",
                    request_id=request_id,
                    problem_type="https://agentic-recovery-agent.local/problems/invalid-content-length",
                    headers={"X-Request-ID": request_id},
                )

        body_too_large = await cache_limited_body(request)
        if body_too_large:
            return problem_response(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                title="Request entity too large",
                detail="Request size exceeds RECOVERY_AGENT_MAX_REQUEST_BYTES.",
                request_id=request_id,
                problem_type="https://agentic-recovery-agent.local/problems/request-too-large",
                headers={"X-Request-ID": request_id},
            )
        request.state.request_id = request_id

        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception(
                "Unhandled request error", extra={"request_id": request_id}
            )
            return problem_response(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                title="Internal server error",
                detail="The recovery agent hit an unexpected error.",
                request_id=request_id,
                problem_type="https://agentic-recovery-agent.local/problems/internal-error",
                headers={"X-Request-ID": request_id},
            )

        elapsed_ms = round((time.perf_counter() - start) * 1000, 3)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Process-Time-ms"] = str(elapsed_ms)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if settings.rate_limit_per_minute:
            response.headers["X-RateLimit-Limit"] = str(settings.rate_limit_per_minute)
            if hasattr(request.state, "rate_limit_remaining"):
                response.headers["X-RateLimit-Remaining"] = str(
                    request.state.rate_limit_remaining
                )
        return response

    @service.get("/")
    async def index() -> dict[str, str]:
        return {
            "service": settings.service_name,
            "version": settings.version,
            "docs": "/docs",
            "recover": "/v1/recover",
            "triage": "/v1/triage",
        }

    @service.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @service.get("/ready")
    async def ready() -> dict[str, object]:
        return {
            "status": "ready",
            "service": settings.service_name,
            "version": settings.version,
            "max_retries": settings.max_retries,
            "auth_enabled": bool(settings.api_key),
            "audit_enabled": settings.audit_enabled,
            "rate_limit_per_minute": settings.rate_limit_per_minute,
            "otel_enabled": settings.otel_enabled,
            "otel_instrumented": bool(
                getattr(service.state, "otel_instrumented", False)
            ),
            "dependency_status_ttl_seconds": settings.dependency_status_ttl_seconds,
        }

    @service.get("/metadata")
    async def metadata() -> dict[str, object]:
        return {
            "name": settings.service_name,
            "version": settings.version,
            "capabilities": [
                "transient_retry_policy",
                "opt_in_schema_transform",
                "cascade_root_cause",
                "idempotency_safety",
                "deterministic_retry_jitter",
                "policy_checks",
                "recovery_commands",
                "batch_triage",
                "redacted_audit",
                "metrics",
                "rate_limiting",
                "problem_detail_errors",
                "optional_opentelemetry",
                "dependency_health_registry",
                "circuit_state_aware_recovery",
            ],
            "endpoints": [
                "/v1/recover",
                "/v1/recover/batch",
                "/v1/triage",
                "/v1/triage/batch",
                "/v1/audit/recent",
                "/v1/dependencies",
                "/metrics",
                "/health",
                "/ready",
            ],
        }

    @service.post("/v1/recover", response_model=TriageResponse)
    async def recover(
        request: TriageRequest,
        _: None = Depends(require_api_key),
    ) -> TriageResponse:
        response = await run_in_threadpool(
            agent.recover, enrich_dependency_health(request)
        )
        return finalize_response(response)

    @service.post("/v1/recover/batch", response_model=BatchTriageResponse)
    async def recover_batch(
        request: BatchTriageRequest,
        http_request: Request,
        _: None = Depends(require_api_key),
    ) -> BatchTriageResponse:
        charge_batch_items(http_request, len(request.items))
        enriched = [enrich_dependency_health(item) for item in request.items]
        responses = await run_in_threadpool(
            lambda: [agent.recover(item) for item in enriched]
        )
        return BatchTriageResponse(
            items=[finalize_response(item) for item in responses]
        )

    @service.post("/v1/triage", response_model=TriageResponse)
    async def triage(
        request: TriageRequest,
        _: None = Depends(require_api_key),
    ) -> TriageResponse:
        response = await run_in_threadpool(
            agent.triage, enrich_dependency_health(request)
        )
        return finalize_response(response)

    @service.post("/v1/triage/batch", response_model=BatchTriageResponse)
    async def triage_batch(
        request: BatchTriageRequest,
        http_request: Request,
        _: None = Depends(require_api_key),
    ) -> BatchTriageResponse:
        charge_batch_items(http_request, len(request.items))
        enriched = [enrich_dependency_health(item) for item in request.items]
        responses = await run_in_threadpool(
            lambda: [agent.triage(item) for item in enriched]
        )
        return BatchTriageResponse(
            items=[finalize_response(item) for item in responses]
        )

    @service.put("/v1/dependencies/{name}", response_model=DependencyHealth)
    async def upsert_dependency(
        name: str,
        health: DependencyHealth,
        _: None = Depends(require_control_plane_key),
    ) -> DependencyHealth:
        normalized_name = dependency_name_or_400(name)
        normalized = DependencyHealth(
            **{**health.model_dump(), "name": normalized_name}
        )
        try:
            return dependency_registry.upsert(normalized)
        except DependencyRegistryFullError as exc:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail={
                    "title": "Dependency registry capacity reached",
                    "detail": str(exc),
                },
            ) from exc
        except StaleDependencyHealthError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "title": "Stale dependency health update",
                    "detail": str(exc),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "title": "Invalid dependency health expiry",
                    "detail": str(exc),
                },
            ) from exc

    @service.get("/v1/dependencies", response_model=list[DependencyHealth])
    async def list_dependencies(
        limit: int = 100,
        offset: int = 0,
        _: None = Depends(require_api_key),
    ) -> list[DependencyHealth]:
        return dependency_registry.list(
            max(0, min(500, limit)), offset=max(0, min(100_000, offset))
        )

    @service.get("/v1/dependencies/{name}", response_model=DependencyHealth)
    async def get_dependency(
        name: str,
        _: None = Depends(require_api_key),
    ) -> DependencyHealth:
        dependency_name_or_400(name)
        health = dependency_registry.get(name)
        if health is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "title": "Dependency not found",
                    "detail": "No unexpired dependency health record exists for this name.",
                },
            )
        return health

    @service.delete("/v1/dependencies/{name}")
    async def delete_dependency(
        name: str,
        _: None = Depends(require_control_plane_key),
    ) -> dict[str, bool]:
        dependency_name_or_400(name)
        return {"deleted": dependency_registry.delete(name)}

    @service.get("/v1/audit/recent")
    async def recent_audit(
        limit: int = 100,
        _: None = Depends(require_api_key),
    ) -> dict[str, object]:
        bounded_limit = max(0, min(500, limit))
        return {"items": audit_store.recent(bounded_limit)}

    @service.get("/metrics", response_class=PlainTextResponse)
    async def prometheus_metrics(
        _: None = Depends(require_api_key),
    ) -> PlainTextResponse:
        return PlainTextResponse(
            metrics.prometheus_text(), media_type="text/plain; version=0.0.4"
        )

    service.state.otel_instrumented = try_instrument_fastapi(
        service, enabled=settings.otel_enabled
    )
    return service


def finalize_response(response: TriageResponse) -> TriageResponse:
    response.audit.stored = audit_store.append(response)
    metrics.record(response)
    return response


def enrich_dependency_health(request: TriageRequest) -> TriageRequest:
    names = [request.tool_name] if request.tool_name else []
    names.extend(
        call.tool_name
        for call in request.tool_trace
        if call.tool_name and _is_failed_trace_call(call)
    )
    registered = [
        health
        for name in names
        if (health := dependency_registry.get(name)) is not None
    ]
    if not registered:
        # Inline health is caller-controlled and must not steer automated recovery.
        return request.model_copy(update={"dependency_health": None})
    selected = max(registered, key=dependency_risk_score)
    return request.model_copy(update={"dependency_health": selected})


def dependency_risk_score(health: DependencyHealth) -> int:
    if (
        health.circuit_state == CircuitState.open
        or health.status == DependencyStatus.unhealthy
    ):
        return 4
    if health.circuit_state in {CircuitState.half_open, CircuitState.unknown}:
        return 3
    if health.status in {DependencyStatus.degraded, DependencyStatus.unknown}:
        return 2
    return 1


def dependency_name_or_400(name: str) -> str:
    try:
        return validate_dependency_name(name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "title": "Invalid dependency name",
                "detail": str(exc),
            },
        ) from exc


def require_api_key(
    request: Request,
    _: str | None = Security(api_key_header),
) -> None:
    if getattr(request.state, "api_authorized", False):
        return
    authorize_api_request(request)


def require_control_plane_key(
    request: Request,
    _: str | None = Security(control_plane_key_header),
) -> None:
    if getattr(request.state, "control_plane_authorized", False):
        return
    authorize_control_plane_request(request)


def is_protected_endpoint(request: Request) -> bool:
    if request.method.upper() == "OPTIONS":
        return False
    path = request.scope.get("path", request.url.path)
    return path.startswith("/v1/") or path == "/metrics"


def is_control_plane_write(request: Request) -> bool:
    return request.scope.get("path", request.url.path).startswith(
        "/v1/dependencies/"
    ) and request.method.upper() in {"PUT", "DELETE"}


def authorize_api_request(request: Request) -> None:
    configured_key = settings.api_key
    supplied_key = request.headers.get("X-API-Key")
    if configured_key:
        if not supplied_key or not secrets.compare_digest(supplied_key, configured_key):
            check_rate_limit(request, None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "title": "Invalid API key",
                    "detail": "Provide a valid X-API-Key header.",
                },
            )
        check_rate_limit(request, supplied_key, use_api_key_identity=True)
    else:
        if not settings.allow_unauthenticated_local or not is_local_client(request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "title": "Authentication required",
                    "detail": "Unauthenticated access requires the explicit loopback-only local bypass.",
                },
            )
        check_rate_limit(request, None)
    request.state.api_authorized = True


def authorize_control_plane_request(request: Request) -> None:
    configured_key = settings.control_plane_api_key
    supplied_key = request.headers.get("X-Control-API-Key")
    if configured_key:
        if not supplied_key or not secrets.compare_digest(supplied_key, configured_key):
            check_rate_limit(request, None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "title": "Invalid control-plane API key",
                    "detail": "Provide a valid X-Control-API-Key header.",
                },
            )
        check_rate_limit(request, supplied_key, use_api_key_identity=True)
    else:
        if not settings.allow_unauthenticated_local or not is_local_client(request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "title": "Authentication required",
                    "detail": "Unauthenticated access requires the explicit loopback-only local bypass.",
                },
            )
        check_rate_limit(request, None)
    request.state.control_plane_authorized = True


def http_exception_problem(
    request_id: str, exc: HTTPException | StarletteHTTPException
):
    title = "HTTP error"
    detail = str(exc.detail)
    extra = None
    if isinstance(exc.detail, dict):
        title = str(exc.detail.get("title", title))
        detail = str(exc.detail.get("detail", title))
        extra = {
            key: value
            for key, value in exc.detail.items()
            if key not in {"title", "detail"}
        }
    headers = {**dict(exc.headers or {}), "X-Request-ID": request_id}
    return problem_response(
        status_code=exc.status_code,
        title=title,
        detail=detail,
        request_id=request_id,
        problem_type=f"https://agentic-recovery-agent.local/problems/http-{exc.status_code}",
        extra=extra,
        headers=headers,
    )


def _is_failed_trace_call(call: Any) -> bool:
    status_value = str(getattr(call, "status", "")).lower()
    return status_value not in {"success", "succeeded", "ok", "completed", "complete"} and (
        status_value in {"failed", "failure", "error", "timeout", "timed_out", "exception"}
        or bool(getattr(call, "error", None))
    )


def check_rate_limit(
    request: Request,
    api_key: str | None,
    *,
    use_api_key_identity: bool = False,
    cost: int = 1,
) -> None:
    client_host = request_client_host(request)
    identifier_source = (
        f"api-key:{api_key}|client:{client_host}"
        if use_api_key_identity and api_key
        else f"client:{client_host}"
    )
    identifier = stable_hmac_fingerprint(
        {"client": identifier_source},
        key=settings.fingerprint_secret or settings.api_key,
        prefix="client",
    )
    allowed, retry_after, limit, remaining = rate_limiter.check(identifier, cost=cost)
    request.state.rate_limit_identifier = identifier
    request.state.rate_limit_remaining = remaining
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "title": "Rate limit exceeded",
                "detail": "Too many requests for this client in the current window.",
                "limit_per_minute": limit,
            },
            headers={"Retry-After": str(retry_after), "X-RateLimit-Limit": str(limit)},
        )


def charge_batch_items(request: Request, item_count: int) -> None:
    if item_count <= 1 or settings.rate_limit_per_minute == 0:
        return
    identifier = getattr(request.state, "rate_limit_identifier", None)
    if identifier is None:
        return
    allowed, retry_after, limit, remaining = rate_limiter.check(
        identifier, cost=item_count - 1
    )
    request.state.rate_limit_remaining = remaining
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "title": "Rate limit exceeded",
                "detail": "Batch cost exceeds the remaining client rate-limit budget.",
                "limit_per_minute": limit,
            },
            headers={"Retry-After": str(retry_after), "X-RateLimit-Limit": str(limit)},
        )


def request_client_host(request: Request) -> str:
    peer = request.client.host if request.client else "unknown-client"
    if not is_trusted_proxy(peer):
        return peer
    forwarded = request.headers.get("X-Forwarded-For", "")
    hops = [item.strip() for item in forwarded.split(",") if item.strip()]
    for hop in reversed(hops):
        try:
            candidate = str(ip_address(hop))
        except ValueError:
            return peer
        if not is_trusted_proxy(candidate):
            return candidate
    return peer


def is_local_client(request: Request) -> bool:
    host = request_client_host(request)
    if host == "testclient":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def is_trusted_proxy(host: str) -> bool:
    try:
        address = ip_address(host)
    except ValueError:
        return False
    for cidr in settings.trusted_proxy_cidrs:
        try:
            if address in ip_network(cidr, strict=False):
                return True
        except ValueError:
            logger.warning("Ignoring invalid trusted proxy CIDR", extra={"cidr": cidr})
    return False


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run("dlq_triage.app:app", host=settings.host, port=settings.port)


if __name__ == "__main__":
    main()
