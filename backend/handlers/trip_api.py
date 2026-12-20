"""API Gateway HTTP API Lambda handler integrating Particle Filter, Pareto Graph Solver, Cedar, Weather & Metrics."""

from __future__ import annotations

import hmac
import math
import os
import random
import re
import secrets
import time
from typing import Any, Dict, Optional

from backend.core.cedar_guardrails import CedarGuardrailEngine
from backend.core.event_pipeline import PIPELINE_METRICS
from backend.core.network_graph import SCHEDULED_SERVICES, STATIONS, solve_pareto_recovery_routes
from backend.core.particle_filter import RailParticleFilter, compute_evsi_wait_value
from backend.core.probability_engine import (
    MOBILITY_MULTIPLIERS,
    PLATFORM_TRANSFER_BASE_MIN,
    VALID_LEG2_STATUSES,
    compute_delay_distribution,
    compute_transfer_distribution,
    evaluate_connection,
)
from backend.core.rail_catalog import CORRIDOR_PRESETS, FOG_ESCALATION_STEPS
from backend.core.store import ConflictError, get_store, utc_now_iso
from backend.core.strands_briefing import synthesize_trip_briefing
from backend.core.weather_feed import fetch_station_weather
from backend.core.backtest import run_fog_day_backtest, summarize_calibration
from backend.handlers.common import get_method, get_path, json_response, parse_body


ALERT_COOLDOWN_SECONDS = 900.0


def _validate_finite_number(val: Any, name: str, min_val: float, max_val: float) -> float:
    if val is None or isinstance(val, bool):
        raise ValueError(f"{name} must be a number between {min_val} and {max_val}")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a valid number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite (NaN/Infinity rejected)")
    if num < min_val or num > max_val:
        raise ValueError(f"{name} must be between {min_val} and {max_val}")
    return num


def _validate_trip_updates(body: Dict[str, Any]) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    numeric_bounds = {
        "scheduled_layover_min": (0.0, 720.0),
        "reported_delay_min": (0.0, 720.0),
        "ping_age_min": (0.0, 480.0),
        "visibility_m": (20.0, 5000.0),
        "leg2_delay_min": (0.0, 720.0),
        "regret_ratio": (1.2, 8.0),
        "event_ts": (0.0, 1e12),
        "observed_km": (0.0, 2000.0),
        "advance_dt_min": (0.0, 120.0),
    }
    for key, (lo, hi) in numeric_bounds.items():
        if key in body:
            if body[key] is None and key in ("observed_km", "advance_dt_min"):
                continue
            cleaned[key] = _validate_finite_number(body[key], key, lo, hi)

    if "platform_change" in body:
        val = str(body["platform_change"])
        if val not in PLATFORM_TRANSFER_BASE_MIN:
            raise ValueError(f"Invalid platform_change: {val}")
        cleaned["platform_change"] = val

    if "mobility_profile" in body:
        val = str(body["mobility_profile"])
        if val not in MOBILITY_MULTIPLIERS:
            raise ValueError(f"Invalid mobility_profile: {val}")
        cleaned["mobility_profile"] = val

    if "leg2_status" in body:
        val = str(body["leg2_status"]).upper()
        if val not in VALID_LEG2_STATUSES:
            raise ValueError(f"Invalid leg2_status: {val}")
        cleaned["leg2_status"] = val

    for text_field in ("title", "passenger_label", "leg1_train", "leg1_origin", "junction", "leg2_train", "destination"):
        if text_field in body:
            txt = str(body[text_field]).strip()
            if not txt or len(txt) > 120:
                raise ValueError(f"{text_field} must be 1..120 characters")
            cleaned[text_field] = txt

    if "rescue_services" in body:
        if not isinstance(body["rescue_services"], list):
            raise ValueError("rescue_services must be a list")
        cleaned["rescue_services"] = body["rescue_services"]

    return cleaned


