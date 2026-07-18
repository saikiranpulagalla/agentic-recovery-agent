# Agentic Recovery Agent

A FastAPI service for failure triage, retry safety, and recovery planning. Its decision policy is stateless; the default audit, metrics, dependency-health, and rate-limit implementations are intentionally in-process and must be replaced with shared services for multi-worker production deployments. Your application sends a failed-event payload, and the agent returns a conservative recovery decision with policy checks, retry timing, risk flags, audit fingerprints, and machine-readable recovery commands.

The default policy is deterministic and does not require an LLM.

## Feature Summary

- Failure classification: `transient`, `schema_mismatch`, `cascading`, `silent_corruption`, or `unknown`.
- Recovery decisions: `RETRY`, `TRANSFORM_AND_RETRY`, `ESCALATE`, `SKIP`, or `COMPENSATE`.
- Safe replay policy for side-effecting operations using idempotency keys.
- Capped backoff with deterministic jitter.
- Exact `Retry-After` handling from headers or error messages.
- Opt-in top-level payload transformation for simple schema mismatches.
- Cascading failure root-cause detection from tool traces.
- Approval-gated compensation only for server-allowlisted workflow targets and idempotent incident state.
- Dependency health and circuit-state registry, so the agent can defer retries during known outages.
- Policy checks with `passed`, `warning`, or `failed` status.
- Machine-readable recovery commands: `schedule_retry`, `transform_payload`, `open_manual_review`, `run_compensation`, `defer_retry`.
- Redacted in-memory audit records using fingerprints, not raw payload storage.
- Lightweight Prometheus-style metrics.
- RFC 9457-style `application/problem+json` error responses.
- OpenAPI-visible API-key security.
- Bounded in-memory sliding-window rate limiting with per-item batch cost.
- Optional OpenTelemetry FastAPI instrumentation hook.

## Quick Start

```bash
pip install -e ".[dev]"
uvicorn dlq_triage.app:app --host 0.0.0.0 --port 8000
```

Open:

- API docs: `http://localhost:8000/docs`
- Health: `http://localhost:8000/health`
- Metadata: `http://localhost:8000/metadata`

## Main Endpoint

Use `/v1/recover` for new integrations. `/v1/triage` is kept as a compatibility alias.

```bash
curl -X POST http://localhost:8000/v1/recover \
  -H "Content-Type: application/json" \
  -d '{
    "request_id": "evt_123",
    "trace_id": "trace_abc",
    "tenant_id": "tenant_1",
    "resource_id": "order_123",
    "source": "orders-worker",
    "tool_name": "payment_processor",
    "operation_type": "create",
    "error_message": "ValidationError: field amount expected float, got str",
    "retry_count": 1,
    "idempotency_key": "payment_evt_123_v1",
    "payload": {"amount": "150.00", "currency": "USD"},
    "expected_schema": {"amount": "float", "currency": "str"}
  }'
```

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Service index with docs and primary endpoint links. |
| `GET` | `/health` | Liveness check. |
| `GET` | `/ready` | Readiness and active runtime settings summary. |
| `GET` | `/metadata` | Capabilities and endpoint inventory. |
| `POST` | `/v1/recover` | Primary single-event recovery decision. |
| `POST` | `/v1/recover/batch` | Batch recovery decisions for up to 100 items. |
| `POST` | `/v1/triage` | Compatibility alias for `/v1/recover`. |
| `POST` | `/v1/triage/batch` | Compatibility batch alias. |
| `PUT` | `/v1/dependencies/{name}` | Publish dependency health/circuit state using the control-plane credential. |
| `GET` | `/v1/dependencies` | List unexpired dependency health records. |
| `GET` | `/v1/dependencies/{name}` | Get one dependency health record. |
| `DELETE` | `/v1/dependencies/{name}` | Clear one dependency health record using the control-plane credential. |
| `GET` | `/v1/audit/recent?limit=100` | Recent redacted decisions. Raw payloads are not stored. |
| `GET` | `/metrics` | Prometheus-style counters. |

