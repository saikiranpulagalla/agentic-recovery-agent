"""Dependency health registry used to avoid retrying into known outages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import ceil
from threading import Lock

from dlq_triage.models import DependencyHealth

MAX_DEPENDENCY_NAME_LENGTH = 256
MAX_FUTURE_OBSERVATION_SECONDS = 300


class DependencyRegistry:
    def __init__(
        self,
        default_ttl_seconds: int,
        *,
        max_ttl_seconds: int,
        max_records: int,
    ) -> None:
        self.default_ttl_seconds = max(1, default_ttl_seconds)
        self.max_ttl_seconds = max(self.default_ttl_seconds, max_ttl_seconds)
        self.max_records = max(1, max_records)
        self._items: dict[str, DependencyHealth] = {}
        self._lock = Lock()

    def upsert(self, health: DependencyHealth) -> DependencyHealth:
        now = datetime.now(timezone.utc)
        observed_at = _aware_utc(health.observed_at) or now
        if observed_at > now + timedelta(seconds=MAX_FUTURE_OBSERVATION_SECONDS):
            raise ValueError(
                "Dependency health observation must not be more than five minutes in the future."
            )
        requested_expiry = _aware_utc(health.expires_at)
        if requested_expiry is not None and requested_expiry <= now:
            raise ValueError("Dependency health expiry must be in the future.")
        expires_at = min(
            requested_expiry or (now + timedelta(seconds=self.default_ttl_seconds)),
            now + timedelta(seconds=self.max_ttl_seconds),
        )
        if health.retry_after_seconds is not None and health.retry_after_seconds > ceil(
            (expires_at - now).total_seconds()
        ):
            raise ValueError(
                "Dependency retry_after_seconds must not exceed the remaining health TTL."
            )
        data = health.model_dump()
        data.update(
            {
                "name": validate_dependency_name(health.name),
                "observed_at": observed_at,
                "expires_at": expires_at,
            }
        )
        normalized = DependencyHealth(**data)
        with self._lock:
            self._evict_expired(now)
            existing = self._items.get(normalized.name)
            if existing is not None and normalized.observed_at < existing.observed_at:
                raise StaleDependencyHealthError(
                    "Dependency health update is older than the stored observation."
                )
            if existing is not None and normalized.observed_at == existing.observed_at:
                if _same_observation(normalized, existing):
                    return existing.model_copy(deep=True)
                raise StaleDependencyHealthError(
                    "Dependency health update conflicts with the stored observation."
                )
            if (
                normalized.name not in self._items
                and len(self._items) >= self.max_records
            ):
                raise DependencyRegistryFullError(
                    "Dependency registry capacity is exhausted."
                )
            self._items[normalized.name] = normalized.model_copy(deep=True)
        return normalized.model_copy(deep=True)

    def get(self, name: str) -> DependencyHealth | None:
        try:
            key = validate_dependency_name(name)
        except ValueError:
            return None
        now = datetime.now(timezone.utc)
        with self._lock:
            health = self._items.get(key)
            if health is None:
                return None
            if health.expires_at and health.expires_at <= now:
                del self._items[key]
                return None
            return health.model_copy(deep=True)

    def delete(self, name: str) -> bool:
        try:
            key = validate_dependency_name(name)
        except ValueError:
            return False
        with self._lock:
            return self._items.pop(key, None) is not None

    def list(
        self, limit: int | None = None, *, offset: int = 0
    ) -> list[DependencyHealth]:
        now = datetime.now(timezone.utc)
        with self._lock:
            self._evict_expired(now)
            items = [
                item.model_copy(deep=True)
                for _, item in sorted(self._items.items(), key=lambda pair: pair[0])
            ]
            start = max(0, offset)
            return items[start:] if limit is None else items[start : start + max(0, limit)]

    def _evict_expired(self, now: datetime) -> None:
        expired = [
            key
            for key, value in self._items.items()
            if value.expires_at and value.expires_at <= now
        ]
        for key in expired:
            del self._items[key]


class DependencyRegistryFullError(RuntimeError):
    """Raised when an untrusted publisher exhausts the bounded registry."""


class StaleDependencyHealthError(RuntimeError):
    """Raised when a delayed health update would overwrite newer state."""


def normalize_dependency_name(name: str) -> str:
    return name.strip().lower()


def validate_dependency_name(name: str) -> str:
    normalized = normalize_dependency_name(name)
    if not normalized:
        raise ValueError("Dependency name must not be empty.")
    if len(normalized) > MAX_DEPENDENCY_NAME_LENGTH:
        raise ValueError(
            f"Dependency name must not exceed {MAX_DEPENDENCY_NAME_LENGTH} characters."
        )
    return normalized


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _same_observation(
    candidate: DependencyHealth, existing: DependencyHealth
) -> bool:
    return candidate.model_dump(exclude={"expires_at"}) == existing.model_dump(
        exclude={"expires_at"}
    )
