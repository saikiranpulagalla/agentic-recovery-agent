from dataclasses import replace

import pytest

import dlq_triage.agent as agent_module
from dlq_triage.agent import DLQTriageAgent
from dlq_triage.models import Decision, ErrorType, TriageRequest
from dlq_triage.settings import Settings


def make_agent(max_retries: int = 3) -> DLQTriageAgent:
    settings = Settings(
        service_name="test",
        version="2.0.0",
        environment="test",
        api_key=None,
        control_plane_api_key=None,
        fingerprint_secret="test-fingerprint-secret",
        allowed_origins=(),
        max_retries=max_retries,
        default_backoff_seconds=30,
        max_backoff_seconds=900,
        retry_jitter_ratio=0.2,
        default_timeout_seconds=30,
        max_timeout_seconds=3600,
        max_request_bytes=1_048_576,
        rate_limit_per_minute=120,
        audit_enabled=True,
        audit_max_records=100,
        otel_enabled=False,
        schema_transforms_enabled=True,
        dependency_status_ttl_seconds=300,
        dependency_max_ttl_seconds=3600,
        dependency_max_records=1000,
        rate_limit_max_identifiers=1000,
        trusted_proxy_cidrs=(),
        host="127.0.0.1",
        port=8000,
    )
    return DLQTriageAgent(settings)


def test_transient_rate_limit_retries_with_retry_after():
    response = make_agent().triage(
        TriageRequest(
            request_id="evt_1",
            tool_name="stripe_charge_api",
            error_message="HTTPError 429: Too Many Requests, retry_after: 32s",
            retry_count=1,
            idempotency_key="stripe_evt_1_v1",
            payload={"amount": 150.0},
        )
    )

    assert response.decision == Decision.retry
    assert response.classification.error_type == ErrorType.transient
    assert response.retry_plan.retry_after_seconds == 32
    assert response.retry_plan.backoff_strategy == "retry_after"
    assert response.retry_plan.idempotency_fingerprint.startswith("idem_")
    assert response.safe_to_retry is True
    assert response.recovery_commands[0].command == "schedule_retry"


def test_schema_mismatch_transforms_safe_payload_types():
    response = make_agent().triage(
        TriageRequest(
            request_id="evt_2",
            tool_name="payment_processor",
            error_message="ValidationError: field amount expected float, got str",
            retry_count=0,
            idempotency_key="payment_evt_2_v1",
            payload={"amount": "150.00", "currency": "USD"},
            expected_schema={"amount": "float", "currency": "str"},
        )
    )

    assert response.decision == Decision.transform_and_retry
    assert response.transformation.transformed_payload == {
        "amount": 150.0,
        "currency": "USD",
    }
    assert response.retry_plan.retry_scope == "same_tool"
    assert any(check.name == "payload_transform" for check in response.policy_checks)


def test_schema_mismatch_escalates_when_conversion_is_unsafe():
    response = make_agent().triage(
        TriageRequest(
            error_message="ValidationError: field amount expected float, got str",
            payload={"amount": "not-a-number"},
            expected_schema={"amount": "float"},
        )
    )

    assert response.decision == Decision.escalate
    assert "schema_transform_unavailable" in response.risk_flags


def test_schema_transform_does_not_bypass_idempotency_for_side_effects():
    response = make_agent().triage(
        TriageRequest(
            tool_name="payment_processor",
            operation_type="create",
            error_message="ValidationError: field amount expected float, got str",
            payload={"amount": "150.00"},
            expected_schema={"amount": "float"},
        )
    )

    assert response.decision == Decision.escalate
    assert response.safe_to_retry is False
    assert "side_effect_without_idempotency_key" in response.risk_flags
    assert response.transformation.changed is True


def test_cascade_retry_does_not_bypass_idempotency_for_side_effects():
    response = make_agent().triage(
        TriageRequest(
            operation_type="create",
            error_message="Pipeline failure: downstream failed due to missing input",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "write_order",
                    "status": "failed",
                    "idempotent": True,
                },
                {
                    "call_id": 2,
                    "tool": "notify_customer",
                    "status": "failed",
                    "error": "missing_input: order_id",
                    "idempotent": True,
                },
            ],
        )
    )

    assert response.decision == Decision.escalate
    assert response.safe_to_retry is False
    assert "side_effect_without_idempotency_key" in response.risk_flags


