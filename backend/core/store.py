"""Unified storage & SNS alert dispatcher with optimistic locking, dedupe, and AWS alerts persistence."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from backend.core.cedar_guardrails import CedarGuardrailEngine
from backend.core.network_graph import solve_pareto_recovery_routes
from backend.core.particle_filter import RailParticleFilter, compute_evsi_wait_value
from backend.core.probability_engine import evaluate_connection
from backend.core.rail_catalog import CORRIDOR_PRESETS
from backend.core.strands_briefing import synthesize_trip_briefing


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_now_epoch() -> float:
    return time.time()


def _to_dynamo(obj: Any) -> Any:
    if isinstance(obj, float):
        return Decimal(str(obj))
    if isinstance(obj, dict):
        return {k: _to_dynamo(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_dynamo(v) for v in obj]
    return obj


def _from_dynamo(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return int(obj) if obj == int(obj) else float(obj)
    if isinstance(obj, dict):
        return {k: _from_dynamo(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_from_dynamo(v) for v in obj]
    return obj


def _build_initial_trip(preset: Dict[str, Any]) -> Dict[str, Any]:
    pf = RailParticleFilter(
        total_km=preset.get("total_km", 440.0),
        scheduled_run_min=preset.get("scheduled_run_min", 280.0),
        num_particles=400,
    )
    pf.elapsed_min = float(preset.get("initial_elapsed_min", 200.0))
    obs_km = float(preset.get("initial_observed_km", 260.0))
    pf.positions = [max(0.0, min(pf.total_km, obs_km + pf.rng.gauss(0.0, 6.0))) for _ in range(pf.n)]
    if float(preset.get("ping_age_min", 0)) > 0:
        pf.step_advance(min(30.0, float(preset["ping_age_min"]) * 0.4), preset["visibility_m"])
    samples = pf.arrival_delay_samples(preset["visibility_m"])
    evsi = compute_evsi_wait_value(
        samples, preset["scheduled_layover_min"], preset["platform_change"], preset["mobility_profile"], preset["visibility_m"]
    )
    diag = pf.diagnostics(preset["visibility_m"], evsi_wait_value=evsi).to_dict()

    assessment = evaluate_connection(
        scheduled_layover_min=preset["scheduled_layover_min"],
        reported_delay_min=preset["reported_delay_min"],
        ping_age_min=preset["ping_age_min"],
        visibility_m=preset["visibility_m"],
        platform_change=preset["platform_change"],
        mobility_profile=preset["mobility_profile"],
        candidates=preset.get("rescue_services", []),
        last_alert_state=None,
    ).to_dict()
    pareto_routes = solve_pareto_recovery_routes(
        junction_station=preset.get("junction_code", "CNB"),
        dest_station=preset.get("dest_code", "LJN"),
        arrival_samples=samples,
        mobility_profile=preset["mobility_profile"],
        visibility_m=preset["visibility_m"],
        excluded_service=preset["leg2_train"].split()[0],
    )
    now = utc_now_iso()
    train_num = preset["leg1_train"].split()[0]
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    trip = {
        **preset,
        "leg2_status": preset.get("leg2_status", "ON_TIME"),
        "leg2_delay_min": preset.get("leg2_delay_min", 0),
        "regret_ratio": 3.5,
        "status": "ACTIVE",
        "next_check_epoch": int(time.time()) + 300,
        "train_date_key": f"{train_num}#{today_str}",
        "version": 1,
        "is_public_preset": True,
        "share_token": f"pub-{preset['trip_id']}",
        "updated_at": now,
        "last_event_ts": 0.0,
        "consecutive_safe_ticks": 0,
        "last_alert_epoch": 0.0,
        "last_alert_state": assessment["decision_state"] if assessment["should_send_alert"] else None,
        "particle_state": pf.to_state(),
        "filter_diagnostics": diag,
        "pareto_routes": pareto_routes,
        "assessment": assessment,
    }
    trip["briefing"] = synthesize_trip_briefing(trip, assessment, cedar_engine=CedarGuardrailEngine())
    return trip


class ConflictError(Exception):
    """Raised when optimistic concurrency version check fails."""


class LocalStore:
    """Zero-dependency SQLite store mirroring DynamoDB + deduplication + SNS alert log."""

    def __init__(self, data_dir: Optional[Path] = None):
        root = Path(
            data_dir
            or os.environ.get("FOGLINE_DATA_DIR", Path(__file__).resolve().parent.parent.parent / "data")
        )
        root.mkdir(parents=True, exist_ok=True)
        self.db_path = root / "fogline.db"
        self._init_db()
        self.seed_presets()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS trips (
                    trip_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telemetry_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trip_id TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_hist_trip_ts ON telemetry_history(trip_id, timestamp DESC);
                CREATE TABLE IF NOT EXISTS alerts (
                    alert_id TEXT PRIMARY KEY,
                    trip_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at DESC);
                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    response_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    def seed_presets(self) -> None:
        with self._conn() as conn:
            count = conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0]
            if count == 0:
                for preset in CORRIDOR_PRESETS.values():
                    trip = _build_initial_trip(preset)
                    conn.execute(
                        "INSERT OR REPLACE INTO trips(trip_id, version, updated_at, payload) VALUES (?, ?, ?, ?)",
                        (trip["trip_id"], trip["version"], trip["updated_at"], json.dumps(trip)),
                    )

    def get_processed_event(self, event_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not event_id:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT response_json FROM processed_events WHERE event_id = ?", (event_id,)).fetchone()
            return json.loads(row["response_json"]) if row else None

    def save_processed_event(self, event_id: Optional[str], response_payload: Dict[str, Any]) -> None:
        if not event_id:
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO processed_events(event_id, response_json, created_at) VALUES (?, ?, ?)",
                (event_id, json.dumps(response_payload), utc_now_iso()),
            )

    def list_trips(self, include_private: bool = False) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT payload FROM trips ORDER BY trip_id").fetchall()
            trips = [json.loads(r["payload"]) for r in rows]
            if include_private:
                return trips
            return [t for t in trips if t.get("is_public_preset", False)]

    def get_trip(self, trip_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT payload FROM trips WHERE trip_id = ?", (trip_id,)).fetchone()
            return json.loads(row["payload"]) if row else None

    def save_trip(self, trip: Dict[str, Any], expected_version: Optional[int] = None) -> Dict[str, Any]:
        trip_id = trip.get("trip_id") or f"trip-{secrets.token_hex(6)}"
        updated_at = trip.get("updated_at") or utc_now_iso()
        new_version = (expected_version + 1) if expected_version is not None else int(trip.get("version", 1))
        full = {
            **trip,
            "trip_id": trip_id,
            "share_token": trip.get("share_token") or secrets.token_urlsafe(12),
            "version": new_version,
            "updated_at": updated_at,
        }
        with self._conn() as conn:
            if expected_version is not None:
                cur = conn.execute(
                    "UPDATE trips SET version = ?, updated_at = ?, payload = ? WHERE trip_id = ? AND version = ?",
                    (new_version, updated_at, json.dumps(full), trip_id, expected_version),
                )
                if cur.rowcount == 0:
                    raise ConflictError(f"Concurrent update conflict on {trip_id} (expected v{expected_version})")
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO trips(trip_id, version, updated_at, payload) VALUES (?, ?, ?, ?)",
                    (trip_id, new_version, updated_at, json.dumps(full)),
                )
        return full

    def append_history(self, trip_id: str, point: Dict[str, Any]) -> Dict[str, Any]:
        ts = point.get("timestamp") or f"{utc_now_iso()}#{uuid.uuid4().hex[:6]}"
        full = {**point, "trip_id": trip_id, "timestamp": ts}
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO telemetry_history(trip_id, timestamp, payload) VALUES (?, ?, ?)",
                (trip_id, ts, json.dumps(full)),
            )
        return full

    def get_history(self, trip_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT payload FROM telemetry_history WHERE trip_id = ? ORDER BY timestamp DESC, id DESC LIMIT ?",
                (trip_id, limit),
            ).fetchall()
            return [json.loads(r["payload"]) for r in rows]

    def publish_alert(self, trip: Dict[str, Any], assessment: Dict[str, Any], source: str) -> Dict[str, Any]:
        alert_id = f"sns-{uuid.uuid4().hex[:8]}"
        now = utc_now_iso()
        viable_rescues = [r for r in assessment.get("rescue_options", []) if r.get("viable", True)]
        top_rescue = viable_rescues[0] if viable_rescues else None
        message = (
            f"[{assessment['decision_state']}] {trip['leg1_train']} -> {trip['leg2_train']} at {trip['junction']}: "
            f"{assessment['catch_pct']}% catch odds (expected +{assessment['expected_delay_min']}m delay, "
            f"ping {int(trip['ping_age_min'])}m old)."
        )
        if top_rescue:
            message += (
                f" Recommended backup: {top_rescue['service_number']} {top_rescue['service_name']} "
                f"({top_rescue['catch_pct']}% catch)."
            )
        elif assessment.get("no_viable_backup"):
            message += " No viable backup rail/bus currently available; contact station helpdesk."

        record = {
            "alert_id": alert_id,
            "trip_id": trip["trip_id"],
            "created_at": now,
            "channel": "SNS_LOCAL_SIM",
            "source": source,
            "decision_state": assessment["decision_state"],
            "catch_pct": assessment["catch_pct"],
            "cedar_policies": trip.get("_last_cedar_policies", []),
            "notify_external": bool(trip.get("_notify_external", True)),
            "message": message,
        }
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO alerts(alert_id, trip_id, created_at, payload) VALUES (?, ?, ?, ?)",
                (alert_id, trip["trip_id"], now, json.dumps(record)),
            )
        return record

    def list_alerts(self, limit: int = 25, trip_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            if trip_id:
                rows = conn.execute(
                    "SELECT payload FROM alerts WHERE trip_id = ? ORDER BY created_at DESC LIMIT ?",
                    (trip_id, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT payload FROM alerts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
            return [json.loads(r["payload"]) for r in rows]

    def save_feedback(self, trip_id: str, caught: bool, predicted_pct: int) -> Dict[str, Any]:
        return self.append_history(
            "__CALIBRATION__",
            {
                "source_trip_id": trip_id,
                "caught": bool(caught),
                "predicted_pct": int(predicted_pct),
                "source": "USER_FEEDBACK",
            },
        )

    def list_feedback(self) -> List[Dict[str, Any]]:
        return self.get_history("__CALIBRATION__", limit=200)


class AwsStore:
    """AWS DynamoDB + SNS backend (ap-southeast-2 or LocalStack) with pagination, OCC, and persisted AlertsTable."""

    def __init__(self) -> None:
        import boto3  # type: ignore
        from boto3.dynamodb.conditions import Attr, Key  # type: ignore
        from botocore.exceptions import ClientError  # type: ignore

        self._Key = Key
        self._Attr = Attr
        self._ClientError = ClientError
        endpoint_url = os.environ.get("AWS_ENDPOINT_URL")
        kwargs = {"endpoint_url": endpoint_url} if endpoint_url else {}
        self.dynamodb = boto3.resource("dynamodb", **kwargs)
        self.sns = boto3.client("sns", **kwargs)
        self.trips_table = self.dynamodb.Table(os.environ.get("TRIPS_TABLE", "fogline-trips-dev"))
        self.history_table = self.dynamodb.Table(os.environ.get("TELEMETRY_TABLE", "fogline-telemetry-dev"))
        self.alerts_table = self.dynamodb.Table(os.environ.get("ALERTS_TABLE", "fogline-alerts-dev"))
        self.topic_arn = os.environ.get("ALERT_TOPIC_ARN", "")
        if os.environ.get("SEED_DEMO_PRESETS", "true").lower() == "true":
            self.seed_presets()

    def _scan_all(self, table: Any, filter_expr: Any = None) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        scan_kwargs: Dict[str, Any] = {}
        if filter_expr is not None:
            scan_kwargs["FilterExpression"] = filter_expr
        while True:
            resp = table.scan(**scan_kwargs)
            items.extend(_from_dynamo(i) for i in resp.get("Items", []))
            if "LastEvaluatedKey" not in resp:
                break
            scan_kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return items

    def seed_presets(self) -> None:
        if not self.trips_table.scan(Limit=1).get("Items"):
            for preset in CORRIDOR_PRESETS.values():
                trip = _build_initial_trip(preset)
                trip["ttl"] = int(time.time()) + 86400 * 7
                self.trips_table.put_item(Item=_to_dynamo(trip))

    def get_processed_event(self, event_id: Optional[str]) -> Optional[Dict[str, Any]]:
        return None

    def save_processed_event(self, event_id: Optional[str], response_payload: Dict[str, Any]) -> None:
        return None

    def list_trips(self, include_private: bool = False) -> List[Dict[str, Any]]:
        flt = None if include_private else self._Attr("is_public_preset").eq(True)
        items = self._scan_all(self.trips_table, flt)
        return sorted(items, key=lambda x: x["trip_id"])

    def get_trip(self, trip_id: str) -> Optional[Dict[str, Any]]:
        item = self.trips_table.get_item(Key={"trip_id": trip_id}).get("Item")
        return _from_dynamo(item) if item else None

    def save_trip(self, trip: Dict[str, Any], expected_version: Optional[int] = None) -> Dict[str, Any]:
        trip_id = trip.get("trip_id") or f"trip-{secrets.token_hex(6)}"
        updated_at = trip.get("updated_at") or utc_now_iso()
        new_version = (expected_version + 1) if expected_version is not None else int(trip.get("version", 1))
        full = {
            **trip,
            "trip_id": trip_id,
            "share_token": trip.get("share_token") or secrets.token_urlsafe(12),
            "version": new_version,
            "updated_at": updated_at,
            "ttl": int(time.time()) + 86400 * 7,
        }
        put_kwargs: Dict[str, Any] = {"Item": _to_dynamo(full)}
        if expected_version is not None:
            put_kwargs["ConditionExpression"] = self._Attr("version").eq(expected_version)
        try:
            self.trips_table.put_item(**put_kwargs)
        except self._ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ConflictError(f"Concurrent update conflict on {trip_id}") from exc
            raise
        return full

    def append_history(self, trip_id: str, point: Dict[str, Any]) -> Dict[str, Any]:
        ts = point.get("timestamp") or f"{utc_now_iso()}#{uuid.uuid4().hex[:6]}"
        full = {**point, "trip_id": trip_id, "timestamp": ts, "ttl": int(time.time()) + 86400 * 7}
        self.history_table.put_item(Item=_to_dynamo(full))
        return full

    def get_history(self, trip_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        resp = self.history_table.query(
            KeyConditionExpression=self._Key("trip_id").eq(trip_id),
            ScanIndexForward=False,
            Limit=limit,
        )
        return [_from_dynamo(i) for i in resp.get("Items", [])]

    def publish_alert(self, trip: Dict[str, Any], assessment: Dict[str, Any], source: str) -> Dict[str, Any]:
        viable_rescues = [r for r in assessment.get("rescue_options", []) if r.get("viable", True)]
        top_rescue = viable_rescues[0] if viable_rescues else None
        message = (
            f"[{assessment['decision_state']}] {trip['leg1_train']} -> {trip['leg2_train']} at {trip['junction']}: "
            f"{assessment['catch_pct']}% catch odds."
        )
        if top_rescue:
            message += f" Backup: {top_rescue['service_number']} ({top_rescue['catch_pct']}% catch)."
        msg_id = f"alert-{uuid.uuid4().hex[:8]}"
        # AlertsTable DynamoDB Stream triggers AlertNotifierFunction -> SNS (+ optional Telegram)
        record = {
            "alert_id": msg_id,
            "trip_id": trip["trip_id"],
            "created_at": utc_now_iso(),
            "channel": "DYNAMODB_STREAM_TO_SNS",
            "source": source,
            "decision_state": assessment["decision_state"],
            "catch_pct": assessment["catch_pct"],
            "cedar_policies": trip.get("_last_cedar_policies", []),
            "junction": trip.get("junction", ""),
            "message": message,
            "notify_external": bool(trip.get("_notify_external", True)),
            "ttl": int(time.time()) + 86400 * 7,
        }
        self.alerts_table.put_item(Item=_to_dynamo(record))
        return record

    def query_due_active_trips(self, now_epoch: Optional[int] = None) -> List[Dict[str, Any]]:
        """Query StatusNextCheckIndex GSI instead of full table scan."""
        cutoff = int(now_epoch or time.time())
        resp = self.trips_table.query(
            IndexName="StatusNextCheckIndex",
            KeyConditionExpression=self._Key("status").eq("ACTIVE") & self._Key("next_check_epoch").lte(cutoff),
        )
        return [_from_dynamo(i) for i in resp.get("Items", [])]

    def list_alerts(self, limit: int = 25, trip_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if trip_id:
            resp = self.alerts_table.query(
                KeyConditionExpression=self._Key("trip_id").eq(trip_id),
                ScanIndexForward=False,
                Limit=limit,
            )
            return [_from_dynamo(i) for i in resp.get("Items", [])]
        items = self._scan_all(self.alerts_table)
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items[:limit]

    def save_feedback(self, trip_id: str, caught: bool, predicted_pct: int) -> Dict[str, Any]:
        return self.append_history(
            "__CALIBRATION__",
            {
                "source_trip_id": trip_id,
                "caught": bool(caught),
                "predicted_pct": int(predicted_pct),
                "source": "USER_FEEDBACK",
            },
        )

    def list_feedback(self) -> List[Dict[str, Any]]:
        return self.get_history("__CALIBRATION__", limit=200)


_STORE_INSTANCE: Optional[Any] = None


def get_store(force_local: bool = False, data_dir: Optional[Path] = None) -> Any:
    global _STORE_INSTANCE
    if force_local or data_dir is not None:
        return LocalStore(data_dir=data_dir)
    if _STORE_INSTANCE is not None:
        return _STORE_INSTANCE
    backend = os.environ.get("STORAGE_BACKEND", "local").lower()
    _STORE_INSTANCE = AwsStore() if backend == "aws" else LocalStore()
    return _STORE_INSTANCE
