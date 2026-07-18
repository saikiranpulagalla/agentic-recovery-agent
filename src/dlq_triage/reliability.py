"""Reliability helpers for deterministic recovery decisions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import secrets
from typing import Any

_PROCESS_FINGERPRINT_SECRET = secrets.token_bytes(32)


def stable_hmac_fingerprint(
    value: Any, *, key: str | None, prefix: str, length: int = 24
) -> str:
    normalized = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    secret = key.encode("utf-8") if key else _PROCESS_FINGERPRINT_SECRET
    digest = hmac.new(secret, normalized.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{prefix}_{digest[:length]}"


def deterministic_jitter_seconds(
    seed: str, base_delay_seconds: int, ratio: float
) -> int:
    if base_delay_seconds <= 1 or ratio <= 0:
        return 0
    max_jitter = max(1, int(base_delay_seconds * ratio))
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], byteorder="big") % (max_jitter + 1)


def utc_not_before(delay_seconds: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(seconds=max(1, delay_seconds))
