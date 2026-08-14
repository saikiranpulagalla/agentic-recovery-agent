"""Deterministic recovery policy for failed workflow events."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
import json
import math
import re
import secrets
import uuid
from typing import Any

from dlq_triage.models import (
    AuditSummary,
    BackoffStrategy,
    CircuitState,
    Classification,
    Decision,
    DependencyHealth,
    DependencyStatus,
    ErrorType,
    OperationType,
    PayloadTransformation,
    PolicyCheck,
    PolicyStatus,
    RecoveryCommand,
    RetryPlan,
    RetryScope,
    RootCause,
    Severity,
    ToolCall,
    TriageRequest,
    TriageResponse,
    validate_bounded_json,
)
from dlq_triage.reliability import (
    deterministic_jitter_seconds,
    stable_hmac_fingerprint,
    utc_not_before,
)
from dlq_triage.settings import Settings, get_settings


TRANSIENT_SIGNALS = (
    "timeout",
    "timed out",
    "rate limit",
    "rate_limit",
    "too many requests",
    "temporarily unavailable",
    "connection reset",
    "connection refused",
    "service unavailable",
    "gateway timeout",
    "deadlock",
    "lock timeout",
)

SCHEMA_SIGNALS = (
    "validationerror",
    "validation error",
    "schema",
    "type mismatch",
    "missing required",
    "invalid type",
)

RETRYABLE_HTTP_STATUSES = {"408", "425", "429", "500", "502", "503", "504"}

CASCADE_SIGNALS = (
    "cascade",
    "cascading",
    "pipeline failure",
    "downstream",
    "upstream",
    "missing input",
    "missing_input",
    "dependency failed",
)

CORRUPTION_SIGNALS = (
    "silent corruption",
    "checksum mismatch",
    "data corruption",
    "integrity violation",
    "invalid signature",
    "tampered",
    "duplicate side effect",
)

SUCCESS_STATUSES = {"success", "succeeded", "ok", "completed", "complete"}
FAILURE_STATUSES = {"failed", "failure", "error", "timeout", "timed_out", "exception"}
SUPPORTED_SCHEMA_TYPES = {
    "str",
    "string",
    "int",
    "integer",
    "float",
    "number",
    "bool",
    "boolean",
    "dict",
    "object",
    "list",
    "array",
}


class DLQTriageAgent:
    """Stateless recovery agent safe to reuse across API requests."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def recover(self, request: TriageRequest) -> TriageResponse:
        return self.triage(request)

    def triage(self, request: TriageRequest) -> TriageResponse:
        request_id = request.request_id or str(uuid.uuid4())
        classification = self._classify(request)
        input_fingerprint = self._input_fingerprint(request)
        payload_fingerprint = stable_hmac_fingerprint(
            request.payload,
            key=self._fingerprint_key(),
            prefix="payload",
        )
        idempotency_fingerprint = self._idempotency_fingerprint(
            request, payload_fingerprint
        )
        scheduled_retry_after, jitter_seconds, strategy = self._retry_schedule(
            request, payload_fingerprint
        )
        retry_after: int | None = scheduled_retry_after
        transformation = PayloadTransformation(changed=False)
        root_cause: RootCause | None = None
        risk_flags: list[str] = []
        reasons = list(classification.signals)
        next_actions: list[str] = []
        policy_checks: list[PolicyCheck] = []
        dependency_health = request.dependency_health

        max_retries_exceeded = request.retry_count >= self.settings.max_retries
        if max_retries_exceeded:
            risk_flags.append("max_retries_exceeded")
            reasons.append(
                f"retry_count {request.retry_count} reached max_retries {self.settings.max_retries}"
            )
            policy_checks.append(
                PolicyCheck(
                    name="retry_budget",
                    status=PolicyStatus.failed,
                    message="Retry budget is exhausted.",
                )
            )
        else:
            policy_checks.append(
                PolicyCheck(
                    name="retry_budget",
                    status=PolicyStatus.passed,
                    message="Retry budget is available.",
                )
            )

        decision = Decision.escalate
        retry_scope = RetryScope.manual_review
        safe_to_retry = False
        action_confidence = 0.55
        side_effect_risk = self._side_effect_risk(request)
        unknown_operation_in_deployed_mode = (
            self.settings.deployed
            and request.operation_type == OperationType.unknown
        )
        side_effect_without_idempotency = (
            side_effect_risk and not request.idempotency_key
        )
        partial_side_effects = self._partial_side_effects(request)
        ambiguous_non_idempotent_step = self._ambiguous_non_idempotent_step(request)
        compensation_candidate = self._compensation_candidate(request)

        if partial_side_effects:
            risk_flags.append("partial_side_effects_present")
            reasons.append(
                "a completed side-effecting step precedes a workflow failure"
            )
            next_actions.append(
                "Reconcile the incident against durable execution records before any replay."
            )
            policy_checks.append(
                PolicyCheck(
                    name="partial_side_effects",
                    status=PolicyStatus.failed,
                    message="Completed side effects prohibit automatic workflow replay.",
                )
            )

        if ambiguous_non_idempotent_step:
            risk_flags.append("ambiguous_non_idempotent_step")
            reasons.append(
                "a non-idempotent step failed without a durable commit checkpoint"
            )
            next_actions.append(
                "Reconcile the non-idempotent step before any replay."
            )
            policy_checks.append(
                PolicyCheck(
                    name="non_idempotent_step",
                    status=PolicyStatus.failed,
                    message="Ambiguous non-idempotent execution prohibits automatic replay.",
                )
            )

        if compensation_candidate:
            risk_flags.append("caller_supplied_compensation_ignored")
            reasons.append(
                "caller-supplied compensation metadata is not execution authority"
            )
            next_actions.append(
                "Use a server-owned saga registry and durable approval record for compensation."
            )
            policy_checks.append(
                PolicyCheck(
                    name="compensation",
                    status=PolicyStatus.failed,
                    message="Generic caller-supplied compensation is disabled by policy.",
                )
            )

        dependency_blocks_retry, dependency_retry_after = self._dependency_blocks_retry(
            dependency_health
        )
        if dependency_health is not None:
            if dependency_blocks_retry:
                risk_flags.append("dependency_not_ready")
                if dependency_health.circuit_state == CircuitState.open:
                    risk_flags.append("dependency_circuit_open")
                if dependency_health.circuit_state == CircuitState.unknown:
                    risk_flags.append("dependency_circuit_unknown")
                if dependency_health.circuit_state == CircuitState.half_open:
                    risk_flags.append("dependency_circuit_half_open")
                if dependency_health.status == DependencyStatus.unhealthy:
                    risk_flags.append("dependency_unhealthy")
                if dependency_health.status == DependencyStatus.unknown:
                    risk_flags.append("dependency_status_unknown")
                if dependency_health.status == DependencyStatus.degraded:
                    risk_flags.append("dependency_degraded")
                policy_checks.append(
                    PolicyCheck(
                        name="dependency_health",
                        status=PolicyStatus.failed,
                        message=f"Dependency {dependency_health.name} is not ready for replay.",
                    )
                )
            else:
                policy_checks.append(
                    PolicyCheck(
                        name="dependency_health",
                        status=PolicyStatus.passed,
                        message=f"Dependency {dependency_health.name} permits replay.",
                    )
                )

        if side_effect_without_idempotency:
            risk_flags.append("side_effect_without_idempotency_key")
            policy_checks.append(
                PolicyCheck(
                    name="idempotency",
                    status=PolicyStatus.failed,
                    message="Side-effecting operation has no caller-provided idempotency key.",
                )
            )

        if unknown_operation_in_deployed_mode:
            risk_flags.append("unknown_operation_type")
            policy_checks.append(
                PolicyCheck(
                    name="operation_type",
                    status=PolicyStatus.failed,
                    message="Deployed environments require an explicit operation type before replay.",
                )
            )
            next_actions.append(
                "Classify the operation as read or side-effecting before replay."
            )
        elif request.idempotency_key:
            policy_checks.append(
                PolicyCheck(
                    name="idempotency",
                    status=PolicyStatus.passed,
                    message="Caller provided an idempotency key.",
                )
            )
        else:
            policy_checks.append(
                PolicyCheck(
                    name="idempotency",
                    status=PolicyStatus.warning,
                    message="Operation has no idempotency key; only clearly safe retries may proceed.",
                )
            )

        if classification.error_type == ErrorType.silent_corruption:
            risk_flags.append("data_integrity_risk")
            reasons.append(
                "data integrity failures should not be retried automatically"
            )
            next_actions.append(
                "Escalate with original payload and trace for manual investigation."
            )
            policy_checks.append(
                PolicyCheck(
                    name="data_integrity",
                    status=PolicyStatus.failed,
                    message="Integrity-related failures require manual investigation.",
                )
            )

        elif classification.error_type == ErrorType.schema_mismatch:
            if not self.settings.schema_transforms_enabled:
                risk_flags.append("schema_transforms_disabled")
                reasons.append(
                    "schema transforms are disabled until an owned registry is configured"
                )
                next_actions.append(
                    "Escalate with the schema version and validator response for manual repair."
                )
                policy_checks.append(
                    PolicyCheck(
                        name="payload_transform",
                        status=PolicyStatus.failed,
                        message="Automatic schema transforms are disabled by deployment policy.",
                    )
                )
            else:
                transformation = self._transform_payload(request)
                risk_flags.extend(
                    f"schema:{warning}" for warning in transformation.warnings
                )
                if max_retries_exceeded:
                    next_actions.append("Escalate because retry budget is exhausted.")
                elif transformation.changed and not transformation.warnings:
                    decision = Decision.transform_and_retry
                    retry_scope = RetryScope.same_tool
                    safe_to_retry = True
                    action_confidence = 0.86
                    reasons.append(
                        "payload can be safely transformed to the expected schema"
                    )
                    next_actions.append(
                        "Retry the failed tool with transformed_payload."
                    )
                    policy_checks.append(
                        PolicyCheck(
                            name="payload_transform",
                            status=PolicyStatus.passed,
                            message="Payload can be safely transformed.",
                        )
                    )
                elif self._payload_matches_schema(
                    request.payload, request.expected_schema
                ):
                    decision = Decision.retry
                    retry_scope = RetryScope.same_tool
                    safe_to_retry = True
                    action_confidence = 0.68
                    reasons.append("payload already matches expected schema")
                    next_actions.append(
                        "Retry once and capture the validator response if it fails again."
                    )
                    policy_checks.append(
                        PolicyCheck(
                            name="payload_transform",
                            status=PolicyStatus.warning,
                            message="Payload already matches schema; validator may be stale or external.",
                        )
                    )
                else:
                    risk_flags.append("schema_transform_unavailable")
                    reasons.append("schema mismatch could not be repaired safely")
                    next_actions.append(
                        "Escalate with expected schema and payload sample."
                    )
                    policy_checks.append(
                        PolicyCheck(
                            name="payload_transform",
                            status=PolicyStatus.failed,
                            message="Payload could not be transformed safely.",
                        )
                    )

        elif classification.error_type == ErrorType.cascading:
            root_cause = self._find_root_cause(request)
            if root_cause is None:
                risk_flags.append("root_cause_unknown")
                reasons.append("tool trace did not expose a clear root cause")
                next_actions.append("Escalate with the full tool trace.")
                policy_checks.append(
                    PolicyCheck(
                        name="root_cause",
                        status=PolicyStatus.failed,
                        message="Root cause could not be isolated.",
                    )
                )
            elif max_retries_exceeded:
                next_actions.append("Escalate because retry budget is exhausted.")
            elif root_cause.idempotent is False and not request.idempotency_key:
                risk_flags.append("non_idempotent_root_without_idempotency_key")
                reasons.append(
                    "root cause tool is non-idempotent and no idempotency key was provided"
                )
                next_actions.append(
                    "Do not auto-retry. Reconcile side effects before replay."
                )
                policy_checks.append(
                    PolicyCheck(
                        name="root_cause",
                        status=PolicyStatus.warning,
                        message="Root cause found, but replay is unsafe without idempotency.",
                    )
                )
            elif root_cause.idempotent is None and not request.idempotency_key:
                risk_flags.append("unknown_idempotency")
                reasons.append("root cause idempotency is unknown")
                next_actions.append(
                    "Escalate or retry only after confirming idempotency."
                )
                policy_checks.append(
                    PolicyCheck(
                        name="root_cause",
                        status=PolicyStatus.warning,
                        message="Root cause found, but idempotency is unknown.",
                    )
                )
            else:
                decision = Decision.retry
                retry_scope = RetryScope.root_cause_tool
                safe_to_retry = True
                action_confidence = min(0.9, 0.72 + root_cause.confidence * 0.2)
                reasons.append("retry can be scoped to the root cause tool")
                next_actions.append(
                    f"Retry from {root_cause.tool_name or 'the root cause tool'} without replaying completed downstream work."
                )
                policy_checks.append(
                    PolicyCheck(
                        name="root_cause",
                        status=PolicyStatus.passed,
                        message="Root cause isolated and retry can be scoped.",
                    )
                )

        elif classification.error_type == ErrorType.transient:
            if max_retries_exceeded:
                next_actions.append("Escalate because retry budget is exhausted.")
            elif side_effect_risk and not request.idempotency_key:
                reasons.append(
                    "transient failure involves side effects without idempotency protection"
                )
                next_actions.append(
                    "Escalate or provide an idempotency key before replay."
                )
            else:
                decision = Decision.retry
                retry_scope = RetryScope.same_tool
                safe_to_retry = True
                action_confidence = 0.82
                reasons.append("failure appears transient")
                next_actions.append(f"Retry after {retry_after} seconds.")
                policy_checks.append(
                    PolicyCheck(
                        name="transient_retry",
                        status=PolicyStatus.passed,
                        message="Failure is retryable under the configured retry policy.",
                    )
                )

        else:
            risk_flags.append("ambiguous_error_type")
            reasons.append("failure type is ambiguous")
            next_actions.append(
                "Escalate with error message, payload sample, and trace."
            )

        if safe_to_retry and side_effect_without_idempotency:
            decision = Decision.escalate
            safe_to_retry = False
            action_confidence = min(action_confidence, 0.62)
            reasons.append("side-effecting operation lacks idempotency protection")
            next_actions.append(
                "Provide an idempotency key or reconcile side effects before replay."
            )

        if safe_to_retry and unknown_operation_in_deployed_mode:
            decision = Decision.escalate
            safe_to_retry = False
            action_confidence = min(action_confidence, 0.62)
            reasons.append("deployed replay requires an explicit operation type")

        if safe_to_retry and (
            partial_side_effects
            or ambiguous_non_idempotent_step
            or compensation_candidate
        ):
            decision = Decision.escalate
            safe_to_retry = False
            action_confidence = min(action_confidence, 0.62)
            reasons.append(
                "automatic replay is forbidden until the incident is durably reconciled"
            )

        if safe_to_retry and dependency_blocks_retry:
            decision = Decision.skip
            safe_to_retry = False
            retry_after = None
            jitter_seconds = 0
            strategy = BackoffStrategy.none
            retry_scope = RetryScope.none
            action_confidence = max(action_confidence, 0.76)
            reasons.append("dependency health says replay should be deferred")
            if dependency_retry_after is not None:
                next_actions.append(
                    f"Defer replay for {dependency_retry_after} seconds or until dependency health improves."
                )
            else:
                next_actions.append("Defer replay until dependency health improves.")

        if decision == Decision.escalate:
            safe_to_retry = False
            retry_after = None
            jitter_seconds = 0
            strategy = BackoffStrategy.none
            retry_scope = RetryScope.manual_review

        severity = self._severity(
            classification.error_type, risk_flags, request.retry_count
        )
        confidence = round(
            min(
                0.99,
                max(
                    0.0, (classification.confidence * 0.65) + (action_confidence * 0.35)
                ),
            ),
            3,
        )
        commands = self._recovery_commands(
            request=request,
            decision=decision,
            retry_scope=retry_scope,
            retry_after=retry_after,
            transformation=transformation,
            root_cause=root_cause,
            dependency_health=dependency_health,
            dependency_retry_after=dependency_retry_after,
        )

        return TriageResponse(
            request_id=request_id,
            trace_id=request.trace_id,
            decision=decision,
            classification=classification,
            severity=severity,
            confidence=confidence,
            safe_to_retry=safe_to_retry,
            retry_plan=RetryPlan(
                should_retry=safe_to_retry,
                retry_after_seconds=retry_after if safe_to_retry else None,
                jitter_seconds=jitter_seconds if safe_to_retry else 0,
                not_before=utc_not_before(retry_after)
                if safe_to_retry and retry_after
                else None,
                backoff_strategy=strategy,
                retry_scope=retry_scope,
                attempt_number=request.retry_count + 1,
                max_retries=self.settings.max_retries,
                idempotency_key=request.idempotency_key,
                idempotency_fingerprint=idempotency_fingerprint,
                timeout_seconds=self._timeout_seconds(request),
            ),
            transformation=transformation,
            root_cause=root_cause,
            dependency_health=dependency_health,
            reasons=_dedupe(reasons),
            risk_flags=_dedupe(risk_flags),
            next_actions=_dedupe(next_actions),
            policy_checks=_dedupe_policy_checks(policy_checks),
            recovery_commands=commands,
            audit=AuditSummary(
                input_fingerprint=input_fingerprint,
                payload_fingerprint=payload_fingerprint,
                policy_version=self.settings.version,
            ),
            generated_at=datetime.now(timezone.utc),
        )

    def _classify(self, request: TriageRequest) -> Classification:
        text = self._combined_text(request)
        trace_failures = [call for call in request.tool_trace if _is_failed_call(call)]

        corruption_hits = _keyword_hits(text, CORRUPTION_SIGNALS)
        if corruption_hits or request.error_type == ErrorType.silent_corruption:
            signals = corruption_hits
            if request.error_type == ErrorType.silent_corruption and not signals:
                signals = ["explicit error_type=silent_corruption"]
            elif (
                request.error_type and request.error_type != ErrorType.silent_corruption
            ):
                signals = [
                    *signals,
                    f"explicit error_type={request.error_type.value} overridden by integrity signal",
                ]
            return Classification(
                error_type=ErrorType.silent_corruption,
                confidence=0.88,
                signals=signals,
            )

        cascade_hits = _keyword_hits(text, CASCADE_SIGNALS)
        if len(request.tool_trace) > 1 and (
            cascade_hits
            or len(trace_failures) > 1
            or request.error_type == ErrorType.cascading
        ):
            signals = cascade_hits or ["multiple failed calls in tool_trace"]
            if request.error_type == ErrorType.cascading and not cascade_hits:
                signals.append(
                    "explicit error_type=cascading corroborated by tool_trace"
                )
            return Classification(
                error_type=ErrorType.cascading,
                confidence=0.82,
                signals=signals,
            )

        schema_hits = _keyword_hits(text, SCHEMA_SIGNALS)
        if schema_hits or (
            request.error_type == ErrorType.schema_mismatch and request.expected_schema
        ):
            signals = schema_hits or ["expected_schema provided"]
            if request.error_type == ErrorType.schema_mismatch and not schema_hits:
                signals.append("explicit error_type=schema_mismatch")
            return Classification(
                error_type=ErrorType.schema_mismatch,
                confidence=0.8,
                signals=signals,
            )

        transient_hits = _unnegated_keyword_hits(text, TRANSIENT_SIGNALS)
        retryable_status = re.search(
            rf"\b(?:http(?:/\d(?:\.\d)?)?\s+|status\s*[=:]?\s*)"
            rf"({'|'.join(sorted(RETRYABLE_HTTP_STATUSES))})\b",
            text,
        )
        retryable_trace = any(
            _is_retryable_trace_failure(call) for call in trace_failures
        )
        if transient_hits or retryable_status or retryable_trace:
            signals = transient_hits or ["retryable HTTP status code"]
            if retryable_trace and not transient_hits and not retryable_status:
                signals = ["retryable timeout in tool_trace"]
            if request.error_type == ErrorType.transient:
                signals.append(
                    "explicit error_type=transient corroborated by retry evidence"
                )
            return Classification(
                error_type=ErrorType.transient,
                confidence=0.78,
                signals=signals,
            )

        signals = ["no known triage signal matched"]
        if request.error_type and request.error_type != ErrorType.unknown:
            signals.append(
                f"explicit error_type={request.error_type.value} was not corroborated"
            )
        return Classification(
            error_type=ErrorType.unknown,
            confidence=0.35,
            signals=signals,
        )

    def _combined_text(self, request: TriageRequest) -> str:
        parts = [request.tool_name or "", request.error_message]
        for call in request.tool_trace:
            parts.extend([call.tool_name or "", call.status, call.error or ""])
        return " ".join(parts).lower()

    def _retry_after_seconds(self, request: TriageRequest) -> int:
        header_value = request.headers.get("retry-after")

        parsed = _parse_retry_after(header_value, self.settings.max_backoff_seconds)
        if parsed is not None:
            return parsed

        text = request.error_message.lower()
        patterns = (
            r"retry[_ -]?after[:=]?\s*(\d+)\s*(?:s|sec|secs|second|seconds)?",
            r"retry in\s*(\d+)\s*(?:s|sec|secs|second|seconds)?",
            r"after\s*(\d+)\s*(?:s|sec|secs|second|seconds)",
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                seconds = _parse_bounded_seconds(
                    match.group(1), self.settings.max_backoff_seconds
                )
                if seconds is not None:
                    return seconds

        exponential = self.settings.default_backoff_seconds * (
            2 ** min(request.retry_count, self.settings.max_retries)
        )
        return _clamp_seconds(exponential, self.settings.max_backoff_seconds)

    def _retry_schedule(
        self, request: TriageRequest, payload_fingerprint: str
    ) -> tuple[int, int, BackoffStrategy]:
        explicit_retry_after = self._explicit_retry_after_seconds(request)
        if explicit_retry_after is not None:
            return explicit_retry_after, 0, BackoffStrategy.retry_after

        base_delay = self._retry_after_seconds(request)
        stable_identity = request.request_id or request.trace_id
        seed = "|".join(
            [
                stable_identity or secrets.token_urlsafe(16),
                request.tenant_id or "",
                request.resource_id or "",
                request.source or "",
                request.tool_name or "",
                payload_fingerprint,
                str(request.retry_count),
            ]
        )
        jitter = deterministic_jitter_seconds(
            seed, base_delay, self.settings.retry_jitter_ratio
        )
        delay = _clamp_seconds(base_delay + jitter, self.settings.max_backoff_seconds)
        return delay, max(0, delay - base_delay), BackoffStrategy.exponential_jitter

    def _explicit_retry_after_seconds(self, request: TriageRequest) -> int | None:
        header_value = request.headers.get("retry-after")
        if header_value is not None:
            return _parse_retry_after(header_value, self.settings.max_backoff_seconds)

        text = request.error_message.lower()
        patterns = (
            r"retry[_ -]?after[:=]?\s*(\d+)\s*(?:s|sec|secs|second|seconds)?",
            r"retry in\s*(\d+)\s*(?:s|sec|secs|second|seconds)?",
        )
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                seconds = _parse_bounded_seconds(
                    match.group(1), self.settings.max_backoff_seconds
                )
                if seconds is not None:
                    return seconds
        return None

    def _timeout_seconds(self, request: TriageRequest) -> int:
        raw = request.metadata.get("timeout_seconds")
        if isinstance(raw, bool):
            return self.settings.default_timeout_seconds
        if isinstance(raw, int):
            return _clamp_seconds(raw, self.settings.max_timeout_seconds)
        if isinstance(raw, str) and raw.isdigit():
            seconds = _parse_bounded_seconds(raw, self.settings.max_timeout_seconds)
            if seconds is not None:
                return seconds
        return self.settings.default_timeout_seconds

    def _input_fingerprint(self, request: TriageRequest) -> str:
        public_shape = request.model_dump(mode="json", exclude={"payload"})
        public_shape["payload_fingerprint"] = stable_hmac_fingerprint(
            request.payload,
            key=self._fingerprint_key(),
            prefix="payload",
        )
        return stable_hmac_fingerprint(
            public_shape, key=self._fingerprint_key(), prefix="input"
        )

    def _idempotency_fingerprint(
        self, request: TriageRequest, payload_fingerprint: str
    ) -> str:
        if request.idempotency_key:
            return stable_hmac_fingerprint(
                {
                    "tenant_id": request.tenant_id,
                    "resource_id": request.resource_id,
                    "source": request.source,
                    "tool_name": request.tool_name,
                    "operation_type": request.operation_type.value,
                    "idempotency_key": request.idempotency_key,
                    "payload": payload_fingerprint,
                    "expected_schema": request.expected_schema,
                },
                key=self._fingerprint_key(),
                prefix="idem",
            )
        return stable_hmac_fingerprint(
            {
                "tenant_id": request.tenant_id,
                "resource_id": request.resource_id,
                "tool_name": request.tool_name,
                "operation_type": request.operation_type.value,
                "payload": payload_fingerprint,
            },
            key=self._fingerprint_key(),
            prefix="idem_suggested",
        )

    def _fingerprint_key(self) -> str | None:
        return self.settings.fingerprint_secret or self.settings.api_key

    def _side_effect_risk(self, request: TriageRequest) -> bool:
        if request.operation_type in {
            OperationType.create,
            OperationType.update,
            OperationType.delete,
            OperationType.upsert,
            OperationType.side_effect,
        }:
            return True

        if any(self._call_has_side_effect(call) for call in request.tool_trace):
            return True

        text = f"{request.tool_name or ''} {request.error_message}".lower()
        side_effect_terms = (
            "charge",
            "payment",
            "capture",
            "refund",
            "transfer",
            "email",
            "sms",
            "delete",
            "write",
            "create",
            "update",
            "ship",
            "fulfillment",
        )
        return any(term in text for term in side_effect_terms)

    def _dependency_blocks_retry(
        self, dependency_health: DependencyHealth | None
    ) -> tuple[bool, int | None]:
        if dependency_health is None:
            return False, None
        if (
            dependency_health.circuit_state == CircuitState.open
            or dependency_health.circuit_state
            in {CircuitState.half_open, CircuitState.unknown}
            or dependency_health.status
            in {
                DependencyStatus.unhealthy,
                DependencyStatus.degraded,
                DependencyStatus.unknown,
            }
        ):
            return True, dependency_health.retry_after_seconds
        return False, dependency_health.retry_after_seconds

    def _partial_side_effects(self, request: TriageRequest) -> bool:
        successful_side_effects = {
            str(call.call_id)
            for call in request.tool_trace
            if call.call_id is not None
            and _is_success_call(call)
            and self._call_has_side_effect(call)
        }
        if not successful_side_effects:
            return False

        calls_by_id = {
            str(call.call_id): call
            for call in request.tool_trace
            if call.call_id is not None
        }
        for call in request.tool_trace:
            if not _is_failed_call(call):
                continue
            parent_id = (
                str(call.parent_call_id)
                if call.parent_call_id is not None
                else None
            )
            while parent_id is not None:
                if parent_id in successful_side_effects:
                    return True
                parent = calls_by_id.get(parent_id)
                parent_id = (
                    str(parent.parent_call_id)
                    if parent is not None and parent.parent_call_id is not None
                    else None
                )

        # Unrelated branches cannot establish safe replay either: the plan has no
        # durable execution ledger that could prove the side effect was independent.
        return any(_is_failed_call(call) for call in request.tool_trace)

    def _ambiguous_non_idempotent_step(self, request: TriageRequest) -> bool:
        return any(
            call.idempotent is False and _is_failed_call(call)
            for call in request.tool_trace
        )

    def _call_has_side_effect(self, call: ToolCall) -> bool:
        if call.idempotent is False:
            return True
        name = (call.tool_name or "").lower()
        return any(
            token in name
            for token in (
                "charge",
                "payment",
                "capture",
                "refund",
                "transfer",
                "email",
                "sms",
                "ship",
                "write",
                "delete",
                "update",
                "create",
            )
        )

    def _compensation_candidate(self, request: TriageRequest) -> str | None:
        for key in ("compensation_tool", "compensating_tool", "compensation_command"):
            value = request.metadata.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    def _recovery_commands(
        self,
        *,
        request: TriageRequest,
        decision: Decision,
        retry_scope: RetryScope,
        retry_after: int | None,
        transformation: PayloadTransformation,
        root_cause: RootCause | None,
        dependency_health: DependencyHealth | None,
        dependency_retry_after: int | None,
    ) -> list[RecoveryCommand]:
        if decision == Decision.retry:
            target = (
                root_cause.tool_name or "current_event"
                if retry_scope == RetryScope.root_cause_tool and root_cause
                else request.tool_name or "current_event"
            )
            return [
                RecoveryCommand(
                    command="schedule_retry",
                    target=target,
                    reason="Retry is allowed by policy checks.",
                    requires_durable_idempotency=(
                        self._side_effect_risk(request)
                        or (root_cause is not None and root_cause.idempotent is False)
                    ),
                    payload={
                        "retry_after_seconds": retry_after,
                        "retry_scope": retry_scope.value,
                    },
                )
            ]

        if decision == Decision.transform_and_retry:
            return [
                RecoveryCommand(
                    command="transform_payload",
                    target=request.tool_name,
                    reason="Payload can be safely coerced to the expected schema.",
                    requires_approval=True,
                    payload=transformation.transformed_payload,
                ),
                RecoveryCommand(
                    command="schedule_retry",
                    target=request.tool_name,
                    reason="Retry transformed payload.",
                    requires_durable_idempotency=self._side_effect_risk(request),
                    payload={
                        "retry_after_seconds": retry_after,
                        "retry_scope": retry_scope.value,
                    },
                ),
            ]

        if decision == Decision.skip and dependency_health is not None:
            return [
                RecoveryCommand(
                    command="defer_retry",
                    target=dependency_health.name,
                    reason="Dependency health or circuit state blocks replay.",
                    payload={
                        "dependency_status": dependency_health.status.value,
                        "circuit_state": dependency_health.circuit_state.value,
                        "retry_after_seconds": dependency_retry_after,
                    },
                )
            ]

        return [
            RecoveryCommand(
                command="open_manual_review",
                target=request.tool_name,
                reason="Automatic replay is unsafe or ambiguous.",
                payload=None,
            )
        ]

    def _transform_payload(self, request: TriageRequest) -> PayloadTransformation:
        schema = request.expected_schema or self._schema_from_error_message(
            request.error_message
        )
        if not schema:
            return PayloadTransformation(
                changed=False,
                warnings=["missing_expected_schema"],
            )

        transformed = deepcopy(request.payload)
        changes: list[str] = []
        warnings: list[str] = []

        for field_name, expected_type in schema.items():
            if expected_type not in SUPPORTED_SCHEMA_TYPES:
                warnings.append(f"unsupported_type:{field_name}:{expected_type}")
                continue
            if field_name not in transformed:
                warnings.append(f"missing_field:{field_name}")
                continue
            original = transformed[field_name]
            converted, changed, warning = _convert_value(original, expected_type)
            if warning:
                warnings.append(f"{field_name}:{warning}")
                continue
            if changed:
                transformed[field_name] = converted
                changes.append(
                    f"{field_name}:{type(original).__name__}->{type(converted).__name__}"
                )

        if changes:
            try:
                validate_bounded_json(
                    transformed,
                    field_name="Transformed payload",
                    maximum_bytes=524_288,
                    maximum_depth=8,
                )
            except ValueError:
                return PayloadTransformation(
                    changed=False,
                    warnings=[*warnings, "transformed_payload_limits"],
                )

        return PayloadTransformation(
            changed=bool(changes),
            transformed_payload=transformed if changes else None,
            changes=changes,
            warnings=warnings,
        )

    def _schema_from_error_message(self, error_message: str) -> dict[str, str]:
        schema: dict[str, str] = {}
        patterns = (
            r"field ['\"]?([A-Za-z0-9_]+)['\"]? expected ([A-Za-z]+), got ([A-Za-z]+)",
            r"([A-Za-z0-9_]+) expected ([A-Za-z]+)",
        )
        for pattern in patterns:
            for match in re.finditer(pattern, error_message, flags=re.IGNORECASE):
                field = match.group(1)
                expected_type = match.group(2).lower()
                if expected_type in SUPPORTED_SCHEMA_TYPES:
                    schema[field] = expected_type
        return schema

    def _payload_matches_schema(
        self, payload: dict[str, Any], schema: dict[str, str]
    ) -> bool:
        if not schema:
            return False
        for field_name, expected_type in schema.items():
            if field_name not in payload:
                return False
            if not _value_matches_type(payload[field_name], expected_type):
                return False
        return True

    def _find_root_cause(self, request: TriageRequest) -> RootCause | None:
        if not request.tool_trace:
            if request.tool_name:
                return RootCause(
                    tool_name=request.tool_name,
                    status="unknown",
                    idempotent=None,
                    confidence=0.35,
                    evidence=["no tool_trace provided; falling back to tool_name"],
                )
            return None

        calls_by_id = {
            str(call.call_id): call for call in request.tool_trace if call.call_id is not None
        }
        failed_roots: dict[str, ToolCall] = {}
        for call in request.tool_trace:
            if not _is_failed_call(call):
                continue
            root = _failed_root_call(call, calls_by_id)
            if root is None or root.call_id is None:
                return None
            failed_roots[str(root.call_id)] = root

        if len(failed_roots) != 1:
            return None
        return _root_cause_from_call(next(iter(failed_roots.values())))

    def _severity(
        self, error_type: ErrorType, risk_flags: list[str], retry_count: int
    ) -> Severity:
        if (
            error_type == ErrorType.silent_corruption
            or "data_integrity_risk" in risk_flags
        ):
            return Severity.critical
        if any(
            flag in risk_flags
            for flag in (
                "non_idempotent_root_without_idempotency_key",
                "max_retries_exceeded",
                "side_effect_without_idempotency_key",
                "unknown_operation_type",
                "partial_side_effects_present",
                "ambiguous_non_idempotent_step",
                "caller_supplied_compensation_ignored",
            )
        ):
            return Severity.high
        if error_type == ErrorType.cascading:
            return Severity.high
        if retry_count >= max(2, self.settings.max_retries - 1):
            return Severity.medium
        if error_type == ErrorType.transient:
            return Severity.low
        return Severity.medium


def _keyword_hits(text: str, keywords: tuple[str, ...]) -> list[str]:
    return [f"matched:{keyword}" for keyword in keywords if keyword in text]


def _unnegated_keyword_hits(text: str, keywords: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    for keyword in keywords:
        for match in re.finditer(re.escape(keyword), text):
            prefix = text[max(0, match.start() - 32) : match.start()]
            if re.search(r"\b(?:no|not|without)\s+(?:an?\s+)?$", prefix):
                continue
            hits.append(f"matched:{keyword}")
            break
    return hits


def _is_failed_call(call: ToolCall) -> bool:
    status = (call.status or "").lower()
    if status in SUCCESS_STATUSES:
        return False
    return status in FAILURE_STATUSES or bool(call.error)


def _is_success_call(call: ToolCall) -> bool:
    return (call.status or "").lower() in SUCCESS_STATUSES


def _is_retryable_trace_failure(call: ToolCall) -> bool:
    status = (call.status or "").lower()
    if status in {"timeout", "timed_out"}:
        return True
    error = (call.error or "").lower()
    return bool(_keyword_hits(error, TRANSIENT_SIGNALS)) or bool(
        re.search(rf"\b({'|'.join(sorted(RETRYABLE_HTTP_STATUSES))})\b", error)
    )


def _failed_root_call(
    call: ToolCall, calls_by_id: dict[str, ToolCall]
) -> ToolCall | None:
    current = call
    visited: set[str] = set()

    while current.parent_call_id is not None:
        parent_id = str(current.parent_call_id)
        if parent_id in visited:
            return None
        visited.add(parent_id)
        parent = calls_by_id.get(parent_id)
        if parent is None:
            return None
        if not _is_failed_call(parent):
            break
        current = parent
    return current


def _root_cause_from_call(
    call: ToolCall, extra_evidence: list[str] | None = None
) -> RootCause:
    evidence = [f"first non-success call status={call.status}"]
    if call.error:
        evidence.append("tool call error was redacted")
    if extra_evidence:
        evidence.extend(extra_evidence)
    confidence = 0.82 if (call.status or "").lower() in FAILURE_STATUSES else 0.65
    return RootCause(
        tool_name=call.tool_name,
        call_id=call.call_id,
        status=call.status,
        idempotent=call.idempotent,
        confidence=confidence,
        evidence=evidence,
    )


def _parse_retry_after(value: str | None, max_backoff_seconds: int) -> int | None:
    if value is None or value.strip() == "":
        return None
    raw = value.strip()
    if raw.isdigit():
        return _parse_bounded_seconds(raw, max_backoff_seconds)
    try:
        retry_at = parsedate_to_datetime(raw)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        seconds = math.ceil((retry_at - datetime.now(timezone.utc)).total_seconds())
        return _clamp_seconds(seconds, max_backoff_seconds)
    except (TypeError, ValueError):
        return None


def _clamp_seconds(value: int | float, max_backoff_seconds: int) -> int:
    return max(1, min(max_backoff_seconds, int(value)))


def _parse_bounded_seconds(value: str, maximum: int) -> int | None:
    normalized = value.strip()
    if not normalized.isdigit() or len(normalized) > 18:
        return None
    try:
        return _clamp_seconds(int(normalized), maximum)
    except ValueError:
        return None


def _convert_value(value: Any, expected_type: str) -> tuple[Any, bool, str | None]:
    expected = expected_type.lower()
    if _value_matches_type(value, expected):
        return value, False, None

    if expected in {"str", "string"}:
        return value, False, "unsafe_string_conversion"

    if expected in {"int", "integer"}:
        if isinstance(value, bool):
            return value, False, "bool_is_not_int"
        if isinstance(value, float) and value.is_integer():
            return int(value), True, None
        if isinstance(value, str) and re.fullmatch(r"[-+]?\d+", value.strip()):
            normalized = value.strip()
            digits = normalized.lstrip("+-")
            if len(digits) > 18:
                return value, False, "unsafe_int_conversion"
            try:
                return int(normalized), True, None
            except ValueError:
                return value, False, "unsafe_int_conversion"
        return value, False, "unsafe_int_conversion"

    if expected in {"float", "number"}:
        if isinstance(value, bool):
            return value, False, "bool_is_not_number"
        if isinstance(value, int):
            if abs(value) > (2**53 - 1):
                return value, False, "unsafe_float_conversion"
            return float(value), True, None
        if isinstance(value, float) and math.isfinite(value):
            return value, False, None
        if isinstance(value, str):
            try:
                decimal_value = Decimal(value.strip())
                converted = float(decimal_value)
            except (InvalidOperation, ValueError, OverflowError):
                return value, False, "unsafe_float_conversion"
            if math.isfinite(converted) and Decimal(str(converted)) == decimal_value:
                return converted, True, None
        return value, False, "unsafe_float_conversion"

    if expected in {"bool", "boolean"}:
        if isinstance(value, str) and value.strip().lower() in {
            "true",
            "false",
            "1",
            "0",
        }:
            return value.strip().lower() in {"true", "1"}, True, None
        return value, False, "unsafe_bool_conversion"

    if expected in {"dict", "object", "list", "array"} and isinstance(value, str):
        try:
            parsed = json.loads(value, parse_constant=_reject_json_constant)
            validate_bounded_json(
                parsed,
                field_name="Decoded JSON value",
                maximum_bytes=524_288,
                maximum_depth=8,
            )
        except (json.JSONDecodeError, ValueError):
            return value, False, f"unsafe_{expected}_conversion"
        if _value_matches_type(parsed, expected):
            return parsed, True, None
        return value, False, f"unsafe_{expected}_conversion"

    return value, False, f"unsupported_type:{expected}"


def _value_matches_type(value: Any, expected_type: str) -> bool:
    expected = expected_type.lower()
    if expected in {"str", "string"}:
        return isinstance(value, str)
    if expected in {"int", "integer"}:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected in {"float", "number"}:
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            return True
        return isinstance(value, float) and math.isfinite(value)
    if expected in {"bool", "boolean"}:
        return isinstance(value, bool)
    if expected in {"dict", "object"}:
        return isinstance(value, dict)
    if expected in {"list", "array"}:
        return isinstance(value, list)
    return False


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _dedupe_policy_checks(items: list[PolicyCheck]) -> list[PolicyCheck]:
    seen: set[tuple[str, str, str]] = set()
    result: list[PolicyCheck] = []
    for item in items:
        key = (item.name, item.status.value, item.message)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result