## Request Contract

`POST /v1/recover` accepts a `TriageRequest`.

| Field | Type | Notes |
|---|---|---|
| `request_id` | string, optional | Caller event id. Generated if missing. |
| `trace_id` | string, optional | Distributed trace or workflow trace id. |
| `tenant_id` | string, optional | Useful for audit and idempotency fingerprints. |
| `resource_id` | string, optional | Order id, job id, entity id, etc. |
| `source` | string, optional | Worker/app/system that produced the failed event. |
| `tool_name` | string, optional | Failed dependency/tool/workflow step. Also used to enrich dependency health from the registry. |
| `operation_type` | enum | `read`, `create`, `update`, `delete`, `upsert`, `side_effect`, `unknown`. |
| `error_type` | enum, optional | Caller classification hint. It cannot make recovery less conservative: transient, schema, and cascading labels need corroborating evidence; `silent_corruption` always escalates. |
| `error_message` | string, required | Main failure text. Used for classification and retry-after parsing. |
| `retry_count` | integer | Current number of attempts already made. |
| `payload` | object | Failed input payload. Used for safe transforms and fingerprinting. |
| `expected_schema` | object | Simple top-level expected type map, e.g. `{"amount": "float"}`. |
| `tool_trace` | array | Multi-step tool trace for root-cause and side-effect analysis. |
| `headers` | object | Dependency response headers. `Retry-After` is recognized. |
| `idempotency_key` | string, optional | Required for automatic replay of side-effecting operations. |
| `dependency_health` | object, optional | Ignored by HTTP recovery endpoints. Registered health for the top-level tool and trace tools is authoritative. |
| `metadata` | object | Optional context like `timeout_seconds`. Compensation fields are candidates only and never grant execution authority. |

## Tool Trace Shape

Each `tool_trace` entry accepts:

| Field | Type | Notes |
|---|---|---|
| `call_id` | string/int | Step identifier. |
| `tool` or `tool_name` | string | Tool/dependency/step name. |
| `status` | string | Common values: `success`, `failed`, `timeout`, `error`. |
| `error` | string | Step-level error text. |
| `idempotent` | boolean/null | Whether this step is safe to replay. |
| `input` | object/null | Optional step input. |
| `output` | any | Optional step output. `null` after a success can signal missing upstream output. |
| `metadata` | object | Extra step context. |

## Response Contract

The response is a `TriageResponse`.

| Field | Meaning |
|---|---|
| `request_id`, `trace_id` | Correlation ids. |
| `decision` | One of `RETRY`, `TRANSFORM_AND_RETRY`, `ESCALATE`, `SKIP`, `COMPENSATE`. |
| `classification` | Detected error type, confidence, and matched signals. |
| `severity` | `low`, `medium`, `high`, or `critical`. |
| `confidence` | Overall confidence score from `0.0` to `1.0`. |
| `safe_to_retry` | Whether policy permits scheduling a retry. The executor must still resolve targets server-side and enforce any command safeguards. |
| `retry_plan` | Timing, backoff, scope, timeout, attempt number, max retries, idempotency fingerprint. |
| `transformation` | Safe payload transform details, if any. |
| `root_cause` | Root-cause tool/call evidence for cascading failures. |
| `dependency_health` | Authoritative registered dependency/circuit state used in the decision, when available. HTTP callers cannot override it inline. |
| `reasons` | Human-readable decision reasons. |
| `risk_flags` | Stable machine-readable risk flags. |
| `next_actions` | Human-readable operational advice. |
| `policy_checks` | Structured pass/warn/fail checks. |
| `recovery_commands` | Machine-readable commands for your app/orchestrator. |
| `audit` | Redacted input and payload fingerprints plus policy version. |
| `generated_at` | UTC response timestamp. |

## Decisions

