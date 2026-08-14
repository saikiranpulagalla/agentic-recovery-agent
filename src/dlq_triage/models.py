"""Pydantic models for the production DLQ triage API."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


IDEMPOTENCY_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,255}\Z")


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


class Severity(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class RetryScope(str, Enum):
    none = "none"
    same_tool = "same_tool"
    root_cause_tool = "root_cause_tool"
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

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    call_id: str | int | None = None
    parent_call_id: str | int | None = None
    tool_name: str | None = Field(default=None, alias="tool", max_length=256)
    status: str = Field(default="unknown", max_length=64)
    error: str | None = Field(default=None, max_length=20_000)
    idempotent: bool | None = None
    input: dict[str, Any] | None = None
    output: Any | None = None
    metadata: dict[str, Any] = Field(default_factory=dict, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def normalize_tool_name(cls, data: Any) -> Any:
        if (
            isinstance(data, dict)
            and "tool" not in data
            and "tool_name" not in data
        ):
            for alias in ("name", "service"):
                if alias in data:
                    data = dict(data)
                    data["tool"] = data.pop(alias)
                    break
        return data

    @field_validator("call_id", "parent_call_id")
    @classmethod
    def bound_call_identifier(cls, value: str | int | None) -> str | int | None:
        if isinstance(value, bool):
            raise ValueError("Tool call identifiers must be strings or integers.")
        if isinstance(value, str) and len(value) > 128:
            raise ValueError("Tool call identifiers must not exceed 128 characters.")
        if isinstance(value, str):
            normalized = value.strip()
            if not normalized:
                raise ValueError("Tool call identifiers must not be empty.")
            return normalized
        return value

    @field_validator("input", "metadata")
    @classmethod
    def bound_trace_objects(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None:
            validate_bounded_json(
                value,
                field_name="Tool trace object",
                maximum_bytes=16_384,
                maximum_depth=5,
            )
        return value

    @field_validator("output")
    @classmethod
    def bound_trace_output(cls, value: Any) -> Any:
        if value is not None:
            validate_bounded_json(
                value,
                field_name="Tool trace output",
                maximum_bytes=16_384,
                maximum_depth=5,
            )
        return value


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

    @field_validator("idempotency_key")
    @classmethod
    def normalize_idempotency_key(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not IDEMPOTENCY_KEY_PATTERN.fullmatch(normalized):
            raise ValueError(
                "Idempotency keys must be 8-256 ASCII characters using letters, "
                "numbers, '.', '_', ':', or '-'."
            )
        return normalized

    @field_validator("headers")
    @classmethod
    def normalize_headers(cls, value: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for name, header_value in value.items():
            canonical_name = name.strip().lower()
            if not canonical_name or len(canonical_name) > 128:
                raise ValueError("Header names must be between 1 and 128 characters.")
            if any(ord(character) < 33 or ord(character) > 126 for character in canonical_name):
                raise ValueError("Header names must use visible ASCII characters.")
            if canonical_name in normalized:
                raise ValueError("Duplicate header names are not allowed.")
            canonical_value = header_value.strip()
            if len(canonical_value) > 8_192:
                raise ValueError("Header values must not exceed 8 KiB.")
            normalized[canonical_name] = canonical_value
        return normalized

    @field_validator("payload")
    @classmethod
    def bound_payload(cls, value: dict[str, Any]) -> dict[str, Any]:
        validate_bounded_json(
            value,
            field_name="Payload",
            maximum_bytes=524_288,
            maximum_depth=8,
        )
        return value

    @field_validator("metadata")
    @classmethod
    def bound_metadata(cls, value: dict[str, Any]) -> dict[str, Any]:
        validate_bounded_json(
            value,
            field_name="Metadata",
            maximum_bytes=16_384,
            maximum_depth=5,
        )
        return value

    @model_validator(mode="after")
    def validate_tool_trace_graph(self) -> "TriageRequest":
        if not self.tool_trace:
            return self

        calls_by_id: dict[str, ToolCall] = {}
        for call in self.tool_trace:
            if call.call_id is None:
                raise ValueError("Every tool-trace entry must include a call_id.")
            identifier = str(call.call_id)
            if identifier in calls_by_id:
                raise ValueError("Tool-trace call_id values must be unique.")
            calls_by_id[identifier] = call

        parents: dict[str, str | None] = {}
        for identifier, call in calls_by_id.items():
            parent = (
                str(call.parent_call_id)
                if call.parent_call_id is not None
                else None
            )
            if parent == identifier:
                raise ValueError("Tool-trace calls cannot be their own parent.")
            if parent is not None and parent not in calls_by_id:
                raise ValueError("Tool-trace parent_call_id must reference an existing call.")
            parents[identifier] = parent

        for identifier in parents:
            visited: set[str] = set()
            current: str | None = identifier
            while current is not None:
                if current in visited:
                    raise ValueError("Tool-trace parent relationships must be acyclic.")
                visited.add(current)
                current = parents[current]
        return self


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

    @field_validator("metadata")
    @classmethod
    def bound_metadata_size(cls, value: dict[str, Any]) -> dict[str, Any]:
        validate_bounded_json(
            value,
            field_name="Dependency metadata",
            maximum_bytes=16_384,
            maximum_depth=5,
        )
        return value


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


def validate_bounded_json(
    value: Any,
    *,
    field_name: str,
    maximum_bytes: int,
    maximum_depth: int,
) -> None:
    if _json_depth(value) > maximum_depth:
        raise ValueError(
            f"{field_name} must not exceed {maximum_depth} nested levels."
        )
    try:
        encoded = json.dumps(
            value, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"{field_name} must be JSON-serializable.") from exc
    if len(encoded) > maximum_bytes:
        raise ValueError(f"{field_name} must not exceed {maximum_bytes // 1024} KiB.")


def _json_depth(value: Any) -> int:
    maximum = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    seen_containers: set[int] = set()
    while stack:
        item, depth = stack.pop()
        if not isinstance(item, (dict, list)):
            continue
        identifier = id(item)
        if identifier in seen_containers:
            raise ValueError("JSON structures must not contain circular references.")
        seen_containers.add(identifier)
        child_depth = depth + 1
        maximum = max(maximum, child_depth)
        children = item.values() if isinstance(item, dict) else item
        stack.extend((child, child_depth) for child in children)
    return maximum