def test_cascade_escalates_ambiguous_non_idempotent_root_even_with_key():
    response = make_agent().triage(
        TriageRequest(
            request_id="evt_3",
            tool_name="order_fulfillment_pipeline",
            error_message="Pipeline failure: downstream shipping failed due to payment timeout",
            retry_count=1,
            idempotency_key="ord_123_payment_v1",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "inventory_check",
                    "status": "success",
                    "idempotent": True,
                },
                {
                    "call_id": 2,
                    "tool": "payment_capture",
                    "status": "timeout",
                    "idempotent": False,
                },
                {
                    "call_id": 3,
                    "tool": "shipping_label",
                    "status": "failed",
                    "error": "missing_input: payment_id",
                    "idempotent": True,
                    "parent_call_id": 2,
                },
            ],
        )
    )

    assert response.decision == Decision.escalate
    assert "ambiguous_non_idempotent_step" in response.risk_flags
    assert response.root_cause is not None
    assert response.root_cause.tool_name == "payment_capture"
    assert response.retry_plan.retry_scope == "manual_review"


def test_cascade_escalates_non_idempotent_root_without_key():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failure: payment timed out and downstream failed",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "payment_capture",
                    "status": "timeout",
                    "idempotent": False,
                },
                {
                    "call_id": 2,
                    "tool": "shipping_label",
                    "status": "failed",
                    "error": "missing_input",
                    "parent_call_id": 1,
                },
            ],
        )
    )

    assert response.decision == Decision.escalate
    assert "non_idempotent_root_without_idempotency_key" in response.risk_flags


def test_cascade_missing_input_looks_upstream_for_root_cause():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failure: downstream failed due to missing input",
            idempotency_key="sync_123",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "customer_lookup",
                    "status": "success",
                    "output": None,
                    "idempotent": True,
                },
                {
                    "call_id": 2,
                    "tool": "crm_update",
                    "status": "failed",
                    "error": "missing_input: customer_id",
                    "idempotent": True,
                },
            ],
        )
    )

    assert response.decision == Decision.retry
    assert response.root_cause is not None
    assert response.root_cause.tool_name == "crm_update"


def test_cascade_uses_nearest_explicit_failed_parent():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failure: downstream failed due to missing input",
            idempotency_key="sync_125",
            tool_trace=[
                {"call_id": 1, "tool": "lookup", "status": "success"},
                {
                    "call_id": 2,
                    "parent_call_id": 1,
                    "tool": "transform",
                    "status": "failed",
                    "error": "timeout",
                    "idempotent": True,
                },
                {
                    "call_id": 3,
                    "parent_call_id": 2,
                    "tool": "publish",
                    "status": "failed",
                    "error": "missing_input: transformed_value",
                    "idempotent": True,
                },
            ],
        )
    )

    assert response.root_cause is not None
    assert response.root_cause.tool_name == "transform"


def test_root_cause_evidence_redacts_raw_tool_error():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failure: downstream failed",
            idempotency_key="sync_124",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "worker",
                    "status": "failed",
                    "error": "credential=do-not-return-this",
                    "idempotent": True,
                },
                {
                    "call_id": 2,
                    "parent_call_id": 1,
                    "tool": "downstream",
                    "status": "failed",
                    "error": "dependency",
                },
            ],
        )
    )

    assert response.root_cause is not None
    assert "credential=do-not-return-this" not in response.root_cause.evidence
    assert "tool call error was redacted" in response.root_cause.evidence


def test_max_retries_always_escalates():
    response = make_agent(max_retries=2).triage(
        TriageRequest(
            error_message="HTTP 503 service unavailable",
            retry_count=2,
        )
    )

    assert response.decision == Decision.escalate
    assert "max_retries_exceeded" in response.risk_flags


def test_side_effecting_transient_without_idempotency_escalates():
    response = make_agent().triage(
        TriageRequest(
            tool_name="payment_capture",
            operation_type="side_effect",
            error_message="HTTP 504 gateway timeout",
            retry_count=0,
        )
    )

    assert response.decision == Decision.escalate
    assert "side_effect_without_idempotency_key" in response.risk_flags
    assert response.recovery_commands[0].command == "open_manual_review"
    assert response.severity == "high"


def test_deployed_mode_requires_explicit_operation_type_before_retry():
    agent = make_agent()
    agent.settings = replace(agent.settings, environment="production")
    response = agent.triage(TriageRequest(error_message="HTTP 503 service unavailable"))

    assert response.decision == Decision.escalate
    assert "unknown_operation_type" in response.risk_flags


