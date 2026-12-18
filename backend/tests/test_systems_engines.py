"""Unit tests for Bayesian Particle Filter, Time-Expanded Pareto Graph, Weather Bridge, and Metrics."""

import json
import tempfile
import unittest
from pathlib import Path

from backend.core.network_graph import solve_pareto_recovery_routes
from backend.core.particle_filter import RailParticleFilter, compute_evsi_wait_value, fog_speed_cap_kmh
from backend.core.store import LocalStore
from backend.core.weather_feed import fetch_station_weather
from backend.handlers.trip_api import lambda_handler as trip_api


class SystemsEngineTests(unittest.TestCase):
    def test_particle_filter_blackout_widens_and_ping_resamples(self) -> None:
        pf = RailParticleFilter(total_km=440.0, scheduled_run_min=280.0, num_particles=400)
        pf.positions = [240.0 + (i % 10) for i in range(400)]
        pf.step_advance(dt_min=25.0, visibility_m=60.0)
        spread_before = pf.diagnostics(60.0).pos_p90_km - pf.diagnostics(60.0).pos_p10_km
        self.assertLess(fog_speed_cap_kmh(60.0), 70.0)

        pf.update_observation(observed_km=pf.diagnostics(60.0).pos_mean_km, sensor_sigma_km=3.0)
        diag_after = pf.diagnostics(60.0)
        spread_after = diag_after.pos_p90_km - diag_after.pos_p10_km
        self.assertEqual(diag_after.bayes_updates_count, 1)
        self.assertLess(spread_after, spread_before + 2.0)

    def test_time_expanded_pareto_solver_finds_1hop_and_2hop_routes(self) -> None:
        samples = [18.0, 22.0, 25.0, 30.0, 36.0, 42.0]
        routes = solve_pareto_recovery_routes(
            junction_station="CNB",
            dest_station="LJN",
            arrival_samples=samples,
            mobility_profile="family_luggage",
            visibility_m=90.0,
            excluded_service="12180",
            max_hops=2,
        )
        self.assertGreaterEqual(len(routes), 3)
        self.assertTrue(any(r["hops"] == 2 for r in routes))
        self.assertTrue(any(r["pareto_optimal"] for r in routes))
        self.assertFalse(any("12180" in r["route_id"] for r in routes))

    def test_evsi_and_weather_offline_fallback(self) -> None:
        evsi = compute_evsi_wait_value([10.0, 15.0, 24.0, 35.0, 42.0], 35.0, "adjacent_footbridge", "solo_light", 150.0)
        self.assertGreaterEqual(evsi, 0.0)
        w = fetch_station_weather("CNB", fallback_visibility_m=140.0, force_offline=True)
        self.assertEqual(w["station"], "CNB")
        self.assertEqual(w["visibility_m"], 140.0)
        self.assertEqual(w["source"], "DETERMINISTIC_OFFLINE_FALLBACK")

    def test_block_ping_metrics_and_dlq_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=Path(tmp))
            ping_resp = trip_api(
                {
                    "rawPath": "/api/trips/trip-del-cnb-01/ping",
                    "pathParameters": {"trip_id": "trip-del-cnb-01"},
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps({"observed_km": 310.0}),
                },
                store=store,
            )
            self.assertEqual(ping_resp["statusCode"], 200)
            trip = json.loads(ping_resp["body"])["trip"]
            self.assertEqual(trip["ping_age_min"], 0.0)
            self.assertEqual(trip["filter_diagnostics"]["bayes_updates_count"], 1)

            # Trigger DLQ via malformed input
            bad_resp = trip_api(
                {
                    "rawPath": "/api/trips/evaluate",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps({"trip_id": "trip-del-cnb-01", "reported_delay_min": "bad"}),
                },
                store=store,
            )
            self.assertEqual(bad_resp["statusCode"], 400)

            metrics = json.loads(trip_api({"rawPath": "/api/metrics", "requestContext": {"http": {"method": "GET"}}}, store=store)["body"])
            self.assertGreaterEqual(metrics["metrics"]["events_processed"], 1)
            self.assertGreaterEqual(metrics["metrics"]["dlq_depth"], 1)

    def test_regret_ratio_hindi_whatsapp_and_dispatcher_stream_notifier(self) -> None:
        from unittest.mock import MagicMock, patch
        from backend.core.probability_engine import evaluate_connection
        from backend.core.strands_briefing import synthesize_trip_briefing
        from backend.handlers.dispatcher import lambda_handler as dispatch_handler
        from backend.handlers.stream_notifier import lambda_handler as stream_handler
        from backend.handlers.telemetry_tick import lambda_handler as tick_worker

        early = evaluate_connection(40, 20, 18, 120, "adjacent_footbridge", "solo_light", regret_ratio=6.0)
        late = evaluate_connection(40, 20, 18, 120, "adjacent_footbridge", "solo_light", regret_ratio=1.5)
        self.assertLess(early.optimal_miss_threshold_pct, late.optimal_miss_threshold_pct)
        self.assertGreaterEqual(early.latest_decision_min, 0)
        self.assertIn("25%", early.sensitivity_note)

        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=Path(tmp))
            trip = store.get_trip("trip-del-cnb-01")
            briefing = synthesize_trip_briefing(trip, early.to_dict())
            self.assertTrue(briefing["voice_brief_hi"])
            self.assertIn("FogLine", briefing["whatsapp_text"])

            disp = dispatch_handler({}, store=store)
            self.assertEqual(disp["status"], "ok")
            self.assertEqual(disp["due_trips"], 4)
            self.assertGreaterEqual(len(disp["train_keys"]), 1)

            sqs_tick = tick_worker(
                {"Records": [{"body": json.dumps({"trip_ids": ["trip-del-cnb-01"], "delta_min": 5.0})}]},
                store=store,
            )
            self.assertEqual(sqs_tick["status"], "ok")
            self.assertEqual(sqs_tick["trips_evaluated"], 1)

        mock_sns = MagicMock()
        with patch("backend.handlers.stream_notifier._get_sns_client", return_value=mock_sns), \
             patch.dict("os.environ", {"ALERT_TOPIC_ARN": "arn:aws:sns:ap-southeast-2:000000000000:fogline"}):
            stream_res = stream_handler(
                {
                    "Records": [
                        {
                            "eventName": "INSERT",
                            "dynamodb": {
                                "NewImage": {
                                    "message": {"S": "Connection AT RISK at CNB"},
                                    "decision_state": {"S": "ALERT_SWITCH_NOW"},
                                    "junction": {"S": "CNB"},
                                }
                            },
                        }
                    ]
                }
            )
            self.assertEqual(stream_res["sns_published"], 1)
            mock_sns.publish.assert_called_once()

    def test_backtest_and_one_tap_feedback_calibration(self) -> None:
        from unittest.mock import MagicMock, patch
        from backend.handlers.stream_notifier import lambda_handler as stream_handler

        with tempfile.TemporaryDirectory() as tmp:
            store = LocalStore(data_dir=Path(tmp))
            bt = json.loads(trip_api({"rawPath": "/api/backtest", "requestContext": {"http": {"method": "GET"}}}, store=store)["body"])
            self.assertEqual(bt["total_trips"], 60)
            self.assertIn("tuned_heuristic", bt)
            self.assertGreater(bt["fogline"]["warned_in_time"], bt["tuned_heuristic"]["warned_in_time"])
            self.assertLessEqual(bt["fogline"]["false_alarms"], bt["tuned_heuristic"]["false_alarms"])
            self.assertGreater(bt["lead_time_gain_vs_tuned_min"], 0.0)

            with patch.dict("os.environ", {"DEMO_DISPATCH_KEY": "secret-demo-key"}):
                pub_eval = trip_api(
                    {
                        "rawPath": "/api/trips/evaluate",
                        "requestContext": {"http": {"method": "POST"}},
                        "body": json.dumps({"reported_delay_min": 42, "ping_age_min": 35, "visibility_m": 65}),
                    },
                    store=store,
                )
                self.assertEqual(pub_eval["statusCode"], 200)
                self.assertFalse(json.loads(pub_eval["body"])["alert"]["notify_external"])

            mock_sns = MagicMock()
            with patch("backend.handlers.stream_notifier._get_sns_client", return_value=mock_sns), \
                 patch.dict("os.environ", {"ALERT_TOPIC_ARN": "arn:aws:sns:ap-southeast-2:000000000000:fogline"}):
                blocked = stream_handler(
                    {
                        "Records": [
                            {
                                "eventName": "INSERT",
                                "dynamodb": {
                                    "NewImage": {
                                        "message": {"S": "Public test"},
                                        "notify_external": {"BOOL": False},
                                    }
                                },
                            }
                        ]
                    }
                )
                self.assertEqual(blocked["skipped_public"], 1)
                mock_sns.publish.assert_not_called()

            bad_fb = trip_api(
                {
                    "rawPath": "/api/trips/trip-del-cnb-01/feedback",
                    "requestContext": {"http": {"method": "POST"}},
                    "body": json.dumps({"caught": "maybe"}),
                },
                store=store,
            )
            self.assertEqual(bad_fb["statusCode"], 400)

            ok_fb = json.loads(
                trip_api(
                    {
                        "rawPath": "/api/trips/trip-del-cnb-01/feedback",
                        "requestContext": {"http": {"method": "POST"}},
                        "body": json.dumps({"caught": False}),
                    },
                    store=store,
                )["body"]
            )
            self.assertEqual(ok_fb["calibration"]["live_user_taps"], 1)
            cal = json.loads(trip_api({"rawPath": "/api/calibration", "requestContext": {"http": {"method": "GET"}}}, store=store)["body"])
            self.assertEqual(cal["live_user_taps"], 1)


if __name__ == "__main__":
    unittest.main()
