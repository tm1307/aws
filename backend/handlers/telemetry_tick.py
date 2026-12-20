"""SQS Worker / EventBridge tick Lambda handler advancing due trips with optimistic concurrency."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List

from backend.core.rail_catalog import CORRIDOR_PRESETS
from backend.core.store import ConflictError, get_store
from backend.handlers.trip_api import _evaluate_and_persist

_PRESET_BY_ID = {p["trip_id"]: p for p in CORRIDOR_PRESETS.values()}


def lambda_handler(event: Dict[str, Any], context: Any = None, store: Any = None) -> Dict[str, Any]:
    store = store or get_store()
    target_trip_ids: List[str] = []
    delta_min = 5.0

    # Support SQS batch invocation from Dispatcher Lambda -> TripDispatchQueue
    if "Records" in event:
        for rec in event["Records"]:
            body = json.loads(rec.get("body", "{}"))
            target_trip_ids.extend(body.get("trip_ids", []))
            delta_min = float(body.get("delta_min", 5.0))
    else:
        target_trip_ids = [t["trip_id"] for t in store.list_trips(include_private=True)]

    processed: List[Dict[str, Any]] = []
    alerts_sent = 0

    for tid in target_trip_ids:
        for attempt in range(3):
            latest = store.get_trip(tid)
            if not latest:
                break
            expected_ver = int(latest.get("version", 1))
            next_age = min(480.0, float(latest.get("ping_age_min", 0.0)) + delta_min)
            obs_km = None
            adv_dt = delta_min

            # Keep public demo presets cycling realistically on scheduled background ticks
            preset = _PRESET_BY_ID.get(tid)
            if preset and next_age > float(preset["ping_age_min"]) + 15.0:
                next_age = float(preset["ping_age_min"])
                obs_km = float(preset.get("initial_observed_km", 220.0))
                adv_dt = None

            updated = {
                **latest,
                "ping_age_min": next_age,
            }
            try:
                result = _evaluate_and_persist(
                    store,
                    updated,
                    source="SQS_WORKER_TICK" if "Records" in event else "EVENTBRIDGE_SCHEDULE",
                    expected_version=expected_ver,
                    observed_km=obs_km,
                    advance_dt_min=adv_dt,
                    allow_external_notify=(
                        not os.environ.get("DEMO_DISPATCH_KEY")
                        or os.environ.get("ALLOW_SCHEDULED_ALERTS", "false").lower() == "true"
                    ),
                )
                if result["alert"] is not None:
                    alerts_sent += 1
                processed.append(
                    {
                        "trip_id": tid,
                        "catch_pct": result["trip"]["assessment"]["catch_pct"],
                        "decision_state": result["trip"]["assessment"]["decision_state"],
                        "alert_sent": result["alert"] is not None,
                    }
                )
                break
            except ConflictError:
                if attempt == 2:
                    processed.append({"trip_id": tid, "status": "skipped_on_conflict"})

    return {"status": "ok", "trips_evaluated": len(processed), "alerts_sent": alerts_sent, "results": processed}