def _sync_particle_filter(
    trip: Dict[str, Any],
    observed_km: Optional[float] = None,
    advance_dt_min: Optional[float] = None,
) -> tuple[Dict[str, Any], Dict[str, Any], list[float]]:
    if "particle_state" in trip:
        pf = RailParticleFilter.from_state(trip["particle_state"])
    else:
        pf = RailParticleFilter(
            total_km=trip.get("total_km", 440.0),
            scheduled_run_min=trip.get("scheduled_run_min", 280.0),
            num_particles=400,
        )
        pf.elapsed_min = float(trip.get("initial_elapsed_min", 200.0))
        init_km = float(trip.get("initial_observed_km", pf.total_km * 0.62))
        pf.positions = [max(0.0, min(pf.total_km, init_km + pf.rng.gauss(0.0, 5.0))) for _ in range(pf.n)]

    if advance_dt_min is not None and advance_dt_min > 0:
        pf.step_advance(advance_dt_min, trip["visibility_m"])
    if observed_km is not None:
        pf.update_observation(observed_km, sensor_sigma_km=4.5)

    samples = pf.arrival_delay_samples(trip["visibility_m"])
    evsi = compute_evsi_wait_value(
        samples,
        trip["scheduled_layover_min"],
        trip["platform_change"],
        trip["mobility_profile"],
        trip["visibility_m"],
    )
    diag = pf.diagnostics(trip["visibility_m"], evsi_wait_value=evsi).to_dict()
    return pf.to_state(), diag, samples


def _is_demo_authorized(event: Dict[str, Any]) -> bool:
    expected = os.environ.get("DEMO_DISPATCH_KEY", "")
    if not expected:
        return True
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    provided = str(headers.get("x-demo-key", ""))
    return bool(provided) and hmac.compare_digest(provided, expected)


def _extract_station_code(label: str, fallback: str) -> str:
    m = re.search(r"\(([A-Za-z0-9]{2,6})\)", label or "")
    if m:
        return m.group(1).upper()
    letters = re.sub(r"[^A-Za-z]", "", label or "")
    return letters[:4].upper() if letters else fallback


def _resolve_custom_corridor(cleaned: Dict[str, Any]) -> Dict[str, Any]:
    """Match a custom junction to an existing corridor preset or synthesize clean route metadata."""
    junc_label = cleaned.get("junction", "Kanpur Central (CNB)")
    j_code = _extract_station_code(junc_label, "JNC")
    for preset in CORRIDOR_PRESETS.values():
        if preset["junction_code"].upper() == j_code or j_code in preset["junction"].upper():
            base = dict(preset)
            orig = cleaned.get("leg1_origin") or base["leg1_origin"]
            dest = cleaned.get("destination") or base["destination"]
            return {
                **base,
                "leg1_origin": orig,
                "origin_code": _extract_station_code(orig, base["origin_code"]),
                "junction": junc_label,
                "junction_code": base["junction_code"],
                "destination": dest,
                "dest_code": _extract_station_code(dest, base["dest_code"]),
            }

    orig = cleaned.get("leg1_origin") or "Origin Station"
    dest = cleaned.get("destination") or "Destination"
    o_code = _extract_station_code(orig, "ORG")
    d_code = _extract_station_code(dest, "DST")
    return {
        "passenger_label": cleaned.get("passenger_label", "Custom Trip"),
        "leg1_origin": orig,
        "origin_code": o_code,
        "junction": junc_label,
        "junction_code": j_code,
        "destination": dest,
        "dest_code": d_code,
        "total_km": 240.0,
        "scheduled_run_min": 165.0,
        "initial_elapsed_min": 120.0,
        "initial_observed_km": 152.0,
        "block_stations": [
            {"code": o_code, "name": orig.split("(")[0].strip(), "km": 0},
            {"code": "MID", "name": "Midpoint Signal", "km": 120},
            {"code": j_code, "name": junc_label.split("(")[0].strip(), "km": 240},
        ],
        "scheduled_layover_min": 40,
        "reported_delay_min": 18,
        "ping_age_min": 22,
        "visibility_m": 180,
        "platform_change": "adjacent_footbridge",
        "mobility_profile": "solo_light",
        "rescue_services": [
            {
                "service_number": f"{j_code}-EXP-1",
                "service_name": f"Next Express to {dest.split('(')[0].strip()}",
                "departure_offset_after_leg2_min": 35,
                "platform": "PF 2",
                "platform_change": "adjacent_footbridge",
                "availability": "Seats open",
                "seats_available": 24,
                "status": "RUNNING",
            },
            {
                "service_number": f"{j_code}-COACH-2",
                "service_name": f"Intercity Coach -> {d_code}",
                "departure_offset_after_leg2_min": 65,
                "platform": "Station Gate 1",
                "platform_change": "cross_concourse",
                "availability": "Confirmed",
                "seats_available": 18,
                "status": "RUNNING",
            },
        ],
    }


