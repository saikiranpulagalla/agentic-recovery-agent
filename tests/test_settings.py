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
        allow_unauthenticated_local=True,
    )


def test_deployed_environment_requires_separate_strong_secrets():
    with pytest.raises(ValueError, match="RECOVERY_AGENT_API_KEY"):
        _validate_settings(
            replace(
                base_settings(),
                environment="production",
                allow_unauthenticated_local=False,
            )
        )


def test_deployed_environment_accepts_strong_secrets():
    settings = replace(
        base_settings(),
        environment="production",
        api_key="a" * 32,
        control_plane_api_key="b" * 32,
        fingerprint_secret="c" * 32,
        allow_unauthenticated_local=False,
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
        allow_unauthenticated_local=False,
    )

    with pytest.raises(ValueError, match="must be distinct"):
        _validate_settings(settings)


def test_invalid_setting_relationship_fails_fast():
    with pytest.raises(ValueError, match="DEFAULT_BACKOFF"):
        _validate_settings(replace(base_settings(), default_backoff_seconds=901))


def test_local_unauthenticated_access_requires_an_explicit_opt_in():
    with pytest.raises(ValueError, match="explicitly set"):
        _validate_settings(
            replace(base_settings(), allow_unauthenticated_local=False)
        )


def test_deployed_environment_rejects_the_local_bypass():
    with pytest.raises(ValueError, match="cannot be enabled"):
        _validate_settings(replace(base_settings(), environment="production"))


def test_local_public_bind_requires_both_authentication_keys():
    with pytest.raises(ValueError, match="requires a loopback"):
        _validate_settings(replace(base_settings(), host="0.0.0.0"))


def test_local_public_bind_accepts_both_authentication_keys():
    _validate_settings(
        replace(
            base_settings(),
            host="0.0.0.0",
            api_key="local-api-key",
            control_plane_api_key="local-control-key",
        )
    )
