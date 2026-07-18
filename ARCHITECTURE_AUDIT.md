# Architecture Audit

## Current State

The project is now a standalone **Agentic Recovery Agent**, not just a DLQ triage service. DLQ events are still supported, but the broader API is meant for any application that needs a conservative recovery decision after a failed tool call, background job, workflow step, or integration call.

Primary endpoint:

- `POST /v1/recover`

Compatibility endpoints:

- `POST /v1/triage`
- `POST /v1/recover/batch`
- `POST /v1/triage/batch`

Operational endpoints:

- `GET /health`
- `GET /ready`
- `GET /metadata`
- `GET /metrics`
- `GET /v1/audit/recent`
- `PUT /v1/dependencies/{name}`
- `GET /v1/dependencies`
- `GET /v1/dependencies/{name}`
- `DELETE /v1/dependencies/{name}`

## External Guidance Used

- AWS Builders Library: retries need timeouts, capped backoff, jitter, retry limits, and care with side effects. It also recommends consistent jitter for easier troubleshooting.
  Source: https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/
- Stripe API docs: idempotency keys make create/update retries safe and should avoid sensitive data.
  Source: https://docs.stripe.com/api/idempotent_requests
- FastAPI docs: API security should be modeled as standard API-key/Bearer/etc. schemes and integrated into OpenAPI.
  Source: https://fastapi.tiangolo.com/tutorial/security/
- OpenTelemetry FastAPI instrumentation docs: production FastAPI services should be instrumentable with app-level tracing hooks.
  Source: https://opentelemetry-python-contrib.readthedocs.io/en/latest/instrumentation/fastapi/fastapi.html
- OWASP API4:2023 Unrestricted Resource Consumption: APIs should enforce size, operation, and interaction-frequency limits.
  Source: https://owasp.org/API-Security/editions/2023/en/0xa4-unrestricted-resource-consumption/
- RFC 9457: problem details provide a common `application/problem+json` error format for HTTP APIs.
  Source: https://www.rfc-editor.org/rfc/rfc9457.html
- FastAPI security reference: `APIKeyHeader` integrates header API-key auth into generated OpenAPI docs.
  Source: https://fastapi.tiangolo.com/reference/security/
- Temporal Python error-handling docs: retry policies should be matched to failure types, permanent failures should be non-retryable, and saga-style compensation can roll back previous side effects.
  Source: https://docs.temporal.io/develop/python/best-practices/error-handling
- Microsoft Azure Architecture Center Circuit Breaker pattern: circuit breakers block operations that are likely to fail, prevent retry storms and cascading failures, and use closed/open/half-open states with observability.
  Source: https://learn.microsoft.com/en-us/azure/architecture/patterns/circuit-breaker

## Implemented In This Pass

