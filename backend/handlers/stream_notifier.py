"""DynamoDB Streams Lambda handler on AlertsTable -> publishes to SNS and optional Telegram Bot."""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Dict, List


_SNS_CLIENT = None


def _get_sns_client() -> Any:
    global _SNS_CLIENT
    if _SNS_CLIENT is None:
        import boto3  # type: ignore

        _SNS_CLIENT = boto3.client("sns")
    return _SNS_CLIENT


def _send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return resp.status == 200
    except Exception:
        return False


def _ddb_str(attr: Dict[str, Any], default: str = "") -> str:
    return str(attr.get("S", default))


def lambda_handler(event: Dict[str, Any], context: Any = None) -> Dict[str, Any]:
    topic_arn = os.environ.get("ALERT_TOPIC_ARN", "")
    records = event.get("Records", [])
    sent_sns = 0
    sent_tg = 0
    skipped_public = 0
    errors: List[str] = []

    for rec in records:
        if rec.get("eventName") != "INSERT":
            continue
        img = rec.get("dynamodb", {}).get("NewImage", {})
        notify_ext = img.get("notify_external")
        if notify_ext is not None and notify_ext.get("BOOL") is False:
            skipped_public += 1
            continue
        message = _ddb_str(img.get("message", {}))
        decision_state = _ddb_str(img.get("decision_state", {}), "ALERT")
        junction = _ddb_str(img.get("junction", {}), "Junction")
        if not message:
            continue

        if topic_arn:
            try:
                _get_sns_client().publish(
                    TopicArn=topic_arn,
                    Subject=f"FogLine {decision_state} - {junction}",
                    Message=message,
                )
                sent_sns += 1
            except Exception as exc:
                errors.append(str(exc))

        if _send_telegram(message):
            sent_tg += 1

    return {"status": "ok", "sns_published": sent_sns, "telegram_sent": sent_tg, "skipped_public": skipped_public, "errors": errors}