def _evaluate_and_persist(
    store: Any,
    trip: Dict[str, Any],
    source: str,
    expected_version: Optional[int] = None,
    bypass_cooldown: bool = False,
    observed_km: Optional[float] = None,
    advance_dt_min: Optional[float] = None,
    allow_external_notify: bool = True,
) -> Dict[str, Any]:
    t0 = time.perf_counter()
    now_epoch = time.time()
    last_alert_epoch = float(trip.get("last_alert_epoch", 0.0))
    last_alert_state = trip.get("last_alert_state")
    cooldown_active = (not bypass_cooldown) and (last_alert_epoch > 0.0) and ((now_epoch - last_alert_epoch) < ALERT_COOLDOWN_SECONDS)

    p_state, p_diag, arrival_samples = _sync_particle_filter(trip, observed_km=observed_km, advance_dt_min=advance_dt_min)
    trip["particle_state"] = p_state
    trip["filter_diagnostics"] = p_diag

    assessment = evaluate_connection(
        scheduled_layover_min=trip["scheduled_layover_min"],
        reported_delay_min=trip["reported_delay_min"],
        ping_age_min=trip["ping_age_min"],
        visibility_m=trip["visibility_m"],
        platform_change=trip["platform_change"],
        mobility_profile=trip["mobility_profile"],
        candidates=trip.get("rescue_services", []),
        last_alert_state=last_alert_state,
        leg2_status=trip.get("leg2_status", "ON_TIME"),
        leg2_delay_min=trip.get("leg2_delay_min", 0.0),
        alert_cooldown_active=cooldown_active,
        regret_ratio=float(trip.get("regret_ratio", 3.5)),
    ).to_dict()

    pareto_routes = solve_pareto_recovery_routes(
        junction_station=trip.get("junction_code", "CNB"),
        dest_station=trip.get("dest_code", "LJN"),
        arrival_samples=arrival_samples,
        mobility_profile=trip["mobility_profile"],
        visibility_m=trip["visibility_m"],
        excluded_service=trip["leg2_train"].split()[0],
    )
    trip["pareto_routes"] = pareto_routes

    trip["_cooldown_active"] = cooldown_active
    briefing = synthesize_trip_briefing(trip, assessment, cedar_engine=CedarGuardrailEngine())
    cedar_decision = briefing["cedar_decision"]
    trip.pop("_cooldown_active", None)

    alert_record = None
    if assessment["should_send_alert"] and cedar_decision["decision"] == "ALLOW":
        trip["_last_cedar_policies"] = cedar_decision["determining_policies"]
        trip["_notify_external"] = allow_external_notify
        alert_record = store.publish_alert(trip, assessment, source=source)
        trip.pop("_last_cedar_policies", None)
        trip.pop("_notify_external", None)
        trip["last_alert_state"] = assessment["decision_state"]
        trip["last_alert_epoch"] = now_epoch
        trip["consecutive_safe_ticks"] = 0
        PIPELINE_METRICS.sns_alerts_sent += 1
    elif assessment["should_send_alert"] and cedar_decision["decision"] == "DENY":
        PIPELINE_METRICS.cedar_suppressed += 1
    elif assessment["decision_state"] == "SAFE":
        safe_count = int(trip.get("consecutive_safe_ticks", 0)) + 1
        trip["consecutive_safe_ticks"] = safe_count
        if safe_count >= 2 or not cooldown_active:
            trip["last_alert_state"] = None
    else:
        trip["consecutive_safe_ticks"] = 0

    trip["briefing"] = briefing
    trip["assessment"] = assessment
    trip["status"] = trip.get("status", "ACTIVE")
    trip["next_check_epoch"] = int(now_epoch) + 300
    trip["updated_at"] = utc_now_iso()
    saved = store.save_trip(trip, expected_version=expected_version)
    store.append_history(
        saved["trip_id"],
        {
            "reported_delay_min": saved["reported_delay_min"],
            "ping_age_min": saved["ping_age_min"],
            "visibility_m": saved["visibility_m"],
            "catch_pct": assessment["catch_pct"],
            "decision_state": assessment["decision_state"],
            "ess": p_diag["effective_sample_size"],
            "source": source,
        },
    )
    PIPELINE_METRICS.events_processed += 1
    PIPELINE_METRICS.record_latency((time.perf_counter() - t0) * 1000.0)
    return {"trip": saved, "alert": alert_record}


