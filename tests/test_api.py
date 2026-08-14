from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

import dlq_triage.app as app_module
from dlq_triage.app import app
from dlq_triage.dependencies import DependencyRegistry, StaleDependencyHealthError
from dlq_triage.models import DependencyHealth
from dlq_triage.rate_limit import RateLimiter


client = TestClient(app)


def test_local_mode_rejects_non_loopback_clients(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(
            app_module.settings,
            api_key=None,
            control_plane_api_key=None,
            trusted_proxy_cidrs=(),
        ),
    )
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/metrics",
            "raw_path": b"/metrics",
            "query_string": b"",
            "headers": [],
            "client": ("203.0.113.10", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        app_module.authorize_api_request(request)

    assert exc_info.value.status_code == 401


def test_loopback_bypass_must_be_enabled_explicitly(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(
            app_module.settings,
            api_key=None,
            control_plane_api_key=None,
            allow_unauthenticated_local=False,
        ),
    )
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/metrics",
            "raw_path": b"/metrics",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "scheme": "http",
            "server": ("127.0.0.1", 8000),
        }
    )

    with pytest.raises(HTTPException) as exc_info:
        app_module.authorize_api_request(request)

    assert exc_info.value.status_code == 401


def test_health_endpoint():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "X-Request-ID" in response.headers