| Decision | When It Happens | Typical Command |
|---|---|---|
| `RETRY` | Transient or scoped cascading failure is safe to replay. | `schedule_retry` |
| `TRANSFORM_AND_RETRY` | Payload can be safely coerced to expected schema. | `transform_payload`, then `schedule_retry` |
| `ESCALATE` | Replay is unsafe, ambiguous, exhausted, or integrity-sensitive. | `open_manual_review` |
| `SKIP` | Dependency health/circuit says retry should be deferred. | `defer_retry` |
| `COMPENSATE` | Partial side effects exist, the candidate is allowlisted, an idempotency key is present, and the failure is not integrity-related. | `run_compensation`, then `open_manual_review` |

## Recovery Commands

Commands are intentionally simple so any app can map them to its own job queue/orchestrator.

| Command | Meaning |
|---|---|
| `schedule_retry` | Queue replay after `retry_after_seconds`. |
| `transform_payload` | Use `payload` as the transformed payload before retrying. |
| `open_manual_review` | Create a ticket/manual intervention task. |
| `run_compensation` | Request an allowlisted compensation workflow. Always requires human approval and durable idempotency enforcement. |
| `defer_retry` | Do not replay while dependency health blocks retry. |

## Dependency Health And Circuit State

Publish dependency state only from a trusted monitor or control-plane client:

```bash
curl -X PUT http://localhost:8000/v1/dependencies/inventory_api \
  -H "Content-Type: application/json" \
  -H "X-Control-API-Key: $RECOVERY_AGENT_CONTROL_PLANE_API_KEY" \
  -d '{
    "name": "inventory_api",
    "status": "unhealthy",
    "circuit_state": "open",
    "retry_after_seconds": 120,
    "consecutive_failures": 8,
    "failure_rate": 0.82,
    "reason": "provider outage"
  }'
```

Later `/v1/recover` calls with `tool_name: "inventory_api"` are enriched automatically. If registered dependency health is `unhealthy`, `degraded`, `unknown`, `open`, or `half_open`, the agent returns:

- `decision`: `SKIP`
- risk flags such as `dependency_not_ready`, `dependency_circuit_open`, `dependency_unhealthy`
- recovery command `defer_retry`

Dependency status values:

- `healthy`
- `degraded`
- `unhealthy`
- `unknown`

Circuit state values:

- `closed`
- `half_open`
- `open`
- `unknown`

Records expire after `RECOVERY_AGENT_DEPENDENCY_STATUS_TTL_SECONDS` unless an explicit `expires_at` is supplied. Explicit expiry is capped by `RECOVERY_AGENT_DEPENDENCY_MAX_TTL_SECONDS`, and the registry is bounded by `RECOVERY_AGENT_DEPENDENCY_MAX_RECORDS`.

## Compensation

The agent only returns `COMPENSATE` when all of these are true:

- The trace indicates partial side effects happened before the failure.
- The caller supplies a compensation candidate that case-insensitively matches `RECOVERY_AGENT_ALLOWED_COMPENSATION_TARGETS`.
- The incident has an idempotency key.
- The failure is not an integrity/corruption incident.

Example:

```json
{
  "error_message": "Pipeline failed after payment capture",
  "idempotency_key": "payment_evt_123_v1",
  "tool_trace": [
    {"call_id": 1, "tool": "payment_capture", "status": "success", "idempotent": false},
    {"call_id": 2, "tool": "ledger_write", "status": "failed", "error": "provider unavailable"}
  ],
  "metadata": {
    "compensation_tool": "refund_payment",
    "compensation_payload": {"payment_id": "pay_123"}
  }
}
```

Every recovery command sets `requires_server_side_resolution: true`. The response includes `run_compensation` with `requires_approval: true`, followed by `open_manual_review`. The executor must resolve every target against its own signed workflow registry and enforce durable idempotency; response fields are not execution authority.

## Retry And Idempotency Policy

- Explicit `Retry-After` wins over computed backoff.
- Otherwise the agent uses capped exponential backoff plus deterministic jitter.
- Retry timing is bounded by `RECOVERY_AGENT_MAX_BACKOFF_SECONDS`.
- Side-effecting operations such as payments, writes, deletes, emails, shipping, and similar actions do not auto-retry without an `idempotency_key`.
- Non-idempotent root-cause tools in cascades do not auto-retry without an `idempotency_key`.
- Silent corruption/checksum/integrity/signature failures always escalate and never return compensation.