def test_exponential_jitter_is_deterministic_without_retry_after():
    request = TriageRequest(
        request_id="evt_jitter",
        error_message="HTTP 503 service unavailable",
        retry_count=1,
    )
    first = make_agent().triage(request)
    second = make_agent().triage(request)

    assert first.retry_plan.backoff_strategy == "exponential_jitter"
    assert first.retry_plan.retry_after_seconds == second.retry_plan.retry_after_seconds
    assert first.retry_plan.jitter_seconds == second.retry_plan.jitter_seconds


def test_exponential_jitter_uses_entropy_without_correlation_identity(monkeypatch):
    request = TriageRequest(
        tool_name="worker",
        error_message="HTTP 503 service unavailable",
        payload={"event": "same"},
        retry_count=1,
    )

    issued_seeds: list[str] = []

    def token_urlsafe(_: int) -> str:
        token = f"random-seed-{len(issued_seeds)}"
        issued_seeds.append(token)
        return token

    monkeypatch.setattr(agent_module.secrets, "token_urlsafe", token_urlsafe)

    first = make_agent().triage(request)
    second = make_agent().triage(request)

    assert first.request_id != second.request_id
    assert first.retry_plan.backoff_strategy == "exponential_jitter"
    assert issued_seeds == ["random-seed-0", "random-seed-1"]


def test_oversized_retry_values_fall_back_without_raising():
    response = make_agent().triage(
        TriageRequest(
            error_message=f"HTTP 429 retry_after: {'9' * 5000}s",
            metadata={"timeout_seconds": "9" * 5000},
        )
    )

    assert response.decision == Decision.retry
    assert response.retry_plan.retry_after_seconds is not None
    assert response.retry_plan.timeout_seconds == 30


def test_silent_corruption_escalates():
    response = make_agent().triage(
        TriageRequest(
            error_message="Checksum mismatch detected while replaying event",
            payload={"id": "evt_bad"},
        )
    )

    assert response.decision == Decision.escalate
    assert response.classification.error_type == ErrorType.silent_corruption
    assert "data_integrity_risk" in response.risk_flags


def test_integrity_signal_overrides_explicit_transient_type():
    response = make_agent().triage(
        TriageRequest(
            error_type="transient",
            error_message="Checksum mismatch detected while replaying event",
            payload={"id": "evt_bad"},
        )
    )

    assert response.decision == Decision.escalate
    assert response.classification.error_type == ErrorType.silent_corruption
    assert any("overridden" in signal for signal in response.classification.signals)


def test_integrity_failure_never_returns_compensation():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failed after payment capture",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "payment_capture",
                    "status": "success",
                    "idempotent": False,
                },
                {
                    "call_id": 2,
                    "tool": "ledger_write",
                    "status": "failed",
                    "error": "integrity violation",
                },
            ],
            metadata={
                "compensation_tool": "refund_payment",
                "compensation_payload": {"payment_id": "pay_123"},
            },
            idempotency_key="payment_evt_1",
        )
    )

    assert response.decision == Decision.escalate
    assert "partial_side_effects_present" in response.risk_flags
    assert response.recovery_commands[0].command == "open_manual_review"


def test_caller_compensation_metadata_is_not_an_execution_command():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failed after payment capture",
            idempotency_key="payment_evt_2",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "payment_capture",
                    "status": "success",
                    "idempotent": False,
                },
                {
                    "call_id": 2,
                    "tool": "ledger_write",
                    "status": "failed",
                    "error": "service unavailable",
                },
            ],
            metadata={
                "compensation_tool": "refund_payment",
                "compensation_payload": {"payment_id": "pay_123"},
            },
        )
    )

    assert response.decision == Decision.escalate
    assert "caller_supplied_compensation_ignored" in response.risk_flags
    assert response.recovery_commands[0].command == "open_manual_review"


def test_compensation_metadata_vetoes_an_otherwise_retryable_incident():
    response = make_agent().triage(
        TriageRequest(
            error_message="HTTP 503 service unavailable",
            metadata={"compensation_command": "refund_payment"},
        )
    )

    assert response.decision == Decision.escalate
    assert response.safe_to_retry is False
    assert "caller_supplied_compensation_ignored" in response.risk_flags