- Added `/v1/recover` as the primary, broader recovery-planning endpoint.
- Kept `/v1/triage` for backward compatibility.
- Added operation context: `trace_id`, `tenant_id`, `resource_id`, `source`, and `operation_type`.
- Added deterministic capped retry jitter when there is no explicit `Retry-After`.
- Preserved exact `Retry-After` handling when provided by a dependency.
- Added idempotency fingerprints and stricter side-effect replay policy.
- Added policy checks with `passed`, `warning`, or `failed` status.
- Added machine-readable recovery commands: `schedule_retry`, `transform_payload`, and `open_manual_review`.
- Added redacted in-memory audit records that store fingerprints, not raw payloads.
- Added lightweight Prometheus-style `/metrics`.
- Added RFC 9457-style `application/problem+json` errors for validation, auth, limit, and internal failures.
- Added OpenAPI-visible API-key security via FastAPI `APIKeyHeader`.
- Added bounded in-memory sliding-window rate limiting with standard limit headers and per-item batch cost.
- Added optional OpenTelemetry FastAPI instrumentation hook.
- Added approval-gated compensation behavior for partial side effects only when a caller candidate matches a server-owned allowlist and an idempotency key is present.
- Added in-memory dependency health/circuit registry.
- Added circuit-aware recovery decisions: open, unhealthy, degraded, half-open, and unknown registered dependencies return `SKIP` with `defer_retry` instead of replaying.
- Added dependency TTL cleanup to avoid stale outage records living forever.
- Hardened idempotency enforcement so failed side-effect replay checks veto all automatic retry decisions.
- Added validation-error redaction, safer fingerprint secrets, dependency name/datetime normalization, and stricter rate-limit identity handling.
- Added a universal hash-locked production dependency file and changed Docker to install dependencies with `pip --require-hashes`.
- Made deployed environments fail startup without separate recovery, control-plane, and fingerprint secrets.
- Moved protected-route authentication and rate limiting ahead of request-body buffering.
- Made registered dependency health authoritative over caller-supplied inline health, and bounded registry TTL/capacity.
- Removed generic string coercion, disabled schema transforms by default, and require explicit deployment opt-in for the remaining limited conversions.
- Prevented integrity incidents from issuing compensation, scoped idempotency fingerprints, and marked side-effecting commands as requiring durable idempotency.
- Redacted request and trace identifiers from the audit endpoint using HMAC fingerprints.
- Added richer metadata/readiness output.
- Renamed packaging to `agentic-recovery-agent` while retaining the old console command.
- Updated README, environment variables, tests, and audit docs.

## Important Safety Behavior

- Side-effecting transient failures do **not** auto-retry without a caller-provided idempotency key.
- Silent corruption and integrity failures always escalate and never issue compensation.
- Non-idempotent root-cause tools in cascades do not auto-retry unless protected by an idempotency key.
- Schema mismatch transforms are disabled by default and limited to safe top-level type coercions when explicitly enabled for a trusted integration.
- The audit endpoint does not store raw payload values.
- The service returns `COMPENSATE` only for an allowlisted compensation target, with an idempotency key and human approval requirement.
- The service returns `SKIP` with `defer_retry` when registered dependency health says a replay would hit an open, unhealthy, degraded, half-open, or unknown target.

## Final Structure

```text
.
|-- src/dlq_triage/
|   |-- agent.py        # deterministic recovery policy
|   |-- app.py          # FastAPI app, auth, metrics, audit endpoints
|   |-- audit.py        # in-memory redacted audit and counters
|   |-- dependencies.py # dependency health and circuit registry
|   |-- models.py       # request/response contracts
|   |-- observability.py # optional OpenTelemetry hook
|   |-- problems.py     # RFC-style problem responses
|   |-- rate_limit.py   # in-memory interaction limits
|   |-- reliability.py  # fingerprints and deterministic jitter
|   |-- settings.py     # environment-backed settings
|   `-- __init__.py
|-- tests/
|   |-- test_agent.py
|   `-- test_api.py
|-- Dockerfile
|-- README.md
|-- pyproject.toml
|-- requirements.lock
`-- ARCHITECTURE_AUDIT.md
```

## Validation Performed

- `python -m pytest`: 49 tests passed.
- `python -m compileall src tests`: all service and test modules compile.
- Scanned retained source for stale OpenEnv/RL/evaluator code and unsafe execution helpers.

## Still Missing For Serious Production

- Durable audit/event storage with retention policy, encryption, and per-tenant access control.
- Gateway-level auth such as service-to-service JWT, mTLS, or cloud IAM, beyond the built-in API keys.
- Distributed rate limiting and replay quotas, especially per tenant/tool.
- OpenTelemetry instrumentation and exported traces/metrics/logs.
- A schema-registry integration for nested payload validation.
- Circuit-breaker or token-bucket integration using live dependency health, not only local retry count.
- Real incident golden datasets and regression tests from your applications.
- Optional LLM reviewer mode for ambiguous cases, with JSON schema validation, cost caps, and deterministic fallback.
- Deployment manifests for your platform, including secret management and network policy.
- A scheduled dependency-lock refresh and approval workflow for security updates.