## Schema Transformation

Automatic transforms are disabled by default through `RECOVERY_AGENT_SCHEMA_TRANSFORMS_ENABLED=false`. Enable them only for a trusted input source that validates schema ownership; this service does not include a schema registry. Even when enabled, the agent supports only the following top-level conversions:

- `int` / `integer`
- `float` / `number`
- `bool` / `boolean`
- `dict` / `object`
- `list` / `array`

Object/list/number/boolean values are never coerced to strings. Unsafe conversions lead to `ESCALATE`.

## Audit And Metrics

Audit endpoint:

```bash
curl http://localhost:8000/v1/audit/recent?limit=25
```

Audit records include HMAC fingerprints rather than raw correlation identifiers:

- `request_id_fingerprint`
- `trace_id_fingerprint`
- `decision`
- `error_type`
- `severity`
- `input_fingerprint`
- `payload_fingerprint`
- `generated_at`

Raw payload values are not stored in the in-memory audit log.

Metrics endpoint:

```bash
curl http://localhost:8000/metrics
```

It exposes simple counters such as total requests, decisions, error types, and severities.

## Security And Limits

`RECOVERY_AGENT_ENV` must be `production`, `prod`, `staging`, or `stage` for deployed environments. Startup then requires distinct, 32-character-or-longer values for `RECOVERY_AGENT_API_KEY`, `RECOVERY_AGENT_CONTROL_PLANE_API_KEY`, and `RECOVERY_AGENT_FINGERPRINT_SECRET`. Recovery, audit, dependency reads, and metrics require `X-API-Key`; dependency writes require the separate control-plane header:

```http
X-API-Key: your-secret
```

```http
X-Control-API-Key: your-control-plane-secret
```

The API key is documented in OpenAPI as `RecoveryAgentApiKey`.

The service also:

- authenticates and rate-limits protected routes before buffering request bodies
- enforces a hard maximum of 5 MB for `RECOVERY_AGENT_MAX_REQUEST_BYTES`
- charges batch requests per item and bounds in-memory rate-limit identities
- returns `X-Request-ID`
- returns `X-Process-Time-ms`
- returns rate-limit headers when rate limiting is enabled
- returns RFC-style `application/problem+json` errors
- does not store raw payloads in the audit endpoint
- redacts raw validation-error inputs from problem responses

## Environment Variables

