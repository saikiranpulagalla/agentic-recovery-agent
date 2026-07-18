from dataclasses import replace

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
        allowed_compensation_targets=("refund_payment",),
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


def test_cascade_retries_from_root_cause_when_idempotency_is_known():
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
                },
            ],
        )
    )

    assert response.decision == Decision.retry
    assert response.root_cause is not None
    assert response.root_cause.tool_name == "payment_capture"
    assert response.retry_plan.retry_scope == "root_cause_tool"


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
    assert response.root_cause.tool_name == "customer_lookup"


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


def test_allowlisted_compensation_requires_approval_and_idempotency():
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

    assert response.decision == Decision.compensate
    assert response.recovery_commands[0].command == "run_compensation"
    assert response.recovery_commands[0].requires_approval is True
    assert response.recovery_commands[0].requires_durable_idempotency is True


def test_unapproved_compensation_target_escalates():
    response = make_agent().triage(
        TriageRequest(
            error_message="Pipeline failed after payment capture",
            idempotency_key="payment_evt_3",
            tool_trace=[
                {"tool": "payment_capture", "status": "success", "idempotent": False},
                {"tool": "ledger_write", "status": "failed", "error": "HTTP 503"},
            ],
            metadata={"compensation_tool": "attacker_controlled_tool"},
        )
    )

    assert response.decision == Decision.escalate
    assert "unapproved_compensation_target" in response.risk_flags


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
