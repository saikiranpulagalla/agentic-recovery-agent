"""Runtime settings for the recovery agent service."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from ipaddress import ip_address, ip_network
import math
import os


LOCAL_ENVIRONMENTS = frozenset({"local", "test", "development", "dev"})
DEPLOYED_ENVIRONMENTS = frozenset({"staging", "stage", "production", "prod"})
VALID_ENVIRONMENTS = LOCAL_ENVIRONMENTS | DEPLOYED_ENVIRONMENTS


def _int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _float_env(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number.") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return value


def _bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean value.")


def _list_env(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _environment_env() -> str:
    environment = os.getenv("RECOVERY_AGENT_ENV", "local").strip().lower()
    if environment not in VALID_ENVIRONMENTS:
        allowed = ", ".join(sorted(VALID_ENVIRONMENTS))
        raise ValueError(f"RECOVERY_AGENT_ENV must be one of: {allowed}.")
    return environment


def _secret_env(name: str) -> str | None:
    value = os.getenv(name)
    return value if value and value.strip() else None


def _is_loopback_host(host: str) -> bool:
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ip_address(normalized).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class Settings:
    service_name: str
    version: str
    environment: str
    api_key: str | None
    control_plane_api_key: str | None
    fingerprint_secret: str | None
    allowed_origins: tuple[str, ...]
    max_retries: int
    default_backoff_seconds: int
    max_backoff_seconds: int
    retry_jitter_ratio: float
    default_timeout_seconds: int
    max_timeout_seconds: int
    max_request_bytes: int
    rate_limit_per_minute: int
    audit_enabled: bool
    audit_max_records: int
    otel_enabled: bool
    schema_transforms_enabled: bool
    dependency_status_ttl_seconds: int
    dependency_max_ttl_seconds: int
    dependency_max_records: int
    rate_limit_max_identifiers: int
    trusted_proxy_cidrs: tuple[str, ...]
    host: str
    port: int
    allow_unauthenticated_local: bool = False

    @property
    def deployed(self) -> bool:
        return self.environment in DEPLOYED_ENVIRONMENTS


@lru_cache
def get_settings() -> Settings:
    configured = Settings(
        service_name=os.getenv("RECOVERY_AGENT_SERVICE_NAME", "agentic-recovery-agent"),
        version="2.1.0",
        environment=_environment_env(),
        api_key=_secret_env("RECOVERY_AGENT_API_KEY")
        or _secret_env("DLQ_TRIAGE_API_KEY"),
        control_plane_api_key=_secret_env("RECOVERY_AGENT_CONTROL_PLANE_API_KEY"),
        fingerprint_secret=_secret_env("RECOVERY_AGENT_FINGERPRINT_SECRET"),
        allowed_origins=_list_env("RECOVERY_AGENT_ALLOWED_ORIGINS")
        or _list_env("DLQ_TRIAGE_ALLOWED_ORIGINS"),
        max_retries=_int_env("RECOVERY_AGENT_MAX_RETRIES", 3, minimum=0, maximum=20),
        default_backoff_seconds=_int_env(
            "RECOVERY_AGENT_DEFAULT_BACKOFF_SECONDS", 30, minimum=1, maximum=3600
        ),
        max_backoff_seconds=_int_env(
            "RECOVERY_AGENT_MAX_BACKOFF_SECONDS", 900, minimum=1, maximum=86400
        ),
        retry_jitter_ratio=_float_env(
            "RECOVERY_AGENT_RETRY_JITTER_RATIO", 0.2, minimum=0.0, maximum=1.0
        ),
        default_timeout_seconds=_int_env(
            "RECOVERY_AGENT_DEFAULT_TIMEOUT_SECONDS", 30, minimum=1, maximum=3600
        ),
        max_timeout_seconds=_int_env(
            "RECOVERY_AGENT_MAX_TIMEOUT_SECONDS", 3600, minimum=1, maximum=86_400
        ),
        max_request_bytes=_int_env(
            "RECOVERY_AGENT_MAX_REQUEST_BYTES",
            1_048_576,
            minimum=1024,
            maximum=5_000_000,
        ),
        rate_limit_per_minute=_int_env(
            "RECOVERY_AGENT_RATE_LIMIT_PER_MINUTE", 120, minimum=0, maximum=100_000
        ),
        audit_enabled=_bool_env("RECOVERY_AGENT_AUDIT_ENABLED", True),
        audit_max_records=_int_env(
            "RECOVERY_AGENT_AUDIT_MAX_RECORDS", 1000, minimum=0, maximum=100_000
        ),
        otel_enabled=_bool_env("RECOVERY_AGENT_OTEL_ENABLED", False),
        schema_transforms_enabled=_bool_env(
            "RECOVERY_AGENT_SCHEMA_TRANSFORMS_ENABLED", False
        ),
        dependency_status_ttl_seconds=_int_env(
            "RECOVERY_AGENT_DEPENDENCY_STATUS_TTL_SECONDS",
            300,
            minimum=1,
            maximum=86_400,
        ),
        dependency_max_ttl_seconds=_int_env(
            "RECOVERY_AGENT_DEPENDENCY_MAX_TTL_SECONDS",
            3_600,
            minimum=1,
            maximum=86_400,
        ),
        dependency_max_records=_int_env(
            "RECOVERY_AGENT_DEPENDENCY_MAX_RECORDS",
            1_000,
            minimum=1,
            maximum=100_000,
        ),
        rate_limit_max_identifiers=_int_env(
            "RECOVERY_AGENT_RATE_LIMIT_MAX_IDENTIFIERS",
            10_000,
            minimum=1,
            maximum=1_000_000,
        ),
        trusted_proxy_cidrs=_list_env("RECOVERY_AGENT_TRUSTED_PROXY_CIDRS"),
        host=os.getenv("RECOVERY_AGENT_HOST", "127.0.0.1"),
        port=_int_env("RECOVERY_AGENT_PORT", 8000, minimum=1, maximum=65535),
        allow_unauthenticated_local=_bool_env(
            "RECOVERY_AGENT_ALLOW_UNAUTHENTICATED_LOCAL", False
        ),
    )
    _validate_settings(configured)
    return configured


def _validate_settings(settings: Settings) -> None:
    if settings.default_backoff_seconds > settings.max_backoff_seconds:
        raise ValueError(
            "RECOVERY_AGENT_DEFAULT_BACKOFF_SECONDS cannot exceed "
            "RECOVERY_AGENT_MAX_BACKOFF_SECONDS."
        )
    if settings.default_timeout_seconds > settings.max_timeout_seconds:
        raise ValueError(
            "RECOVERY_AGENT_DEFAULT_TIMEOUT_SECONDS cannot exceed "
            "RECOVERY_AGENT_MAX_TIMEOUT_SECONDS."
        )
    if settings.dependency_status_ttl_seconds > settings.dependency_max_ttl_seconds:
        raise ValueError(
            "RECOVERY_AGENT_DEPENDENCY_STATUS_TTL_SECONDS cannot exceed "
            "RECOVERY_AGENT_DEPENDENCY_MAX_TTL_SECONDS."
        )
    if settings.deployed:
        if settings.allow_unauthenticated_local:
            raise ValueError(
                "RECOVERY_AGENT_ALLOW_UNAUTHENTICATED_LOCAL cannot be enabled "
                "in deployed environments."
            )
        _require_production_secret("RECOVERY_AGENT_API_KEY", settings.api_key)
        _require_production_secret(
            "RECOVERY_AGENT_CONTROL_PLANE_API_KEY", settings.control_plane_api_key
        )
        _require_production_secret(
            "RECOVERY_AGENT_FINGERPRINT_SECRET", settings.fingerprint_secret
        )
        if (
            len(
                {
                    settings.api_key,
                    settings.control_plane_api_key,
                    settings.fingerprint_secret,
                }
            )
            != 3
        ):
            raise ValueError(
                "RECOVERY_AGENT_API_KEY, RECOVERY_AGENT_CONTROL_PLANE_API_KEY, and "
                "RECOVERY_AGENT_FINGERPRINT_SECRET must be distinct in deployed environments."
            )
        if "*" in settings.allowed_origins:
            raise ValueError(
                "RECOVERY_AGENT_ALLOWED_ORIGINS must list explicit origins in deployed environments."
            )
    elif not settings.api_key or not settings.control_plane_api_key:
        if not settings.allow_unauthenticated_local:
            raise ValueError(
                "Set both RECOVERY_AGENT_API_KEY and "
                "RECOVERY_AGENT_CONTROL_PLANE_API_KEY, or explicitly set "
                "RECOVERY_AGENT_ALLOW_UNAUTHENTICATED_LOCAL=true for a "
                "loopback-only local instance."
            )
        if not _is_loopback_host(settings.host):
            raise ValueError(
                "RECOVERY_AGENT_ALLOW_UNAUTHENTICATED_LOCAL requires a loopback "
                "RECOVERY_AGENT_HOST."
            )
        if settings.trusted_proxy_cidrs:
            raise ValueError(
                "RECOVERY_AGENT_ALLOW_UNAUTHENTICATED_LOCAL cannot be used with "
                "RECOVERY_AGENT_TRUSTED_PROXY_CIDRS."
            )
    for cidr in settings.trusted_proxy_cidrs:
        try:
            ip_network(cidr, strict=False)
        except ValueError as exc:
            raise ValueError(
                "RECOVERY_AGENT_TRUSTED_PROXY_CIDRS must contain valid CIDRs."
            ) from exc


def _require_production_secret(name: str, value: str | None) -> None:
    if value is None or len(value) < 32:
        raise ValueError(
            f"{name} must be set to a secret of at least 32 characters in deployed environments."
        )
