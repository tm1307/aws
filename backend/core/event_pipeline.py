"""Idempotent Event-Driven Telemetry Bus with DLQ, OCC retries, and observability metrics."""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List


class EventPipelineMetrics:
    """In-memory telemetry pipeline counters & P95 latency window."""

    def __init__(self) -> None:
        self.events_processed = 0
        self.duplicates_suppressed = 0
        self.out_of_order_dropped = 0
        self.occ_retries = 0
        self.dlq_messages: List[Dict[str, Any]] = []
        self.sns_alerts_sent = 0
        self.cedar_suppressed = 0
        self.latencies_ms: List[float] = []

    def record_latency(self, ms: float) -> None:
        self.latencies_ms.append(round(ms, 3))
        if len(self.latencies_ms) > 200:
            self.latencies_ms.pop(0)

    def push_dlq(self, event: Dict[str, Any], error: str) -> Dict[str, Any]:
        entry = {
            "dlq_id": f"dlq-{uuid.uuid4().hex[:8]}",
            "error": error,
            "payload": event,
            "timestamp": time.time(),
        }
        self.dlq_messages.insert(0, entry)
        if len(self.dlq_messages) > 50:
            self.dlq_messages.pop()
        return entry

    def snapshot(self) -> Dict[str, Any]:
        sorted_lat = sorted(self.latencies_ms)
        p95 = sorted_lat[int(0.95 * (len(sorted_lat) - 1))] if sorted_lat else 0.0
        return {
            "events_processed": self.events_processed,
            "duplicates_suppressed": self.duplicates_suppressed,
            "out_of_order_dropped": self.out_of_order_dropped,
            "occ_retries": self.occ_retries,
            "dlq_depth": len(self.dlq_messages),
            "dlq_recent": self.dlq_messages[:5],
            "sns_alerts_sent": self.sns_alerts_sent,
            "cedar_suppressed": self.cedar_suppressed,
            "p95_eval_latency_ms": p95,
        }


PIPELINE_METRICS = EventPipelineMetrics()