| Variable | Default | Purpose |
|---|---:|---|
| `RECOVERY_AGENT_SERVICE_NAME` | `agentic-recovery-agent` | Service name in readiness/metadata. |
| `RECOVERY_AGENT_ENV` | `local` | Environment label. |
| `RECOVERY_AGENT_API_KEY` | empty | Recovery/read API key. Required in deployed environments. |
| `RECOVERY_AGENT_CONTROL_PLANE_API_KEY` | empty | Dependency-health publisher key. Required in deployed environments. |
| `RECOVERY_AGENT_FINGERPRINT_SECRET` | empty | Stable HMAC secret for audit and idempotency fingerprints. Required in deployed environments. |
| `RECOVERY_AGENT_ALLOWED_COMPENSATION_TARGETS` | empty | Comma-separated, server-owned compensation workflow allowlist. |
| `RECOVERY_AGENT_ALLOWED_ORIGINS` | empty | Comma-separated CORS origins. |
| `RECOVERY_AGENT_MAX_RETRIES` | `3` | Retry budget. |
| `RECOVERY_AGENT_DEFAULT_BACKOFF_SECONDS` | `30` | Base backoff. |
| `RECOVERY_AGENT_MAX_BACKOFF_SECONDS` | `900` | Backoff cap. |
| `RECOVERY_AGENT_RETRY_JITTER_RATIO` | `0.2` | Deterministic jitter ratio. |
| `RECOVERY_AGENT_DEFAULT_TIMEOUT_SECONDS` | `30` | Default timeout in returned retry plan. |
| `RECOVERY_AGENT_MAX_TIMEOUT_SECONDS` | `3600` | Maximum caller-supplied timeout in returned retry plan. |
| `RECOVERY_AGENT_MAX_REQUEST_BYTES` | `1048576` | Request-size guard. |
| `RECOVERY_AGENT_RATE_LIMIT_PER_MINUTE` | `120` | In-memory sliding-window rate limit. `0` disables. |
| `RECOVERY_AGENT_AUDIT_ENABLED` | `true` | Enable in-memory redacted audit. |
| `RECOVERY_AGENT_AUDIT_MAX_RECORDS` | `1000` | Audit ring-buffer size. |
| `RECOVERY_AGENT_OTEL_ENABLED` | `false` | Try to instrument FastAPI with OpenTelemetry. |
| `RECOVERY_AGENT_SCHEMA_TRANSFORMS_ENABLED` | `false` | Allow the limited schema transformations for a trusted integration. |
| `RECOVERY_AGENT_DEPENDENCY_STATUS_TTL_SECONDS` | `300` | Default TTL for dependency health records. |
| `RECOVERY_AGENT_DEPENDENCY_MAX_TTL_SECONDS` | `3600` | Maximum accepted dependency-health TTL. |
| `RECOVERY_AGENT_DEPENDENCY_MAX_RECORDS` | `1000` | Maximum in-memory dependency-health records. |
| `RECOVERY_AGENT_RATE_LIMIT_MAX_IDENTIFIERS` | `10000` | Maximum in-memory rate-limit client identities. |
| `RECOVERY_AGENT_TRUSTED_PROXY_CIDRS` | empty | CIDRs allowed to supply `X-Forwarded-For`. |
| `RECOVERY_AGENT_HOST` | `127.0.0.1` | Host for `python -m dlq_triage.app`. Docker still binds `0.0.0.0` explicitly. |
| `RECOVERY_AGENT_PORT` | `8000` | Port for `python -m dlq_triage.app`. |

Compatibility fallbacks still accepted in code:

- `DLQ_TRIAGE_API_KEY`
- `DLQ_TRIAGE_ALLOWED_ORIGINS`

## Docker

```bash
docker build -t agentic-recovery-agent .
docker run -p 8000:8000 \
  -e RECOVERY_AGENT_API_KEY='replace-with-at-least-32-characters' \
  -e RECOVERY_AGENT_CONTROL_PLANE_API_KEY='replace-with-at-least-32-characters' \
  -e RECOVERY_AGENT_FINGERPRINT_SECRET='replace-with-at-least-32-characters' \
  agentic-recovery-agent
```

The image defaults to `RECOVERY_AGENT_ENV=production`, so it will not start without the required secrets. The Docker base image is pinned by manifest digest. The image installs runtime dependencies from `requirements.lock` with
`pip --require-hashes` and imports the application directly from `src`, avoiding
an unpinned isolated package-build dependency download. Keep `pyproject.toml` as
the editable dependency declaration; refresh the production lock after intentional dependency changes:

```bash
uv pip compile pyproject.toml --universal --generate-hashes --output-file requirements.lock
```

## Tests

```bash
pip install -e ".[dev]"
pytest
```

Current test coverage includes recovery decisions, schema transforms, idempotency gating, deterministic jitter, compensation, dependency/circuit deferral, API endpoints, problem responses, audit redaction, OpenAPI security, and rate limiting.

## Production Notes

The in-process audit, metrics, dependency registry, and rate limiter are intentionally lightweight. For serious production use, back them with durable storage and platform services:

- durable encrypted audit/event storage with tenant-scoped authorization
- distributed rate limiting
- service-to-service JWT, mTLS, cloud IAM, or gateway auth
- exported OpenTelemetry traces, metrics, and logs
- schema registry support for nested payload validation
- real incident golden datasets and regression tests
- deployment manifests, secret management, and network policy
- scheduled dependency-lock refreshes plus advisory scans
