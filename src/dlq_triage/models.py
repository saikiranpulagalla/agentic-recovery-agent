"""Pydantic models for the production DLQ triage API."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ErrorType(str, Enum):
    transient = "transient"
    schema_mismatch = "schema_mismatch"
    cascading = "cascading"
    silent_corruption = "silent_corruption"
    unknown = "unknown"


class Decision(str, Enum):
    retry = "RETRY"
    transform_and_retry = "TRANSFORM_AND_RETRY"
    escalate = "ESCALATE"
    skip = "SKIP"
    compensate = "COMPENSATE"


class Severity(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class RetryScope(str, Enum):
    none = "none"
    same_tool = "same_tool"
    root_cause_tool = "root_cause_tool"
    full_workflow = "full_workflow"
    manual_review = "manual_review"


class OperationType(str, Enum):
    read = "read"
    create = "create"
    update = "update"
    delete = "delete"
    upsert = "upsert"
    side_effect = "side_effect"
    unknown = "unknown"


class BackoffStrategy(str, Enum):
    none = "none"
    retry_after = "retry_after"
    exponential_jitter = "exponential_jitter"


class PolicyStatus(str, Enum):
    passed = "passed"
    warning = "warning"
    failed = "failed"


class DependencyStatus(str, Enum):
    healthy = "healthy"
    degraded = "degraded"
    unhealthy = "unhealthy"
    unknown = "unknown"


class CircuitState(str, Enum):
    closed = "closed"
    half_open = "half_open"
    open = "open"
    unknown = "unknown"


class ToolCall(BaseModel):
    """One tool invocation in a pipeline trace."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    call_id: str | int | None = None
    tool_name: str | None = Field(default=None, alias="tool")
    status: str = "unknown"
    error: str | None = None
    idempotent: bool | None = None
    input: dict[str, Any] | None = None
    output: Any | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalize_tool_name(cls, data: Any) -> Any:
        if isinstance(data, dict) and "tool_name" not in data:
            for alias in ("tool", "name", "service"):
                if alias in data:
                    data = dict(data)
                    data["tool_name"] = data[alias]
                    break
        return data


class TriageRequest(BaseModel):
    """A failed workflow or DLQ event to triage and recover."""

    model_config = ConfigDict(extra="forbid")

    request_id: str | None = Field(default=None, max_length=128)
    trace_id: str | None = Field(default=None, max_length=128)
    tenant_id: str | None = Field(default=None, max_length=128)
    resource_id: str | None = Field(default=None, max_length=256)
    source: str | None = Field(default=None, max_length=128)
    tool_name: str | None = Field(default=None, max_length=256)
    operation_type: OperationType = OperationType.unknown
    error_type: ErrorType | None = None
    error_message: str = Field(..., min_length=1, max_length=20_000)
    retry_count: int = Field(default=0, ge=0, le=1000)
    payload: dict[str, Any] = Field(default_factory=dict, max_length=500)
    expected_schema: dict[str, str] = Field(default_factory=dict, max_length=500)
    tool_trace: list[ToolCall] = Field(default_factory=list, max_length=100)
    headers: dict[str, str] = Field(default_factory=dict, max_length=100)
    idempotency_key: str | None = Field(default=None, max_length=256)
    dependency_health: "DependencyHealth | None" = None
    metadata: dict[str, Any] = Field(default_factory=dict, max_length=200)

    @field_validator("expected_schema")
    @classmethod
    def normalize_schema_types(cls, value: dict[str, str]) -> dict[str, str]:
        return {
            str(key): str(type_name).strip().lower() for key, type_name in value.items()
        }


class BatchTriageRequest(BaseModel):
    items: list[TriageRequest] = Field(..., min_length=1, max_length=100)


class Classification(BaseModel):
    error_type: ErrorType
    confidence: float = Field(..., ge=0.0, le=1.0)
    signals: list[str] = Field(default_factory=list)


class RetryPlan(BaseModel):
    should_retry: bool
    retry_after_seconds: int | None = Field(default=None, ge=1)
    jitter_seconds: int = Field(default=0, ge=0)
    not_before: datetime | None = None
    backoff_strategy: BackoffStrategy = BackoffStrategy.none
    retry_scope: RetryScope
    attempt_number: int = Field(..., ge=1)
    max_retries: int = Field(..., ge=0)
    idempotency_key: str | None = None
    idempotency_fingerprint: str
    timeout_seconds: int = Field(..., ge=1)


class PayloadTransformation(BaseModel):
    changed: bool
    transformed_payload: dict[str, Any] | None = None
    changes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class RootCause(BaseModel):
    tool_name: str | None = None
    call_id: str | int | None = None
    status: str | None = None
    idempotent: bool | None = None
    confidence: float = Field(..., ge=0.0, le=1.0)
    evidence: list[str] = Field(default_factory=list)


class DependencyHealth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=256)
    status: DependencyStatus = DependencyStatus.unknown
    circuit_state: CircuitState = CircuitState.unknown
    retry_after_seconds: int | None = Field(default=None, ge=1)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime | None = None
    consecutive_failures: int = Field(default=0, ge=0)
    failure_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    reason: str | None = Field(default=None, max_length=500)
    metadata: dict[str, Any] = Field(default_factory=dict, max_length=100)


class PolicyCheck(BaseModel):
    name: str
    status: PolicyStatus
    message: str


class RecoveryCommand(BaseModel):
    command: str
    target: str | None = None
    reason: str
    payload: dict[str, Any] | None = None
    requires_server_side_resolution: bool = True
    requires_approval: bool = False
    requires_durable_idempotency: bool = False


class AuditSummary(BaseModel):
    input_fingerprint: str
    payload_fingerprint: str
    policy_version: str
    stored: bool = False


class TriageResponse(BaseModel):
    request_id: str
    trace_id: str | None = None
    decision: Decision
    classification: Classification
    severity: Severity
    confidence: float = Field(..., ge=0.0, le=1.0)
    safe_to_retry: bool
    retry_plan: RetryPlan
    transformation: PayloadTransformation
    root_cause: RootCause | None = None
    dependency_health: DependencyHealth | None = None
    reasons: list[str] = Field(default_factory=list)
    risk_flags: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    policy_checks: list[PolicyCheck] = Field(default_factory=list)
    recovery_commands: list[RecoveryCommand] = Field(default_factory=list)
    audit: AuditSummary
    generated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class BatchTriageResponse(BaseModel):
    items: list[TriageResponse]