def _independent_mc_check(trip: Dict[str, Any], samples: int = 25000, seed: int = 17) -> float:
    """Independent correlated Monte Carlo check (Gaussian copula) for live audit proof."""
    if trip.get("leg2_status") == "CANCELLED":
        return 0.0
    lay = float(trip["scheduled_layover_min"]) + (
        float(trip.get("leg2_delay_min", 0.0)) if trip.get("leg2_status") == "DELAYED" else 0.0
    )
    dp = compute_delay_distribution(trip["reported_delay_min"], trip["ping_age_min"], trip["visibility_m"])
    tp = compute_transfer_distribution(trip["platform_change"], trip["mobility_profile"], trip["visibility_m"])
    rng = random.Random(seed)
    catches = 0
    d_min = dp["d_min"]
    mu_d, sig_d = dp["mu_d"], dp["sigma_d"]
    mu_t, sig_t = tp["mu_t"], tp["sigma_t"]
    rho = float(tp.get("congestion_rho", 0.0))
    perp = math.sqrt(max(1e-6, 1.0 - rho * rho))
    for _ in range(samples):
        z1 = rng.gauss(0.0, 1.0)
        z2 = rng.gauss(0.0, 1.0)
        u2 = rho * z1 + perp * z2
        d1 = d_min + math.exp(mu_d + sig_d * z1)
        tx = math.exp(mu_t + sig_t * u2)
        if d1 + tx <= lay:
            catches += 1
    return round(catches / samples, 4)


_CACHED_BACKTEST: Optional[Dict[str, Any]] = None


def _get_backtest_summary() -> Dict[str, Any]:
    global _CACHED_BACKTEST
    if _CACHED_BACKTEST is None:
        _CACHED_BACKTEST = run_fog_day_backtest()
    return _CACHED_BACKTEST