def test_any_caller_compensation_target_escalates():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failed after payment capture",
            idempotency_key="payment_evt_3",
            tool_trace=[
                {
                    "call_id": 1,
                    "tool": "payment_capture",
                    "status": "success",
                    "idempotent": False,
                },
                {
                    "call_id": 2,
                    "parent_call_id": 1,
                    "tool": "ledger_write",
                    "status": "failed",
                    "error": "HTTP 503",
                },
            ],
            metadata={"compensation_tool": "attacker_controlled_tool"},
        )
    )

    assert response.decision == Decision.escalate
    assert "caller_supplied_compensation_ignored" in response.risk_flags


def test_open_dependency_circuit_defers_retry():
    response = make_agent().triage(
        TriageRequest(
            request_id="evt_circuit",
            tool_name="inventory_api",
            error_message="HTTP 503 Service Unavailable",
            retry_count=0,
            dependency_health={
                "name": "inventory_api",
                "status": "unhealthy",
                "circuit_state": "open",
                "retry_after_seconds": 120,
                "reason": "provider outage",
            },
        )
    )

    assert response.decision == Decision.skip
    assert response.safe_to_retry is False
    assert response.dependency_health is not None
    assert "dependency_circuit_open" in response.risk_flags
    assert response.recovery_commands[0].command == "defer_retry"
    assert response.recovery_commands[0].payload["retry_after_seconds"] == 120


def test_unknown_dependency_state_defers_retry():
    response = make_agent().triage(
        TriageRequest(
            error_message="HTTP 503 Service Unavailable",
            dependency_health={
                "name": "inventory_api",
                "status": "unknown",
                "circuit_state": "unknown",
            },
        )
    )

    assert response.decision == Decision.skip
    assert "dependency_status_unknown" in response.risk_flags
    assert "dependency_circuit_unknown" in response.risk_flags
    assert any(
        check.name == "dependency_health" and check.status == "failed"
        for check in response.policy_checks
    )


def test_object_to_string_transform_is_rejected():
    response = make_agent().triage(
        TriageRequest(
            error_message="ValidationError: field metadata expected string, got object",
            payload={"metadata": {"privileged": True}},
            expected_schema={"metadata": "string"},
            idempotency_key="schema_evt_1",
        )
    )

    assert response.decision == Decision.escalate
    assert "schema:metadata:unsafe_string_conversion" in response.risk_flags


def test_schema_transforms_are_disabled_by_default_policy():
    agent = make_agent()
    agent.settings = replace(agent.settings, schema_transforms_enabled=False)
    response = agent.triage(
        TriageRequest(
            error_message="ValidationError: field amount expected float, got str",
            payload={"amount": "150.00"},
            expected_schema={"amount": "float"},
            idempotency_key="schema_evt_2",
        )
    )

    assert response.decision == Decision.escalate
    assert "schema_transforms_disabled" in response.risk_flags


def test_unverified_explicit_transient_type_does_not_enable_retry():
    response = make_agent().triage(
        TriageRequest(error_type="transient", error_message="operation failed")
    )

    assert response.decision == Decision.escalate
    assert response.classification.error_type == ErrorType.unknown


def test_conflict_status_does_not_enable_retry():
    response = make_agent().triage(TriageRequest(error_message="HTTP 409 Conflict"))

    assert response.decision == Decision.escalate


def test_idempotency_fingerprint_is_scoped_to_the_tenant_and_resource():
    agent = make_agent()
    first = agent.triage(
        TriageRequest(
            tenant_id="tenant-a",
            resource_id="order-1",
            tool_name="payments",
            operation_type="create",
            idempotency_key="shared-key",
            error_message="HTTP 503",
        )
    )
    second = agent.triage(
        TriageRequest(
            tenant_id="tenant-b",
            resource_id="order-1",
            tool_name="payments",
            operation_type="create",
            idempotency_key="shared-key",
            error_message="HTTP 503",
        )
    )

    assert (
        first.retry_plan.idempotency_fingerprint
        != second.retry_plan.idempotency_fingerprint
    )


def test_idempotency_key_is_canonical_and_payload_bound():
    agent = make_agent()
    first = agent.triage(
        TriageRequest(
            tenant_id="tenant-a",
            resource_id="order-1",
            operation_type="create",
            idempotency_key="  shared-key ",
            error_message="HTTP 503",
            payload={"amount": 1},
        )
    )
    second = agent.triage(
        TriageRequest(
            tenant_id="tenant-a",
            resource_id="order-1",
            operation_type="create",
            idempotency_key="shared-key",
            error_message="HTTP 503",
            payload={"amount": 2},
        )
    )

    assert first.retry_plan.idempotency_key == "shared-key"
    assert (
        first.retry_plan.idempotency_fingerprint
        != second.retry_plan.idempotency_fingerprint
    )