def test_triage_endpoint_returns_decision():
    response = client.post(
        "/v1/triage",
        json={
            "request_id": "api_evt_1",
            "tool_name": "worker",
            "error_message": "HTTP 503 Service Unavailable",
            "retry_count": 0,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["request_id"] == "api_evt_1"
    assert body["decision"] == "RETRY"
    assert body["retry_plan"]["should_retry"] is True
    assert body["audit"]["stored"] is True


def test_recover_endpoint_returns_policy_checks_and_commands():
    response = client.post(
        "/v1/recover",
        json={
            "request_id": "api_evt_2",
            "trace_id": "trace_abc",
            "tool_name": "worker",
            "error_message": "HTTP 503 Service Unavailable",
            "retry_count": 0,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["trace_id"] == "trace_abc"
    assert body["policy_checks"]
    assert body["recovery_commands"][0]["command"] == "schedule_retry"


def test_batch_endpoint():
    response = client.post(
        "/v1/triage/batch",
        json={
            "items": [
                {"error_message": "HTTP 429 rate limit", "retry_count": 0},
                {"error_message": "Checksum mismatch", "retry_count": 0},
            ]
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [item["decision"] for item in body["items"]] == ["RETRY", "ESCALATE"]


def test_metrics_endpoint():
    response = client.get("/metrics")

    assert response.status_code == 200
    assert "recovery_agent_requests_total" in response.text


def test_recent_audit_endpoint_is_redacted():
    client.post(
        "/v1/recover",
        json={
            "request_id": "audit_evt_1",
            "error_message": "HTTP 429 rate limit",
            "payload": {"secret": "do-not-store"},
        },
    )

    response = client.get("/v1/audit/recent?limit=10")

    assert response.status_code == 200
    text = response.text
    assert "audit_evt_1" not in text
    assert "do-not-store" not in text
    assert "request_id_fingerprint" in text


def test_recent_audit_limit_zero_returns_empty_list():
    response = client.get("/v1/audit/recent?limit=0")

    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_validation_errors_use_problem_json():
    response = client.post("/v1/recover", json={"retry_count": 0})

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["title"] == "Request validation failed"
    assert "errors" in body


def test_validation_errors_do_not_echo_raw_input():
    response = client.post(
        "/v1/recover",
        json={"error_message": "x", "payload": "secret-value"},
    )

    assert response.status_code == 422
    assert "secret-value" not in response.text
    assert "input" not in response.json()["errors"][0]


def test_unmatched_and_method_errors_use_problem_json():
    missing = client.get("/v1/does-not-exist")
    method = client.get("/v1/triage")

    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")
    assert method.status_code == 405
    assert method.headers["content-type"].startswith("application/problem+json")


def test_protected_routes_stay_protected_when_mounted(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(
            app_module.settings,
            api_key="api-secret",
            control_plane_api_key="control-secret",
        ),
    )
    wrapper = FastAPI()
    wrapper.mount("/agent", app_module.create_app())

    response = TestClient(wrapper).post(
        "/agent/v1/triage", json={"error_message": "HTTP 503"}
    )

    assert response.status_code == 401


def test_openapi_includes_api_key_security_scheme():
    response = client.get("/openapi.json")

    assert response.status_code == 200
    schemes = response.json()["components"]["securitySchemes"]
    assert "RecoveryAgentApiKey" in schemes


def test_rate_limiter_blocks_after_limit():
    limiter = RateLimiter(limit_per_minute=1)

    allowed_first, _, limit, remaining = limiter.check("client-a")
    allowed_second, retry_after, _, remaining_second = limiter.check("client-a")

    assert allowed_first is True
    assert limit == 1
    assert remaining == 0
    assert allowed_second is False
    assert retry_after >= 1
    assert remaining_second == 0


def test_rate_limiter_rejects_a_cost_larger_than_the_empty_bucket_limit():
    allowed, retry_after, _, remaining = RateLimiter(limit_per_minute=1).check(
        "client-a", cost=2
    )

    assert allowed is False
    assert retry_after == 60
    assert remaining == 0


def test_rate_limiter_waits_for_enough_events_to_expire(monkeypatch):
    limiter = RateLimiter(limit_per_minute=5)
    limiter._events["client-a"] = deque([50.0, 55.0, 58.0, 59.0])
    monkeypatch.setattr("dlq_triage.rate_limit.time.monotonic", lambda: 100.0)

    allowed, retry_after, _, remaining = limiter.check("client-a", cost=5)

    assert allowed is False
    assert retry_after == 19
    assert remaining == 0


def test_rate_limit_ignores_spoofed_api_key_header_when_auth_disabled(monkeypatch):
    monkeypatch.setattr(app_module, "rate_limiter", RateLimiter(limit_per_minute=1))

    first = client.get("/metrics", headers={"X-API-Key": "one"})
    second = client.get("/metrics", headers={"X-API-Key": "two"})

    assert first.status_code == 200
    assert second.status_code == 429


def test_invalid_api_key_attempts_are_rate_limited(monkeypatch):
    monkeypatch.setattr(
        app_module, "settings", replace(app_module.settings, api_key="secret")
    )
    monkeypatch.setattr(app_module, "rate_limiter", RateLimiter(limit_per_minute=1))

    first = client.get("/metrics", headers={"X-API-Key": "wrong"})
    second = client.get("/metrics", headers={"X-API-Key": "wrong"})

    assert first.status_code == 401
    assert second.status_code == 429


def test_rate_limiter_prunes_empty_buckets():
    limiter = RateLimiter(limit_per_minute=1)
    limiter.check("client-a")
    limiter._events["client-a"].clear()
    limiter._next_sweep_at = 0.0

    limiter.check("client-b")

    assert "client-a" not in limiter._events


def test_batch_rate_limit_charges_each_item(monkeypatch):
    monkeypatch.setattr(app_module, "rate_limiter", RateLimiter(limit_per_minute=2))

    response = client.post(
        "/v1/recover/batch",
        json={
            "items": [
                {"error_message": "HTTP 503"},
                {"error_message": "HTTP 503"},
            ]
        },
    )
    follow_up = client.post("/v1/recover", json={"error_message": "HTTP 503"})

    assert response.status_code == 200
    assert follow_up.status_code == 429


def test_dependency_registry_blocks_recover_retry():
    put_response = client.put(
        "/v1/dependencies/inventory_api",
        json={
            "name": "inventory_api",
            "status": "unhealthy",
            "circuit_state": "open",
            "retry_after_seconds": 90,
            "reason": "provider outage",
        },
    )
    assert put_response.status_code == 200

    recover_response = client.post(
        "/v1/recover",
        json={
            "request_id": "dep_evt_1",
            "tool_name": "inventory_api",
            "error_message": "HTTP 503 Service Unavailable",
            "retry_count": 0,
        },
    )

    assert recover_response.status_code == 200
    body = recover_response.json()
    assert body["decision"] == "SKIP"
    assert body["dependency_health"]["circuit_state"] == "open"
    assert body["recovery_commands"][0]["command"] == "defer_retry"

    delete_response = client.delete("/v1/dependencies/inventory_api")
    assert delete_response.status_code == 200
    assert delete_response.json() == {"deleted": True}


def test_successful_trace_steps_do_not_import_dependency_outage_state():
    put_response = client.put(
        "/v1/dependencies/already_succeeded",
        json={
            "name": "already_succeeded",
            "status": "unhealthy",
            "circuit_state": "open",
        },
    )
    recover_response = client.post(
        "/v1/recover",
        json={
            "tool_name": "current_step",
            "error_message": "HTTP 503",
            "tool_trace": [
                {
                    "call_id": "done",
                    "tool": "already_succeeded",
                    "status": "success",
                }
            ],
        },
    )

    assert put_response.status_code == 200
    assert recover_response.status_code == 200
    assert recover_response.json()["decision"] == "RETRY"

    client.delete("/v1/dependencies/already_succeeded")


def test_inline_dependency_health_cannot_override_registry():
    put_response = client.put(
        "/v1/dependencies/inventory_api",
        json={
            "name": "inventory_api",
            "status": "unhealthy",
            "circuit_state": "open",
        },
    )
    assert put_response.status_code == 200

    recover_response = client.post(
        "/v1/recover",
        json={
            "tool_name": "inventory_api",
            "error_message": "HTTP 503 Service Unavailable",
            "dependency_health": {
                "name": "inventory_api",
                "status": "healthy",
                "circuit_state": "closed",
            },
        },
    )

    assert recover_response.status_code == 200
    assert recover_response.json()["decision"] == "SKIP"
    assert recover_response.json()["dependency_health"]["circuit_state"] == "open"

    client.delete("/v1/dependencies/inventory_api")


def test_configured_control_plane_key_protects_dependency_writes(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(app_module.settings, control_plane_api_key="control-secret"),
    )

    denied = client.put(
        "/v1/dependencies/monitoring-test",
        json={"name": "monitoring-test", "status": "healthy"},
    )
    allowed = client.put(
        "/v1/dependencies/monitoring-test",
        headers={"X-Control-API-Key": "control-secret"},
        json={"name": "monitoring-test", "status": "healthy"},
    )

    assert denied.status_code == 401
    assert allowed.status_code == 200


def test_cors_preflight_is_not_forced_through_api_auth(monkeypatch):
    monkeypatch.setattr(
        app_module,
        "settings",
        replace(
            app_module.settings,
            api_key="api-secret",
            allowed_origins=("https://console.example",),
        ),
    )
    service = app_module.create_app()

    response = TestClient(service).options(
        "/v1/recover",
        headers={
            "Origin": "https://console.example",
            "Access-Control-Request-Method": "POST",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://console.example"


def test_blank_dependency_name_is_rejected():
    response = client.put(
        "/v1/dependencies/%20%20%20",
        json={"name": "inventory_api", "status": "healthy"},
    )

    assert response.status_code == 400
    assert response.json()["title"] == "Invalid dependency name"


def test_overlong_dependency_name_is_rejected_without_server_error():
    name = "a" * 257
    response = client.put(
        f"/v1/dependencies/{name}",
        json={"name": "inventory_api", "status": "healthy"},
    )

    assert response.status_code == 400
    assert response.json()["title"] == "Invalid dependency name"


def test_naive_dependency_expiry_is_normalized():
    put_response = client.put(
        "/v1/dependencies/naive_time",
        json={
            "name": "naive_time",
            "status": "healthy",
            "expires_at": "2999-01-01T00:00:00",
        },
    )
    assert put_response.status_code == 200

    get_response = client.get("/v1/dependencies/naive_time")

    assert get_response.status_code == 200
    assert get_response.json()["name"] == "naive_time"

    client.delete("/v1/dependencies/naive_time")


def test_stale_dependency_health_update_is_rejected():
    name = "ordered_health"
    observed_at = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    first = client.put(
        f"/v1/dependencies/{name}",
        json={
            "name": name,
            "status": "unhealthy",
            "circuit_state": "open",
            "observed_at": observed_at,
        },
    )
    stale = client.put(
        f"/v1/dependencies/{name}",
        json={
            "name": name,
            "status": "healthy",
            "circuit_state": "closed",
            "observed_at": "2000-01-01T00:00:00Z",
        },
    )

    assert first.status_code == 200
    assert stale.status_code == 409
    assert stale.json()["title"] == "Stale dependency health update"

    client.delete(f"/v1/dependencies/{name}")


def test_dependency_registry_rejects_future_observations_and_invalid_ttl():
    future = (datetime.now(timezone.utc) + timedelta(minutes=6)).isoformat()
    too_far = client.put(
        "/v1/dependencies/future_health",
        json={
            "name": "future_health",
            "status": "healthy",
            "observed_at": future,
        },
    )
    short_expiry = (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()
    invalid_retry_after = client.put(
        "/v1/dependencies/short_ttl",
        json={
            "name": "short_ttl",
            "status": "unhealthy",
            "retry_after_seconds": 60,
            "expires_at": short_expiry,
        },
    )

    assert too_far.status_code == 422
    assert invalid_retry_after.status_code == 422


def test_dependency_registry_same_observation_is_idempotent_and_isolated():
    registry = DependencyRegistry(60, max_ttl_seconds=300, max_records=10)
    observed_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    health = DependencyHealth(
        name="payments",
        status="unhealthy",
        observed_at=observed_at,
        metadata={"details": {"attempt": 1}},
    )

    first = registry.upsert(health)
    repeated = registry.upsert(health)
    repeated.metadata["details"]["attempt"] = 99

    assert first.name == repeated.name
    assert registry.get("payments").metadata["details"]["attempt"] == 1

    with pytest.raises(StaleDependencyHealthError, match="conflicts"):
        registry.upsert(
            DependencyHealth(
                name="payments",
                status="healthy",
                observed_at=observed_at,
            )
        )


def test_dependency_metadata_is_bounded():
    response = client.put(
        "/v1/dependencies/metadata_limit",
        json={
            "name": "metadata_limit",
            "status": "healthy",
            "metadata": {"note": "x" * 16_385},
        },
    )

    assert response.status_code == 422


def test_dependency_list_is_paginated():
    first = client.put(
        "/v1/dependencies/page_a",
        json={"name": "page_a", "status": "healthy"},
    )
    second = client.put(
        "/v1/dependencies/page_b",
        json={"name": "page_b", "status": "healthy"},
    )
    all_items = client.get("/v1/dependencies?limit=500").json()
    response = client.get("/v1/dependencies?limit=1&offset=1")

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(response.json()) == 1
    assert response.json() == all_items[1:2]

    client.delete("/v1/dependencies/page_a")
    client.delete("/v1/dependencies/page_b")


def test_tool_trace_rejects_unknown_fields():
    response = client.post(
        "/v1/recover",
        json={
            "error_message": "HTTP 503",
            "tool_trace": [{"tool": "worker", "unexpected": "value"}],
        },
    )

    assert response.status_code == 422


def test_deep_payload_is_rejected_before_fingerprinting():
    payload: dict[str, object] = {"value": "leaf"}
    for _ in range(9):
        payload = {"nested": payload}

    response = client.post(
        "/v1/recover",
        json={"error_message": "HTTP 503", "payload": payload},
    )

    assert response.status_code == 422


def test_missing_dependency_returns_problem_json():
    response = client.get("/v1/dependencies/does-not-exist")

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["title"] == "Dependency not found"