def lambda_handler(event: Dict[str, Any], context: Any = None, store: Any = None) -> Dict[str, Any]:
    store = store or get_store()
    method = get_method(event)
    path = get_path(event)
    query = event.get("queryStringParameters") or {}

    if method == "OPTIONS":
        return json_response(200, {"ok": True})

    if method in ("GET", "HEAD") and not path.startswith("/api/"):
        import mimetypes
        from pathlib import Path

        stage = (event.get("requestContext") or {}).get("stage")
        raw_path = event.get("rawPath") or "/"
        if stage and stage != "$default" and raw_path == f"/{stage}":
            return {
                "statusCode": 302,
                "headers": {"Location": f"/{stage}/"},
                "body": "",
            }
        rel = path.lstrip("/") or "index.html"
        if rel == "config.json":
            api_base = f"/{stage}" if stage and stage != "$default" else ""
            return json_response(200, {"apiBase": api_base})
        frontend_dir = (Path(__file__).resolve().parent.parent.parent / "frontend").resolve()
        target = (frontend_dir / rel).resolve()
        if str(target).startswith(str(frontend_dir)) and target.is_file():
            ctype, _ = mimetypes.guess_type(str(target))
            return {
                "statusCode": 200,
                "headers": {"Content-Type": ctype or "application/octet-stream"},
                "body": "" if method == "HEAD" else target.read_text(encoding="utf-8"),
            }

    if method == "GET" and path.rstrip("/") == "/api/health":
        import os

        return json_response(
            200,
            {
                "status": "ok",
                "service": "FogLine",
                "region": os.environ.get("AWS_REGION", "ap-southeast-2"),
                "storage_backend": os.environ.get("STORAGE_BACKEND", "local"),
                "trips_count": len(store.list_trips(include_private=False)),
            },
        )

    if method == "POST" and path.rstrip("/") == "/api/eventbridge/sweep":
        from backend.handlers.telemetry_tick import lambda_handler as tick_worker

        return json_response(200, tick_worker({}, store=store))

    if method == "GET" and path.rstrip("/") == "/api/trips":
        return json_response(
            200,
            {
                "trips": store.list_trips(include_private=False),
                "escalation_steps": FOG_ESCALATION_STEPS,
            },
        )

    if method == "GET" and path.rstrip("/") == "/api/alerts":
        return json_response(200, {"alerts": store.list_alerts(trip_id=query.get("trip_id"))})

    if method == "GET" and path.rstrip("/") == "/api/metrics":
        return json_response(200, {"metrics": PIPELINE_METRICS.snapshot()})

    if method == "GET" and path.rstrip("/") == "/api/network":
        return json_response(
            200,
            {
                "stations": STATIONS,
                "scheduled_services_count": len(SCHEDULED_SERVICES),
            },
        )

    if method == "GET" and path.rstrip("/") == "/api/backtest":
        return json_response(200, _get_backtest_summary())

    if method == "GET" and path.rstrip("/") == "/api/calibration":
        return json_response(200, summarize_calibration(store.list_feedback()))

    if method == "POST" and path.rstrip("/").endswith("/feedback"):
        parts = [seg for seg in path.split("/") if seg]
        trip_id = (event.get("pathParameters") or {}).get("trip_id") or (parts[-2] if len(parts) >= 3 else "")
        try:
            body = parse_body(event)
        except Exception as exc:
            return json_response(400, {"error": f"Invalid JSON body: {exc}"})
        if not isinstance(body.get("caught"), bool):
            return json_response(400, {"error": "'caught' must be boolean true/false"})
        trip = store.get_trip(trip_id or "")
        if not trip:
            return json_response(404, {"error": f"Unknown trip_id: {trip_id}"})
        predicted_pct = int(trip.get("assessment", {}).get("catch_pct", 50))
        fb = store.save_feedback(trip_id, body["caught"], predicted_pct)
        return json_response(200, {"feedback": fb, "calibration": summarize_calibration(store.list_feedback())})

    if method == "GET" and path.startswith("/api/weather/"):
        station_code = path.rstrip("/").split("/")[-1].upper()
        offline = query.get("offline", "false").lower() == "true"
        return json_response(200, {"weather": fetch_station_weather(station_code, force_offline=offline)})

    if method == "GET" and path.rstrip("/") == "/api/verify":
        trips = store.list_trips(include_private=False)
        checks = []
        for t in trips:
            prod_p = float(t["assessment"]["catch_probability"])
            mc_p = _independent_mc_check(t, samples=25000)
            abs_err = round(abs(prod_p - mc_p), 4)
            checks.append(
                {
                    "trip_id": t["trip_id"],
                    "title": t["title"],
                    "quadrature_prob": prod_p,
                    "monte_carlo_prob": mc_p,
                    "abs_error": abs_err,
                    "passed": abs_err <= 0.015,
                }
            )
        max_err = max((c["abs_error"] for c in checks), default=0.0)
        return json_response(
            200,
            {
                "method": "Correlated Gaussian-Copula Simpson Quadrature vs 25,000-sample Correlated Monte Carlo",
                "max_abs_error": round(max_err, 4),
                "all_passed": all(c["passed"] for c in checks),
                "checks": checks,
            },
        )

    if method == "POST" and path.rstrip("/") == "/api/trips/evaluate":
        try:
            body = parse_body(event)
            cleaned = _validate_trip_updates(body)
        except ValueError as exc:
            PIPELINE_METRICS.push_dlq({"path": path, "raw": event.get("body", "")[:200]}, str(exc))
            return json_response(400, {"error": str(exc)})
        except Exception as exc:
            PIPELINE_METRICS.push_dlq({"path": path}, str(exc))
            return json_response(400, {"error": f"Invalid request payload: {exc}"})

        event_id = body.get("event_id")
        cached = store.get_processed_event(event_id)
        if cached is not None:
            PIPELINE_METRICS.duplicates_suppressed += 1
            return json_response(200, {**cached, "duplicate_suppressed": True})

        obs_km = cleaned.pop("observed_km", None)
        adv_dt = cleaned.pop("advance_dt_min", None)
        trip_id = body.get("trip_id")
        demo_auth = _is_demo_authorized(event)

        for attempt in range(3):
            existing = store.get_trip(trip_id) if trip_id else None
            if existing:
                incoming_ts = cleaned.get("event_ts")
                last_ts = float(existing.get("last_event_ts", 0.0))
                if incoming_ts is not None and incoming_ts < last_ts:
                    PIPELINE_METRICS.out_of_order_dropped += 1
                    store.append_history(
                        existing["trip_id"],
                        {
                            "reported_delay_min": cleaned.get("reported_delay_min", existing["reported_delay_min"]),
                            "ping_age_min": cleaned.get("ping_age_min", existing["ping_age_min"]),
                            "source": "STALE_OUT_OF_ORDER_DROPPED",
                        },
                    )
                    return json_response(200, {"trip": existing, "alert": None, "out_of_order_ignored": True})

                trip = {**existing, **cleaned}
                if incoming_ts is not None:
                    trip["last_event_ts"] = incoming_ts
                if demo_auth and body.get("reset_alert_state"):
                    trip["last_alert_state"] = None
                    trip["last_alert_epoch"] = 0.0
                    trip["consecutive_safe_ticks"] = 0
                expected_ver = int(existing.get("version", 1))
                source = str(body.get("source", "LIVE_SIMULATOR"))[:60]
                bypass_cd = demo_auth and bool(body.get("bypass_cooldown", False))
            else:
                base = _resolve_custom_corridor(cleaned)
                new_id = f"trip-{secrets.token_hex(6)}"
                trip = {
                    **base,
                    **cleaned,
                    "trip_id": new_id,
                    "is_public_preset": False,
                    "share_token": secrets.token_urlsafe(12),
                    "version": 1,
                    "last_event_ts": cleaned.get("event_ts", 0.0),
                    "last_alert_state": None,
                    "last_alert_epoch": 0.0,
                    "consecutive_safe_ticks": 0,
                    "title": cleaned.get("title")
                    or f"{base['leg1_origin']} -> {cleaned.get('junction', base['junction'])} -> {base['destination']}",
                    "rescue_services": cleaned.get("rescue_services") or base["rescue_services"],
                }
                expected_ver = None
                source = "CUSTOM_TRIP"
                bypass_cd = True

            try:
                result = _evaluate_and_persist(
                    store,
                    trip,
                    source=source,
                    expected_version=expected_ver,
                    bypass_cooldown=bypass_cd,
                    observed_km=obs_km,
                    advance_dt_min=adv_dt,
                    allow_external_notify=demo_auth,
                )
                store.save_processed_event(event_id, result)
                return json_response(200, {**result, "duplicate_suppressed": False})
            except ConflictError:
                PIPELINE_METRICS.occ_retries += 1
                if attempt == 2:
                    return json_response(409, {"error": "Concurrent update conflict; please retry."})

    if method == "POST" and (path.endswith("/tick") or path.endswith("/ping")):
        is_ping = path.endswith("/ping")
        parts = [seg for seg in path.split("/") if seg]
        trip_id = (event.get("pathParameters") or {}).get("trip_id") or (parts[-2] if len(parts) >= 3 else "")
        try:
            body = parse_body(event)
        except Exception as exc:
            return json_response(400, {"error": f"Invalid JSON body: {exc}"})

        for attempt in range(3):
            trip = store.get_trip(trip_id or "")
            if not trip:
                return json_response(404, {"error": f"Unknown trip_id: {trip_id}"})
            expected_ver = int(trip.get("version", 1))
            updated = {**trip}

            if is_ping:
                try:
                    obs_km = _validate_finite_number(
                        body.get("observed_km", trip.get("total_km", 440.0) * 0.72),
                        "observed_km",
                        0.0,
                        float(trip.get("total_km", 440.0)),
                    )
                except ValueError as exc:
                    return json_response(400, {"error": str(exc)})
                updated["ping_age_min"] = 0.0
                source = f"BLOCK_PING:{int(obs_km)}km"
                obs_arg: Optional[float] = obs_km
                adv_arg: Optional[float] = None
                bypass_cd = False
            else:
                step_index = body.get("step_index")
                if step_index is not None:
                    try:
                        idx = int(step_index)
                    except (TypeError, ValueError):
                        return json_response(400, {"error": "step_index must be an integer"})
                    if idx < 0 or idx >= len(FOG_ESCALATION_STEPS):
                        return json_response(400, {"error": f"Invalid step_index: {step_index}"})
                    step = FOG_ESCALATION_STEPS[idx]
                    updated["reported_delay_min"] = step["reported_delay_min"]
                    updated["ping_age_min"] = step["ping_age_min"]
                    updated["visibility_m"] = step["visibility_m"]
                    if idx == 0:
                        updated["last_alert_state"] = None
                        updated["last_alert_epoch"] = 0.0
                        updated["consecutive_safe_ticks"] = 0
                    source = f"REPLAY_STEP:{step['step_label']}"
                    obs_arg = step.get("observed_km")
                    adv_arg = 12.0 if obs_arg is None else None
                    bypass_cd = True
                else:
                    try:
                        delta = _validate_finite_number(body.get("delta_min", 5), "delta_min", 0.0, 120.0)
                    except ValueError as exc:
                        return json_response(400, {"error": str(exc)})
                    updated["ping_age_min"] = min(480.0, float(updated.get("ping_age_min", 0.0)) + delta)
                    source = "GPS_BLACKOUT_TICK"
                    obs_arg = None
                    adv_arg = delta
                    bypass_cd = False

            try:
                result = _evaluate_and_persist(
                    store,
                    updated,
                    source=source,
                    expected_version=expected_ver,
                    bypass_cooldown=bypass_cd,
                    observed_km=obs_arg,
                    advance_dt_min=adv_arg,
                    allow_external_notify=_is_demo_authorized(event),
                )
                return json_response(200, result)
            except ConflictError:
                PIPELINE_METRICS.occ_retries += 1
                if attempt == 2:
                    return json_response(409, {"error": "Concurrent tick conflict; please retry."})

    if method == "GET" and path.startswith("/api/trips/"):
        trip_id = (event.get("pathParameters") or {}).get("trip_id") or path.rstrip("/").split("/")[-1]
        trip = store.get_trip(trip_id)
        if not trip:
            return json_response(404, {"error": f"Unknown trip_id: {trip_id}"})
        if not trip.get("is_public_preset", False):
            token = query.get("token") or (event.get("headers") or {}).get("x-share-token")
            if token != trip.get("share_token"):
                return json_response(403, {"error": "Valid share token required for private trip"})
        return json_response(200, {"trip": trip, "history": store.get_history(trip_id, limit=25)})

    return json_response(404, {"error": f"Route not found: {method} {path}"})