@pytest.mark.parametrize(
    "tool_trace, message",
    [
        ([{"tool": "worker", "status": "failed"}], "include a call_id"),
        (
            [
                {"call_id": 1, "tool": "one", "status": "failed"},
                {"call_id": "1", "tool": "two", "status": "failed"},
            ],
            "must be unique",
        ),
        (
            [
                {"call_id": 1, "parent_call_id": 2, "status": "failed"},
                {"call_id": 2, "parent_call_id": 1, "status": "failed"},
            ],
            "must be acyclic",
        ),
    ],
)
def test_tool_trace_rejects_ambiguous_or_invalid_causal_graphs(tool_trace, message):
    with pytest.raises(ValueError, match=message):
        TriageRequest(error_message="Pipeline failure", tool_trace=tool_trace)


def test_root_cause_is_independent_of_trace_list_order():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failure: downstream missing input",
            idempotency_key="causal-event-1",
            tool_trace=[
                {
                    "call_id": "child",
                    "parent_call_id": "root",
                    "tool": "publisher",
                    "status": "failed",
                    "error": "missing input",
                    "idempotent": True,
                },
                {
                    "call_id": "root",
                    "tool": "transformer",
                    "status": "failed",
                    "error": "timeout",
                    "idempotent": True,
                },
            ],
        )
    )

    assert response.decision == Decision.retry
    assert response.root_cause is not None
    assert response.root_cause.tool_name == "transformer"


def test_independent_failed_branches_do_not_produce_a_root_retry():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failure: downstream unavailable",
            idempotency_key="causal-event-2",
            tool_trace=[
                {"call_id": "a", "tool": "first", "status": "failed", "idempotent": True},
                {"call_id": "b", "tool": "second", "status": "failed", "idempotent": True},
            ],
        )
    )

    assert response.decision == Decision.escalate
    assert "root_cause_unknown" in response.risk_flags


def test_header_names_are_canonical_and_only_retry_after_can_steer_backoff():
    request = TriageRequest(
        error_message="operation failed",
        headers={"Retry-After": "47", "Content-Length": "500"},
    )
    response = make_agent().triage(request)

    assert request.headers == {"retry-after": "47", "content-length": "500"}
    assert response.decision == Decision.escalate

    transient = make_agent().triage(
        TriageRequest(
            error_message="HTTP 503",
            headers={"Retry-After": "47"},
        )
    )
    assert transient.retry_plan.retry_after_seconds == 47

    with pytest.raises(ValueError, match="Duplicate header"):
        TriageRequest(
            error_message="HTTP 503",
            headers={"Retry-After": "47", "retry-after": "48"},
        )


def test_negated_timeout_does_not_enable_retry():
    response = make_agent().triage(
        TriageRequest(error_message="The failure was not a timeout.")
    )

    assert response.decision == Decision.escalate
    assert response.classification.error_type == ErrorType.unknown


def test_json_validation_and_transform_reject_nonfinite_or_unsafe_values():
    with pytest.raises(ValueError, match="JSON-serializable"):
        TriageRequest(error_message="HTTP 503", payload={"value": float("nan")})

    precision_loss = make_agent().triage(
        TriageRequest(
            error_message="ValidationError: field amount expected float, got str",
            idempotency_key="schema-precision-1",
            payload={"amount": "9007199254740993"},
            expected_schema={"amount": "float"},
        )
    )
    assert precision_loss.decision == Decision.escalate
    assert "schema:amount:unsafe_float_conversion" in precision_loss.risk_flags

    deeply_nested = "\"leaf\""
    for _ in range(9):
        deeply_nested = '{"nested":' + deeply_nested + "}"
    decoded = make_agent().triage(
        TriageRequest(
            error_message="ValidationError: field config expected object, got str",
            idempotency_key="schema-depth-1",
            payload={"config": deeply_nested},
            expected_schema={"config": "object"},
        )
    )
    assert decoded.decision == Decision.escalate
    assert "schema:config:unsafe_object_conversion" in decoded.risk_flags
