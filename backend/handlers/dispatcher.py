"""EventBridge -> Dispatcher Lambda: queries StatusNextCheckIndex GSI and fans out to SQS by train/date."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List

from backend.core.store import get_store


def lambda_handler(event: Dict[str, Any], context: Any = None, store: Any = None) -> Dict[str, Any]:
    store = store or get_store()
    now_epoch = int(time.time())
    if hasattr(store, "query_due_active_trips"):
        due_trips = store.query_due_active_trips(now_epoch=now_epoch)
    else:
        due_trips = store.list_trips(include_private=True)

    queue_url = os.environ.get("DISPATCH_QUEUE_URL", "")
    # Group trips sharing the same Leg 1 train_date_key so particle filtering runs once per train
    grouped: Dict[str, List[str]] = {}
    for t in due_trips:
        key = t.get("train_date_key") or t["trip_id"]
        grouped.setdefault(key, []).append(t["trip_id"])

    dispatched = 0
    if queue_url and grouped:
        import boto3  # type: ignore

        sqs = boto3.client("sqs")
        for train_key, trip_ids in grouped.items():
            sqs.send_message(
                QueueUrl=queue_url,
                MessageBody=json.dumps({"train_date_key": train_key, "trip_ids": trip_ids, "delta_min": 5.0}),
            )
            dispatched += 1

    return {
        "status": "ok",
        "due_trips": len(due_trips),
        "train_batches_enqueued": dispatched,
        "train_keys": list(grouped.keys()),
    }
