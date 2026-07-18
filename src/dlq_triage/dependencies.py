"""Dependency health registry used to avoid retrying into known outages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from threading import Lock

from dlq_triage.models import DependencyHealth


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
        requested_expiry = _aware_utc(health.expires_at)
        if requested_expiry is not None and requested_expiry <= now:
            raise ValueError("Dependency health expiry must be in the future.")
        expires_at = min(
            requested_expiry or (now + timedelta(seconds=self.default_ttl_seconds)),
            now + timedelta(seconds=self.max_ttl_seconds),
        )
        data = health.model_dump()
        data.update(
            {
                "name": validate_dependency_name(health.name),
                "observed_at": _aware_utc(health.observed_at) or now,
                "expires_at": expires_at,
            }
        )
        normalized = DependencyHealth(**data)
        with self._lock:
            self._evict_expired(now)
            if (
                normalized.name not in self._items
                and len(self._items) >= self.max_records
            ):
                raise DependencyRegistryFullError(
                    "Dependency registry capacity is exhausted."
                )
            self._items[normalized.name] = normalized
        return normalized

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
            return health

    def delete(self, name: str) -> bool:
        try:
            key = validate_dependency_name(name)
        except ValueError:
            return False
        with self._lock:
            return self._items.pop(key, None) is not None

    def list(self) -> list[DependencyHealth]:
        now = datetime.now(timezone.utc)
        with self._lock:
            self._evict_expired(now)
            return list(self._items.values())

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


def normalize_dependency_name(name: str) -> str:
    return name.strip().lower()


def validate_dependency_name(name: str) -> str:
    normalized = normalize_dependency_name(name)
    if not normalized:
        raise ValueError("Dependency name must not be empty.")
    return normalized


def _aware_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
