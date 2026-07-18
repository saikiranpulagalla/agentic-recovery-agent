"""In-process audit and metrics primitives.

This is intentionally small and dependency-free. Production deployments should
ship these events to durable storage and central metrics.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Any

from dlq_triage.models import TriageResponse
from dlq_triage.reliability import stable_hmac_fingerprint


@dataclass(frozen=True)
class AuditRecord:
    request_id_fingerprint: str
    trace_id_fingerprint: str | None
    decision: str
    error_type: str
    severity: str
    input_fingerprint: str
    payload_fingerprint: str
    generated_at: datetime


class AuditStore:
    def __init__(self, max_records: int, *, fingerprint_key: str | None) -> None:
        self._records: deque[AuditRecord] = deque(maxlen=max(0, max_records))
        self._lock = Lock()
        self._fingerprint_key = fingerprint_key

    def append(self, response: TriageResponse) -> bool:
        if self._records.maxlen == 0:
            return False
        record = AuditRecord(
            request_id_fingerprint=stable_hmac_fingerprint(
                response.request_id,
                key=self._fingerprint_key,
                prefix="request",
            ),
            trace_id_fingerprint=(
                stable_hmac_fingerprint(
                    response.trace_id,
                    key=self._fingerprint_key,
                    prefix="trace",
                )
                if response.trace_id
                else None
            ),
            decision=response.decision.value,
            error_type=response.classification.error_type.value,
            severity=response.severity.value,
            input_fingerprint=response.audit.input_fingerprint,
            payload_fingerprint=response.audit.payload_fingerprint,
            generated_at=response.generated_at,
        )
        with self._lock:
            self._records.append(record)
        return True

    def recent(self, limit: int = 100) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self._lock:
            records = list(self._records)[-limit:]
        return [
            {
                "request_id_fingerprint": item.request_id_fingerprint,
                "trace_id_fingerprint": item.trace_id_fingerprint,
                "decision": item.decision,
                "error_type": item.error_type,
                "severity": item.severity,
                "input_fingerprint": item.input_fingerprint,
                "payload_fingerprint": item.payload_fingerprint,
                "generated_at": item.generated_at.isoformat(),
            }
            for item in records
        ]


class Metrics:
    def __init__(self) -> None:
        self._lock = Lock()
        self._counters: Counter[str] = Counter()

    def record(self, response: TriageResponse) -> None:
        with self._lock:
            self._counters["requests_total"] += 1
            self._counters[f"decision_{response.decision.value.lower()}"] += 1
            self._counters[
                f"error_type_{response.classification.error_type.value}"
            ] += 1
            self._counters[f"severity_{response.severity.value}"] += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counters)

    def prometheus_text(self) -> str:
        snapshot = self.snapshot()
        lines = [
            "# HELP recovery_agent_requests_total Total recovery-agent requests handled.",
            "# TYPE recovery_agent_requests_total counter",
            f"recovery_agent_requests_total {snapshot.get('requests_total', 0)}",
        ]

        for key, value in sorted(snapshot.items()):
            if key == "requests_total":
                continue
            lines.append(f"recovery_agent_{key}_total {value}")

        lines.append(
            f"recovery_agent_last_scrape_timestamp {datetime.now(timezone.utc).timestamp()}"
        )
        return "\n".join(lines) + "\n"
