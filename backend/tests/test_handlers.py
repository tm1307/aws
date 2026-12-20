"""Unit tests for API Gateway validation, deduplication, ordering, cooldown, OCC, and /api/verify."""

import json
import os
import tempfile
import unittest
from pathlib import Path

from backend.core.store import ConflictError, LocalStore
from backend.handlers.telemetry_tick import lambda_handler as tick_worker
from backend.handlers.trip_api import lambda_handler as trip_api


class HandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = LocalStore(data_dir=Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_invalid_inputs_return_400_never_500(self) -> None:
        for payload in [
            {"trip_id": "trip-del-cnb-01", "reported_delay_min": "abc"},
            {"trip_id": "trip-del-cnb-01", "visibility_m": float("nan")},
            {"trip_id": "trip-del-cnb-01", "scheduled_layover_min": None},
            {"trip_id": "trip-del-cnb-01", "mobility_profile": "jetpack"},
            {"trip_id": "trip-del-cnb-01", "leg2_status": "TELEPORTED"},
        ]:
            resp = trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps(payload, allow_nan=True),
                },
                store=self.store,
            )
            self.assertEqual(resp["statusCode"], 400)

    def test_duplicate_event_id_and_out_of_order_rejection(self) -> None:
        evt1 = {
            "rawPath": "/api/trips/evaluate",
            "requestContext": {"http": {"method": "POST"}},
            "body": json.dumps({
                "trip_id": "trip-del-cnb-01",
                "event_id": "evt-uniq-101",
                "event_ts": 2000,
                "reported_delay_min": 25,
                "ping_age_min": 10,
                "visibility_m": 200,
            }),
        }
        r1 = json.loads(trip_api(evt1, store=self.store)["body"])
        r2 = json.loads(trip_api(evt1, store=self.store)["body"])
        self.assertFalse(r1["duplicate_suppressed"])
        self.assertTrue(r2["duplicate_suppressed"])

        stale_ooo = json.loads(
            trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps({
                        "trip_id": "trip-del-cnb-01",
                        "event_ts": 1500,
                        "reported_delay_min": 5,
                    }),
                },
                store=self.store,
            )["body"]
        )
        self.assertTrue(stale_ooo["out_of_order_ignored"])
        self.assertEqual(stale_ooo["trip"]["reported_delay_min"], 25)

    def test_oscillation_cooldown_prevents_repeated_alerts(self) -> None:
        for delay, ping, vis in [(38, 35, 80), (1, 1, 1400), (38, 35, 80)]:
            trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps({
                        "trip_id": "trip-del-cnb-01",
                        "reported_delay_min": delay,
                        "ping_age_min": ping,
                        "visibility_m": vis,
                    }),
                },
                store=self.store,
            )
        self.assertEqual(len(self.store.list_alerts(trip_id="trip-del-cnb-01")), 1)

    def test_optimistic_concurrency_conflict_and_private_share_token(self) -> None:
        trip = self.store.get_trip("trip-del-cnb-01")
        v1 = trip["version"]
        self.store.save_trip({**trip, "reported_delay_min": 12}, expected_version=v1)
        with self.assertRaises(ConflictError):
            self.store.save_trip({**trip, "reported_delay_min": 15}, expected_version=v1)

        created = json.loads(
            trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps({"leg1_train": "12417 Exp", "junction": "CNB", "leg2_train": "12559 Exp"}),
                },
                store=self.store,
            )["body"]
        )["trip"]
        tid = created["trip_id"]
        tok = created["share_token"]

        # Private trip is omitted from public list and blocked without valid token
        listed = json.loads(trip_api({"rawPath": "/api/trips", "requestContext": {"http": {"method": "GET"}}}, store=self.store)["body"])
        self.assertFalse(any(t["trip_id"] == tid for t in listed["trips"]))

        denied = trip_api({"rawPath": f"/api/trips/{tid}", "requestContext": {"http": {"method": "GET"}}}, store=self.store)
        self.assertEqual(denied["statusCode"], 403)

        allowed = trip_api(
            {"rawPath": f"/api/trips/{tid}", "queryStringParameters": {"token": tok}, "requestContext": {"http": {"method": "GET"}}},
            store=self.store,
        )
        self.assertEqual(allowed["statusCode"], 200)

    def test_verify_endpoint_and_eventbridge_sweep(self) -> None:
        verify = json.loads(trip_api({"rawPath": "/api/verify", "requestContext": {"http": {"method": "GET"}}}, store=self.store)["body"])
        self.assertTrue(verify["all_passed"])
        self.assertLessEqual(verify["max_abs_error"], 0.015)

        sweep = tick_worker({}, store=self.store)
        self.assertEqual(sweep["status"], "ok")
        self.assertEqual(sweep["trips_evaluated"], 4)

        staged_health = trip_api(
            {
                "rawPath": "/dev/api/health",
                "requestContext": {"stage": "dev", "http": {"method": "GET"}},
            },
            store=self.store,
        )
        self.assertEqual(staged_health["statusCode"], 200)
        self.assertEqual(json.loads(staged_health["body"])["status"], "ok")

        api_sweep = trip_api(
            {
                "rawPath": "/dev/api/eventbridge/sweep",
                "requestContext": {"stage": "dev", "http": {"method": "POST"}},
            },
            store=self.store,
        )
        self.assertEqual(api_sweep["statusCode"], 200)

        cfg = trip_api(
            {
                "rawPath": "/dev/config.json",
                "requestContext": {"stage": "dev", "http": {"method": "GET"}},
            },
            store=self.store,
        )
        self.assertEqual(cfg["statusCode"], 200)
        self.assertEqual(json.loads(cfg["body"])["apiBase"], "/dev")

        redir = trip_api(
            {
                "rawPath": "/dev",
                "requestContext": {"stage": "dev", "http": {"method": "GET"}},
            },
            store=self.store,
        )
        self.assertEqual(redir["statusCode"], 302)

    def test_custom_corridor_matching_and_preset_tick_wraparound(self) -> None:
        zrh_trip = json.loads(
            trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps(
                        {
                            "leg1_origin": "Zurich HB (ZRH)",
                            "leg1_train": "EC 195",
                            "junction": "Munich Hbf (MUC)",
                            "leg2_train": "ICE 504",
                            "destination": "Berlin Hbf (BER)",
                            "scheduled_layover_min": 35,
                            "reported_delay_min": 16,
                        }
                    ),
                },
                store=self.store,
            )["body"]
        )["trip"]
        self.assertEqual(zrh_trip["junction_code"], "MUC")
        self.assertEqual(zrh_trip["block_stations"][-1]["code"], "MUC")
        self.assertGreater(zrh_trip["filter_diagnostics"]["pos_mean_km"], 50.0)
        self.assertNotIn("12420", [r["service_number"] for r in zrh_trip["rescue_services"]])

        cdg_trip = json.loads(
            trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps(
                        {
                            "leg1_train": "12057 Jan Shatabdi",
                            "junction": "Chandigarh (CDG)",
                            "leg2_train": "52453 Himalayan Queen",
                        }
                    ),
                },
                store=self.store,
            )["body"]
        )["trip"]
        self.assertEqual(cdg_trip["junction_code"], "CDG")
        self.assertIn("14795", [r["service_number"] for r in cdg_trip["rescue_services"]])

        # Preset trip ping_age_min wraps cleanly instead of climbing to 480m indefinitely
        clear = self.store.get_trip("trip-clear-04")
        self.store.save_trip({**clear, "ping_age_min": 16.0})
        tick_worker({"Records": [{"body": json.dumps({"trip_ids": ["trip-clear-04"], "delta_min": 5.0})}]}, store=self.store)
        refreshed = self.store.get_trip("trip-clear-04")
        self.assertEqual(refreshed["ping_age_min"], 2.0)

    def test_cedar_guardrails_and_strands_briefing(self) -> None:
        from backend.core.cedar_guardrails import CedarGuardrailEngine

        cedar = CedarGuardrailEngine()
        blocked_watch = cedar.evaluate_alert({
            "leg2_status": "ON_TIME", "catch_pct": 55, "ping_age_min": 18,
            "fog_regime": "MODERATE_FOG", "last_alert_state": "NONE", "alert_cooldown_active": False,
        })
        self.assertEqual(blocked_watch.decision, "DENY")
        self.assertIn("forbid-watch-false-panic", blocked_watch.matched_forbids)

        allowed_switch = cedar.evaluate_alert({
            "leg2_status": "ON_TIME", "catch_pct": 18, "ping_age_min": 40,
            "fog_regime": "DENSE_FOG", "last_alert_state": "NONE", "alert_cooldown_active": False,
        })
        self.assertEqual(allowed_switch.decision, "ALLOW")
        self.assertIn("permit-urgent-switch-low-catch", allowed_switch.matched_permits)


if __name__ == "__main__":
    unittest.main()
