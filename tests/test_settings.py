from dataclasses import replace

import pytest

from dlq_triage.settings import Settings, _validate_settings


def base_settings() -> Settings:
    return Settings(
        service_name="test",
        version="2.1.0",
        environment="local",
        api_key=None,
        control_plane_api_key=None,
        fingerprint_secret=None,
        allowed_compensation_targets=(),
        allowed_origins=(),
        max_retries=3,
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
        schema_transforms_enabled=False,
        dependency_status_ttl_seconds=300,
        dependency_max_ttl_seconds=3600,
        dependency_max_records=1000,
        rate_limit_max_identifiers=1000,
        trusted_proxy_cidrs=(),
        host="127.0.0.1",
        port=8000,
    )


def test_deployed_environment_requires_separate_strong_secrets():
    with pytest.raises(ValueError, match="RECOVERY_AGENT_API_KEY"):
        _validate_settings(replace(base_settings(), environment="production"))


def test_deployed_environment_accepts_strong_secrets():
    settings = replace(
        base_settings(),
        environment="production",
        api_key="a" * 32,
        control_plane_api_key="b" * 32,
        fingerprint_secret="c" * 32,
    )

    _validate_settings(settings)


def test_deployed_environment_rejects_reused_secrets():
    shared = "a" * 32
    settings = replace(
        base_settings(),
        environment="production",
        api_key=shared,
        control_plane_api_key=shared,
        fingerprint_secret="c" * 32,
    )

    with pytest.raises(ValueError, match="must be distinct"):
        _validate_settings(settings)


def test_invalid_setting_relationship_fails_fast():
    with pytest.raises(ValueError, match="DEFAULT_BACKOFF"):
        _validate_settings(replace(base_settings(), default_backoff_seconds=901))
